"""定时任务的全检水位与事务内向量变更核验。"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import chain

from trivae.retrieval.semantic.contracts import (
    SemanticBuildStats,
    SemanticIndexIntegrityReport,
    SemanticIndexStale,
    SemanticIndexState,
    SemanticIndexStorageError,
)


def validation_day() -> str:
    """北京时间 03:00 换日，停机后首轮补检。"""
    return (datetime.now(timezone(timedelta(hours=8))) - timedelta(hours=3)).date().isoformat()


def _snapshot(state: SemanticIndexState) -> str:
    return json.dumps(state.to_dict(), sort_keys=True)


class ScheduledValidation:
    """先独立提交凭据失效，强停或失败后下轮必须重新全检。"""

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
    """只跟踪受影响块的身份和主键，向量留在 SQLite。"""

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
            # vec0 对 IN (子查询) 会遍历所有编号。等值点查还可逐一拒绝缺失或无输入的旧块。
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
