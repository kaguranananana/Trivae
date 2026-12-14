"""Lexical Retrieval 与自动 Context Expansion 的业务编排。"""

from __future__ import annotations

from dataclasses import replace

from trivae.retrieval.context import ContextExpander, context_scope
from trivae.retrieval.structured import (
    ORDERING_DESCRIPTION,
    CanonicalReadRepository,
    Coverage,
    LexicalQuery,
    RetrievalMetadata,
    RetrievalResult,
)
from trivae.retrieval.timing import RetrievalTimer

MAX_ZERO_HIT_TERM_DIAGNOSTICS = 6


class LexicalRetrieval:
    """调用 derived lexical read adapter，再自动执行 bounded context expansion。"""

    def __init__(self, repository: CanonicalReadRepository, context_expander: ContextExpander | None = None) -> None:
        self.repository = repository
        self.context_expander = context_expander or ContextExpander(repository)

    def _zero_hit_term_counts(self, query: LexicalQuery) -> dict[str, int] | None:
        """多词 AND 返回 0 命中时，统计单个分词在同一范围内的命中数以辅助拆词重搜。"""

        unique_terms = list(dict.fromkeys(query.terms))
        if len(unique_terms) < 2:
            return None
        return {
            term: self.repository.count_lexical_hits(replace(query, keyword=term, discussion=None))
            for term in unique_terms[:MAX_ZERO_HIT_TERM_DIAGNOSTICS]
        }

    def search(self, query: LexicalQuery) -> RetrievalResult:
        """返回 lexical hits 和合并后的 bounded messages。"""

        timer = RetrievalTimer()
        total_hits = self.repository.count_lexical_hits(query)
        timer.mark("count")
        hits = self.repository.read_lexical_hits(query)
        timer.mark("rank_and_read")
        zero_hit_term_counts = self._zero_hit_term_counts(query) if total_hits == 0 else None
        expansion = self.context_expander.expand(
            hits=hits,
            before=query.context_before,
            after=query.context_after,
            limit=query.message_limit,
            scope=context_scope(query),
            search=True,
        )
        timer.mark("context")
        gaps = self.repository.forward_content_gaps(query)
        timer.mark("forward_gaps")
        latency_ms = timer.elapsed_ms()

        # total_hits 超过本次 bounded hit fetch 时，不能声称所有真实 hit 都已返回。
        partial = total_hits > len(hits) or expansion.partial
        truncated = total_hits > len(hits) or expansion.truncated
        details: dict[str, object] = {
            "returned_hits": len(hits),
            "search_keywords": (query.keyword, *query.discussion.extra_keywords) if query.discussion else None,
            **expansion.diagnostics(),
            "context_before": query.context_before,
            "context_after": query.context_after,
            "unexpanded_forward_nodes": len(gaps),
            "unexpanded_forward_locations": gaps[:20],
        }
        if zero_hit_term_counts is not None:
            details["zero_hit_term_counts"] = zero_hit_term_counts
        return RetrievalResult(
            query=query,
            filters=query.to_dict(),
            strategy="lexical",
            hits=hits,
            expanded_messages=expansion.messages,
            total_hits=total_hits,
            returned_messages=len(expansion.messages),
            coverage=Coverage(
                status="partial" if gaps else "complete",
                basis="canonical_plus_lexical_index",
                known_gaps=("unexpanded_forward_content",) if gaps else (),
            ),
            partial=partial,
            truncated=truncated,
            metadata=RetrievalMetadata(
                filters=query.to_dict(),
                ordering=("round-robin per keyword, " if query.discussion and query.discussion.extra_keywords else "")
                + "FTS5 score ASC, " + ORDERING_DESCRIPTION,
                latency_ms=latency_ms,
                stage_timings_ms=timer.stages,
                context_priority=expansion.context_priority,
                details=details,
            ),
        )
