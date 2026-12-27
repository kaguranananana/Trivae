from __future__ import annotations

import importlib
import json
import math
import sqlite3
import struct
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import chain

from trivae.retrieval.semantic.contracts import (
    SemanticBuildStats,
    SemanticChunk,
    SemanticChunkRange,
    SemanticIndexCandidate,
    SemanticIndexIdentity,
    SemanticIndexIntegrityReport,
    SemanticIndexStale,
    SemanticIndexState,
    SemanticIndexStorageError,
)


def validation_day() -> str:
    return (datetime.now(timezone(timedelta(hours=8))) - timedelta(hours=3)).date().isoformat()


def _snapshot(state: SemanticIndexState) -> str:
    return json.dumps(state.to_dict(), sort_keys=True)


class ScheduledValidation:
    def __init__(
        self, connection: sqlite3.Connection, state: Callable[[], SemanticIndexState | None],
        validate: Callable[[], SemanticIndexIntegrityReport],
    ) -> None:
        self.day = validation_day()
        self.validate = validate
        self.report: dict[str, object] | None = None
        self.checked: SemanticIndexState | None = None
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS semantic_validation ("
                "id INTEGER PRIMARY KEY CHECK (id=1), day TEXT NOT NULL, snapshot TEXT NOT NULL)"
            )
            previous = connection.execute("SELECT day, snapshot FROM semantic_validation").fetchone()
            self.base = state()
            connection.execute("DELETE FROM semantic_validation")
        if (
            not previous or self.base is None or self.base.status != "completed"
            or self.base.last_error is not None or previous[1] != _snapshot(self.base)
        ):
            self.reason = "baseline"
        elif previous[0] != self.day:
            self.reason = "daily"
        else:
            self.reason = "incremental"

    def check_before_commit(self, state: SemanticIndexState, has_inputs: Callable[[], bool]) -> None:
        self.checked = state
        if (
            state.status != "completed" or state.indexed_message_count != state.canonical_message_count
            or state.indexed_forwarded_message_count != state.forwarded_message_count
        ):
            raise SemanticIndexStorageError("semantic scheduled coverage incomplete")
        if self.reason == "incremental":
            return
        if not has_inputs():
            raise SemanticIndexStorageError("semantic full check requires complete replay inputs")
        report = self.validate()
        if report.status != "valid":
            raise SemanticIndexStorageError(
                f"semantic full check failed: missing={report.missing_vector_count}, "
                f"orphan={report.orphan_vector_count}, invalid_ranges={report.invalid_range_count}, "
                f"norm_deviation={report.max_sample_norm_deviation}"
            )
        self.report = {**report.to_dict(), "scope": "full", "reason": self.reason}

    def finish(
        self, connection: sqlite3.Connection, state: SemanticIndexState, stats: SemanticBuildStats,
        has_inputs: Callable[[], bool],
    ) -> dict[str, object]:
        if stats.build_mode == "unchanged":
            if state != self.base:
                raise SemanticIndexStale("semantic scheduled base changed")
            self.check_before_commit(state, has_inputs)
        if state != self.checked:
            raise SemanticIndexStale("semantic index changed during scheduled validation")
        connection.execute(
            "INSERT OR REPLACE INTO semantic_validation VALUES (1, ?, ?)", (self.day, _snapshot(state))
        )
        return self.report or {
            "scope": stats.build_mode, "status": "valid",
            "checked_inserted": stats.affected_chunk_count - stats.retained_chunk_count,
            "checked_removed": stats.removed_chunk_count, "checked_retained": stats.retained_chunk_count,
        }


