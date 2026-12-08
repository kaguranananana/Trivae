"""hybrid_search Capability：trusted scope 校验后委托 HybridRetrieval (FTS5 + Dense RRF)。"""

from __future__ import annotations

from trivae.capabilities.contracts import (
    CapabilityContractError,
    CapabilityMetadata,
    ExecutionScope,
    HybridSearchInput,
)
from trivae.capabilities.scope import (
    effective_end,
    effective_sessions,
    effective_start,
    resolve_relative_time_range,
)
from trivae.config.limits import MAX_LEXICAL_RESULT_LIMIT
from trivae.retrieval.hybrid import HybridQuery, HybridRetrieval, HybridRetrievalResult
from trivae.retrieval.structured import ScopeFilters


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
        scoped_sessions = effective_sessions(request, scope)
        if request.time_range is None:
            resolved_time_range = None
            scoped_start = effective_start(request, scope)
            scoped_end = effective_end(request, scope)
        else:
            anchor_scope = ScopeFilters(
                session_ids=scoped_sessions,
                start_timestamp=scope.start_timestamp,
                end_timestamp=scope.end_timestamp,
            )
            latest_timestamp = self.retrieval.repository.latest_message_timestamp(anchor_scope)
            resolved_time_range = resolve_relative_time_range(
                request,
                scope,
                latest_timestamp=latest_timestamp,
            )
            if resolved_time_range is None:
                raise CapabilityContractError("relative time range did not resolve")
            scoped_start = resolved_time_range.start_timestamp
            scoped_end = resolved_time_range.end_timestamp

        query = HybridQuery(
            query=request.query,
            keyword=request.keyword,
            session_ids=scoped_sessions,
            start_timestamp=scoped_start,
            end_timestamp=scoped_end,
            sender_user_ids=request.sender_user_ids,
            message_types=request.message_types,
            limit=request.limit,
            context_before=request.context_before,
            context_after=request.context_after,
            dense_top_k=request.dense_top_k,
            resolved_time_range=None if resolved_time_range is None else resolved_time_range.to_dict(),
        )
        return self.retrieval.search(query)
