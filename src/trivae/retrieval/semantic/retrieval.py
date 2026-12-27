from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from trivae.retrieval.context import (
    ContextExpander,
    ContextRange,
    context_scope,
)
from trivae.retrieval.semantic.chunking import (
    DEFAULT_SEMANTIC_CHUNK_CONFIG,
    SEMANTIC_CHUNKER_VERSION,
    SemanticChunker,
)
from trivae.retrieval.semantic.contracts import (
    EmbeddingProvider,
    SemanticContextRecoveryError,
    SemanticHit,
    SemanticIndexCandidate,
    SemanticIndexIdentity,
    SemanticIndexStale,
    SemanticIndexUnavailable,
    SemanticQuery,
    SemanticRetrievalResult,
)
from trivae.retrieval.structured import (
    ORDERING_DESCRIPTION,
    CanonicalReadRepository,
    Coverage,
    MessageProjection,
    MessageQuery,
    RetrievalError,
    RetrievalMetadata,
)
from trivae.retrieval.timing import RetrievalTimer

if TYPE_CHECKING:
    from trivae.retrieval.semantic.index import SQLiteSemanticIndex


@dataclass(frozen=True)
class _RecoveredCandidate:
    candidate: SemanticIndexCandidate
    messages: tuple[MessageProjection, ...]
    matching_messages: tuple[MessageProjection, ...]
    literal_message_ids: tuple[str, ...]