@dataclass
class VectorChanges:
    original_count: int
    pending: dict[str, int] = field(default_factory=dict)
    retained: list[int] = field(default_factory=list)
    removed: list[int] = field(default_factory=list)
    inserted: list[int] = field(default_factory=list)

    @property
    def count(self) -> int:
        return self.original_count + len(self.inserted) - len(self.removed)

    def prepare_ranges(
        self, connection: sqlite3.Connection, table: str, ranges: Sequence[tuple[str, int | None, int | None]],
    ) -> int:
        before = len(self.pending)
        for session_id, start, end in ranges:
            clauses = ["session_id = ?"]
            parameters: list[object] = [session_id]
            if start is not None:
                clauses.append("end_timestamp >= ?")
                parameters.append(start)
            if end is not None:
                clauses.append("start_timestamp <= ?")
                parameters.append(end)
            predicate = " AND ".join(clauses)
            affected = connection.execute(
                f"SELECT chunk_id, vector_id, embedding_input FROM semantic_chunks WHERE {predicate} ORDER BY vector_id",
                parameters,
            )
            for chunk_id, key, text in affected:
                if chunk_id in self.pending:
                    continue
                row = connection.execute(f"SELECT embedding FROM {table} WHERE vector_id=?", (key,)).fetchone()
                if row is None or text is None:
                    raise SemanticIndexStorageError(f"semantic incremental missing vector or input: {key}")
                connection.execute("INSERT OR IGNORE INTO semantic_incremental_reuse VALUES (?, ?)", (text, row[0]))
                self.pending[chunk_id] = key
        return len(self.pending) - before

    def remove(self, connection: sqlite3.Connection, table: str, chunk_id: str) -> None:
        key = self.pending.pop(chunk_id)
        connection.execute(f"DELETE FROM {table} WHERE vector_id=?", (key,))
        connection.execute("DELETE FROM semantic_chunks WHERE vector_id=?", (key,))
        self.removed.append(key)

    def verify(
        self, connection: sqlite3.Connection, table: str, state: SemanticIndexState,
        unpack: Callable[[object, int], tuple[float, ...]],
    ) -> None:
        if self.pending or state.chunk_count != self.count:
            raise SemanticIndexStorageError("semantic incremental chunk count mismatch")
        for key in self.removed:
            if connection.execute(
                f"SELECT 1 FROM semantic_chunks WHERE vector_id=? UNION ALL SELECT 1 FROM {table} WHERE vector_id=?",
                (key, key),
            ).fetchone():
                raise SemanticIndexStorageError(f"semantic incremental deletion failed: {key}")
        model = state.identity.embedding
        for key in chain(self.inserted, self.retained):
            row = connection.execute(
                f"SELECT v.embedding FROM semantic_chunks c CROSS JOIN {table} v "
                "WHERE c.vector_id=? AND v.vector_id=? AND c.embedding_input IS NOT NULL", (key, key),
            ).fetchone()
            if row is None:
                raise SemanticIndexStorageError(f"semantic incremental missing vector pair: {key}")
            norm = math.hypot(*unpack(row[0], model.dimension))
            if not math.isfinite(norm) or not norm or (model.normalized and abs(norm - 1) > 1e-4):
                raise SemanticIndexStorageError(f"semantic incremental invalid vector: {key}")


def vector_table_name(dimension: int) -> str:
    if isinstance(dimension, bool) or not isinstance(dimension, int) or dimension <= 0:
        raise ValueError("embedding dimension must be positive")
    return f"semantic_vectors_{dimension}"


def validate_vector(values: Sequence[float], dimension: int) -> tuple[float, ...]:
    try:
        vector = tuple(float(item) for item in values)
    except (TypeError, ValueError) as exc:
        raise SemanticIndexStorageError("semantic vector contains a non-numeric value") from exc
    if len(vector) != dimension:
        raise SemanticIndexStorageError(
            f"semantic vector dimension mismatch: expected {dimension}, got {len(vector)}"
        )
    if any(not math.isfinite(item) for item in vector):
        raise SemanticIndexStorageError("semantic vector contains a non-finite value")
    if not any(vector):
        raise SemanticIndexStorageError("semantic cosine distance requires a non-zero vector")
    return vector


