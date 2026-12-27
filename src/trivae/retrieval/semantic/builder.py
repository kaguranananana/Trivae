from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from itertools import chain
from time import perf_counter
from typing import TYPE_CHECKING

from trivae.retrieval.semantic.chunking import (
    DEFAULT_SEMANTIC_CHUNK_CONFIG,
    SEMANTIC_CHUNKER_VERSION,
    SemanticChunker,
    is_semantic_void,
)
from trivae.retrieval.semantic.contracts import (
    EmbeddingProvider,
    SemanticBuildStats,
    SemanticChunk,
    SemanticEmbeddingError,
    SemanticIndexIdentity,
    SemanticIndexStale,
    SemanticIndexStatus,
    SemanticIndexStorageError,
    SemanticMessage,
)
from trivae.retrieval.semantic.lock import probe_semantic_lock_busy, semantic_write_lock
from trivae.retrieval.structured import CanonicalReadRepository, MessageQuery, ScopeFilters

if TYPE_CHECKING:
    from trivae.retrieval.semantic.index import SQLiteSemanticIndex

_LONG_INPUT_ISOLATION_CHARS = 2048

__all__ = ["SemanticIndexBuilder", "probe_semantic_lock_busy", "semantic_write_lock"]


@dataclass
class _PendingParent:
    message_count: int
    remaining_chunk_count: int
    forwarded: bool


@dataclass
class _BuildAccumulator:
    processed: int = 0
    processed_forwarded: int = 0
    eligible: int = 0
    void: int = 0
    eligible_forwarded: int = 0
    void_forwarded: int = 0
    parent_count: int = 0
    chunk_count: int = 0
    skipped_void_chunks: int = 0
    embedding_count: int = 0
    reused_chunk_count: int = 0
    embedding_batch_count: int = 0
    embedding_elapsed_ms: float = 0.0
    index_write_elapsed_ms: float = 0.0


