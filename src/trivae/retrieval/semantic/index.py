from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from trivae.data.storage.sqlite_pragmas import (
    ThreadLocalReadConnectionPool,
    _readonly_uri,
    configure_sqlite_connection,
)
from trivae.retrieval.semantic.contracts import (
    SemanticBuildStats,
    SemanticChunk,
    SemanticChunkRange,
    SemanticIndexCandidate,
    SemanticIndexIdentity,
    SemanticIndexIntegrityReport,
    SemanticIndexStale,
    SemanticIndexState,
    SemanticIndexStatus,
    SemanticIndexStorageError,
    SemanticIndexUnavailable,
)
from trivae.retrieval.semantic.dense import ranked_vector_rows
from trivae.retrieval.semantic.validation import (
    ScheduledValidation,
    VectorChanges,
    build_dense_candidates,
    build_integrity_report,
    ensure_semantic_schema,
    find_reusable_chunk_ids,
    load_sqlite_vec,
    pack_vector,
    read_semantic_state,
    sample_chunk_ranges,
    unpack_vector,
    validate_vector,
    vector_row_counts,
    vector_table_name,
)

_CHUNK_FIELDS = (
    "chunk_id", "parent_id", "session_id", "parent_start_message_id", "parent_end_message_id",
    "start_message_id", "end_message_id", "start_timestamp", "end_timestamp", "message_count", "effective_chars",
    "embedding_input",
)
_INSERT_CHUNK = (
    f"INSERT INTO semantic_chunks({', '.join(_CHUNK_FIELDS)}) VALUES ({', '.join('?' for _ in _CHUNK_FIELDS)})"
)


