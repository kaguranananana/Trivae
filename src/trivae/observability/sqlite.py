"""Trace Store 与 Import diagnostics 的 SQLite 读写边界。"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Mapping, cast
from urllib.parse import quote

from trivae.data.storage.sqlite_pragmas import configure_sqlite_connection
from trivae.observability.contracts import (
    FailureInfo,
    ImportBatchDiagnostic,
    ImportDiagnosticsProjection,
    ImportErrorDiagnostic,
    NormalizedQueryEvent,
    StoredTrace,
    TraceContractError,
    TraceOutcome,
    TracePhase,
    TraceProfile,
    TraceStage,
    TraceStore,
)
from trivae.observability.text import TraceTextLogError, TraceTextLogWriter


class TraceStoreError(RuntimeError):
    """Trace SQLite 读写失败；Collector 会把它作为显式 TRACE diagnostic。"""


class ImportDiagnosticsError(RuntimeError):
    """Import diagnostics 读取失败。"""


TRACE_SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS traces (
    trace_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    profile TEXT NOT NULL CHECK (profile IN ('normal', 'debug')),
    started_at TEXT NOT NULL,
    terminal_at TEXT,
    terminal_outcome TEXT
);

CREATE TABLE IF NOT EXISTS trace_events (
    event_id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    schema_version INTEGER NOT NULL CHECK (schema_version > 0),
    occurred_at TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    stage TEXT NOT NULL,
    operation TEXT NOT NULL,
    phase TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    parent_operation_id TEXT,
    outcome TEXT,
    duration_ms REAL,
    payload_json TEXT NOT NULL,
    limitations_json TEXT NOT NULL,
    failure_json TEXT,
    FOREIGN KEY(trace_id) REFERENCES traces(trace_id),
    UNIQUE(trace_id, sequence)
);

CREATE INDEX IF NOT EXISTS idx_trace_events_trace_sequence ON trace_events(trace_id, sequence);
CREATE INDEX IF NOT EXISTS idx_trace_events_trace_operation ON trace_events(trace_id, operation_id);
CREATE INDEX IF NOT EXISTS idx_traces_request ON traces(request_id, started_at);
"""

_EVENT_COLUMNS = (
    "event_id", "trace_id", "sequence", "schema_version", "occurred_at", "observed_at",
    "stage", "operation", "phase", "operation_id", "parent_operation_id", "outcome", "duration_ms",
)


def _json_dumps(value: object) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise TraceStoreError("trace payload is not JSON serializable") from exc


def _json_loads(value: str, field_name: str) -> object:
    try:
        return json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise TraceStoreError(f"invalid JSON in trace field: {field_name}") from exc


def _row_text(row: sqlite3.Row, field_name: str) -> str:
    value = row[field_name]
    if not isinstance(value, str) or not value:
        raise TraceStoreError(f"trace row field is invalid: {field_name}")
    return value


def _failure_from_json(value: object) -> FailureInfo | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise TraceStoreError("trace failure JSON must be an object")
    try:
        return FailureInfo(
            error_code=cast(str, value["error_code"]),
            origin_stage=cast(TraceStage, value["origin_stage"]),
            observed_stage=cast(TraceStage, value["observed_stage"]),
            category=cast(str, value["category"]),
            handling=cast(str, value["handling"]),
            cause_event_id=cast(str | None, value.get("cause_event_id")),
            cause_operation_id=cast(str | None, value.get("cause_operation_id")),
            retry_count=cast(int | None, value.get("retry_count")),
            diagnostic_reference=cast(str | None, value.get("diagnostic_reference")),
        )
    except (KeyError, TypeError, TraceContractError) as exc:
        raise TraceStoreError("trace failure JSON does not match FailureInfo") from exc


def default_trace_database_path(canonical_database_path: Path) -> Path:
    """将运行期 Trace 独立到伴生 SQLite 文件，避免与消息写入争抢同一把 SQLite 写锁。"""

    return canonical_database_path.with_name(f"{canonical_database_path.name}.traces.sqlite3")