def pack_vector(vector: Sequence[float]) -> bytes:
    return struct.pack(f"<{len(vector)}f", *vector)


def unpack_vector(value: object, dimension: int) -> tuple[float, ...]:
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise SemanticIndexStorageError("semantic vector sample is not a float32 blob")
    payload = bytes(value)
    expected_bytes = dimension * 4
    if len(payload) != expected_bytes:
        raise SemanticIndexStorageError(
            f"semantic vector sample size mismatch: expected {expected_bytes}, got {len(payload)}"
        )
    return tuple(struct.unpack(f"<{dimension}f", payload))


def vector_row_counts(connection: sqlite3.Connection, dimension: int) -> tuple[int, int, int, int]:
    table = vector_table_name(dimension)
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    if exists is None and connection.execute("SELECT 1 FROM semantic_chunks LIMIT 1").fetchone() is None:
        return 0, 0, 0, 0
    metadata_count, vector_count, paired = connection.execute(
        f"""
        WITH vectors AS MATERIALIZED (SELECT vector_id FROM {table})
        SELECT (SELECT COUNT(*) FROM semantic_chunks), (SELECT COUNT(*) FROM vectors), COUNT(*) FROM (
            SELECT vector_id FROM semantic_chunks INDEXED BY semantic_chunks_session_time
            INTERSECT SELECT vector_id FROM vectors
        )
        """
    ).fetchone()
    return metadata_count, vector_count, metadata_count - paired, vector_count - paired


def build_integrity_report(
    connection: sqlite3.Connection,
    state: SemanticIndexState,
    identity: SemanticIndexIdentity,
    *,
    sample_size: int = 16,
) -> SemanticIndexIntegrityReport:
    dimension = identity.embedding.dimension
    table = vector_table_name(dimension)
    metadata_count, vector_count, missing_vector_count, orphan_vector_count = vector_row_counts(connection, dimension)
    parent_count = int(connection.execute("SELECT COUNT(DISTINCT parent_id) FROM semantic_chunks").fetchone()[0])
    vector_rows = [] if vector_count == 0 else connection.execute(
        f"SELECT embedding FROM {table} ORDER BY vector_id ASC LIMIT ?", (sample_size,),
    ).fetchall()
    max_norm_deviation = 0.0
    for row in vector_rows:
        norm = math.hypot(*unpack_vector(row["embedding"], dimension))
        if not math.isfinite(norm) or not norm:
            raise SemanticIndexStorageError("semantic sample contains an invalid cosine vector")
        max_norm_deviation = max(max_norm_deviation, abs(norm - 1.0))
    invalid = any((
        state.chunk_count != metadata_count,
        metadata_count != vector_count,
        missing_vector_count != 0,
        orphan_vector_count != 0,
        identity.embedding.normalized and max_norm_deviation > 1e-4,
    ))
    return SemanticIndexIntegrityReport(
        status="invalid" if invalid else "valid",
        identity=identity, dimension=dimension, parent_count=parent_count,
        metadata_chunk_count=metadata_count, vector_count=vector_count,
        missing_vector_count=missing_vector_count, orphan_vector_count=orphan_vector_count,
        sampled_vector_count=len(vector_rows), max_sample_norm_deviation=max_norm_deviation,
    )


