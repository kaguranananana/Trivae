from __future__ import annotations

from dataclasses import replace
from time import perf_counter

from trivae.capabilities.contracts import (
    CapabilityContractError,
    CapabilityMetadata,
    CapabilityScopeError,
    ExecutionScope,
    GetMessageContextInput,
)
from trivae.capabilities.scope import scope_filters
from trivae.retrieval.context import (
    MAX_CONTEXT_EXPANSION_MESSAGES,
    ContextExpander,
    MessageContextResult,
)
from trivae.retrieval.structured import (
    CanonicalReadRepository,
    Coverage,
    MessageHit,
    RetrievalMetadata,
    message_sort_key,
)


class MessageContextNotFound(CapabilityContractError):
    error_code = "MESSAGE_NOT_FOUND"


class GetMessageContextCapability:
    metadata = CapabilityMetadata(
        name="get_message_context",
        description=(
            "Recover a larger but bounded same-conversation context around a known message_id. "
            "Use only after lexical_search or semantic_search returned an important message whose "
            "local context is insufficient; include_replies=true retrieves direct replies beyond the local window. "
            "Do not call mechanically for every hit."
        ),
        bounded=True,
        input_fields=("message_id", "source_id", "context_before", "context_after", "include_replies",
                      "content_offset", "content_limit"),
    )

    def __init__(
        self,
        repository: CanonicalReadRepository,
        context_expander: ContextExpander | None = None,
    ) -> None:
        self.repository = repository
        self.context_expander = context_expander or ContextExpander(repository)

    def execute(self, request: GetMessageContextInput, scope: ExecutionScope) -> MessageContextResult:
        if not isinstance(request, GetMessageContextInput):
            raise CapabilityContractError("get_message_context received an invalid request type")
        reader = getattr(self.repository, "read_message_by_id", None)
        if not callable(reader):
            raise RuntimeError("canonical read repository does not provide message lookup")

        started = perf_counter()
        anchor = reader(request.message_id)
        if anchor is None:
            raise MessageContextNotFound(f"message_id does not exist: {request.message_id}")
        if not _scope_allows_anchor(anchor, scope):
            raise CapabilityScopeError("message_id is outside trusted data access scope")
        if request.include_replies and anchor.source_message_id is None:
            raise CapabilityContractError("reply lookup requires an anchor source_message_id")

        result_limit = min(scope.max_results, MAX_CONTEXT_EXPANSION_MESSAGES)
        expansion = self.context_expander.expand(
            hits=(MessageHit(anchor, (), 0.0, "context_anchor"),),
            before=request.context_before,
            after=request.context_after,
            limit=result_limit,
            scope=scope_filters(scope),
        )
        messages = expansion.messages
        truncated = expansion.truncated
        candidate_count = expansion.candidate_count
        parent_reader = getattr(self.repository, "read_message_reply_targets_for_anchors", None)
        if (
            callable(parent_reader)
            and anchor.reply_to_source_message_id is not None
            and (request.context_before > 0 or request.include_replies)
            and result_limit > 1
        ):
            parents = parent_reader((anchor,), scope_filters(scope), 1)
            existing_ids = {message.internal_message_id for message in messages}
            missing_parents = tuple(p for p in parents if p.internal_message_id not in existing_ids)
            if missing_parents:
                selected_map = {anchor.internal_message_id: anchor}
                for message in (*missing_parents, *messages):
                    if len(selected_map) < result_limit:
                        selected_map[message.internal_message_id] = message
                messages = tuple(sorted(selected_map.values(), key=message_sort_key))
                candidate_count += len(missing_parents)
                truncated = truncated or any(
                    message.internal_message_id not in selected_map for message in expansion.messages
                )
        reply_details: dict[str, object] = {"include_replies": request.include_replies}
        if request.include_replies:
            replies = self.repository.read_message_replies_scoped(anchor, scope_filters(scope), result_limit)
            prior_messages = messages
            candidate_count = len({message.internal_message_id for message in (*prior_messages, *replies, anchor)})
            selected = {anchor.internal_message_id: anchor}
            for message in (*replies, *prior_messages):
                if len(selected) < result_limit:
                    selected[message.internal_message_id] = message
            messages = tuple(sorted(selected.values(), key=message_sort_key))
            returned_replies = sum(message.internal_message_id in selected for message in replies)
            has_more_replies = returned_replies < len(replies)
            truncated = truncated or has_more_replies or any(
                message.internal_message_id not in selected for message in (*expansion.messages, *prior_messages)
            )
            reply_details.update({
                "reply_relation": "direct_only",
                "returned_replies": returned_replies,
                "has_more_replies": has_more_replies,
                "neighbor_candidate_count": expansion.candidate_count,
                "candidate_count_basis": "observed_neighbor_and_reply_union",
                "reply_boundary": "same_session_and_forward_container_within_scope",
            })
        if any(message.session_id != anchor.session_id for message in messages):
            raise RuntimeError("context expansion crossed conversation boundary")

        total_chars = len(anchor.normalized_content)
        if request.content_offset > total_chars:
            raise CapabilityContractError("content_offset is beyond the message content")
        content_end = min(total_chars, request.content_offset + request.content_limit)
        messages = tuple(
            replace(message, normalized_content=message.normalized_content[request.content_offset:content_end])
            if message.internal_message_id == anchor.internal_message_id else message
            for message in messages
        )

        return MessageContextResult(
            strategy="context",
            message_id=anchor.internal_message_id,
            session_id=anchor.session_id,
            messages=messages,
            requested_before=request.context_before,
            requested_after=request.context_after,
            coverage=Coverage(status="complete", basis="canonical_store"),
            partial=expansion.partial,
            truncated=truncated,
            metadata=RetrievalMetadata(
                filters={
                    "message_id": request.message_id,
                    "context_before": request.context_before,
                    "context_after": request.context_after,
                    "include_replies": request.include_replies,
                    "content_offset": request.content_offset,
                    "content_limit": request.content_limit,
                    "scope": scope_filters(scope).scope_dict(),
                },
                ordering="timestamp ASC, present seq ASC, missing seq after present seq, internal_message_id ASC",
                latency_ms=(perf_counter() - started) * 1000,
                details={
                    "explicit_deepening": True,
                    "automatic_search_context": False,
                    "anchor_message_id": anchor.internal_message_id,
                    "candidate_count": candidate_count,
                    "result_limit": result_limit,
                    "conversation_boundary": anchor.session_id,
                    "content_page": {"message_id": anchor.internal_message_id,
                        "offset": request.content_offset, "end": content_end, "total_chars": total_chars,
                        "next_offset": content_end if content_end < total_chars else None},
                    **reply_details,
                },
            ),
        )


def _scope_allows_anchor(anchor: object, scope: ExecutionScope) -> bool:
    session_id = getattr(anchor, "session_id", None)
    timestamp = getattr(anchor, "timestamp", None)
    if not isinstance(session_id, str) or not isinstance(timestamp, int):
        raise RuntimeError("canonical message anchor projection is invalid")
    if scope.allowed_session_ids is not None and session_id not in scope.allowed_session_ids:
        return False
    if scope.start_timestamp is not None and timestamp < scope.start_timestamp:
        return False
    if scope.end_timestamp is not None and timestamp >= scope.end_timestamp:
        return False
    return True
