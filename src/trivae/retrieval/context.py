from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Protocol, Sequence

from trivae.config.limits import (
    MAX_AUTOMATIC_CONTEXT_SOURCE_HITS,
    MAX_STRUCTURED_RESULT_ITEMS,
    MAX_TOOL_RESULT_MESSAGE_ITEMS,
)
from trivae.retrieval.structured import (
    Coverage,
    MessageHit,
    MessageProjection,
    RetrievalError,
    RetrievalMetadata,
    ScopeFilters,
    message_sort_key,
)

MAX_CONTEXT_EXPANSION_MESSAGES = MAX_STRUCTURED_RESULT_ITEMS


def context_scope(query: ScopeFilters) -> ScopeFilters:
    return ScopeFilters(
        session_ids=query.session_ids, start_timestamp=query.start_timestamp, end_timestamp=query.end_timestamp
    )


class ContextReadRepository(Protocol):
    def read_message_by_id(self, internal_message_id: str) -> MessageProjection | None:
        ...

    def read_message_context(
        self,
        session_id: str,
        internal_message_id: str,
        before: int,
        after: int,
    ) -> tuple[MessageProjection, ...]:
        ...

    def read_message_context_scoped(
        self,
        session_id: str,
        internal_message_id: str,
        before: int,
        after: int,
        scope: ScopeFilters,
    ) -> tuple[MessageProjection, ...]:
        ...

    def read_message_replies_scoped(
        self,
        anchor: MessageProjection,
        scope: ScopeFilters,
        limit: int,
    ) -> tuple[MessageProjection, ...]:
        ...

    def read_message_reply_targets_for_anchors(
        self, anchors: tuple[MessageProjection, ...], scope: ScopeFilters, limit: int,
    ) -> tuple[MessageProjection, ...]:
        ...

    def read_search_neighbors(
        self, anchors: tuple[MessageProjection, ...], scope: ScopeFilters, before: int, after: int, limit: int,
    ) -> tuple[MessageProjection, ...]:
        ...

    def read_message_replies_for_anchors(
        self, anchors: tuple[MessageProjection, ...], scope: ScopeFilters, limit: int,
    ) -> tuple[MessageProjection, ...]:
        ...

    def read_message_range(
        self,
        session_id: str,
        start_message_id: str,
        end_message_id: str,
        limit: int,
    ) -> tuple[MessageProjection, ...]:
        ...


@dataclass(frozen=True)
class ContextRange:
    session_id: str
    start_message_id: str
    end_message_id: str
    message_limit: int


@dataclass(frozen=True)
class ContextExpansionResult:
    messages: tuple[MessageProjection, ...]
    partial: bool
    truncated: bool
    candidate_count: int
    primary_message_ids: tuple[str, ...] = ()
    context_priority: tuple[str, ...] = ()
    context_source_hits: int = 0
    context_source_budget: int = MAX_AUTOMATIC_CONTEXT_SOURCE_HITS
    reply_source_hits: int = 0
    expanded_reply_messages: int = 0

    def diagnostics(self) -> dict[str, int]:
        return {
            "expanded_candidate_messages": self.candidate_count,
            "context_source_hits": self.context_source_hits,
            "context_source_budget": self.context_source_budget,
            "reply_source_hits": self.reply_source_hits,
            "expanded_reply_messages": self.expanded_reply_messages,
        }


@dataclass(frozen=True)
class MessageContextResult:
    strategy: str
    message_id: str
    session_id: str
    messages: tuple[MessageProjection, ...]
    requested_before: int
    requested_after: int
    coverage: Coverage
    partial: bool
    truncated: bool
    metadata: RetrievalMetadata

    def __post_init__(self) -> None:
        if self.strategy != "context":
            raise ValueError("message context strategy must be context")
        if not self.message_id or not self.session_id:
            raise ValueError("message context identity must be non-empty")
        if self.requested_before < 0 or self.requested_after < 0:
            raise ValueError("message context bounds must be non-negative")

    def to_dict(self) -> dict[str, object]:
        return {
            "strategy": self.strategy,
            "message_id": self.message_id,
            "session_id": self.session_id,
            "messages": [asdict(message) for message in self.messages],
            "requested_before": self.requested_before,
            "requested_after": self.requested_after,
            "returned_messages": len(self.messages),
            "coverage": {
                "status": self.coverage.status,
                "basis": self.coverage.basis,
            },
            "partial": self.partial,
            "truncated": self.truncated,
            "metadata": {
                "filters": dict(self.metadata.filters),
                "ordering": self.metadata.ordering,
                "latency_ms": self.metadata.latency_ms,
                "details": dict(self.metadata.details),
            },
        }


