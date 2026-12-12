"""semantic_search Capability：trusted scope 校验后委托 Semantic Retrieval。"""

from __future__ import annotations

from trivae.capabilities.contracts import (
    CapabilityContractError,
    CapabilityMetadata,
    ExecutionScope,
    SemanticSearchInput,
)
from trivae.capabilities.scope import search_scope
from trivae.config.limits import MAX_SEMANTIC_RESULT_LIMIT
from trivae.retrieval.semantic.contracts import SemanticQuery, SemanticRetrievalResult
from trivae.retrieval.semantic.retrieval import SemanticRetrieval


class SemanticSearchCapability:
    """让 Agent 明确选择 conceptual semantic retrieval，不把策略塞进旧工具参数。"""

    metadata = CapabilityMetadata(
        name="semantic_search",
        description=(
            "Search conversation meaning with local semantic embeddings. "
            "Use when wording differs from the question; use lexical_search for exact terms."
        ),
        bounded=True,
        input_fields=(
            "query",
            "session_ids",
            "start_timestamp",
            "end_timestamp",
            "sender_user_ids",
            "message_types",
            "source_message_id",
            "reply_to_source_message_id",
            "limit",
            "context_before",
            "context_after",
            "dense_top_k",
            "time_range",
        ),
    )

    def __init__(self, retrieval: SemanticRetrieval) -> None:
        self.retrieval = retrieval

    def execute(self, request: SemanticSearchInput, scope: ExecutionScope) -> SemanticRetrievalResult:
        """继承 trusted scope，并让 SemanticQuery 保留完整可追踪字段。"""

        effective_maximum = min(scope.max_results, MAX_SEMANTIC_RESULT_LIMIT)
        if request.limit > effective_maximum:
            raise CapabilityContractError(
                f"requested semantic limit exceeds trusted maximum {effective_maximum}"
            )
        filters, window = search_scope(request, scope, self.retrieval)
        query = SemanticQuery(
            query=request.query,
            session_ids=filters.session_ids,
            start_timestamp=filters.start_timestamp,
            end_timestamp=filters.end_timestamp,
            sender_user_ids=request.sender_user_ids,
            message_types=request.message_types,
            source_message_id=request.source_message_id,
            reply_to_source_message_id=request.reply_to_source_message_id,
            limit=request.limit,
            message_limit=scope.max_results,
            context_before=request.context_before,
            context_after=request.context_after,
            dense_top_k=request.dense_top_k,
            resolved_time_range=window,
        )
        return self.retrieval.search(query)