class SQLiteTraceStore(TraceStore):
    """拥有独立 SQLite connection 的 append-only Trace Store。"""

    def __init__(self, database_path: Path, *, legacy_database_path: Path | None = None) -> None:
        database_path.parent.mkdir(parents=True, exist_ok=True)
        self.database_path = database_path
        self._legacy_database_path = legacy_database_path
        self._lock = threading.RLock()
        self.connection = sqlite3.connect(str(database_path), check_same_thread=False)
        configure_sqlite_connection(self.connection, readonly=False, cache_kb=16_384, mmap_bytes=0)
        self.connection.execute("PRAGMA journal_mode = WAL")
        self.connection.executescript(TRACE_SCHEMA_SQL)
        self.connection.commit()
        self._text_log_writer = TraceTextLogWriter(database_path.parent / "traces")
        self._closed = False

    @classmethod
    def for_canonical_database(cls, canonical_database_path: Path) -> SQLiteTraceStore:
        """为规范化消息库构造伴生 TraceStore，并保留对历史同库 Trace 的只读兼容。"""

        return cls(
            default_trace_database_path(canonical_database_path),
            legacy_database_path=canonical_database_path,
        )

    @contextmanager
    def _write_tx(self, error_message: str) -> Iterator[None]:
        with self._lock:
            self._ensure_open()
            try:
                yield
                self.connection.commit()
            except TraceStoreError:
                self.connection.rollback()
                raise
            except sqlite3.Error as exc:
                self.connection.rollback()
                raise TraceStoreError(error_message) from exc

    @contextmanager
    def _text_log_guard(self, error_message: str) -> Iterator[None]:
        try:
            yield
        except TraceTextLogError as exc:
            raise TraceStoreError(error_message) from exc

    def create_trace(self, trace_id: str, request_id: str, profile: TraceProfile, started_at: str) -> None:
        with self._write_tx("trace metadata creation failed"):
            self.connection.execute(
                "INSERT INTO traces(trace_id, request_id, profile, started_at) VALUES (?, ?, ?, ?)",
                (trace_id, request_id, profile, started_at),
            )
        with self._text_log_guard("trace text log creation failed"):
            self._text_log_writer.create_trace(trace_id, request_id, profile, started_at)

    def append_event(self, event: NormalizedQueryEvent) -> None:
        row = event.to_row()
        cols = ", ".join((*_EVENT_COLUMNS, "payload_json", "limitations_json", "failure_json"))
        placeholders = ", ".join("?" for _ in range(len(_EVENT_COLUMNS) + 3))
        with self._write_tx("trace event append failed"):
            self.connection.execute(
                f"INSERT INTO trace_events({cols}) VALUES ({placeholders})",
                (
                    *(row[col] for col in _EVENT_COLUMNS),
                    _json_dumps(row["payload"]),
                    _json_dumps(row["limitations"]),
                    None if row["failure"] is None else _json_dumps(row["failure"]),
                ),
            )
        with self._text_log_guard("trace text log event append failed"):
            self._text_log_writer.append_event(event)

    def mark_terminal(self, trace_id: str, terminal_outcome: str, terminal_at: str) -> None:
        with self._write_tx("trace terminal projection update failed"):
            cursor = self.connection.execute(
                "UPDATE traces SET terminal_at = ?, terminal_outcome = ? WHERE trace_id = ?",
                (terminal_at, terminal_outcome, trace_id),
            )
            if cursor.rowcount != 1:
                raise TraceStoreError(f"trace not found while marking terminal: {trace_id}")
        with self._text_log_guard("trace text log terminal append failed"):
            self._text_log_writer.append_terminal(trace_id, terminal_outcome, terminal_at)

    def read_trace(self, trace_id: str) -> StoredTrace:
        with self._lock:
            self._ensure_open()
            trace_row, event_rows = self._query_trace_rows(self.connection, trace_id)
        if trace_row is None and self._legacy_database_path is not None:
            trace_row, event_rows = self._read_legacy_trace_rows(trace_id)
        if trace_row is None:
            raise TraceStoreError(f"trace not found: {trace_id}")

        if (profile := trace_row["profile"]) not in ("normal", "debug"):
            raise TraceStoreError("trace row contains an invalid profile")
        return StoredTrace(
            trace_id=_row_text(trace_row, "trace_id"),
            request_id=_row_text(trace_row, "request_id"),
            profile=cast(TraceProfile, profile),
            started_at=_row_text(trace_row, "started_at"),
            terminal_at=trace_row["terminal_at"],
            terminal_outcome=trace_row["terminal_outcome"],
            events=tuple(self._event_from_row(row, request_id=trace_row["request_id"]) for row in event_rows),
        )

    @staticmethod
    def _query_trace_rows(
        connection: sqlite3.Connection,
        trace_id: str,
    ) -> tuple[sqlite3.Row | None, list[sqlite3.Row]]:
        cols = ", ".join((*_EVENT_COLUMNS, "payload_json", "limitations_json", "failure_json"))
        try:
            trace_row = connection.execute(
                "SELECT trace_id, request_id, profile, started_at, terminal_at, terminal_outcome FROM traces WHERE trace_id = ?",
                (trace_id,),
            ).fetchone()
            if trace_row is None:
                return None, []
            event_rows = connection.execute(
                f"SELECT {cols} FROM trace_events WHERE trace_id = ? ORDER BY sequence ASC",
                (trace_id,),
            ).fetchall()
            return trace_row, event_rows
        except sqlite3.Error as exc:
            raise TraceStoreError("trace read failed") from exc

    def _read_legacy_trace_rows(self, trace_id: str) -> tuple[sqlite3.Row | None, list[sqlite3.Row]]:
        legacy = self._legacy_database_path
        if legacy is None or legacy == self.database_path or not legacy.is_file():
            return None, []
        uri = f"file:{quote(str(legacy.resolve()), safe='/')}?mode=ro"
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(uri, uri=True)
            configure_sqlite_connection(connection, readonly=True, cache_kb=4_096, mmap_bytes=0)
            has_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'traces'"
            ).fetchone()
            if has_table is None:
                return None, []
            return self._query_trace_rows(connection, trace_id)
        except sqlite3.Error as exc:
            raise TraceStoreError("legacy trace read failed") from exc
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    def _event_from_row(row: sqlite3.Row, *, request_id: str) -> NormalizedQueryEvent:
        payload = _json_loads(row["payload_json"], "payload_json")
        limitations = _json_loads(row["limitations_json"], "limitations_json")
        failure_val = None if row["failure_json"] is None else _json_loads(row["failure_json"], "failure_json")
        if not isinstance(payload, Mapping) or not isinstance(limitations, list):
            raise TraceStoreError("trace event JSON shape is invalid")
        try:
            return NormalizedQueryEvent(
                schema_version=row["schema_version"],
                event_id=_row_text(row, "event_id"),
                trace_id=_row_text(row, "trace_id"),
                request_id=request_id,
                sequence=row["sequence"],
                occurred_at=_row_text(row, "occurred_at"),
                observed_at=_row_text(row, "observed_at"),
                stage=cast(TraceStage, _row_text(row, "stage")),
                operation=_row_text(row, "operation"),
                phase=cast(TracePhase, _row_text(row, "phase")),
                operation_id=_row_text(row, "operation_id"),
                parent_operation_id=row["parent_operation_id"],
                outcome=cast(TraceOutcome | None, row["outcome"]),
                duration_ms=row["duration_ms"],
                payload=payload,
                limitations=tuple(limitations),
                failure=_failure_from_json(failure_val),
            )
        except (TypeError, TraceContractError) as exc:
            raise TraceStoreError("trace event row does not match normalized contract") from exc

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self.connection.close()

    def _ensure_open(self) -> None:
        if self._closed:
            raise TraceStoreError("trace store is closed")