class ContextExpander:
    def __init__(self, repository: ContextReadRepository) -> None:
        self.repository = repository

    def _read_relations(
        self, anchors: tuple[MessageProjection, ...], scope: ScopeFilters, capacity: int,
    ) -> tuple[tuple[MessageProjection, ...], tuple[MessageProjection, ...]]:
        replies = self.repository.read_message_replies_for_anchors(anchors, scope, capacity + 1)
        parents: tuple[MessageProjection, ...] = ()
        if any(a.reply_to_source_message_id is not None for a in anchors):
            parents = self.repository.read_message_reply_targets_for_anchors(anchors, scope, capacity + 1)
        return replies, parents

    def expand(
        self,
        hits: tuple[MessageHit, ...],
        before: int,
        after: int,
        limit: int,
        *,
        scope: ScopeFilters | None = None,
        search: bool = False,
    ) -> ContextExpansionResult:
        if not hits:
            return ContextExpansionResult(messages=(), partial=False, truncated=False, candidate_count=0)

        messages_by_id: dict[str, MessageProjection] = {
            hit.message.internal_message_id: hit.message for hit in hits
        }
        hit_ids = set(messages_by_id)
        reply_messages: tuple[MessageProjection, ...] = ()
        reply_source_hits = 0
        if search and (before or after) and len(hit_ids) < limit:
            anchors = tuple(messages_by_id.values())
            reply_source_hits = sum(a.source_message_id is not None for a in anchors)
            reply_messages, parents = self._read_relations(anchors, scope or ScopeFilters(), limit - len(hit_ids))
            messages_by_id.update((m.internal_message_id, m) for m in (*parents, *reply_messages))
        reply_ids = {message.internal_message_id for message in reply_messages}

        requested = bool(before or after)
        candidates = hits if requested and len(hit_ids) < limit else ()
        batch = tuple(hit.message for hit in candidates if search and hit.message.forward is None)
        individual = candidates if not search else tuple(h for h in candidates if h.message.forward)
        source_hits = individual[:MAX_AUTOMATIC_CONTEXT_SOURCE_HITS]
        source_count = len(batch) + len(source_hits)
        clipped = requested and source_count < len(hits)
        if batch:
            per_anchor = MAX_TOOL_RESULT_MESSAGE_ITEMS // len(batch)
            clipped |= max(before, after) > per_anchor
            neighbors = self.repository.read_search_neighbors(
                batch, scope or ScopeFilters(), min(before, per_anchor), min(after, per_anchor), limit - len(hit_ids) + 1,
            )
            messages_by_id.update((m.internal_message_id, m) for m in neighbors)
        per_hit_windows: dict[str, tuple[int, int, MessageProjection]] = {}
        for position, hit in enumerate(source_hits):
            if scope is None:
                window = self.repository.read_message_context(
                    session_id=hit.message.session_id,
                    internal_message_id=hit.message.internal_message_id,
                    before=before,
                    after=after,
                )
            else:
                scoped_reader = getattr(self.repository, "read_message_context_scoped", None)
                if not callable(scoped_reader):
                    raise RetrievalError("Context repository does not provide scoped context reads")
                window = scoped_reader(
                    session_id=hit.message.session_id,
                    internal_message_id=hit.message.internal_message_id,
                    before=before,
                    after=after,
                    scope=scope,
                )
            anchor_index = next((i for i, m in enumerate(window) if m.internal_message_id == hit.message.internal_message_id), None)
            if anchor_index is None:
                raise RetrievalError(f"Context window missing anchor: {hit.message.internal_message_id}")
            for index, message in enumerate(window):
                if message.session_id != hit.message.session_id:
                    raise RetrievalError(
                        f"Context repository crossed session boundary for {hit.message.internal_message_id}"
                    )
                mid = message.internal_message_id
                distance = abs(index - anchor_index)
                if mid not in messages_by_id and (mid not in per_hit_windows or distance < per_hit_windows[mid][0]):
                    per_hit_windows[mid] = (distance, position, message)
        for _, _, message in sorted(per_hit_windows.values(), key=lambda item: item[:2]):
            messages_by_id[message.internal_message_id] = message

        selected = tuple(messages_by_id.values())[:limit]
        ordered = tuple(sorted(selected, key=message_sort_key))
        return ContextExpansionResult(
            messages=ordered,
            partial=len(hit_ids) > limit,
            truncated=clipped or len(messages_by_id) > limit,
            candidate_count=len(messages_by_id),
            primary_message_ids=tuple(m.internal_message_id for m in ordered if m.internal_message_id in hit_ids),
            context_priority=tuple(m.internal_message_id for m in selected if m.internal_message_id not in hit_ids),
            context_source_hits=source_count,
            context_source_budget=len(batch) + (MAX_AUTOMATIC_CONTEXT_SOURCE_HITS if individual else 0),
            reply_source_hits=reply_source_hits,
            expanded_reply_messages=len(reply_ids & {m.internal_message_id for m in ordered}),
        )

    def expand_ranges(
        self,
        ranges: Sequence[ContextRange],
        before: int,
        after: int,
        limit: int,
        *,
        scope: ScopeFilters | None = None,
        preferred_primary_message_ids: Sequence[str] = (),
        include_direct_replies: bool = False,
        preloaded_cores: Sequence[tuple[MessageProjection, ...]] | None = None,
    ) -> ContextExpansionResult:
        if not ranges:
            return ContextExpansionResult(messages=(), partial=False, truncated=False, candidate_count=0)
        if before < 0 or after < 0 or limit <= 0:
            raise ValueError("context range expansion bounds must be non-negative and limit must be positive")
        if len(ranges) > MAX_AUTOMATIC_CONTEXT_SOURCE_HITS:
            raise RetrievalError(
                f"semantic context source hits must not exceed {MAX_AUTOMATIC_CONTEXT_SOURCE_HITS}"
            )

        clipped = max(before, after) > limit
        before, after = min(before, limit), min(after, limit)
        messages_by_id: dict[str, MessageProjection] = {}
        core_ids: set[str] = set()
        for index, item in enumerate(ranges):
            if preloaded_cores is not None and index < len(preloaded_cores):
                core = preloaded_cores[index]
            else:
                core = self.repository.read_message_range(
                    session_id=item.session_id,
                    start_message_id=item.start_message_id,
                    end_message_id=item.end_message_id,
                    limit=item.message_limit,
                )
            if not core:
                raise RetrievalError(
                    f"Semantic range returned no canonical messages: "
                    f"{item.session_id}/{item.start_message_id}:{item.end_message_id}"
                )
            if any(message.session_id != item.session_id for message in core):
                raise RetrievalError(f"Semantic range crossed session boundary: {item.session_id}")
            core_ids.update(message.internal_message_id for message in core)
            for message in core:
                messages_by_id[message.internal_message_id] = message

            first = core[0]
            last = core[-1]
            if before:
                before_messages = (
                    self.repository.read_message_context(item.session_id, first.internal_message_id, before, 0)
                    if scope is None
                    else self.repository.read_message_context_scoped(
                        item.session_id, first.internal_message_id, before, 0, scope
                    )
                )
                for message in before_messages:
                    if message.session_id != item.session_id:
                        raise RetrievalError(f"Semantic context crossed session boundary: {item.session_id}")
                    messages_by_id[message.internal_message_id] = message
            if after:
                after_messages = (
                    self.repository.read_message_context(item.session_id, last.internal_message_id, 0, after)
                    if scope is None
                    else self.repository.read_message_context_scoped(
                        item.session_id, last.internal_message_id, 0, after, scope
                    )
                )
                for message in after_messages:
                    if message.session_id != item.session_id:
                        raise RetrievalError(f"Semantic context crossed session boundary: {item.session_id}")
                    messages_by_id[message.internal_message_id] = message

        reply_ids: set[str] = set()
        parent_ids: set[str] = set()
        reply_source_hits = 0
        if include_direct_replies and (before or after) and len(core_ids) < limit:
            anchors = tuple(m for mid, m in messages_by_id.items() if mid in core_ids)
            reply_source_hits = sum(a.source_message_id is not None for a in anchors)
            replies, parents = self._read_relations(anchors, scope or ScopeFilters(), limit - len(core_ids))
            reply_ids = {m.internal_message_id for m in replies}
            parent_ids = {m.internal_message_id for m in parents}
            messages_by_id.update((m.internal_message_id, m) for m in (*replies, *parents))
        ordered = tuple(sorted(messages_by_id.values(), key=message_sort_key))
        if len(ordered) <= limit:
            return ContextExpansionResult(
                messages=ordered,
                partial=False,
                truncated=clipped or bool(include_direct_replies and (before or after) and len(core_ids) >= limit),
                candidate_count=len(ordered),
                primary_message_ids=tuple(message.internal_message_id for message in ordered if message.internal_message_id in core_ids),
                context_source_hits=len(ranges),
                reply_source_hits=reply_source_hits,
                expanded_reply_messages=len(reply_ids),
            )

        core_messages = tuple(message for message in ordered if message.internal_message_id in core_ids)
        if len(core_messages) >= limit:
            preferred_ids = dict.fromkeys(preferred_primary_message_ids)
            preferred_messages = tuple(
                messages_by_id[message_id] for message_id in preferred_ids if message_id in core_ids
            )
            other_core_messages = tuple(
                message for message in core_messages if message.internal_message_id not in preferred_ids
            )
            selected = tuple(
                sorted((*preferred_messages, *other_core_messages)[:limit], key=message_sort_key)
            )
        else:
            context_messages = tuple(sorted(
                (message for message in ordered if message.internal_message_id not in core_ids),
                key=lambda m: (m.internal_message_id not in parent_ids, m.internal_message_id not in reply_ids, message_sort_key(m)),
            ))
            selected = tuple(sorted((*core_messages, *context_messages[: limit - len(core_messages)]), key=message_sort_key))
        return ContextExpansionResult(
            messages=selected,
            partial=len(core_messages) > limit,
            truncated=True,
            candidate_count=len(ordered),
            primary_message_ids=tuple(message.internal_message_id for message in selected if message.internal_message_id in core_ids),
            context_source_hits=len(ranges),
            reply_source_hits=reply_source_hits,
            expanded_reply_messages=len(reply_ids & {message.internal_message_id for message in selected}),
        )
