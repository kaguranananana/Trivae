from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from fastapi import HTTPException

from trivae.bootstrap.application import TrivaeApplication
from trivae.capabilities.contracts import ExecutionScope, format_timestamp_beijing
from trivae.capabilities.scope import scope_filters
from trivae.conversation.contracts import (
    ConversationError,
    ConversationNotFoundError,
    ConversationPersistenceError,
    ConversationScopeError,
    ConversationScopeSelector,
)
from trivae.query.evidence import (
    MessageSource,
    SourceInspectionError,
    answer_source_summaries,
)
from trivae.retrieval.structured import MessageProjection, RetrievalError

from .contracts import ConversationCreateRequest, ConversationRenameRequest, FollowUpQuoteRequest, WebScopeError
from .projection import project_context_messages, project_conversation, project_conversation_summary

MAX_CONVERSATION_CONTEXT_BEFORE = 5
MAX_CONVERSATION_CONTEXT_AFTER = 5


def _conversation_http_error(exc: Exception, status_code: int, error_code: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"error_code": error_code, "message": str(exc)})


@contextmanager
def _map_conversation_store_errors() -> Iterator[None]:
    try:
        yield
    except ConversationNotFoundError as exc:
        raise _conversation_http_error(exc, 404, "CONVERSATION_NOT_FOUND") from exc
    except ConversationPersistenceError as exc:
        raise _conversation_http_error(exc, 500, "CONVERSATION_STORE_ERROR") from exc


def compile_conversation_list_selector(
    scope_mode: str | None,
    session_id: str | None,
) -> ConversationScopeSelector:
    if scope_mode == "all":
        if session_id is not None:
            raise WebScopeError("scope_mode 'all' does not accept session_id")
        return ConversationScopeSelector(allowed_session_ids=None)
    if scope_mode == "sessions":
        if session_id is None or not session_id.strip():
            raise WebScopeError("scope_mode 'sessions' requires a non-empty session_id")
        return ConversationScopeSelector(allowed_session_ids=(session_id,))
    raise WebScopeError("scope_mode must be 'all' or 'sessions'")


def list_conversations(
    application: TrivaeApplication,
    *,
    scope_mode: str | None,
    session_id: str | None,
    limit: int,
    query: str = "",
    offset: int = 0,
    archived: bool = False,
) -> list[dict[str, object]]:
    try:
        selector = compile_conversation_list_selector(scope_mode, session_id)
        if application.weflow_mode and selector.allowed_session_ids is None:
            raise WebScopeError("请选择一个微信群查看对话。")
    except WebScopeError as exc:
        raise HTTPException(
            status_code=422,
            detail={"error_code": "CONVERSATION_SCOPE_SELECTOR_INVALID", "message": str(exc)},
        ) from exc
    if selector.allowed_session_ids is not None:
        catalog_ids = {session.session_id for session in application.list_sessions()}
        requested = selector.allowed_session_ids
        missing = next((item for item in requested if item not in catalog_ids), None)
        if missing is not None:
            raise HTTPException(
                status_code=404,
                detail={
                    "error_code": "SOURCE_SESSION_NOT_FOUND",
                    "message": f"source session does not exist: {missing}",
                },
            )
    with _map_conversation_store_errors():
        summaries = application.list_conversations(
            limit, selector=selector, query=query, offset=offset, archived=archived
        )
    return [project_conversation_summary(summary) for summary in summaries]


def create_conversation(application: TrivaeApplication, payload: ConversationCreateRequest) -> dict[str, object]:
    try:
        with _map_conversation_store_errors():
            scope = payload.scope.to_scope()
            conversation = application.create_conversation(scope)
    except ValueError as exc:
        raise _conversation_http_error(exc, 422, "SCOPE_INVALID") from exc
    return project_conversation(conversation)


def read_conversation(application: TrivaeApplication, conversation_id: str) -> dict[str, object]:
    with _map_conversation_store_errors():
        conversation = application.read_conversation(conversation_id)
    return project_conversation(conversation)


def rename_conversation(
    application: TrivaeApplication,
    conversation_id: str,
    payload: ConversationRenameRequest,
) -> dict[str, object]:
    with _map_conversation_store_errors():
        conversation = None
        if payload.title is not None:
            conversation = application.rename_conversation(conversation_id, payload.title)
        if payload.archived is not None:
            conversation = application.set_conversation_archived(conversation_id, payload.archived)
        if conversation is None:
            conversation = application.read_conversation(conversation_id)
    return project_conversation(conversation)


