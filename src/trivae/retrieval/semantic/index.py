"""独立 sqlite-vec derived index 的 schema、状态和 dense candidate 读取。"""

from __future__ import annotations

import importlib
import json
import math
import sqlite3
import struct
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from trivae.data.storage.sqlite_pragmas import ThreadLocalReadConnectionPool, configure_sqlite_connection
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
from trivae.retrieval.semantic.validation import ScheduledValidation, VectorChanges


class SQLiteSemanticIndex:
    """把 semantic vectors 放在 canonical store 之外，并用 state 表作为可用性事实来源。"""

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
            # 定时增量会跨多批向量持有事务；WAL 让 Web 读端继续读取上次已提交快照。
            journal = self._connection.execute("PRAGMA journal_mode = WAL").fetchone()
            # SQLite 不支持 WAL 时可能只返回旧模式，必须明确暴露而不能悄悄继续互斥读写。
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
        encoded = quote(self.database_path.resolve().as_posix(), safe="/:")
        conn = sqlite3.connect(f"file:{encoded}?mode=ro", uri=True, check_same_thread=False)
        configure_sqlite_connection(conn, readonly=True)
        self._load_sqlite_vec(conn)
        return conn

    def _read_connection(self) -> sqlite3.Connection:
        if self._read_pool is None or threading.get_ident() == self._owner_thread_id:
            return self._connection
        return self._read_pool.get()

    def _load_sqlite_vec(self, connection: sqlite3.Connection | None = None) -> None:
        """显式加载 sqlite-vec；缺失时失败，不退回 Python 全表扫描。"""

        target = self._connection if connection is None else connection
        try:
            module = importlib.import_module("sqlite_vec")
            loader = getattr(module, "load", None)
            if not callable(loader):
                raise RuntimeError("sqlite_vec.load is unavailable")
            target.enable_load_extension(True)
            loader(target)
        except Exception as exc:
            raise SemanticIndexStorageError(
                f"sqlite-vec is required for semantic index: {type(exc).__name__}"
            ) from exc
        finally:
            try:
                target.enable_load_extension(False)
            except sqlite3.Error:
                pass

    @contextmanager
    def _storage_errors(self, action: str, *, include_detail: bool = True) -> Iterator[None]:
        try:
            yield
        except sqlite3.Error as exc:
            suffix = f": {type(exc).__name__}: {exc}" if include_detail else f": {type(exc).__name__}"
            raise SemanticIndexStorageError(f"{action}{suffix}") from exc

    def _create_schema(self) -> None:
        """创建只包含 metadata/vector derived rows 的 schema。"""

        with self._storage_errors("failed to create semantic index schema"):
            self._connection.executescript(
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
            # 既有派生文件只迁移 metadata 列；旧 identity 仍由查询主链路明确判为 stale。
            migrations = (
                ("semantic_index_state", "canonical_revision", "INTEGER NOT NULL DEFAULT 0"),
                ("semantic_index_state", "forwarded_message_count", "INTEGER NOT NULL DEFAULT 0"),
                ("semantic_index_state", "indexed_forwarded_message_count", "INTEGER NOT NULL DEFAULT 0"),
                ("semantic_index_state", "embedding_input_format", "INTEGER NOT NULL DEFAULT 0"),
                ("semantic_chunks", "embedding_input", "TEXT"),
            )
            table_columns = {
                table: {str(row["name"]) for row in self._connection.execute(f"PRAGMA table_info({table})")}
                for table in ("semantic_index_state", "semantic_chunks")
            }
            for table, column, column_def in migrations:
                if column not in table_columns[table]:
                    self._connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_def}")
            self._connection.commit()

    @contextmanager
    def _write_transaction(self) -> Iterator[None]:
        """全量批次独立提交；增量的所有写操作由外层发布事务统一提交。"""

        if self._changes is not None:
            # connection 上下文会提交已有事务，因此增量期间只能复用当前事务。
            yield
        else:
            with self._connection:
                yield

    def supports_incremental(self) -> bool:
        """仅完整的新格式快照可作增量基线，打开旧文件不会伪造输入凭据。"""

        state = self.state()
        if (
            state is None
            or state.status != "completed"
            or state.indexed_message_count != state.canonical_message_count
            or state.indexed_forwarded_message_count != state.forwarded_message_count
        ):
            return False
        return self._has_input_format() and (self._scheduled is not None or self._inputs_complete())

    def has_replay_inputs(self) -> bool:
        """空旧索引与失败旧构建同样必须先迁移，不能伪造输入比较事实。"""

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
        """只有定时入口可消费上轮凭据。无变化与重建也必须在同一快照下确认结果。"""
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
        """持有写锁后校验旧快照，原子发布新快照；异常与强停均回滚。"""

        if self._changes is not None:
            raise SemanticIndexStorageError("semantic incremental transaction is already active")
        entered = False
        try:
            # 写锁必须先于基线读取，第二个 builder 等待后不能提交已经过期的计划。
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
            # 临时表属于本次事务；旧输入与 float32 blob 留在 SQLite，避免 Python 持有整段向量。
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
            # 调用方须明确完成 coverage，再允许事务发布，避免遗漏 finish 时半成品被提交。
            completed = self.state()
            if (
                completed is None
                or completed.status != "completed"
                or completed.indexed_message_count != canonical_message_count
                or completed.indexed_forwarded_message_count != forwarded_message_count
            ):
                raise SemanticIndexStorageError("semantic incremental transaction did not complete its source coverage")
            if self._scheduled is not None:
                table = self._vector_table(identity.embedding.dimension)
                self._changes.verify(self._connection, table, completed, self._unpack_vector)
                self._scheduled.check_before_commit(completed, self.has_replay_inputs)
            self._connection.execute("DROP TABLE semantic_incremental_reuse")
            self._connection.commit()
        except BaseException as exc:
            # KeyboardInterrupt/SystemExit 同样回滚 vec0 和 metadata，旧版 revision 仍是可追踪事实。
            self._connection.rollback()
            self._changes = None
            if entered:
                with self._connection:
                    # 只记录错误，不把未提交的新 revision 标成 completed 或破坏旧 coverage。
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
        """先保存受影响旧块的精确输入与向量，再删除对应 metadata/vector。"""

        if self._changes is None:
            raise SemanticIndexStorageError("semantic incremental ranges require an active transaction")
        state = self.state()
        assert state is not None
        table = self._vector_table(state.identity.embedding.dimension)
        with self._storage_errors("failed to prepare semantic incremental ranges"):
            return self._changes.remove_ranges(self._connection, table, ranges)

    def reusable_vectors(self, chunks: Sequence[SemanticChunk]) -> dict[str, tuple[float, ...]]:
        """按输入全文等值查询本次旧向量池；chunk ID 不参与向量正确性判定。"""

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
        self,
        identity: SemanticIndexIdentity,
        canonical_message_count: int,
        *,
        canonical_revision: int = 0,
        forwarded_message_count: int = 0,
    ) -> None:
        """原子清空旧 vectors，写入新 identity，并进入 building。"""

        if canonical_message_count < 0:
            raise ValueError("canonical_message_count must be non-negative")
        with self._storage_errors("failed to start semantic rebuild"), self._write_transaction():
            self._drop_vector_tables()
            self._connection.execute("DELETE FROM semantic_chunks")
            self._connection.execute(
                """
                INSERT INTO semantic_index_state(
                    state_id, identity_json, status, canonical_message_count,
                    indexed_message_count, chunk_count, last_error, updated_at,
                    canonical_revision, forwarded_message_count, indexed_forwarded_message_count,
                    embedding_input_format
                ) VALUES (1, ?, 'building', ?, 0, 0, NULL, ?, ?, ?, 0, 1)
                ON CONFLICT(state_id) DO UPDATE SET
                    identity_json = excluded.identity_json,
                    status = excluded.status,
                    canonical_message_count = excluded.canonical_message_count,
                    indexed_message_count = excluded.indexed_message_count,
                    chunk_count = excluded.chunk_count,
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at,
                    canonical_revision = excluded.canonical_revision,
                    forwarded_message_count = excluded.forwarded_message_count,
                    indexed_forwarded_message_count = excluded.indexed_forwarded_message_count,
                    embedding_input_format = excluded.embedding_input_format
                """,
                (identity.serialized, canonical_message_count, _now_ms(), canonical_revision, forwarded_message_count),
            )

    def insert_chunks(self, chunks: Sequence[tuple[SemanticChunk, Sequence[float]]]) -> None:
        """在同一事务写入 chunk metadata 与对应 vec0 row。"""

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
                row = self._connection.execute(
                    """
                    INSERT INTO semantic_chunks(
                        chunk_id, parent_id, session_id, parent_start_message_id,
                        parent_end_message_id, start_message_id, end_message_id,
                        start_timestamp, end_timestamp, message_count, effective_chars, embedding_input
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chunk.chunk_id,
                        chunk.parent_id,
                        chunk.session_id,
                        chunk.parent_start_message_id,
                        chunk.parent_end_message_id,
                        chunk.start_message_id,
                        chunk.end_message_id,
                        chunk.start_timestamp,
                        chunk.end_timestamp,
                        chunk.message_count,
                        chunk.effective_chars,
                        chunk.embedding_input,
                    ),
                )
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
        self,
        identity: SemanticIndexIdentity,
        canonical_message_count: int,
        *,
        canonical_revision: int = 0,
        forwarded_message_count: int = 0,
    ) -> int:
        """只续建相同源快照的未完成索引，任何校验失败都保留原 rows/state。"""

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
            # 同批 metadata 与 vector 必须完整配对；不把真实损坏当作可复用缓存。
            metadata_count, vector_count, missing, orphan = self._vector_row_counts(identity.embedding.dimension)
            if metadata_count != vector_count or missing or orphan:
                raise SemanticIndexStorageError(
                    "semantic resume metadata/vector mismatch: "
                    f"metadata={metadata_count}, vectors={vector_count}, missing={missing}, orphan={orphan}"
                )
            # insert 与 progress 分属两个事务，强停允许 state 水位落后已经原子提交的 rows。
            if metadata_count < state.chunk_count:
                raise SemanticIndexStorageError(
                    "semantic resume chunk count is below saved progress: "
                    f"state={state.chunk_count}, metadata={metadata_count}"
                )
            with self._write_transaction():
                # 进度由确定性重放恢复；此处只校正 chunk 事实并显式开启新一次执行。
                self._connection.execute(
                    """
                    UPDATE semantic_index_state
                    SET status = 'building', chunk_count = ?, last_error = NULL, updated_at = ?
                    WHERE state_id = 1
                    """,
                    (metadata_count, _now_ms()),
                )
            return metadata_count

    def reusable_chunk_ids(self, chunks: Sequence[SemanticChunk]) -> frozenset[str]:
        """有界检查重放 chunk 的全部持久 metadata，返回可以直接复用的 ID。"""

        if not chunks:
            return frozenset()
        state = self.state()
        if state is None or state.status != "building":
            raise SemanticIndexStorageError("semantic chunks can only be reused during a resumed build")
        placeholders = ", ".join("?" for _ in chunks)
        fields = (
            "chunk_id", "parent_id", "session_id", "parent_start_message_id", "parent_end_message_id",
            "start_message_id", "end_message_id", "start_timestamp", "end_timestamp", "message_count", "effective_chars",
            "embedding_input",
        )
        with self._storage_errors("semantic resume chunk lookup failed"):
            rows = self._connection.execute(
                f"SELECT vector_id, {', '.join(fields)} FROM semantic_chunks WHERE chunk_id IN ({placeholders})",
                tuple(chunk.chunk_id for chunk in chunks),
            ).fetchall()
            # 首批尚未产生 vec 表时没有旧块，因此可以直接计算本批。
            if not rows:
                return frozenset()
            table = self._vector_table(state.identity.embedding.dimension)
            vector_ids = {
                int(row[0])
                for row in self._connection.execute(
                    f"SELECT vector_id FROM {table} WHERE vector_id IN ({', '.join('?' for _ in rows)})",
                    tuple(int(row["vector_id"]) for row in rows),
                )
            }

        replayed = {chunk.chunk_id: chunk for chunk in chunks}
        for row in rows:
            chunk = replayed[str(row["chunk_id"])]
            # 重放同时比较精确输入，避免同边界但正文改变的旧向量被复用。
            for field in fields:
                if row[field] != getattr(chunk, field):
                    raise SemanticIndexStorageError(
                        f"semantic resume chunk metadata mismatch: {chunk.chunk_id}, field={field}"
                    )
            if int(row["vector_id"]) not in vector_ids:
                raise SemanticIndexStorageError(f"semantic resume chunk is missing its vector: {chunk.chunk_id}")
        return frozenset(str(row["chunk_id"]) for row in rows)

    def _chunk_count(self) -> int:
        if self._changes is not None:
            return self._changes.count
        return int(self._connection.execute("SELECT COUNT(*) FROM semantic_chunks").fetchone()[0])

    def update_progress(self, indexed_message_count: int, *, indexed_forwarded_message_count: int = 0) -> None:
        """更新 canonical processed watermark，不把 chunk 数冒充 coverage。"""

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
        """写入显式终态；failed 也保留错误信息，不伪装成 completed。"""

        if status == "building":
            raise ValueError("finish status must be a terminal status")
        with self._storage_errors("failed to finish semantic rebuild", include_detail=False), self._write_transaction():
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
                # 重建批次已持久化，只有全检通过才允许读端看到 completed。
                state = self.state()
                assert state is not None
                self._scheduled.reason = "rebuild"
                self._scheduled.check_before_commit(state, self.has_replay_inputs)

    def state(self) -> SemanticIndexState | None:
        """读取可追踪 state；损坏 metadata 直接暴露为 storage error。"""

        row = self._read_connection().execute(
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
            identity_value = json.loads(str(row["identity_json"]))
            identity = SemanticIndexIdentity.from_dict(identity_value)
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
            raise SemanticIndexStorageError(f"semantic index state metadata is invalid: {type(exc).__name__}: {exc}") from exc

    def size_bytes(self) -> int:
        """返回 derived database 主文件大小，供 rebuild report 记录。"""

        try:
            return self.database_path.stat().st_size
        except OSError as exc:
            raise SemanticIndexStorageError("semantic index file size cannot be read") from exc

    def integrity_report(
        self,
        identity: SemanticIndexIdentity,
        *,
        sample_size: int = 16,
    ) -> SemanticIndexIntegrityReport:
        """验证 metadata/vector 对应关系，并抽样检查持久化向量范数。"""

        if isinstance(sample_size, bool) or not isinstance(sample_size, int) or sample_size <= 0:
            raise ValueError("semantic integrity sample_size must be positive")
        state = self._readable_state(identity)
        dimension = identity.embedding.dimension
        table = self._vector_table(dimension)
        with self._storage_errors("semantic index integrity query failed", include_detail=False):
            metadata_count, vector_count, missing_vector_count, orphan_vector_count = self._vector_row_counts(dimension)
            parent_count = int(
                self._connection.execute(
                    "SELECT COUNT(DISTINCT parent_id) FROM semantic_chunks"
                ).fetchone()[0]
            )
            vector_rows = [] if vector_count == 0 else self._connection.execute(
                f"SELECT embedding FROM {table} ORDER BY vector_id ASC LIMIT ?",
                (sample_size,),
            ).fetchall()

        # sqlite-vec 返回 float32 blob；只抽样计算，不把原始向量放进 report。
        max_norm_deviation = 0.0
        for row in vector_rows:
            vector = self._unpack_vector(row["embedding"], dimension)
            norm = math.hypot(*vector)
            if not math.isfinite(norm):
                raise SemanticIndexStorageError("semantic sample contains a non-finite vector")
            max_norm_deviation = max(max_norm_deviation, abs(norm - 1.0))
        normalized_invalid = identity.embedding.normalized and max_norm_deviation > 1e-4
        invalid = any(
            (
                state.chunk_count != metadata_count,
                metadata_count != vector_count,
                missing_vector_count != 0,
                orphan_vector_count != 0,
                normalized_invalid,
            )
        )
        return SemanticIndexIntegrityReport(
            status="invalid" if invalid else "valid",
            identity=identity,
            dimension=dimension,
            parent_count=parent_count,
            metadata_chunk_count=metadata_count,
            vector_count=vector_count,
            missing_vector_count=missing_vector_count,
            orphan_vector_count=orphan_vector_count,
            sampled_vector_count=len(vector_rows),
            max_sample_norm_deviation=max_norm_deviation,
        )

    def sample_ranges(
        self,
        identity: SemanticIndexIdentity,
        *,
        sample_size: int = 16,
    ) -> tuple[SemanticChunkRange, ...]:
        """从索引首尾抽取 bounded range，用于跨库 canonical recovery 校验。"""

        if isinstance(sample_size, bool) or not isinstance(sample_size, int) or sample_size <= 0:
            raise ValueError("semantic range sample_size must be positive")
        self._readable_state(identity)
        first_count = (sample_size + 1) // 2
        last_count = sample_size // 2
        columns = "chunk_id, session_id, start_message_id, end_message_id, message_count"
        with self._storage_errors("semantic range sample failed", include_detail=False):
            rows = list(
                self._connection.execute(
                    f"SELECT {columns} FROM semantic_chunks ORDER BY vector_id ASC LIMIT ?",
                    (first_count,),
                ).fetchall()
            )
            if last_count:
                rows.extend(
                    self._connection.execute(
                        f"SELECT {columns} FROM semantic_chunks ORDER BY vector_id DESC LIMIT ?",
                        (last_count,),
                    ).fetchall()
                )

        ranges: list[SemanticChunkRange] = []
        seen: set[str] = set()
        for row in rows:
            chunk_id = str(row["chunk_id"])
            if chunk_id in seen:
                continue
            seen.add(chunk_id)
            ranges.append(
                SemanticChunkRange(
                    chunk_id=chunk_id,
                    session_id=str(row["session_id"]),
                    start_message_id=str(row["start_message_id"]),
                    end_message_id=str(row["end_message_id"]),
                    message_count=int(row["message_count"]),
                )
            )
        return tuple(ranges)

    def dense_search(
        self,
        identity: SemanticIndexIdentity,
        query_vector: Sequence[float],
        limit: int,
        *,
        session_ids: Sequence[str] | None = None,
        start_timestamp: int | None = None,
        end_timestamp: int | None = None,
    ) -> tuple[SemanticIndexCandidate, ...]:
        """执行 sqlite-vec ANN 查询并按 chunk range 过滤，不做 Python 全表相似度计算。"""

        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("semantic dense search limit must be positive")
        if self._readable_state(identity).chunk_count <= 0:
            raise SemanticIndexUnavailable("semantic index has no vector chunks")
        dimension = identity.embedding.dimension
        vector = self._validate_vector(query_vector, dimension)
        table = self._vector_table(dimension)
        clauses = ["v.embedding MATCH ?", "v.k = ?"]
        parameters: list[object] = [self._pack_vector(vector), limit]
        # vec0 必须先限制合法 vector_id 再取 Top-K，否则其他群会挤掉目标群的候选。
        scope_clauses: list[str] = []
        if session_ids is not None:
            if not session_ids:
                return ()
            placeholders = ", ".join("?" for _ in session_ids)
            scope_clauses.append(f"session_id IN ({placeholders})")
            parameters.extend(session_ids)
        if start_timestamp is not None:
            scope_clauses.append("end_timestamp >= ?")
            parameters.append(start_timestamp)
        if end_timestamp is not None:
            scope_clauses.append("start_timestamp < ?")
            parameters.append(end_timestamp)
        if scope_clauses:
            clauses.append(
                "v.vector_id IN (SELECT vector_id FROM semantic_chunks WHERE " + " AND ".join(scope_clauses) + ")"
            )
        with self._storage_errors("semantic dense search failed"):
            rows = self._read_connection().execute(
                f"""
                SELECT c.chunk_id, c.parent_id, c.session_id,
                       c.parent_start_message_id, c.parent_end_message_id,
                       c.start_message_id, c.end_message_id,
                       c.start_timestamp, c.end_timestamp,
                       c.message_count, c.effective_chars,
                       v.distance
                FROM {table} AS v
                INNER JOIN semantic_chunks AS c ON c.vector_id = v.vector_id
                WHERE {' AND '.join(clauses)}
                ORDER BY v.distance ASC, c.chunk_id ASC
                """,
                parameters,
            ).fetchall()
        # 所有返回候选已在当前群与外层时间范围内参与 KNN，再执行确定性并列排序。
        candidates = []
        for rank, row in enumerate(rows[:limit], start=1):
            candidates.append(
                SemanticIndexCandidate(
                    chunk_id=str(row["chunk_id"]),
                    parent_id=str(row["parent_id"]),
                    session_id=str(row["session_id"]),
                    parent_start_message_id=str(row["parent_start_message_id"]),
                    parent_end_message_id=str(row["parent_end_message_id"]),
                    start_message_id=str(row["start_message_id"]),
                    end_message_id=str(row["end_message_id"]),
                    start_timestamp=int(row["start_timestamp"]),
                    end_timestamp=int(row["end_timestamp"]),
                    message_count=int(row["message_count"]),
                    effective_chars=int(row["effective_chars"]),
                    distance=float(row["distance"]),
                    dense_rank=rank,
                )
            )
        return tuple(candidates)

    def close(self) -> None:
        """释放独立 derived connection 与线程只读连接池。"""

        if self._read_pool is not None:
            self._read_pool.close()
        self._connection.close()

    def _readable_state(self, identity: SemanticIndexIdentity) -> SemanticIndexState:
        """集中处理 missing/building/failed/stale，避免 retrieval 偷偷改变策略。"""

        state = self.state()
        if state is None:
            raise SemanticIndexUnavailable("semantic index is unavailable; build it first")
        if state.identity.serialized != identity.serialized:
            raise SemanticIndexStale("semantic index identity is stale; rebuild it")
        if state.status == "building":
            raise SemanticIndexUnavailable("semantic index is building")
        if state.status == "failed":
            message = state.last_error or "semantic index build failed"
            raise SemanticIndexUnavailable(message)
        return state

    def _vector_row_counts(self, dimension: int) -> tuple[int, int, int, int]:
        """续建与完整性检查共享 metadata/vector 一一对应检查，不读取向量正文。"""

        table = self._vector_table(dimension)
        exists = self._connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()
        if exists is None and self._connection.execute("SELECT 1 FROM semantic_chunks LIMIT 1").fetchone() is None:
            # 模型首次调用前失败时，vec 表尚未创建，零块是合法未完成状态。
            return 0, 0, 0, 0
        # 两侧 vector_id 都是唯一主键。只顺序读取编号做交集，避免对 vec0 逐块随机查向量。
        # 时间索引覆盖 rowid（即 vector_id），无需遍历存放 embedding_input 的宽表。
        metadata_count, vector_count, paired = self._connection.execute(
            f"""
            WITH vectors AS MATERIALIZED (SELECT vector_id FROM {table})
            SELECT (SELECT COUNT(*) FROM semantic_chunks), (SELECT COUNT(*) FROM vectors), COUNT(*) FROM (
                SELECT vector_id FROM semantic_chunks INDEXED BY semantic_chunks_session_time
                INTERSECT SELECT vector_id FROM vectors
            )
            """
        ).fetchone()
        return metadata_count, vector_count, metadata_count - paired, vector_count - paired

    def _create_vector_table(self, dimension: int) -> None:
        table = self._vector_table(dimension)
        with self._storage_errors("failed to create semantic vector table", include_detail=False):
            self._connection.execute(
                f"""
                CREATE VIRTUAL TABLE IF NOT EXISTS {table}
                USING vec0(vector_id integer primary key, embedding float[{dimension}] distance_metric=cosine)
                """
            )

    def _drop_vector_tables(self) -> None:
        """按 vec0 主表删除向量表；主表删除时 sqlite-vec 会一并清理 shadow tables。"""

        rows = self._connection.execute(
            """
            SELECT name FROM sqlite_master
            WHERE type = 'table' AND name LIKE 'semantic_vectors_%'
            """
        ).fetchall()
        for row in rows:
            name = str(row["name"])
            suffix = name.removeprefix("semantic_vectors_")
            # vec0 为每个主表生成 *_chunks、*_info 等 shadow tables；这里只删除
            # 由本类创建且 suffix 为 dimension 的主虚拟表，避免先删 shadow table。
            if suffix.isdigit():
                self._connection.execute(f"DROP TABLE {name}")

    @staticmethod
    def _vector_table(dimension: int) -> str:
        """dimension 已由 EmbeddingModelIdentity 校验为正整数，因此 identifier 可安全生成。"""

        if isinstance(dimension, bool) or not isinstance(dimension, int) or dimension <= 0:
            raise ValueError("embedding dimension must be positive")
        return f"semantic_vectors_{dimension}"

    @staticmethod
    def _validate_vector(values: Sequence[float], dimension: int) -> tuple[float, ...]:
        """写入和查询共用 shape/finite 校验，避免 vec0 接收不可诊断数据。"""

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
        return vector

    def session_max_end_timestamps(self, session_ids: Sequence[str]) -> dict[str, int]:
        if not session_ids:
            return {}
        placeholders = ",".join("?" for _ in session_ids)
        sql = f"SELECT session_id, MAX(end_timestamp) FROM semantic_chunks WHERE session_id IN ({placeholders}) GROUP BY session_id"
        with self._storage_errors("failed to read semantic chunk session max end_timestamp"):
            rows = self._read_connection().execute(sql, tuple(session_ids)).fetchall()
        return {str(row[0]): int(row[1]) for row in rows if row[1] is not None}

    @staticmethod
    def _pack_vector(vector: Sequence[float]) -> bytes:
        """使用 sqlite-vec 要求的 little-endian float32 二进制表示，不生成 hash。"""

        return struct.pack(f"<{len(vector)}f", *vector)

    @staticmethod
    def _unpack_vector(value: object, dimension: int) -> tuple[float, ...]:
        """把 sqlite-vec 的 float32 blob 恢复为仅供完整性检查的数值。"""

        if not isinstance(value, (bytes, bytearray, memoryview)):
            raise SemanticIndexStorageError("semantic vector sample is not a float32 blob")
        payload = bytes(value)
        expected_bytes = dimension * 4
        if len(payload) != expected_bytes:
            raise SemanticIndexStorageError(
                f"semantic vector sample size mismatch: expected {expected_bytes}, got {len(payload)}"
            )
        return tuple(struct.unpack(f"<{dimension}f", payload))


def _now_ms() -> int:
    """统一使用毫秒时间保存 derived state 更新时间。"""

    return int(time.time() * 1000)
