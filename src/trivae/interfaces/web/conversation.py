"""Conversation 管理与来源查看的 route 实现。

数据全部来自正式 Conversation Store / Application facade；
删除只影响 AI conversation 聚合，canonical chat 数据不可通过本接口触碰。
"""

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
    """把 Conversation Store 的分类异常映射为稳定 API 错误信封。"""

    return HTTPException(status_code=status_code, detail={"error_code": error_code, "message": str(exc)})


@contextmanager
def _map_conversation_store_errors() -> Iterator[None]:
    """把 Conversation Store 常见异常统一映射为稳定的 HTTP 错误。"""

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
    """把 GET /api/conversations 的 bounded selector 编译为 domain selector。

    只接受 ``scope_mode``/``session_id``；start/end/max_results 等 ExecutionScope
    字段不属于 list selector，无法通过 query params 穿透。
    """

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
    """当前 scope 的侧栏 conversation 列表（filter → order → limit）。"""

    try:
        selector = compile_conversation_list_selector(scope_mode, session_id)
    except WebScopeError as exc:
        raise HTTPException(
            status_code=422,
            detail={"error_code": "CONVERSATION_SCOPE_SELECTOR_INVALID", "message": str(exc)},
        ) from exc
    if selector.allowed_session_ids is not None:
        # selector 的 session 必须是 canonical catalog 中的真实 Source Session；
        # 历史遗留的未知 ID 不能通过列表接口伪装成合法导航范围。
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
    """New Chat：先创建带 trusted scope 的 conversation，再在其上发送 query。"""

    try:
        with _map_conversation_store_errors():
            scope = payload.scope.to_scope()
            conversation = application.create_conversation(scope)
    except ValueError as exc:
        raise _conversation_http_error(exc, 422, "SCOPE_INVALID") from exc
    return project_conversation(conversation)


def read_conversation(application: TrivaeApplication, conversation_id: str) -> dict[str, object]:
    """Open/Resume conversation：完整历史 + sources + trace 引用。"""

    with _map_conversation_store_errors():
        conversation = application.read_conversation(conversation_id)
    return project_conversation(conversation)


def rename_conversation(
    application: TrivaeApplication,
    conversation_id: str,
    payload: ConversationRenameRequest,
) -> dict[str, object]:
    """更新 AI conversation 的 title 与/或 archived 状态。"""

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
    """Delete 只删除 AI conversation；绝不触碰 canonical chat messages。"""

    with _map_conversation_store_errors():
        application.delete_conversation(conversation_id)
    return {"status": "deleted", "conversation_id": conversation_id}


def _load_scoped_assistant_message(
    application: TrivaeApplication,
    conversation_id: str,
    ordinal: int,
) -> tuple[ExecutionScope, Any]:
    """在 trusted scope 内加载指定 ordinal 的 assistant 消息与 artifact。"""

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
    """来源上下文 drill-down：在 conversation 的 trusted scope 内重读 canonical 消息。"""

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
    """批量读取一条回答全部引用来源消息的完整 canonical 正文（供复制回答与消息使用）。"""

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
    """命中转发子消息时，顺带读取外层转发消息在群聊里的前后邻居，便于看清触发上下文。"""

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
) -> str | None:
    """将划词引用追问解析为可信消息锚点探索提示；不绕过本轮工具核验约束。"""

    if quote is None or not conversation_id:
        return None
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
            line = f'- message_id="{ref.internal_message_id}" ({author}, {ts_text}; {reply_note})'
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
    return "\n".join(lines)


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