def delete_conversation(application: TrivaeApplication, conversation_id: str) -> dict[str, object]:
    with _map_conversation_store_errors():
        application.delete_conversation(conversation_id)
    return {"status": "deleted", "conversation_id": conversation_id}


def _load_scoped_assistant_message(
    application: TrivaeApplication,
    conversation_id: str,
    ordinal: int,
) -> tuple[ExecutionScope, Any]:
    try:
        get_message = getattr(application.conversation_store, "get_message_with_scope", None)
        if callable(get_message):
            conversation_scope, message = get_message(conversation_id, ordinal)
        else:
            conversation = application.read_conversation(conversation_id)
            conversation_scope = conversation.scope
            message = next((item for item in conversation.messages if item.ordinal == ordinal), None)
    except ConversationNotFoundError as exc:
        raise _conversation_http_error(exc, 404, "CONVERSATION_NOT_FOUND") from exc
    if conversation_scope is None:
        raise _conversation_http_error(
            ConversationScopeError("conversation scope metadata is unavailable"),
            409,
            "CONVERSATION_SCOPE_MISSING",
        )
    if message is None or message.answer_artifact is None:
        raise HTTPException(
            status_code=404,
            detail={"error_code": "MESSAGE_NOT_FOUND", "message": "assistant message is unavailable"},
        )
    return conversation_scope, message


def inspect_source_context(
    application: TrivaeApplication,
    conversation_id: str,
    ordinal: int,
    source_index: int,
    *,
    before: int = 2,
    after: int = 2,
) -> dict[str, object]:
    scope, message = _load_scoped_assistant_message(application, conversation_id, ordinal)
    summary = next(
        (item for item in answer_source_summaries(message.answer_artifact) if item.index == source_index),
        None,
    )
    if summary is None or not isinstance(summary.reference, MessageSource):
        raise HTTPException(
            status_code=404,
            detail={
                "error_code": "SOURCE_NOT_INSPECTABLE",
                "message": "source is unavailable or does not reference a message",
            },
        )
    before_bounded = max(0, min(before, MAX_CONVERSATION_CONTEXT_BEFORE))
    after_bounded = max(0, min(after, MAX_CONVERSATION_CONTEXT_AFTER))
    try:
        messages = application.inspect_message_source(summary.reference, scope, before=before_bounded, after=after_bounded)
    except SourceInspectionError as exc:
        raise _conversation_http_error(exc, 409, "SOURCE_INSPECTION_FAILED") from exc
    except ConversationError as exc:
        raise _conversation_http_error(exc, 500, "CONVERSATION_STORE_ERROR") from exc
    outer_before, outer_after = _read_forward_outer_neighbors(
        application,
        summary.reference,
        scope,
        before=before_bounded,
        after=after_bounded,
    )
    payload = project_context_messages(
        messages,
        target_internal_message_id=summary.reference.internal_message_id,
        outer_before=outer_before,
        outer_after=outer_after,
    )
    return {"source_index": source_index, **payload}


def inspect_source_messages(
    application: TrivaeApplication,
    conversation_id: str,
    ordinal: int,
) -> dict[str, object]:
    scope, message = _load_scoped_assistant_message(application, conversation_id, ordinal)
    items: list[dict[str, object]] = []
    for summary in answer_source_summaries(message.answer_artifact):
        ref = summary.reference
        if not isinstance(ref, MessageSource):
            continue
        try:
            loaded = application.inspect_message_source(ref, scope, before=0, after=0)
            target = next((m for m in loaded if m.internal_message_id == ref.internal_message_id), None)
            if target is not None:
                items.append({"index": summary.index, "content": target.normalized_content, "truncated": False})
                continue
        except SourceInspectionError:
            pass
        except ConversationError as exc:
            raise _conversation_http_error(exc, 500, "CONVERSATION_STORE_ERROR") from exc
        if ref.snapshot is not None:
            items.append({
                "index": summary.index,
                "content": ref.snapshot.excerpt,
                "truncated": ref.snapshot.excerpt_truncated,
            })
    return {"messages": items}


