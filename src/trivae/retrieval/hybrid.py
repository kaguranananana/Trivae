"""FTS5 词法检索 + Dense 语义检索的 Reciprocal Rank Fusion (RRF) 混合检索。"""

from __future__ import annotations

import math
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Literal

from trivae.config.limits import DEFAULT_LEXICAL_RESULT_LIMIT, MAX_LEXICAL_RESULT_LIMIT, MAX_SEMANTIC_RESULT_LIMIT
from trivae.retrieval.context import ContextExpander, context_scope
from trivae.retrieval.discussion import DiscussionSearch
from trivae.retrieval.lexical import LexicalRetrieval
from trivae.retrieval.semantic.contracts import (
    SemanticIndexStale,
    SemanticIndexUnavailable,
    SemanticQuery,
    SemanticRetrievalResult,
)
from trivae.retrieval.semantic.retrieval import SemanticRetrieval
from trivae.retrieval.structured import (
    Coverage,
    InvalidRetrievalQuery,
    LexicalQuery,
    MessageHit,
    MessageProjection,
    RetrievalMetadata,
    SearchScope,
    message_sort_key,
)
from trivae.retrieval.timing import RetrievalTimer

RRF_K = 60
DEFAULT_RECENCY_HALF_LIFE_DAYS = 30.0
RECENCY_DECAY_FLOOR = 0.70
_MS_PER_DAY = 86_400_000.0


def recency_multiplier(age_days: float, *, half_life_days: float) -> float:
    """按天指数衰减并保留高底线权重，同等相关性时新讨论优先且不淹没强相关旧答案。"""

    if age_days <= 0.0:
        return 1.0
    return RECENCY_DECAY_FLOOR + (1.0 - RECENCY_DECAY_FLOOR) * (0.5 ** (age_days / half_life_days))


@dataclass(frozen=True)
class HybridQuery(SearchScope):
    """混合检索输入：同时接收自然语言 query（语义）与可选精确 keyword（词法）。"""

    query: str = ""
    keyword: str | None = None
    discussion: DiscussionSearch | None = field(default=None, kw_only=True)
    limit: int = DEFAULT_LEXICAL_RESULT_LIMIT
    context_before: int = 0
    context_after: int = 0
    dense_top_k: int = 40
    resolved_time_range: Mapping[str, object] | None = None
    recency_half_life_days: float | None = DEFAULT_RECENCY_HALF_LIFE_DAYS

    def __post_init__(self) -> None:
        super().__post_init__()
        if not isinstance(self.query, str) or not self.query.strip():
            raise InvalidRetrievalQuery("hybrid query must be a non-empty string")
        object.__setattr__(self, "query", self.query.strip())
        if self.keyword is not None:
            if not isinstance(self.keyword, str) or not self.keyword.strip():
                raise InvalidRetrievalQuery("hybrid keyword must be a non-empty string when provided")
            object.__setattr__(self, "keyword", self.keyword.strip())
        if isinstance(self.limit, bool) or not isinstance(self.limit, int) or self.limit <= 0:
            raise InvalidRetrievalQuery("hybrid limit must be a positive integer")
        if self.limit > min(self.message_limit, MAX_LEXICAL_RESULT_LIMIT):
            raise InvalidRetrievalQuery(f"hybrid limit must not exceed {min(self.message_limit, MAX_LEXICAL_RESULT_LIMIT)}")
        if isinstance(self.context_before, bool) or not isinstance(self.context_before, int) or self.context_before < 0:
            raise InvalidRetrievalQuery("context_before must be non-negative")
        if isinstance(self.context_after, bool) or not isinstance(self.context_after, int) or self.context_after < 0:
            raise InvalidRetrievalQuery("context_after must be non-negative")
        if isinstance(self.dense_top_k, bool) or not isinstance(self.dense_top_k, int) or self.dense_top_k <= 0:
            raise InvalidRetrievalQuery("dense_top_k must be a positive integer")
        if self.recency_half_life_days is not None:
            if (
                isinstance(self.recency_half_life_days, bool)
                or not isinstance(self.recency_half_life_days, (int, float))
                or not math.isfinite(self.recency_half_life_days)
                or self.recency_half_life_days <= 0
            ):
                raise InvalidRetrievalQuery("recency_half_life_days must be a positive finite number or None")
            object.__setattr__(self, "recency_half_life_days", float(self.recency_half_life_days))

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            **self.scope_dict(),
            "query": self.query,
            "keyword": self.keyword,
            **({"discussion": self.discussion.to_dict()} if self.discussion else {}),
            "limit": self.limit,
            "context_before": self.context_before,
            "context_after": self.context_after,
            "dense_top_k": self.dense_top_k,
        }
        if self.resolved_time_range is not None:
            payload["resolved_time_range"] = dict(self.resolved_time_range)
        return payload