class SemanticRetrieval:
    def __init__(
        self,
        repository: CanonicalReadRepository,
        store: SQLiteSemanticIndex,
        provider: EmbeddingProvider,
        *,
        database_identity: str,
        chunker: SemanticChunker | None = None,
        context_expander: ContextExpander | None = None,
        expansion_message_limit: int = 100,
    ) -> None:
        if expansion_message_limit <= 0:
            raise ValueError("semantic expansion_message_limit must be positive")
        self.expansion_message_limit = expansion_message_limit
        self.repository = repository
        self.store = store
        self.provider = provider
        self.database_identity = database_identity
        self.chunker = chunker or SemanticChunker(DEFAULT_SEMANTIC_CHUNK_CONFIG, SEMANTIC_CHUNKER_VERSION)
        self.context_expander = context_expander or ContextExpander(repository)

    @property
    def identity(self) -> SemanticIndexIdentity:
        return SemanticIndexIdentity(
            database_identity=self.database_identity,
            embedding=self.provider.identity,
            chunker_version=self.chunker.version,
            chunker_config=self.chunker.config.to_dict(),
        )

    def search(self, query: SemanticQuery) -> SemanticRetrievalResult:
        timer = RetrievalTimer()
        identity = self.identity
        state = self.store.state()
        if state is None:
            raise SemanticIndexUnavailable("semantic index is unavailable; build it first")
        if state.identity.serialized != identity.serialized:
            raise SemanticIndexStale("semantic index identity is stale; rebuild it")
        if state.status == "building":
            raise SemanticIndexUnavailable("semantic index is building")
        if state.status == "failed":
            raise SemanticIndexUnavailable(state.last_error or "semantic index build failed")
        if state.chunk_count <= 0:
            raise SemanticIndexUnavailable("semantic index has no vector chunks")

        with self.repository.read_snapshot():
            canonical_count = self.repository.count_messages(MessageQuery(limit=1))
            canonical_revision = self.repository.canonical_revision()
            lag_message_count = canonical_count - state.canonical_message_count
            lag_revisions = canonical_revision - state.canonical_revision
            lagging_tail = False
            if lag_message_count != 0 or lag_revisions != 0:
                if lag_message_count < 0 or lag_revisions <= 0:
                    raise SemanticIndexStale("canonical message content changed; rebuild semantic index")
                min_affected_timestamps = self.repository.session_change_min_timestamps(
                    state.canonical_revision,
                    canonical_revision,
                )
                if not min_affected_timestamps:
                    raise SemanticIndexStale("canonical message content changed; rebuild semantic index")
                indexed_max_timestamps = self.store.session_max_end_timestamps(tuple(min_affected_timestamps))
                for session_id, min_affected_ts in min_affected_timestamps.items():
                    indexed_max_ts = indexed_max_timestamps.get(session_id)
                    if indexed_max_ts is not None and min_affected_ts <= indexed_max_ts:
                        raise SemanticIndexStale(
                            "canonical messages changed inside an indexed time range; rebuild semantic index"
                        )
                lagging_tail = True

        limit = query.limit
        if limit is None:
            raise ValueError("semantic query limit must be present after validation")
        timer.mark("freshness")
        query_vector = self.provider.embed_query(query.query)
        timer.mark("embedding")
        candidate_pool = min(max(query.dense_top_k, limit * 4), 1000)
        candidates = self.store.dense_search(
            identity,
            query_vector,
            candidate_pool,
            session_ids=query.session_ids,
            start_timestamp=query.start_timestamp,
            end_timestamp=query.end_timestamp,
        )

        timer.mark("dense_search")
        recovered_candidates: list[_RecoveredCandidate] = []
        literal_query = query.query.casefold()
        for candidate in candidates:
            messages = self._read_candidate_messages(candidate)
            messages = tuple(message for message in messages if self._within_scope(message, query))
            matching_messages = self._matching_query_messages(messages, query)
            if not matching_messages:
                continue
            literal_message_ids = tuple(
                message.internal_message_id
                for message in matching_messages
                if literal_query in message.normalized_content.casefold()
            )
            recovered_candidates.append(
                _RecoveredCandidate(candidate, messages, matching_messages, literal_message_ids)
            )

        timer.mark("recovery")
        ranked_candidates = sorted(
            recovered_candidates,
            key=lambda item: (not bool(item.literal_message_ids), item.candidate.dense_rank),
        )
        accepted: list[tuple[SemanticHit, int]] = []
        recovered_ranges: list[ContextRange] = []
        recovered_cores: list[tuple[MessageProjection, ...]] = []
        representatives: list[str] = []
        preferred_message_ids: dict[str, None] = {}
        ranked_message_ids: dict[str, None] = {}
        for recovered in ranked_candidates:
            candidate = recovered.candidate
            messages = recovered.messages
            matching_messages = recovered.matching_messages
            message_ids = tuple(message.internal_message_id for message in matching_messages)
            representative = next(
                (mid for mid in (*recovered.literal_message_ids, *message_ids) if mid not in ranked_message_ids), None
            )
            if representative is None:
                continue
            representatives.append(representative)
            ranked_message_ids.update(dict.fromkeys(message_ids))
            preferred_message_ids.update(dict.fromkeys(recovered.literal_message_ids))
            first_match = messages.index(matching_messages[0])
            last_match = messages.index(matching_messages[-1])
            core = messages[first_match : last_match + 1]
            hit = SemanticHit(
                chunk_id=candidate.chunk_id,
                parent_id=candidate.parent_id,
                session_id=candidate.session_id,
                parent_start_message_id=candidate.parent_start_message_id,
                parent_end_message_id=candidate.parent_end_message_id,
                start_message_id=matching_messages[0].internal_message_id,
                end_message_id=matching_messages[-1].internal_message_id,
                score=1.0 - candidate.distance,
                score_type="cosine_similarity",
                dense_rank=candidate.dense_rank,
                index_identity=identity.serialized,
            )
            accepted.append((hit, len(core)))
            recovered_ranges.append(
                ContextRange(
                    session_id=candidate.session_id,
                    start_message_id=core[0].internal_message_id,
                    end_message_id=core[-1].internal_message_id,
                    message_limit=len(core),
                )
            )
            recovered_cores.append(tuple(core))
            if len(accepted) >= limit:
                break

        ranges = tuple(recovered_ranges)
        priority = tuple(dict.fromkeys((*representatives, *preferred_message_ids, *ranked_message_ids)))
        timer.mark("ranking")
        expansion = self.context_expander.expand_ranges(
            ranges,
            before=query.context_before,
            after=query.context_after,
            limit=min(query.message_limit, self.expansion_message_limit),
            scope=context_scope(query),
            preferred_primary_message_ids=priority,
            include_direct_replies=True,
            preloaded_cores=tuple(recovered_cores),
        )
        expanded_messages = tuple(
            message for message in expansion.messages if self._within_scope(message, query)
        )
        expanded_ids = {message.internal_message_id for message in expanded_messages}
        literal_message_ids = tuple(message_id for message_id in preferred_message_ids if message_id in expanded_ids)
        retained_core_ids = set(expansion.primary_message_ids) & expanded_ids
        timer.mark("context")
        missing_forward_nodes = self.repository.forward_content_gaps(query)
        timer.mark("forward_gaps")
        pool_exhausted = len(candidates) >= candidate_pool
        partial = (
            state.status == "partial"
            or lagging_tail
            or pool_exhausted
            or expansion.partial
            or bool(missing_forward_nodes)
        )
        truncated = pool_exhausted or expansion.truncated
        known_gaps = (
            *(("semantic_index_lagging_tail",) if lagging_tail else ()),
            *(("unexpanded_forward_content",) if missing_forward_nodes else ()),
        )
        latency_ms = timer.elapsed_ms()
        return SemanticRetrievalResult(
            query=query,
            filters=query.to_dict(),
            strategy="semantic",
            hits=tuple(hit for hit, _ in accepted),
            expanded_messages=expanded_messages,
            total_hits=len(accepted),
            returned_messages=len(expanded_messages),
            coverage=Coverage(
                status="partial" if partial else "complete",
                basis=(
                    "canonical_plus_partial_semantic_index"
                    if state.status == "partial"
                    else "canonical_plus_semantic_index"
                ),
                known_gaps=known_gaps,
            ),
            partial=partial,
            truncated=truncated,
            metadata=RetrievalMetadata(
                filters=query.to_dict(),
                ordering="literal query match DESC, dense rank ASC; expanded messages: " + ORDERING_DESCRIPTION,
                latency_ms=latency_ms,
                stage_timings_ms=timer.stages,
                details={
                    "index_identity": identity.to_dict(),
                    "index_status": state.status,
                    "canonical_message_count": canonical_count,
                    "indexed_message_count": state.indexed_message_count,
                    "canonical_revision": canonical_revision,
                    "semantic_index_lagging": lagging_tail,
                    "semantic_indexed_revision": state.canonical_revision,
                    "semantic_lag_message_count": lag_message_count,
                    "semantic_lag_revisions": lag_revisions,
                    "forwarded_message_count": state.forwarded_message_count,
                    "indexed_forwarded_message_count": state.indexed_forwarded_message_count,
                    "indexed_chunk_count": state.chunk_count,
                    "dense_candidate_pool": candidate_pool,
                    "dense_candidates_returned": len(candidates),
                    "accepted_candidates": len(accepted),
                    "ranking_strategy": "literal_then_dense_v1",
                    "literal_candidate_count": sum(bool(item.literal_message_ids) for item in recovered_candidates),
                    "literal_message_ids": literal_message_ids,
                    "candidate_chunk_ids": [hit.chunk_id for hit, _ in accepted],
                    "candidate_parent_ids": [hit.parent_id for hit, _ in accepted],
                    "candidate_scores": [hit.score for hit, _ in accepted],
                    "score_type": "cosine_similarity",
                    "context_before": query.context_before,
                    "context_after": query.context_after,
                    **expansion.diagnostics(),
                    "known_gaps": (
                        *(("ann_candidate_pool",) if pool_exhausted else ()),
                        *known_gaps,
                    ),
                    "unexpanded_forward_node_count": len(missing_forward_nodes),
                    "unexpanded_forward_nodes": missing_forward_nodes[:20],
                },
            ),
            primary_message_ids=tuple(mid for mid in priority if mid in retained_core_ids),
        )

    def _read_candidate_messages(self, candidate: SemanticIndexCandidate) -> tuple[MessageProjection, ...]:
        try:
            session_id = candidate.session_id
            start_message_id = candidate.start_message_id
            end_message_id = candidate.end_message_id
            message_count = candidate.message_count
            messages = self.repository.read_message_range(
                session_id,
                start_message_id,
                end_message_id,
                max(1, int(message_count)),
            )
        except (AttributeError, RetrievalError, ValueError, TypeError) as exc:
            raise SemanticContextRecoveryError(
                f"semantic candidate range could not be recovered: {type(exc).__name__}: {exc}"
            ) from exc
        if len(messages) != int(message_count):
            raise SemanticContextRecoveryError(
                f"semantic candidate range count mismatch: expected {message_count}, got {len(messages)}"
            )
        if any(message.session_id != session_id for message in messages):
            raise SemanticContextRecoveryError("semantic candidate range crossed session boundary")
        if messages and (
            messages[0].internal_message_id != start_message_id
            or messages[-1].internal_message_id != end_message_id
        ):
            raise SemanticContextRecoveryError("semantic candidate range endpoints do not match canonical messages")
        return messages

    @staticmethod
    def _within_scope(message: MessageProjection, query: SemanticQuery) -> bool:
        if query.session_ids is not None and message.session_id not in query.session_ids:
            return False
        if query.start_timestamp is not None and message.timestamp < query.start_timestamp:
            return False
        if query.end_timestamp is not None and message.timestamp >= query.end_timestamp:
            return False
        return True

    @staticmethod
    def _matching_query_messages(
        messages: Sequence[MessageProjection], query: SemanticQuery
    ) -> tuple[MessageProjection, ...]:
        matched: list[MessageProjection] = []
        for message in messages:
            if query.sender_user_ids is not None and message.sender_user_id not in query.sender_user_ids:
                continue
            if query.message_types is not None and message.message_type not in query.message_types:
                continue
            if query.source_message_id is not None and message.source_message_id != query.source_message_id:
                continue
            if (
                query.reply_to_source_message_id is not None
                and message.reply_to_source_message_id != query.reply_to_source_message_id
            ):
                continue
            matched.append(message)
        return tuple(matched)
