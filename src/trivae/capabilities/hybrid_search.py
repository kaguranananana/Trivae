"""hybrid_search Capability：trusted scope 校验后委托 HybridRetrieval (FTS5 + Dense RRF)。"""

from __future__ import annotations

from trivae.capabilities.contracts import (
    CapabilityContractError,
    CapabilityMetadata,
    ExecutionScope,
    HybridSearchInput,
)
from trivae.capabilities.scope import search_scope
from trivae.config.limits import MAX_LEXICAL_RESULT_LIMIT
from trivae.retrieval.hybrid import HybridQuery, HybridRetrieval, HybridRetrievalResult
from trivae.retrieval.structured import SenderFollowups


class HybridSearchCapability:
    """结合 FTS5 精确词法与 Dense 语义向量的单步 RRF 融合检索能力。"""

    metadata = CapabilityMetadata(
        name="hybrid_search",
        description=(
            "Run FTS5 lexical + semantic embedding search together and fuse with RRF. "
            "Best when a topic mixes exact terms with paraphrased discussion."
        ),
        bounded=True,
        input_fields=(
            "query",
            "keyword",
            "session_ids",
            "start_timestamp",
            "end_timestamp",
            "sender_user_ids",
            "message_types",
            "limit",
            "context_before",
            "context_after",
            "dense_top_k",
            "time_range",
            "followups",
        ),
    )

    def __init__(self, retrieval: HybridRetrieval) -> None:
        self.retrieval = retrieval

    def execute(self, request: HybridSearchInput, scope: ExecutionScope) -> HybridRetrievalResult:
        effective_maximum = min(scope.max_results, MAX_LEXICAL_RESULT_LIMIT)
        if request.limit > effective_maximum:
            raise CapabilityContractError(
                f"requested hybrid limit exceeds trusted maximum {effective_maximum}"
            )
        filters, window = search_scope(request, scope, self.retrieval)

        query = HybridQuery(
            query=request.query,
            keyword=request.keyword,
            session_ids=filters.session_ids,
            start_timestamp=filters.start_timestamp,
            end_timestamp=filters.end_timestamp,
            sender_user_ids=request.sender_user_ids,
            message_types=request.message_types,
            limit=request.limit,
            context_before=request.context_before,
            context_after=request.context_after,
            dense_top_k=request.dense_top_k,
            resolved_time_range=window,
            followups=SenderFollowups(request.followups, scope.max_results) if request.followups else None,
        )
        return self.retrieval.search(query)