class SemanticIndexBuilder:
    def __init__(
        self,
        repository: CanonicalReadRepository,
        store: SQLiteSemanticIndex,
        provider: EmbeddingProvider,
        *,
        database_identity: str,
        chunker: SemanticChunker | None = None,
        read_batch_size: int = 256,
    ) -> None:
        if isinstance(read_batch_size, bool) or not isinstance(read_batch_size, int) or read_batch_size <= 0:
            raise ValueError("semantic read_batch_size must be positive")
        self.repository = repository
        self.store = store
        self.provider = provider
        self.database_identity = database_identity
        self.chunker = chunker or SemanticChunker(DEFAULT_SEMANTIC_CHUNK_CONFIG, SEMANTIC_CHUNKER_VERSION)
        self.read_batch_size = read_batch_size
        self._incremental_model_loaded = False
        self._incremental_model_load_ms = 0.0

    @property
    def identity(self) -> SemanticIndexIdentity:
        return SemanticIndexIdentity(
            database_identity=self.database_identity,
            embedding=self.provider.identity,
            chunker_version=self.chunker.version,
            chunker_config=self.chunker.config.to_dict(),
        )

    def update(self) -> SemanticBuildStats:
        with semantic_write_lock(getattr(self.store, "database_path", None)):
            return self._update_locked()

    def _update_locked(self) -> SemanticBuildStats:
        started = perf_counter()
        state = self.store.state()
        identity = self.identity
        fallback_resume: bool | None = None
        with self.repository.read_snapshot():
            revision = self.repository.canonical_revision()
            canonical_count = self.repository.count_messages(MessageQuery(limit=1))
            same_identity = state is not None and state.identity.serialized == identity.serialized
            same_snapshot = same_identity and state is not None and state.canonical_revision == revision
            if same_snapshot and state is not None and state.status == "completed":
                if state.canonical_message_count != canonical_count:
                    raise SemanticIndexStale("canonical count changed without its revision")
                return self._unchanged_stats(started)
            if not same_identity or not self.store.supports_incremental():
                fallback_resume = bool(
                    same_snapshot
                    and state is not None
                    and state.status != "completed"
                    and self.store.has_replay_inputs()
                )
            else:
                assert state is not None
                ranges = self.repository.semantic_change_ranges(
                    state.canonical_revision, self.chunker.config.parent_gap_seconds
                )
                forwarded_count = self.repository.count_forwarded_messages()
                self._incremental_model_loaded = False
                self._incremental_model_load_ms = 0.0
                acc = _BuildAccumulator()
                pending_chunks: list[SemanticChunk] = []
                pending_parents: deque[_PendingParent] = deque()
                with self.store.incremental_transaction(
                    identity, canonical_count, base_revision=state.canonical_revision,
                    canonical_revision=revision, forwarded_message_count=forwarded_count,
                ):
                    write_started = perf_counter()
                    previous_chunks = self.store.prepare_incremental_ranges(ranges)
                    acc.index_write_elapsed_ms += (perf_counter() - write_started) * 1000
                    for session_id, first, last in ranges:
                        scope = ScopeFilters(
                            session_ids=(session_id,), start_timestamp=first,
                            end_timestamp=None if last is None else last + 1,
                        )
                        self._stream_scope(
                            acc, pending_chunks, pending_parents,
                            scope=scope, resume=False, incremental=True, report_progress=False,
                        )
                    self._flush_pending(
                        acc, pending_chunks, pending_parents, flush_all=True, resume=False, incremental=True,
                    )
                    if self.repository.canonical_revision() != revision:
                        raise SemanticIndexStale("canonical messages changed during semantic incremental update")
                    publish_started = perf_counter()
                    self.store.update_progress(canonical_count, indexed_forwarded_message_count=forwarded_count)
                    self.store.finish("completed")
                acc.index_write_elapsed_ms += (perf_counter() - publish_started) * 1000
                published = self.store.state()
                assert published is not None
                return SemanticBuildStats(
                    status="completed", canonical_message_count=canonical_count, indexed_message_count=canonical_count,
                    eligible_message_count=acc.eligible, semantic_void_message_count=acc.void,
                    parent_count=acc.parent_count, chunk_count=published.chunk_count,
                    skipped_void_chunks=acc.skipped_void_chunks, embedding_count=acc.embedding_count,
                    embedding_batch_size=self.provider.document_batch_size,
                    embedding_batch_count=acc.embedding_batch_count,
                    model_load_elapsed_ms=self._incremental_model_load_ms,
                    embedding_elapsed_ms=acc.embedding_elapsed_ms,
                    index_write_elapsed_ms=acc.index_write_elapsed_ms,
                    elapsed_ms=(perf_counter() - started) * 1000, index_size_bytes=self.store.size_bytes(),
                    identity=identity, forwarded_message_count=forwarded_count,
                    indexed_forwarded_message_count=forwarded_count,
                    eligible_forwarded_message_count=acc.eligible_forwarded,
                    semantic_void_forwarded_message_count=acc.void_forwarded,
                    reused_chunk_count=published.chunk_count - acc.embedding_count, build_mode="incremental",
                    affected_message_count=acc.processed + acc.processed_forwarded,
                    affected_chunk_count=acc.chunk_count,
                    removed_chunk_count=previous_chunks - acc.reused_chunk_count,
                    retained_chunk_count=acc.reused_chunk_count,
                )
        assert fallback_resume is not None
        return self.rebuild(resume=fallback_resume)

    def _unchanged_stats(self, started: float) -> SemanticBuildStats:
        state = self.store.state()
        assert state is not None
        return SemanticBuildStats(
            status="completed", canonical_message_count=state.canonical_message_count,
            indexed_message_count=state.indexed_message_count, eligible_message_count=0,
            semantic_void_message_count=0, parent_count=0, chunk_count=state.chunk_count,
            skipped_void_chunks=0, embedding_count=0, embedding_batch_size=self.provider.document_batch_size,
            embedding_batch_count=0, model_load_elapsed_ms=0, embedding_elapsed_ms=0, index_write_elapsed_ms=0,
            elapsed_ms=(perf_counter() - started) * 1000, index_size_bytes=self.store.size_bytes(), identity=self.identity,
            forwarded_message_count=state.forwarded_message_count,
            indexed_forwarded_message_count=state.indexed_forwarded_message_count,
            reused_chunk_count=state.chunk_count, build_mode="unchanged",
        )

    def rebuild(self, *, resume: bool = False) -> SemanticBuildStats:
        with semantic_write_lock(getattr(self.store, "database_path", None)):
            return self._rebuild_locked(resume=resume)

    def _rebuild_locked(self, *, resume: bool = False) -> SemanticBuildStats:
        started = perf_counter()
        identity = self.identity
        canonical_revision = self.repository.canonical_revision()
        canonical_count = self.repository.count_messages(MessageQuery(limit=1))
        forwarded_count = self.repository.count_forwarded_messages()
        saved_chunk_count = 0
        if resume:
            saved_chunk_count = self.store.begin_resume(
                identity, canonical_count, canonical_revision=canonical_revision, forwarded_message_count=forwarded_count,
            )
        else:
            self.store.start_rebuild(
                identity, canonical_count, canonical_revision=canonical_revision, forwarded_message_count=forwarded_count,
            )
        acc = _BuildAccumulator()
        pending_chunks: list[SemanticChunk] = []
        pending_parents: deque[_PendingParent] = deque()
        try:
            model_load_started = perf_counter()
            self.provider.preload()
            model_load_elapsed_ms = (perf_counter() - model_load_started) * 1000
            self._stream_scope(
                acc, pending_chunks, pending_parents,
                scope=None, resume=resume, incremental=False, report_progress=True,
            )
            before_done = (acc.processed, acc.processed_forwarded)
            self._flush_pending(acc, pending_chunks, pending_parents, flush_all=True, resume=resume)
            if (acc.processed, acc.processed_forwarded) != before_done:
                self.store.update_progress(acc.processed, indexed_forwarded_message_count=acc.processed_forwarded)
            if self.repository.canonical_revision() != canonical_revision:
                raise SemanticIndexStale("canonical messages changed during semantic rebuild; rebuild it again")
            if acc.reused_chunk_count != saved_chunk_count:
                raise SemanticIndexStorageError(
                    "semantic resume replay did not cover saved chunks: "
                    f"expected {saved_chunk_count}, got {acc.reused_chunk_count}"
                )
            complete = acc.processed == canonical_count and acc.processed_forwarded == forwarded_count
            status: SemanticIndexStatus = "completed" if complete else "partial"
            self.store.finish(status)
        except BaseException as exc:
            self.store.finish("failed", f"{type(exc).__name__}: {exc}".rstrip(": "))
            raise

        return SemanticBuildStats(
            status=status, canonical_message_count=canonical_count, indexed_message_count=acc.processed,
            eligible_message_count=acc.eligible, semantic_void_message_count=acc.void,
            parent_count=acc.parent_count, chunk_count=acc.chunk_count,
            skipped_void_chunks=acc.skipped_void_chunks, embedding_count=acc.embedding_count,
            embedding_batch_size=self.provider.document_batch_size,
            embedding_batch_count=acc.embedding_batch_count, model_load_elapsed_ms=model_load_elapsed_ms,
            embedding_elapsed_ms=acc.embedding_elapsed_ms, index_write_elapsed_ms=acc.index_write_elapsed_ms,
            elapsed_ms=(perf_counter() - started) * 1000, index_size_bytes=self.store.size_bytes(),
            identity=identity, forwarded_message_count=forwarded_count,
            indexed_forwarded_message_count=acc.processed_forwarded,
            eligible_forwarded_message_count=acc.eligible_forwarded,
            semantic_void_forwarded_message_count=acc.void_forwarded,
            reused_chunk_count=acc.reused_chunk_count, build_mode="resume" if resume else "full",
        )

    def _enqueue_parent(
        self, acc: _BuildAccumulator, parent: list[SemanticMessage],
        pending_chunks: list[SemanticChunk], pending_parents: deque[_PendingParent],
    ) -> None:
        result = self.chunker.chunk_parent(parent)
        acc.parent_count += 1
        acc.chunk_count += len(result.chunks)
        acc.skipped_void_chunks += result.skipped_void_chunks
        pending_chunks.extend(result.chunks)
        pending_parents.append(_PendingParent(len(parent), len(result.chunks), parent[0].forward is not None))

    def _stream_scope(
        self,
        acc: _BuildAccumulator,
        pending_chunks: list[SemanticChunk],
        pending_parents: deque[_PendingParent],
        *,
        scope: ScopeFilters | None,
        resume: bool,
        incremental: bool,
        report_progress: bool,
    ) -> None:
        parent: list[SemanticMessage] = []
        projections = (
            chain(
                self.repository.iter_semantic_messages(self.read_batch_size),
                self.repository.iter_forwarded_messages(self.read_batch_size),
            )
            if scope is None
            else chain(
                self.repository.iter_semantic_messages(self.read_batch_size, scope=scope),
                self.repository.iter_forwarded_messages(self.read_batch_size, scope=scope),
            )
        )
        for projection in projections:
            message = SemanticMessage.from_projection(projection)
            is_void = is_semantic_void(message)
            if message.forward is None:
                acc.eligible += int(not is_void)
                acc.void += int(is_void)
            else:
                acc.eligible_forwarded += int(not is_void)
                acc.void_forwarded += int(is_void)
            if parent and self.chunker.starts_new_parent(parent[-1], message, parent):
                self._enqueue_parent(acc, parent, pending_chunks, pending_parents)
                before_done = (acc.processed, acc.processed_forwarded)
                self._flush_pending(acc, pending_chunks, pending_parents, flush_all=False, resume=resume, incremental=incremental)
                if report_progress and (acc.processed, acc.processed_forwarded) != before_done:
                    self.store.update_progress(acc.processed, indexed_forwarded_message_count=acc.processed_forwarded)
                parent = []
            parent.append(message)
        if parent:
            self._enqueue_parent(acc, parent, pending_chunks, pending_parents)
        if incremental:
            self._flush_pending(acc, pending_chunks, pending_parents, flush_all=False, resume=False, incremental=True)

    def _flush_pending(
        self,
        acc: _BuildAccumulator,
        chunks: list[SemanticChunk],
        parents: deque[_PendingParent],
        *,
        flush_all: bool,
        resume: bool,
        incremental: bool = False,
    ) -> None:
        done, done_fwd = self._consume_completed_parents(parents)
        acc.processed += done
        acc.processed_forwarded += done_fwd
        batch_size = self.provider.document_batch_size
        while chunks:
            long_offset = next(
                (i for i, chunk in enumerate(chunks) if len(chunk.embedding_input) > _LONG_INPUT_ISOLATION_CHARS),
                None,
            )
            if len(chunks) < batch_size and not flush_all and long_offset is None:
                break
            current_size = 1 if long_offset == 0 else min(batch_size, long_offset if long_offset is not None else len(chunks))
            batch = tuple(chunks[:current_size])
            lookup_started = perf_counter()
            reused_ids = self.store.reusable_chunk_ids(batch) if resume or incremental else frozenset()
            changed = tuple(chunk for chunk in batch if chunk.chunk_id not in reused_ids)
            reused_vectors = self.store.reusable_vectors(changed) if incremental and changed else {}
            if incremental:
                acc.index_write_elapsed_ms += (perf_counter() - lookup_started) * 1000
            missing = tuple(chunk for chunk in changed if chunk.chunk_id not in reused_vectors)
            vectors: tuple[tuple[float, ...], ...] = ()
            if missing:
                if incremental and not self._incremental_model_loaded:
                    load_started = perf_counter()
                    self.provider.preload()
                    self._incremental_model_load_ms = (perf_counter() - load_started) * 1000
                    self._incremental_model_loaded = True
                embedding_started = perf_counter()
                vectors = self.provider.embed_documents(tuple(chunk.embedding_input for chunk in missing))
                acc.embedding_elapsed_ms += (perf_counter() - embedding_started) * 1000
                acc.embedding_batch_count += 1
                acc.embedding_count += len(missing)
                if len(vectors) != len(missing):
                    raise SemanticEmbeddingError(
                        f"embedding output count mismatch: expected {len(missing)}, got {len(vectors)}"
                    )
            computed = {chunk.chunk_id: vector for chunk, vector in zip(missing, vectors, strict=True)}
            writable = tuple(
                (chunk, reused_vectors[chunk.chunk_id] if chunk.chunk_id in reused_vectors else computed[chunk.chunk_id])
                for chunk in changed
            )
            if writable:
                write_started = perf_counter()
                self.store.insert_chunks(writable)
                acc.index_write_elapsed_ms += (perf_counter() - write_started) * 1000
            acc.reused_chunk_count += len(reused_ids)
            del chunks[:current_size]
            remaining = current_size
            while remaining:
                current_parent = parents[0]
                consumed = min(remaining, current_parent.remaining_chunk_count)
                current_parent.remaining_chunk_count -= consumed
                remaining -= consumed
                done, done_fwd = self._consume_completed_parents(parents)
                acc.processed += done
                acc.processed_forwarded += done_fwd

        if flush_all and (chunks or parents):
            raise SemanticEmbeddingError("semantic pending batches did not drain completely")

    @staticmethod
    def _consume_completed_parents(parents: deque[_PendingParent]) -> tuple[int, int]:
        processed = processed_forwarded = 0
        while parents and parents[0].remaining_chunk_count == 0:
            parent = parents.popleft()
            if parent.forwarded:
                processed_forwarded += parent.message_count
            else:
                processed += parent.message_count
        return processed, processed_forwarded
