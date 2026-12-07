"""get_message_context Capability：复用 canonical read 与 bounded Context Expansion。"""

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
    ContextReadRepository,
    MessageContextResult,
)
from trivae.retrieval.structured import Coverage, MessageHit, RetrievalMetadata, message_sort_key


class MessageContextNotFound(CapabilityContractError):
    """稳定 message locator 不存在时的显式 Tool contract 错误。"""

    error_code = "MESSAGE_NOT_FOUND"


class GetMessageContextCapability:
    """对已确认的 message 做显式、同 session、bounded context deepening。"""

    metadata = CapabilityMetadata(
        name="get_message_context",
        description=(
            "Recover a larger but bounded same-conversation context around a known message_id. "
            "Use only after lexical_search or semantic_search returned an important message whose "
            "local context is insufficient; include_replies=true retrieves direct replies beyond the local window. "
            "Do not call mechanically for every hit."
        ),
        bounded=True,
        # SDK adapter 可把当前 Tool Result 的 source_id 解析成同一个 canonical message_id。
        input_fields=("message_id", "source_id", "context_before", "context_after", "include_replies",
                      "content_offset", "content_limit"),
    )

    def __init__(
        self,
        repository: ContextReadRepository,
        context_expander: ContextExpander | None = None,
    ) -> None:
        """接收 Application 已拥有的 read port，不在 Capability 内打开数据库连接。"""

        self.repository = repository
        self.context_expander = context_expander or ContextExpander(repository)

    def execute(self, request: GetMessageContextInput, scope: ExecutionScope) -> MessageContextResult:
        """先验证 anchor 属于 trusted scope，再复用统一 ContextExpander。"""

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
        # 没有平台消息 ID 就无法确定回复边，显式报告，不能把不可查误报为没有回复。
        if request.include_replies and anchor.source_message_id is None:
            raise CapabilityContractError("reply lookup requires an anchor source_message_id")

        # scope.max_results 同时约束显式 context 的可返回数量，transport bound 保护 ToolResultRecord。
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
        # 当锚点本身是回复消息且调用方读取了前文或回复关系时，自动补全其上游被回复原消息，避免短回复脱离语境。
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
            # 额外读取一条相对于可用回复槽位的哨兵，以准确披露未返回的回复。
            replies = self.repository.read_message_replies_scoped(anchor, scope_filters(scope), result_limit)
            prior_messages = messages
            # 合并计数只报告实际观察到的唯一候选，不把哨兵查询误称为全部回复总数。
            candidate_count = len({message.internal_message_id for message in (*prior_messages, *replies, anchor)})
            # anchor 与直接回复优先占用原来的总容量，不扩大消息或 Token 预算。
            selected = {anchor.internal_message_id: anchor}
            for message in (*replies, *prior_messages):
                if len(selected) < result_limit:
                    selected[message.internal_message_id] = message
            messages = tuple(sorted(selected.values(), key=message_sort_key))
            returned_replies = sum(message.internal_message_id in selected for message in replies)
            has_more_replies = returned_replies < len(replies)
            # 邻居或先前补入的上游被回复目标被下游回复挤出同样属于截断，必须显式披露。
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
            # repository 跨 conversation boundary 是主链路错误，不能把它投影成正常结果。
            raise RuntimeError("context expansion crossed conversation boundary")

        # 从同一个已校验作用域的Canonical锚点切页，不对搜索预览再切片。
        total_chars = len(anchor.normalized_content)
        if request.content_offset > total_chars:
            raise CapabilityContractError("content_offset is beyond the message content")
        content_end = min(total_chars, request.content_offset + request.content_limit)
        # 只有点名锚点应用正文分页，普通邻居与显式回复仍保持原消息语义。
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
    """在读取 context 前检查 anchor session/time，避免越权 locator 进入 expansion。"""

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
