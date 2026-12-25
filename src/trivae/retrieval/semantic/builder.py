from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from itertools import chain
from time import perf_counter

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
    SemanticIndexStore,
    SemanticMessage,
)
from trivae.retrieval.semantic.lock import probe_semantic_lock_busy, semantic_write_lock
from trivae.retrieval.structured import CanonicalReadRepository, MessageQuery, ScopeFilters

_LONG_INPUT_ISOLATION_CHARS = 2048

__all__ = ["SemanticIndexBuilder", "probe_semantic_lock_busy", "semantic_write_lock"]


@dataclass
class _PendingParent:
    message_count: int
    remaining_chunk_count: int
    forwarded: bool


@dataclass(frozen=True)
class _PendingBuildStats:
    processed_message_count: int
    processed_forwarded_message_count: int
    embedding_count: int
    reused_chunk_count: int
    embedding_batch_count: int
    embedding_elapsed_ms: float
    index_write_elapsed_ms: float


class SemanticIndexBuilder:
    def __init__(
        self,
        repository: CanonicalReadRepository,
        store: SemanticIndexStore,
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
                processed = processed_forwarded = eligible = void = eligible_forwarded = void_forwarded = 0
                parent_count = affected_chunks = skipped = embeddings = batches = retained = 0
                embedding_ms = write_ms = 0.0
                pending_chunks: list[SemanticChunk] = []
                pending_parents: deque[_PendingParent] = deque()
                with self.store.incremental_transaction(
                    identity, canonical_count, base_revision=state.canonical_revision,
                    canonical_revision=revision, forwarded_message_count=forwarded_count,
                ):
                    write_started = perf_counter()
                    previous_chunks = self.store.prepare_incremental_ranges(ranges)
                    write_ms += (perf_counter() - write_started) * 1000
                    for session_id, first, last in ranges:
                        scope = ScopeFilters(
                            session_ids=(session_id,), start_timestamp=first,
                            end_timestamp=None if last is None else last + 1,
                        )
                        parent: list[SemanticMessage] = []
                        projections = chain(
                            self.repository.iter_semantic_messages(self.read_batch_size, scope=scope),
                            self.repository.iter_forwarded_messages(self.read_batch_size, scope=scope),
                        )
                        for projection in projections:
                            message = SemanticMessage.from_projection(projection)
                            is_void = is_semantic_void(message)
                            if message.forward is None:
                                eligible += int(not is_void)
                                void += int(is_void)
                            else:
                                eligible_forwarded += int(not is_void)
                                void_forwarded += int(is_void)
                            if parent and self.chunker.starts_new_parent(parent[-1], message, parent):
                                result = self.chunker.chunk_parent(parent)
                                parent_count += 1
                                affected_chunks += len(result.chunks)
                                skipped += result.skipped_void_chunks
                                pending_chunks.extend(result.chunks)
                                pending_parents.append(
                                    _PendingParent(len(parent), len(result.chunks), parent[0].forward is not None)
                                )
                                flushed = self._flush_pending(
                                    pending_chunks, pending_parents, flush_all=False, resume=False, incremental=True,
                                )
                                processed += flushed.processed_message_count
                                processed_forwarded += flushed.processed_forwarded_message_count
                                embeddings += flushed.embedding_count
                                retained += flushed.reused_chunk_count
                                batches += flushed.embedding_batch_count
                                embedding_ms += flushed.embedding_elapsed_ms
                                write_ms += flushed.index_write_elapsed_ms
                                parent = []
                            parent.append(message)
                        if parent:
                            result = self.chunker.chunk_parent(parent)
                            parent_count += 1
                            affected_chunks += len(result.chunks)
                            skipped += result.skipped_void_chunks
                            pending_chunks.extend(result.chunks)
                            pending_parents.append(
                                _PendingParent(len(parent), len(result.chunks), parent[0].forward is not None)
                            )
                        flushed = self._flush_pending(
                            pending_chunks, pending_parents, flush_all=False, resume=False, incremental=True,
                        )
                        processed += flushed.processed_message_count
                        processed_forwarded += flushed.processed_forwarded_message_count
                        embeddings += flushed.embedding_count
                        retained += flushed.reused_chunk_count
                        batches += flushed.embedding_batch_count
                        embedding_ms += flushed.embedding_elapsed_ms
                        write_ms += flushed.index_write_elapsed_ms
                    flushed = self._flush_pending(
                        pending_chunks, pending_parents, flush_all=True, resume=False, incremental=True,
                    )
                    processed += flushed.processed_message_count
                    processed_forwarded += flushed.processed_forwarded_message_count
                    embeddings += flushed.embedding_count
                    retained += flushed.reused_chunk_count
                    batches += flushed.embedding_batch_count
                    embedding_ms += flushed.embedding_elapsed_ms
                    write_ms += flushed.index_write_elapsed_ms
                    if self.repository.canonical_revision() != revision:
                        raise SemanticIndexStale("canonical messages changed during semantic incremental update")
                    publish_started = perf_counter()
                    self.store.update_progress(canonical_count, indexed_forwarded_message_count=forwarded_count)
                    self.store.finish("completed")
                write_ms += (perf_counter() - publish_started) * 1000
                published = self.store.state()
                assert published is not None
                return SemanticBuildStats(
                    status="completed", canonical_message_count=canonical_count, indexed_message_count=canonical_count,
                    eligible_message_count=eligible, semantic_void_message_count=void,
                    parent_count=parent_count, chunk_count=published.chunk_count, skipped_void_chunks=skipped,
                    embedding_count=embeddings, embedding_batch_size=self.provider.document_batch_size,
                    embedding_batch_count=batches, model_load_elapsed_ms=self._incremental_model_load_ms,
                    embedding_elapsed_ms=embedding_ms, index_write_elapsed_ms=write_ms,
                    elapsed_ms=(perf_counter() - started) * 1000, index_size_bytes=self.store.size_bytes(),
                    identity=identity, forwarded_message_count=forwarded_count,
                    indexed_forwarded_message_count=forwarded_count,
                    eligible_forwarded_message_count=eligible_forwarded,
                    semantic_void_forwarded_message_count=void_forwarded,
                    reused_chunk_count=published.chunk_count - embeddings, build_mode="incremental",
                    affected_message_count=processed + processed_forwarded, affected_chunk_count=affected_chunks,
                    removed_chunk_count=previous_chunks - retained, retained_chunk_count=retained,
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
                identity,
                canonical_count,
                canonical_revision=canonical_revision,
                forwarded_message_count=forwarded_count,
            )
        else:
            self.store.start_rebuild(
                identity,
                canonical_count,
                canonical_revision=canonical_revision,
                forwarded_message_count=forwarded_count,
            )
        processed = 0
        processed_forwarded = 0
        eligible_messages = 0
        semantic_void_messages = 0
        eligible_forwarded_messages = 0
        semantic_void_forwarded_messages = 0
        parent_count = 0
        chunk_count = 0
        skipped_void_chunks = 0
        embedding_batch_count = 0
        embedding_count = 0
        reused_chunk_count = 0
        embedding_elapsed_ms = 0.0
        index_write_elapsed_ms = 0.0
        model_load_elapsed_ms = 0.0
        parent: list[SemanticMessage] = []
        pending_chunks: list[SemanticChunk] = []
        pending_parents: deque[_PendingParent] = deque()
        try:
            model_load_started = perf_counter()
            self.provider.preload()
            model_load_elapsed_ms = (perf_counter() - model_load_started) * 1000
            projections = chain(
                self.repository.iter_semantic_messages(self.read_batch_size),
                self.repository.iter_forwarded_messages(self.read_batch_size),
            )
            for projection in projections:
                message = SemanticMessage.from_projection(projection)
                if message.forward is not None:
                    if is_semantic_void(message):
                        semantic_void_forwarded_messages += 1
                    else:
                        eligible_forwarded_messages += 1
                else:
                    if is_semantic_void(message):
                        semantic_void_messages += 1
                    else:
                        eligible_messages += 1
                if parent and self.chunker.starts_new_parent(parent[-1], message, parent):
                    parent_result = self.chunker.chunk_parent(parent)
                    parent_count += 1
                    chunk_count += len(parent_result.chunks)
                    skipped_void_chunks += parent_result.skipped_void_chunks
                    pending_chunks.extend(parent_result.chunks)
                    pending_parents.append(
                        _PendingParent(
                            message_count=len(parent),
                            remaining_chunk_count=len(parent_result.chunks),
                            forwarded=parent[0].forward is not None,
                        )
                    )
                    pending_stats = self._flush_pending(
                        pending_chunks,
                        pending_parents,
                        flush_all=False,
                        resume=resume,
                    )
                    processed += pending_stats.processed_message_count
                    processed_forwarded += pending_stats.processed_forwarded_message_count
                    embedding_batch_count += pending_stats.embedding_batch_count
                    embedding_count += pending_stats.embedding_count
                    reused_chunk_count += pending_stats.reused_chunk_count
                    embedding_elapsed_ms += pending_stats.embedding_elapsed_ms
                    index_write_elapsed_ms += pending_stats.index_write_elapsed_ms
                    if pending_stats.processed_message_count or pending_stats.processed_forwarded_message_count:
                        self.store.update_progress(
                            processed,
                            indexed_forwarded_message_count=processed_forwarded,
                        )
                    parent = []
                parent.append(message)

            if parent:
                parent_result = self.chunker.chunk_parent(parent)
                parent_count += 1
                chunk_count += len(parent_result.chunks)
                skipped_void_chunks += parent_result.skipped_void_chunks
                pending_chunks.extend(parent_result.chunks)
                pending_parents.append(
                    _PendingParent(
                        message_count=len(parent),
                        remaining_chunk_count=len(parent_result.chunks),
                        forwarded=parent[0].forward is not None,
                    )
                )

            pending_stats = self._flush_pending(
                pending_chunks,
                pending_parents,
                flush_all=True,
                resume=resume,
            )
            processed += pending_stats.processed_message_count
            processed_forwarded += pending_stats.processed_forwarded_message_count
            embedding_batch_count += pending_stats.embedding_batch_count
            embedding_count += pending_stats.embedding_count
            reused_chunk_count += pending_stats.reused_chunk_count
            embedding_elapsed_ms += pending_stats.embedding_elapsed_ms
            index_write_elapsed_ms += pending_stats.index_write_elapsed_ms
            if pending_stats.processed_message_count or pending_stats.processed_forwarded_message_count:
                self.store.update_progress(processed, indexed_forwarded_message_count=processed_forwarded)

            if self.repository.canonical_revision() != canonical_revision:
                raise SemanticIndexStale("canonical messages changed during semantic rebuild; rebuild it again")
            if reused_chunk_count != saved_chunk_count:
                raise SemanticIndexStorageError(
                    "semantic resume replay did not cover saved chunks: "
                    f"expected {saved_chunk_count}, got {reused_chunk_count}"
                )
            complete = processed == canonical_count and processed_forwarded == forwarded_count
            status: SemanticIndexStatus = "completed" if complete else "partial"
            self.store.finish(status)
        except BaseException as exc:
            self.store.finish("failed", f"{type(exc).__name__}: {exc}".rstrip(": "))
            raise

        return SemanticBuildStats(
            status=status,
            canonical_message_count=canonical_count,
            indexed_message_count=processed,
            eligible_message_count=eligible_messages,
            semantic_void_message_count=semantic_void_messages,
            parent_count=parent_count,
            chunk_count=chunk_count,
            skipped_void_chunks=skipped_void_chunks,
            embedding_count=embedding_count,
            embedding_batch_size=self.provider.document_batch_size,
            embedding_batch_count=embedding_batch_count,
            model_load_elapsed_ms=model_load_elapsed_ms,
            embedding_elapsed_ms=embedding_elapsed_ms,
            index_write_elapsed_ms=index_write_elapsed_ms,
            elapsed_ms=(perf_counter() - started) * 1000,
            index_size_bytes=self.store.size_bytes(),
            identity=identity,
            forwarded_message_count=forwarded_count,
            indexed_forwarded_message_count=processed_forwarded,
            eligible_forwarded_message_count=eligible_forwarded_messages,
            semantic_void_forwarded_message_count=semantic_void_forwarded_messages,
            reused_chunk_count=reused_chunk_count,
            build_mode="resume" if resume else "full",
        )

    def _flush_pending(
        self,
        chunks: list[SemanticChunk],
        parents: deque[_PendingParent],
        *,
        flush_all: bool,
        resume: bool,
        incremental: bool = False,
    ) -> _PendingBuildStats:
        processed_message_count, processed_forwarded_message_count = self._consume_completed_parents(parents)
        embedding_batch_count = 0
        embedding_count = 0
        reused_chunk_count = 0
        embedding_elapsed_ms = 0.0
        index_write_elapsed_ms = 0.0
        batch_size = self.provider.document_batch_size
        while chunks:
            long_offset = next(
                (
                    index
                    for index, chunk in enumerate(chunks)
                    if len(chunk.embedding_input) > _LONG_INPUT_ISOLATION_CHARS
                ),
                None,
            )
            if len(chunks) < batch_size and not flush_all and long_offset is None:
                break
            if long_offset == 0:
                current_size = 1
            elif long_offset is not None:
                current_size = min(batch_size, long_offset)
            else:
                current_size = min(batch_size, len(chunks))
            batch = tuple(chunks[:current_size])
            lookup_started = perf_counter()
            reused_ids = self.store.reusable_chunk_ids(batch) if resume or incremental else frozenset()
            changed = tuple(chunk for chunk in batch if chunk.chunk_id not in reused_ids)
            reused_vectors = self.store.reusable_vectors(changed) if incremental and changed else {}
            if incremental:
                index_write_elapsed_ms += (perf_counter() - lookup_started) * 1000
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
                embedding_elapsed_ms += (perf_counter() - embedding_started) * 1000
                embedding_batch_count += 1
                embedding_count += len(missing)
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
                index_write_elapsed_ms += (perf_counter() - write_started) * 1000
            reused_chunk_count += len(reused_ids)
            del chunks[:current_size]
            remaining = current_size
            while remaining:
                current_parent = parents[0]
                consumed = min(remaining, current_parent.remaining_chunk_count)
                current_parent.remaining_chunk_count -= consumed
                remaining -= consumed
                completed_native, completed_forwarded = self._consume_completed_parents(parents)
                processed_message_count += completed_native
                processed_forwarded_message_count += completed_forwarded

        if flush_all and (chunks or parents):
            raise SemanticEmbeddingError("semantic pending batches did not drain completely")
        return _PendingBuildStats(
            processed_message_count=processed_message_count,
            processed_forwarded_message_count=processed_forwarded_message_count,
            embedding_count=embedding_count,
            reused_chunk_count=reused_chunk_count,
            embedding_batch_count=embedding_batch_count,
            embedding_elapsed_ms=embedding_elapsed_ms,
            index_write_elapsed_ms=index_write_elapsed_ms,
        )

    @staticmethod
    def _consume_completed_parents(parents: deque[_PendingParent]) -> tuple[int, int]:
        processed = 0
        processed_forwarded = 0
        while parents and parents[0].remaining_chunk_count == 0:
            parent = parents.popleft()
            if parent.forwarded:
                processed_forwarded += parent.message_count
            else:
                processed += parent.message_count
        return processed, processed_forwarded