def _read_forward_outer_neighbors(
    application: TrivaeApplication,
    source: MessageSource,
    scope: ExecutionScope,
    *,
    before: int,
    after: int,
) -> tuple[tuple[MessageProjection, ...], tuple[MessageProjection, ...]]:
    snapshot = source.snapshot
    if snapshot is None or snapshot.forward is None:
        return (), ()
    root_message_id = snapshot.forward.root_message_id
    if not root_message_id or root_message_id == source.internal_message_id:
        return (), ()
    read_repo = getattr(application, "read_repository", None)
    read_context = getattr(read_repo, "read_message_context_scoped", None)
    if not callable(read_context):
        return (), ()
    try:
        outer_messages = read_context(
            source.session_id,
            root_message_id,
            before,
            after,
            scope_filters(scope),
        )
    except (RetrievalError, ValueError):
        return (), ()
    root_idx = next((idx for idx, msg in enumerate(outer_messages) if msg.internal_message_id == root_message_id), None)
    if root_idx is None:
        return (), ()
    return tuple(outer_messages[:root_idx]), tuple(outer_messages[root_idx + 1 :])


def build_follow_up_exploration_hint(
    application: TrivaeApplication,
    conversation_id: str | None,
    quote: FollowUpQuoteRequest | None,
    scope: ExecutionScope,
) -> tuple[str | None, tuple[tuple[str, str], ...]]:
    if quote is None or not conversation_id:
        return None, ()
    message = None
    try:
        if quote.source_message_ordinal is not None:
            get_message = getattr(application.conversation_store, "get_message_with_scope", None)
            if callable(get_message):
                _, message = get_message(conversation_id, quote.source_message_ordinal)
            else:
                conv = application.read_conversation(conversation_id)
                message = next((m for m in conv.messages if m.ordinal == quote.source_message_ordinal), None)
        else:
            conv = application.read_conversation(conversation_id)
            message = next((m for m in reversed(conv.messages) if m.role == "assistant"), None)
    except (ConversationNotFoundError, ConversationError):
        message = None

    anchor_lines: list[str] = []
    locators: list[tuple[str, str]] = []
    if message is not None and message.answer_artifact is not None and quote.source_indices:
        summaries_by_idx = {s.index: s for s in answer_source_summaries(message.answer_artifact)}
        for idx in quote.source_indices:
            summary = summaries_by_idx.get(idx)
            if summary is None or not isinstance(summary.reference, MessageSource):
                continue
            ref = summary.reference
            if scope.allowed_session_ids is not None and ref.session_id not in scope.allowed_session_ids:
                continue
            snap = ref.snapshot
            author = snap.author_display if snap and snap.author_display else "unknown"
            ts_text = format_timestamp_beijing(snap.timestamp_ms) if snap is not None else "unknown-time"
            has_platform_id = bool(snap is not None and snap.source_message_id)
            reply_note = "replies supported" if has_platform_id else "no platform id; do not set include_replies=true"
            locator = ref.internal_message_id
            if application.weflow_mode:
                locator = f"previous-{idx}"
                locators.append((locator, ref.internal_message_id))
            line = f'- message_id="{locator}" ({author}, {ts_text}; {reply_note})'
            if snap is not None and snap.forward is not None and snap.forward.root_message_id != ref.internal_message_id:
                root_reply = (
                    "replies supported" if snap.forward.root_source_message_id else "do not set include_replies=true"
                )
                line += f' [forwarded; outer root_message_id="{snap.forward.root_message_id}" ({root_reply})]'
            anchor_lines.append(line)

    lines = [
        "[Follow-up exploration hint — NOT citable evidence until retrieved via tools in this run]",
        f"The user highlighted and quoted the following excerpt from a prior assistant answer to drill deeper:\n«{quote.text}»",
    ]
    if anchor_lines:
        lines.append(
            "Starting message anchors from that section (use `get_message_context` with `message_id`—only set "
            "`include_replies=true` on anchors marked `replies supported`, and inspect `outer root_message_id` "
            "for surrounding group chat when forwarded—plus targeted search if needed to explore the full discussion before answering):"
        )
        lines.extend(anchor_lines)
    else:
        lines.append(
            "Search and read the original chat messages relevant to this quoted excerpt in this run before answering."
        )
    return "\n".join(lines), tuple(locators)


__all__ = [
    "build_follow_up_exploration_hint",
    "create_conversation",
    "delete_conversation",
    "inspect_source_context",
    "inspect_source_messages",
    "list_conversations",
    "read_conversation",
    "rename_conversation",
]