@dataclass(frozen=True)
class HybridRetrievalResult:
    """FTS5 + Dense RRF 融合结果，保留两路独立覆盖事实与可追踪元数据。"""

    query: HybridQuery
    filters: Mapping[str, object]
    strategy: Literal["hybrid"]
    hits: tuple[MessageHit, ...]
    expanded_messages: tuple[MessageProjection, ...]
    primary_message_ids: tuple[str, ...]
    total_hits: int
    returned_messages: int
    lexical_hit_count: int
    semantic_hit_count: int
    coverage: Coverage
    partial: bool
    truncated: bool
    metadata: RetrievalMetadata


class HybridRetrieval:
    """在单次工具调用内并行聚合 FTS5 词法命中与 Dense 语义命中，并用 RRF 融合排序。"""

    def __init__(
        self,
        lexical_retrieval: LexicalRetrieval,
        semantic_retrieval: SemanticRetrieval,
        context_expander: ContextExpander | None = None,
    ) -> None:
        self.lexical_retrieval = lexical_retrieval
        self.semantic_retrieval = semantic_retrieval
        self.repository = lexical_retrieval.repository
        self.context_expander = context_expander or ContextExpander(self.repository)

    def search(self, query: HybridQuery) -> HybridRetrievalResult:
        timer = RetrievalTimer()
        scope_kwargs = {
            "session_ids": query.session_ids,
            "start_timestamp": query.start_timestamp,
            "end_timestamp": query.end_timestamp,
            "sender_user_ids": query.sender_user_ids,
            "message_types": query.message_types,
            "source_message_id": query.source_message_id,
            "reply_to_source_message_id": query.reply_to_source_message_id,
            "resolved_time_range": query.resolved_time_range,
        }
        lex_keyword = query.keyword or query.query
        lex_limit = min(max(query.limit * 2, 40), MAX_LEXICAL_RESULT_LIMIT)
        lex_query = LexicalQuery(
            keyword=lex_keyword,
            discussion=query.discussion,
            limit=lex_limit,
            context_before=0,
            context_after=0,
            **scope_kwargs,  # type: ignore[arg-type]
        )
        sem_limit = min(max(query.limit, 10), MAX_SEMANTIC_RESULT_LIMIT)
        sem_query = SemanticQuery(
            query=query.query,
            limit=sem_limit,
            context_before=0,
            context_after=0,
            dense_top_k=query.dense_top_k,
            **scope_kwargs,  # type: ignore[arg-type]
        )
        # 利用线程隔离只读连接池，真正并行执行 FTS5 词法与 Dense 语义召回。
        semantic_error: SemanticIndexStale | SemanticIndexUnavailable | None = None
        semantic_timing: dict[str, object] = {}

        def search_semantic() -> SemanticRetrievalResult:
            # 即使降级，也记录工作线程实际耗时，不把等待词法分支的时间算进来。
            branch = RetrievalTimer()
            try:
                result = self.semantic_retrieval.search(sem_query)
                semantic_timing.update(result.metadata.stage_timings_ms)
                return result
            finally:
                semantic_timing["total"] = branch.elapsed_ms()

        timer.mark("prepare")
        with ThreadPoolExecutor(max_workers=2) as executor:
            lex_future = executor.submit(self.lexical_retrieval.search, lex_query)
            sem_future = executor.submit(search_semantic)
            lex_result = lex_future.result()
            try:
                sem_result = sem_future.result()
            except (SemanticIndexStale, SemanticIndexUnavailable) as exc:
                sem_result = None
                semantic_error = exc

        timer.mark("parallel")
        messages_by_id: dict[str, MessageProjection] = {}
        lex_hits_by_id: dict[str, MessageHit] = {}
        lex_ranks: dict[str, int] = {}
        for rank, hit in enumerate(lex_result.hits, start=1):
            mid = hit.message.internal_message_id
            messages_by_id.setdefault(mid, hit.message)
            lex_hits_by_id.setdefault(mid, hit)
            lex_ranks.setdefault(mid, rank)

        sem_ranks: dict[str, int] = {}
        if sem_result is not None:
            sem_by_id = {m.internal_message_id: m for m in sem_result.expanded_messages}
            for rank, mid in enumerate(sem_result.primary_message_ids, start=1):
                if mid in sem_by_id:
                    messages_by_id.setdefault(mid, sem_by_id[mid])
                    sem_ranks.setdefault(mid, rank)

        # 仅在未指定历史时间范围时启用按天衰减；显式查历史时间窗时保持原始相关性排序。
        apply_recency = (
            query.recency_half_life_days is not None
            and query.start_timestamp is None
            and query.end_timestamp is None
            and bool(messages_by_id)
        )
        anchor_ts = max(m.timestamp for m in messages_by_id.values()) if apply_recency else 0
        half_life = query.recency_half_life_days or DEFAULT_RECENCY_HALF_LIFE_DAYS

        fused: list[tuple[float, tuple[object, ...], str]] = []
        for mid, message in messages_by_id.items():
            score = 0.0
            if mid in lex_ranks:
                score += 1.0 / (RRF_K + lex_ranks[mid])
            if mid in sem_ranks:
                score += 1.0 / (RRF_K + sem_ranks[mid])
            if apply_recency:
                age_days = max(0.0, (anchor_ts - message.timestamp) / _MS_PER_DAY)
                score *= recency_multiplier(age_days, half_life_days=half_life)
            fused.append((-score, message_sort_key(message), mid))
        fused.sort(key=lambda item: (item[0], item[1]))

        selected = fused[: query.limit]
        hits = tuple(
            lex_hits_by_id[mid]
            if semantic_error is not None and not apply_recency and mid in lex_hits_by_id
            else MessageHit(
                message=messages_by_id[mid],
                matched_terms=lex_hits_by_id[mid].matched_terms if mid in lex_ranks else (),
                score=round(-neg_score, 6),
                score_type="rrf_recency" if apply_recency else "rrf",
            )
            for neg_score, _, mid in selected
        )
        primary_ids = tuple(hit.message.internal_message_id for hit in hits)

        timer.mark("fusion")
        expansion = None
        if (query.context_before > 0 or query.context_after > 0) and hits:
            expansion = self.context_expander.expand(
                hits,
                before=query.context_before,
                after=query.context_after,
                limit=query.message_limit,
                scope=context_scope(query),
                search=True,
            )
            expanded_messages = expansion.messages
            exp_partial, exp_truncated = expansion.partial, expansion.truncated
            timer.mark("context")
        else:
            expanded_messages = tuple(hit.message for hit in hits)
            exp_partial, exp_truncated = False, False

        total_fused = len(fused)
        sem_truncated = False if sem_result is None else sem_result.truncated
        sem_partial = True if semantic_error is not None else (False if sem_result is None else sem_result.partial)
        truncated = total_fused > len(hits) or lex_result.truncated or sem_truncated or exp_truncated
        partial = truncated or lex_result.partial or sem_partial or exp_partial
        sem_gaps: tuple[str, ...]
        if semantic_error is not None:
            sem_gaps = (
                "semantic_index_stale"
                if isinstance(semantic_error, SemanticIndexStale)
                else "semantic_index_unavailable",
            )
        else:
            sem_gaps = () if sem_result is None else sem_result.coverage.known_gaps
        known_gaps = tuple(dict.fromkeys((*lex_result.coverage.known_gaps, *sem_gaps)))
        coverage_status: Literal["complete", "partial"] = "partial" if partial else "complete"
        coverage_basis = (
            "canonical_plus_lexical_index"
            if semantic_error is not None
            else "canonical_plus_lexical_and_semantic_index"
        )
        details: dict[str, object] = {
            "returned_hits": len(hits),
            **(expansion.diagnostics() if expansion else {}),
            "lexical_total_hits": lex_result.total_hits,
            "search_keywords": lex_result.metadata.details.get("search_keywords"),
            "lexical_candidates": len(lex_ranks),
            "semantic_candidates": len(sem_ranks),
            "rrf_k": RRF_K,
            "fused_unique_candidates": total_fused,
            "lexical_ordering": lex_result.metadata.ordering,
        }
        if sem_result is not None:
            details["semantic_ordering"] = sem_result.metadata.ordering
        if lex_result.total_hits == 0 and (term_counts := lex_result.metadata.details.get("zero_hit_term_counts")) is not None:
            details["zero_hit_term_counts"] = term_counts
        if semantic_error is not None:
            details["semantic_degraded"] = True
            details["semantic_error_code"] = semantic_error.error_code
            details["semantic_error_message"] = str(semantic_error)
        elif sem_result is not None and sem_result.metadata.details.get("semantic_index_lagging"):
            details["semantic_index_lagging"] = True
            details["semantic_indexed_revision"] = sem_result.metadata.details.get("semantic_indexed_revision")
            details["semantic_lag_message_count"] = sem_result.metadata.details.get("semantic_lag_message_count")
        if apply_recency:
            details["recency_half_life_days"] = half_life
            details["recency_decay_floor"] = RECENCY_DECAY_FLOOR
        if query.resolved_time_range is not None:
            details["resolved_time_range"] = dict(query.resolved_time_range)

        if semantic_error is not None:
            ordering = (
                "rrf(lexical_rank) * recency DESC (semantic_degraded)"
                if apply_recency
                else f"{lex_result.metadata.ordering} (semantic_degraded)"
            )
        else:
            ordering = (
                "rrf(lexical_rank, semantic_rank) * recency DESC"
                if apply_recency
                else "rrf(lexical_rank, semantic_rank) DESC"
            )

        timer.mark("coverage")
        return HybridRetrievalResult(
            query=query,
            filters=query.to_dict(),
            strategy="hybrid",
            hits=hits,
            expanded_messages=expanded_messages,
            primary_message_ids=primary_ids,
            total_hits=total_fused,
            returned_messages=len(expanded_messages),
            lexical_hit_count=len(lex_ranks),
            semantic_hit_count=len(sem_ranks),
            coverage=Coverage(
                status=coverage_status,
                basis=coverage_basis,
                known_gaps=known_gaps,
            ),
            partial=partial,
            truncated=truncated,
            metadata=RetrievalMetadata(
                filters=query.to_dict(),
                ordering=ordering,
                latency_ms=timer.elapsed_ms(),
                stage_timings_ms={
                    **timer.stages,
                    "lexical": {**lex_result.metadata.stage_timings_ms, "total": lex_result.metadata.latency_ms},
                    "semantic": semantic_timing,
                },
                context_priority=expansion.context_priority if expansion else (),
                details=details,
            ),
        )
