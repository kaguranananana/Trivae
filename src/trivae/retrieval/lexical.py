from __future__ import annotations

from dataclasses import replace

from trivae.config.limits import MAX_AUTOMATIC_CONTEXT_SOURCE_HITS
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


def _discussion_fallback(query: LexicalQuery, counts: dict[str, int] | None, limit: int) -> str | None:
    # Only an unambiguous, bounded lead in discussion mode. Never relax literal lookups,
    # explicit context requests, incomplete diagnostics or existing version alternatives.
    options = query.discussion
    if not options or not options.compact_neighbors or options.extra_keywords or not counts:
        return None
    if len(counts) != len(set(query.terms)):
        return None
    matches = [term for term, count in counts.items() if count]
    if options.subject and not any(term.casefold() == options.subject for term in matches):
        return None
    if len(matches) < len(counts):
        # A generic activity on its own cannot stand in for an absent named topic.
        if len(matches) != 1 or matches[0].casefold() != options.subject:
            return None
    elif len(counts) >= 3:
        matches = [term for term in matches if counts[term] == 1]
    if len(matches) != 1:
        return None
    term = matches[0]
    if len(term) < 2 or not any(ch.isalpha() for ch in term):
        return None
    return term if counts[term] <= min(limit, MAX_AUTOMATIC_CONTEXT_SOURCE_HITS) else None


class LexicalRetrieval:
    def __init__(self, repository: CanonicalReadRepository, context_expander: ContextExpander | None = None) -> None:
        self.repository = repository
        self.context_expander = context_expander or ContextExpander(repository)

    def _zero_hit_term_counts(self, query: LexicalQuery) -> dict[str, int] | None:
        unique_terms = list(dict.fromkeys(query.terms))
        if len(unique_terms) < 2:
            return None
        return {
            term: self.repository.count_lexical_hits(replace(query, keyword=term, discussion=None))
            for term in unique_terms[:MAX_ZERO_HIT_TERM_DIAGNOSTICS]
        }

    def search(self, query: LexicalQuery, *, fallback_limit: int | None = None) -> RetrievalResult:
        timer = RetrievalTimer()
        total_hits = self.repository.count_lexical_hits(query)
        timer.mark("count")
        hits = self.repository.read_lexical_hits(query)
        zero_hit_term_counts = self._zero_hit_term_counts(query) if total_hits == 0 and not hits else None
        limit = min(query.limit or query.message_limit, fallback_limit or query.message_limit)
        fallback = _discussion_fallback(query, zero_hit_term_counts, limit)
        if fallback and zero_hit_term_counts:
            total_hits = zero_hit_term_counts[fallback]
            hits = self.repository.read_lexical_hits(replace(query, keyword=fallback, discussion=None, limit=total_hits))
        timer.mark("rank_and_read")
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
        if fallback:
            details["discussion_fallback"] = fallback
            details["search_keywords"] = (query.keyword, fallback)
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