class SQLiteImportDiagnosticsReader:
    """使用独立只读连接读取已有 import_batches/import_errors 事实。"""

    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path
        self._lock = threading.RLock()
        encoded = quote(database_path.resolve().as_posix(), safe="/:")
        self.connection = sqlite3.connect(f"file:{encoded}?mode=ro", uri=True, check_same_thread=False)
        configure_sqlite_connection(self.connection, readonly=True, cache_kb=8_192, mmap_bytes=0)
        self._closed = False

    def read(self, *, source_file: str | None = None, batch_id: str | None = None) -> ImportDiagnosticsProjection:
        with self._lock:
            self._ensure_open()
            filters = [(col, val) for col, val in (("source_file", source_file), ("batch_id", batch_id)) if val is not None]
            where = "" if not filters else " WHERE " + " AND ".join(f"{col} = ?" for col, _ in filters)
            try:
                batch_rows = self.connection.execute(
                    "SELECT batch_id, source_id, source_file, session_id, started_at, finished_at, "
                    "received_count, inserted_count, duplicate_count, conflict_count, error_count, status, error_message "
                    f"FROM import_batches{where} ORDER BY started_at ASC, batch_id ASC",
                    [val for _, val in filters],
                ).fetchall()
                errors_by_batch: dict[str, list[ImportErrorDiagnostic]] = defaultdict(list)
                if batch_ids := [row["batch_id"] for row in batch_rows]:
                    placeholders = ",".join("?" for _ in batch_ids)
                    error_rows = self.connection.execute(
                        "SELECT error_id, batch_id, error_code, error_message, source_record_index, raw_locator "
                        f"FROM import_errors WHERE batch_id IN ({placeholders}) ORDER BY batch_id ASC, error_id ASC",
                        batch_ids,
                    ).fetchall()
                    for row in error_rows:
                        errors_by_batch[row["batch_id"]].append(
                            ImportErrorDiagnostic(
                                row["error_id"], row["error_code"], row["error_message"],
                                row["source_record_index"], row["raw_locator"],
                            )
                        )
            except sqlite3.Error as exc:
                raise ImportDiagnosticsError("import diagnostics read failed") from exc

        batches = tuple(
            ImportBatchDiagnostic(
                row["batch_id"], row["source_file"], row["source_id"], row["session_id"],
                row["started_at"], row["finished_at"], row["received_count"], row["inserted_count"],
                row["duplicate_count"], row["conflict_count"], row["error_count"], row["status"],
                row["error_message"], tuple(errors_by_batch.get(row["batch_id"], ())),
            )
            for row in batch_rows
        )
        return ImportDiagnosticsProjection(source_file=source_file, batch_id=batch_id, batches=batches)

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self.connection.close()

    def _ensure_open(self) -> None:
        if self._closed:
            raise ImportDiagnosticsError("import diagnostics reader is closed")