class SQLiteSemanticIndex:
    def __init__(self, database_path: Path) -> None:
        self._changes: VectorChanges | None = None
        self._scheduled: ScheduledValidation | None = None
        self._owner_thread_id = threading.get_ident()
        self.database_path = database_path
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._read_pool: ThreadLocalReadConnectionPool | None = None
        try:
            self._connection = sqlite3.connect(self.database_path, check_same_thread=False)
            configure_sqlite_connection(self._connection, readonly=False)
            journal = self._connection.execute("PRAGMA journal_mode = WAL").fetchone()
            if journal is None or str(journal[0]).lower() != "wal":
                raise SemanticIndexStorageError("semantic index requires WAL for concurrent scheduled updates")
            self._load_sqlite_vec(self._connection)
            self._create_schema()
            self._read_pool = ThreadLocalReadConnectionPool(self._open_readonly_connection)
        except Exception:
            connection = getattr(self, "_connection", None)
            if connection is not None:
                connection.close()
            raise

    def _open_readonly_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(_readonly_uri(self.database_path), uri=True, check_same_thread=False)
        configure_sqlite_connection(conn, readonly=True)
        self._load_sqlite_vec(conn)
        return conn

    def _read_connection(self) -> sqlite3.Connection:
        if self._read_pool is None or threading.get_ident() == self._owner_thread_id:
            return self._connection
        return self._read_pool.get()

    def _load_sqlite_vec(self, connection: sqlite3.Connection | None = None) -> None:
        load_sqlite_vec(self._connection if connection is None else connection)

    @contextmanager
    def _storage_errors(self, action: str, *, include_detail: bool = True) -> Iterator[None]:
        try:
            yield
        except sqlite3.Error as exc:
            suffix = f": {type(exc).__name__}: {exc}" if include_detail else f": {type(exc).__name__}"
            raise SemanticIndexStorageError(f"{action}{suffix}") from exc

    def _create_schema(self) -> None:
        with self._storage_errors("failed to create semantic index schema"):
            ensure_semantic_schema(self._connection)

    @contextmanager
    def _write_transaction(self) -> Iterator[None]:
        if self._changes is not None:
            yield
        else:
            with self._connection:
                yield

    def supports_incremental(self) -> bool:
        state = self.state()
        if not self._state_is_complete(state):
            return False
        return self._has_input_format() and (self._scheduled is not None or self._inputs_complete())

    @staticmethod
    def _state_is_complete(state: SemanticIndexState | None) -> bool:
        return (
            state is not None
            and state.status == "completed"
            and state.indexed_message_count == state.canonical_message_count
            and state.indexed_forwarded_message_count == state.forwarded_message_count
        )

    def has_replay_inputs(self) -> bool:
        return self._has_input_format() and self._inputs_complete()

    def _has_input_format(self) -> bool:
        row = self._connection.execute(
            "SELECT embedding_input_format FROM semantic_index_state WHERE state_id = 1"
        ).fetchone()
        return row is not None and row[0] == 1

    def _inputs_complete(self) -> bool:
        return self._connection.execute(
            "SELECT 1 FROM semantic_chunks WHERE embedding_input IS NULL LIMIT 1"
        ).fetchone() is None

    def scheduled_update(
        self, update: Callable[[], SemanticBuildStats], validate: Callable[[], SemanticIndexIntegrityReport],
    ) -> tuple[SemanticBuildStats, dict[str, object]]:
        with self._storage_errors("semantic scheduled validation failed"):
            cycle = ScheduledValidation(self._connection, self.state, validate)
            self._scheduled = cycle
            try:
                stats = update()
                with self._connection:
                    self._connection.execute("BEGIN IMMEDIATE")
                    state = self._readable_state(stats.identity)
                    return stats, cycle.finish(self._connection, state, stats, self.has_replay_inputs)
            finally:
                self._scheduled = None

    @contextmanager
    def incremental_transaction(
        self,
        identity: SemanticIndexIdentity,
        canonical_message_count: int,
        *,
        base_revision: int,
        canonical_revision: int,
        forwarded_message_count: int,
    ) -> Iterator[None]:
        if self._changes is not None:
            raise SemanticIndexStorageError("semantic incremental transaction is already active")
        entered = False
        try:
            self._connection.execute("BEGIN IMMEDIATE")
            state = self.state()
            if state is None or not self.supports_incremental():
                raise SemanticIndexUnavailable("semantic index requires a full rebuild before incremental updates")
            if state.identity.serialized != identity.serialized or state.canonical_revision != base_revision:
                raise SemanticIndexStale("semantic incremental base identity or revision changed")
            if self._scheduled is not None:
                if state != self._scheduled.base:
                    raise SemanticIndexStale("semantic scheduled base changed")
            if self._scheduled is None or state.last_error:
                metadata, vectors, missing, orphan = self._vector_row_counts(identity.embedding.dimension)
                if metadata != state.chunk_count or metadata != vectors or missing or orphan:
                    raise SemanticIndexStorageError(
                        "semantic incremental metadata/vector mismatch: "
                        f"state={state.chunk_count}, metadata={metadata}, vectors={vectors}, "
                        f"missing={missing}, orphan={orphan}"
                    )
            self._connection.execute(
                "CREATE TEMP TABLE semantic_incremental_reuse (embedding_input TEXT PRIMARY KEY, embedding BLOB NOT NULL)"
            )
            self._connection.execute(
                """
                UPDATE semantic_index_state
                SET status = 'building', canonical_message_count = ?, canonical_revision = ?,
                    forwarded_message_count = ?, last_error = NULL, updated_at = ?
                WHERE state_id = 1
                """,
                (canonical_message_count, canonical_revision, forwarded_message_count, _now_ms()),
            )
            self._changes = VectorChanges(state.chunk_count)
            entered = True
            yield
            completed = self.state()
            if (
                not self._state_is_complete(completed)
                or completed is None
                or completed.canonical_message_count != canonical_message_count
                or completed.forwarded_message_count != forwarded_message_count
            ):
                raise SemanticIndexStorageError("semantic incremental transaction did not complete its source coverage")
            table = self._vector_table(identity.embedding.dimension)
            self._changes.verify(self._connection, table, completed, self._unpack_vector)
            if self._scheduled is not None:
                self._scheduled.check_before_commit(completed, self.has_replay_inputs)
            self._connection.execute("DROP TABLE semantic_incremental_reuse")
            self._connection.commit()
        except BaseException as exc:
            self._connection.rollback()
            self._changes = None
            if entered:
                with self._connection:
                    self._connection.execute(
                        "UPDATE semantic_index_state SET last_error = ?, updated_at = ? WHERE state_id = 1",
                        (f"{type(exc).__name__}: {exc}".rstrip(": "), _now_ms()),
                    )
            if isinstance(exc, sqlite3.Error):
                raise SemanticIndexStorageError(
                    f"semantic incremental transaction failed: {type(exc).__name__}: {exc}"
                ) from exc
            raise
        finally:
            self._changes = None

    def prepare_incremental_ranges(
        self, ranges: Sequence[tuple[str, int | None, int | None]],
    ) -> int:
        if self._changes is None:
            raise SemanticIndexStorageError("semantic incremental ranges require an active transaction")
        state = self.state()
        assert state is not None
        table = self._vector_table(state.identity.embedding.dimension)
        with self._storage_errors("failed to prepare semantic incremental ranges"):
            return self._changes.prepare_ranges(self._connection, table, ranges)

    def reusable_vectors(self, chunks: Sequence[SemanticChunk]) -> dict[str, tuple[float, ...]]:
        if self._changes is None:
            raise SemanticIndexStorageError("semantic vector reuse requires an active transaction")
        state = self.state()
        assert state is not None
        reusable: dict[str, tuple[float, ...]] = {}
        with self._storage_errors("semantic vector reuse query failed"):
            for chunk in chunks:
                row = self._connection.execute(
                    "SELECT embedding FROM semantic_incremental_reuse WHERE embedding_input = ?",
                    (chunk.embedding_input,),
                ).fetchone()
                if row is not None:
                    reusable[chunk.chunk_id] = self._unpack_vector(row[0], state.identity.embedding.dimension)
        return reusable

    def start_rebuild(
        self, identity: SemanticIndexIdentity, canonical_message_count: int,
        *, canonical_revision: int = 0, forwarded_message_count: int = 0,
    ) -> None:
        if canonical_message_count < 0:
            raise ValueError("canonical_message_count must be non-negative")
        with self._storage_errors("failed to start semantic rebuild"), self._write_transaction():
            self._drop_vector_tables()
            self._connection.execute("DELETE FROM semantic_chunks")
            self._connection.execute(
                """
                INSERT OR REPLACE INTO semantic_index_state(
                    state_id, identity_json, status, canonical_message_count,
                    indexed_message_count, chunk_count, last_error, updated_at,
                    canonical_revision, forwarded_message_count, indexed_forwarded_message_count,
                    embedding_input_format
                ) VALUES (1, ?, 'building', ?, 0, 0, NULL, ?, ?, ?, 0, 1)
                """,
                (identity.serialized, canonical_message_count, _now_ms(), canonical_revision, forwarded_message_count),
            )

    def insert_chunks(self, chunks: Sequence[tuple[SemanticChunk, Sequence[float]]]) -> None:
        if not chunks:
            return
        state = self.state()
        if state is None or state.status != "building":
            raise SemanticIndexStorageError("semantic chunks can only be inserted during a rebuild")
        dimension = state.identity.embedding.dimension
        table = self._vector_table(dimension)
        with self._storage_errors("failed to insert semantic chunks", include_detail=False), self._write_transaction():
            self._create_vector_table(dimension)
            for chunk, vector_values in chunks:
                vector = self._validate_vector(vector_values, dimension)
                if self._changes is not None and chunk.chunk_id in self._changes.pending:
                    self._changes.remove(self._connection, table, chunk.chunk_id)
                row = self._connection.execute(_INSERT_CHUNK, tuple(getattr(chunk, field) for field in _CHUNK_FIELDS))
                if row.lastrowid is None:
                    raise SemanticIndexStorageError("semantic chunk insert returned no vector id")
                vector_id = int(row.lastrowid)
                self._connection.execute(
                    f"INSERT INTO {table}(vector_id, embedding) VALUES (?, ?)",
                    (vector_id, self._pack_vector(vector)),
                )
                if self._changes is not None:
                    self._changes.inserted.append(vector_id)

    def begin_resume(
        self, identity: SemanticIndexIdentity, canonical_message_count: int,
        *, canonical_revision: int = 0, forwarded_message_count: int = 0,
    ) -> int:
        state = self.state()
        if state is None:
            raise SemanticIndexUnavailable("semantic index is missing; cannot resume it")
        if state.identity.serialized != identity.serialized:
            raise SemanticIndexStale("semantic index identity changed; cannot resume it")
        if (
            state.canonical_message_count != canonical_message_count
            or state.canonical_revision != canonical_revision
            or state.forwarded_message_count != forwarded_message_count
        ):
            raise SemanticIndexStale("semantic index source snapshot changed; cannot resume it")
        if state.status == "completed":
            raise SemanticIndexUnavailable("semantic index is completed; there is no unfinished build to resume")
        with self._storage_errors("failed to begin semantic resume"):
            metadata_count, vector_count, missing, orphan = self._vector_row_counts(identity.embedding.dimension)
            if metadata_count != vector_count or missing or orphan:
                raise SemanticIndexStorageError(
                    f"semantic resume metadata/vector mismatch: metadata={metadata_count}, "
                    f"vectors={vector_count}, missing={missing}, orphan={orphan}"
                )
            if metadata_count < state.chunk_count:
                raise SemanticIndexStorageError(
                    f"semantic resume chunk count is below saved progress: state={state.chunk_count}, metadata={metadata_count}"
                )
            with self._write_transaction():
                self._connection.execute(
                    "UPDATE semantic_index_state SET status = 'building', chunk_count = ?, last_error = NULL, updated_at = ? WHERE state_id = 1",
                    (metadata_count, _now_ms()),
                )
            return metadata_count

    def reusable_chunk_ids(self, chunks: Sequence[SemanticChunk]) -> frozenset[str]:
        if not chunks:
            return frozenset()
        state = self.state()
        if state is None or state.status != "building":
            raise SemanticIndexStorageError("semantic chunks can only be reused during a build")
        with self._storage_errors("semantic chunk lookup failed"):
            return find_reusable_chunk_ids(self._connection, state, chunks, _CHUNK_FIELDS, self._changes)

    def _chunk_count(self) -> int:
        if self._changes is not None:
            return self._changes.count
        return int(self._connection.execute("SELECT COUNT(*) FROM semantic_chunks").fetchone()[0])

    def update_progress(self, indexed_message_count: int, *, indexed_forwarded_message_count: int = 0) -> None:
        if indexed_message_count < 0:
            raise ValueError("indexed_message_count must be non-negative")
        with self._storage_errors("failed to update semantic progress"), self._write_transaction():
            cursor = self._connection.execute(
                """
                UPDATE semantic_index_state
                SET indexed_message_count = ?, indexed_forwarded_message_count = ?, chunk_count = ?, updated_at = ?
                WHERE state_id = 1 AND status = 'building'
                """,
                (indexed_message_count, indexed_forwarded_message_count, self._chunk_count(), _now_ms()),
            )
            if cursor.rowcount != 1:
                raise SemanticIndexStorageError("semantic rebuild state is not writable")

    def finish(self, status: SemanticIndexStatus, error: str | None = None) -> None:
        if status == "building":
            raise ValueError("finish status must be a terminal status")
        with self._storage_errors("failed to finish semantic rebuild", include_detail=False), self._write_transaction():
            if self._changes is not None and self._changes.pending:
                state = self.state()
                assert state is not None
                table = self._vector_table(state.identity.embedding.dimension)
                for chunk_id in tuple(self._changes.pending):
                    self._changes.remove(self._connection, table, chunk_id)
            cursor = self._connection.execute(
                """
                UPDATE semantic_index_state
                SET status = ?, chunk_count = ?,
                    last_error = ?, updated_at = ?
                WHERE state_id = 1
                """,
                (status, self._chunk_count(), error, _now_ms()),
            )
            if cursor.rowcount != 1:
                raise SemanticIndexStorageError("semantic rebuild state does not exist")
            if status == "completed" and self._scheduled is not None and self._changes is None:
                state = self.state()
                assert state is not None
                self._scheduled.reason = "rebuild"
                self._scheduled.check_before_commit(state, self.has_replay_inputs)

    def state(self) -> SemanticIndexState | None:
        return read_semantic_state(self._read_connection())

    def size_bytes(self) -> int:
        try:
            return self.database_path.stat().st_size
        except OSError as exc:
            raise SemanticIndexStorageError("semantic index file size cannot be read") from exc

    def integrity_report(
        self, identity: SemanticIndexIdentity, *, sample_size: int = 16,
    ) -> SemanticIndexIntegrityReport:
        if isinstance(sample_size, bool) or not isinstance(sample_size, int) or sample_size <= 0:
            raise ValueError("semantic integrity sample_size must be positive")
        state = self._readable_state(identity)
        with self._storage_errors("semantic index integrity query failed", include_detail=False):
            return build_integrity_report(self._connection, state, identity, sample_size=sample_size)

    def sample_ranges(
        self, identity: SemanticIndexIdentity, *, sample_size: int = 16,
    ) -> tuple[SemanticChunkRange, ...]:
        if isinstance(sample_size, bool) or not isinstance(sample_size, int) or sample_size <= 0:
            raise ValueError("semantic range sample_size must be positive")
        self._readable_state(identity)
        with self._storage_errors("semantic range sample failed", include_detail=False):
            return sample_chunk_ranges(self._connection, sample_size=sample_size)

    def dense_search(
        self, identity: SemanticIndexIdentity, query_vector: Sequence[float], limit: int,
        *, session_ids: Sequence[str] | None = None, start_timestamp: int | None = None, end_timestamp: int | None = None,
    ) -> tuple[SemanticIndexCandidate, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("semantic dense search limit must be positive")
        if self._readable_state(identity).chunk_count <= 0:
            raise SemanticIndexUnavailable("semantic index has no vector chunks")
        dimension = identity.embedding.dimension
        vector = self._validate_vector(query_vector, dimension)
        with self._storage_errors("semantic dense search failed"):
            rows = ranked_vector_rows(
                self._read_connection(), self._vector_table(dimension), self._pack_vector(vector), limit,
                session_ids=session_ids, start_timestamp=start_timestamp, end_timestamp=end_timestamp,
            )
        return build_dense_candidates(rows)

    def close(self) -> None:
        if self._read_pool is not None:
            self._read_pool.close()
        self._connection.close()

    def _readable_state(self, identity: SemanticIndexIdentity) -> SemanticIndexState:
        state = self.state()
        if state is None:
            raise SemanticIndexUnavailable("semantic index is unavailable; build it first")
        if state.identity.serialized != identity.serialized:
            raise SemanticIndexStale("semantic index identity is stale; rebuild it")
        if state.status == "building":
            raise SemanticIndexUnavailable("semantic index is building")
        if state.status == "failed":
            raise SemanticIndexUnavailable(state.last_error or "semantic index build failed")
        return state

    def _vector_row_counts(self, dimension: int) -> tuple[int, int, int, int]:
        return vector_row_counts(self._connection, dimension)

    def _create_vector_table(self, dimension: int) -> None:
        table = vector_table_name(dimension)
        with self._storage_errors("failed to create semantic vector table", include_detail=False):
            self._connection.execute(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS {table} "
                f"USING vec0(vector_id integer primary key, embedding float[{dimension}] distance_metric=cosine)"
            )

    def _drop_vector_tables(self) -> None:
        rows = self._connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'semantic_vectors_%'"
        ).fetchall()
        for row in rows:
            name = str(row["name"])
            if name.removeprefix("semantic_vectors_").isdigit():
                self._connection.execute(f"DROP TABLE {name}")

    _vector_table = staticmethod(vector_table_name)
    _validate_vector = staticmethod(validate_vector)
    _pack_vector = staticmethod(pack_vector)
    _unpack_vector = staticmethod(unpack_vector)

    def session_max_end_timestamps(self, session_ids: Sequence[str]) -> dict[str, int]:
        if not session_ids:
            return {}
        placeholders = ",".join("?" for _ in session_ids)
        sql = f"SELECT session_id, MAX(end_timestamp) FROM semantic_chunks WHERE session_id IN ({placeholders}) GROUP BY session_id"
        with self._storage_errors("failed to read semantic chunk session max end_timestamp"):
            rows = self._read_connection().execute(sql, tuple(session_ids)).fetchall()
        return {str(row[0]): int(row[1]) for row in rows if row[1] is not None}


def _now_ms() -> int:
    return int(time.time() * 1000)