def ensure_semantic_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS semantic_index_state (
            state_id INTEGER PRIMARY KEY CHECK (state_id = 1),
            identity_json TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('building', 'completed', 'partial', 'failed')),
            canonical_message_count INTEGER NOT NULL,
            indexed_message_count INTEGER NOT NULL,
            canonical_revision INTEGER NOT NULL DEFAULT 0,
            forwarded_message_count INTEGER NOT NULL DEFAULT 0,
            indexed_forwarded_message_count INTEGER NOT NULL DEFAULT 0,
            embedding_input_format INTEGER NOT NULL DEFAULT 0,
            chunk_count INTEGER NOT NULL,
            last_error TEXT,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS semantic_chunks (
            vector_id INTEGER PRIMARY KEY AUTOINCREMENT,
            chunk_id TEXT NOT NULL UNIQUE,
            parent_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            parent_start_message_id TEXT NOT NULL,
            parent_end_message_id TEXT NOT NULL,
            start_message_id TEXT NOT NULL,
            end_message_id TEXT NOT NULL,
            start_timestamp INTEGER NOT NULL,
            end_timestamp INTEGER NOT NULL,
            message_count INTEGER NOT NULL,
            effective_chars INTEGER NOT NULL,
            embedding_input TEXT
        );
        CREATE INDEX IF NOT EXISTS semantic_chunks_session_time
            ON semantic_chunks(session_id, start_timestamp, end_timestamp);
        """
    )
    migrations = (
        ("semantic_index_state", "canonical_revision", "INTEGER NOT NULL DEFAULT 0"),
        ("semantic_index_state", "forwarded_message_count", "INTEGER NOT NULL DEFAULT 0"),
        ("semantic_index_state", "indexed_forwarded_message_count", "INTEGER NOT NULL DEFAULT 0"),
        ("semantic_index_state", "embedding_input_format", "INTEGER NOT NULL DEFAULT 0"),
        ("semantic_chunks", "embedding_input", "TEXT"),
    )
    table_columns = {
        table: {str(row["name"]) for row in connection.execute(f"PRAGMA table_info({table})")}
        for table in ("semantic_index_state", "semantic_chunks")
    }
    for table, column, column_def in migrations:
        if column not in table_columns[table]:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_def}")
    connection.commit()


def read_semantic_state(connection: sqlite3.Connection) -> SemanticIndexState | None:
    row = connection.execute(
        """
        SELECT identity_json, status, canonical_message_count, indexed_message_count,
               chunk_count, last_error, updated_at, canonical_revision,
               forwarded_message_count, indexed_forwarded_message_count
        FROM semantic_index_state
        WHERE state_id = 1
        """
    ).fetchone()
    if row is None:
        return None
    try:
        identity = SemanticIndexIdentity.from_dict(json.loads(str(row["identity_json"])))
        status = str(row["status"])
        if status not in ("building", "completed", "partial", "failed"):
            raise ValueError(f"unknown semantic index status {status}")
        return SemanticIndexState(
            identity=identity,
            status=status,  # type: ignore[arg-type]
            canonical_message_count=int(row["canonical_message_count"]),
            indexed_message_count=int(row["indexed_message_count"]),
            chunk_count=int(row["chunk_count"]),
            last_error=None if row["last_error"] is None else str(row["last_error"]),
            updated_at=int(row["updated_at"]),
            canonical_revision=int(row["canonical_revision"]),
            forwarded_message_count=int(row["forwarded_message_count"]),
            indexed_forwarded_message_count=int(row["indexed_forwarded_message_count"]),
        )
    except Exception as exc:
        if isinstance(exc, SemanticIndexStorageError):
            raise
        raise SemanticIndexStorageError(
            f"semantic index state metadata is invalid: {type(exc).__name__}: {exc}"
        ) from exc


def build_dense_candidates(rows: Sequence[sqlite3.Row]) -> tuple[SemanticIndexCandidate, ...]:
    candidates: list[SemanticIndexCandidate] = []
    for rank, row in enumerate(rows, start=1):
        if row["distance"] is None or not math.isfinite(row["distance"]):
            raise SemanticIndexStorageError("semantic candidate has an undefined cosine distance")
        candidates.append(
            SemanticIndexCandidate(
                chunk_id=str(row["chunk_id"]), parent_id=str(row["parent_id"]),
                session_id=str(row["session_id"]), parent_start_message_id=str(row["parent_start_message_id"]),
                parent_end_message_id=str(row["parent_end_message_id"]), start_message_id=str(row["start_message_id"]),
                end_message_id=str(row["end_message_id"]), start_timestamp=int(row["start_timestamp"]),
                end_timestamp=int(row["end_timestamp"]), message_count=int(row["message_count"]),
                effective_chars=int(row["effective_chars"]), distance=float(row["distance"]), dense_rank=rank,
            )
        )
    return tuple(candidates)


def load_sqlite_vec(connection: sqlite3.Connection) -> None:
    try:
        module = importlib.import_module("sqlite_vec")
        loader = getattr(module, "load", None)
        if not callable(loader):
            raise RuntimeError("sqlite_vec.load is unavailable")
        connection.enable_load_extension(True)
        loader(connection)
    except Exception as exc:
        raise SemanticIndexStorageError(f"sqlite-vec is required for semantic index: {type(exc).__name__}") from exc
    finally:
        try:
            connection.enable_load_extension(False)
        except sqlite3.Error:
            pass


def find_reusable_chunk_ids(
    connection: sqlite3.Connection,
    state: SemanticIndexState,
    chunks: Sequence[SemanticChunk],
    chunk_fields: tuple[str, ...],
    changes: VectorChanges | None,
) -> frozenset[str]:
    placeholders = ", ".join("?" for _ in chunks)
    rows = connection.execute(
        f"SELECT vector_id, {', '.join(chunk_fields)} FROM semantic_chunks WHERE chunk_id IN ({placeholders})",
        tuple(chunk.chunk_id for chunk in chunks),
    ).fetchall()
    vector_ids: set[int] = set()
    if rows and changes is None:
        table = vector_table_name(state.identity.embedding.dimension)
        vector_ids = {
            int(row[0]) for row in connection.execute(
                f"SELECT vector_id FROM {table} WHERE vector_id IN ({', '.join('?' for _ in rows)})",
                tuple(int(row["vector_id"]) for row in rows),
            )
        }
    replayed = {chunk.chunk_id: chunk for chunk in chunks}
    retained: set[str] = set()
    for row in rows:
        chunk = replayed[row["chunk_id"]]
        key = int(row["vector_id"])
        mismatch = next((f for f in chunk_fields if row[f] != getattr(chunk, f)), None)
        if changes is not None:
            if changes.pending.get(chunk.chunk_id) != key:
                raise SemanticIndexStorageError(f"unexpected semantic incremental chunk: {chunk.chunk_id}")
            if mismatch is not None:
                continue
            changes.retained.append(changes.pending.pop(chunk.chunk_id))
        elif mismatch is not None:
            raise SemanticIndexStorageError(f"semantic resume chunk metadata mismatch: {chunk.chunk_id}, field={mismatch}")
        elif key not in vector_ids:
            raise SemanticIndexStorageError(f"semantic resume chunk is missing its vector: {chunk.chunk_id}")
        retained.add(chunk.chunk_id)
    return frozenset(retained)


def sample_chunk_ranges(connection: sqlite3.Connection, *, sample_size: int = 16) -> tuple[SemanticChunkRange, ...]:
    first_count, last_count = (sample_size + 1) // 2, sample_size // 2
    columns = "chunk_id, session_id, start_message_id, end_message_id, message_count"
    rows = list(connection.execute(f"SELECT {columns} FROM semantic_chunks ORDER BY vector_id ASC LIMIT ?", (first_count,)).fetchall())
    if last_count:
        rows.extend(connection.execute(f"SELECT {columns} FROM semantic_chunks ORDER BY vector_id DESC LIMIT ?", (last_count,)).fetchall())
    ranges: list[SemanticChunkRange] = []
    seen: set[str] = set()
    for row in rows:
        chunk_id = str(row["chunk_id"])
        if chunk_id in seen:
            continue
        seen.add(chunk_id)
        ranges.append(
            SemanticChunkRange(
                chunk_id=chunk_id, session_id=str(row["session_id"]),
                start_message_id=str(row["start_message_id"]), end_message_id=str(row["end_message_id"]),
                message_count=int(row["message_count"]),
            )
        )
    return tuple(ranges)
