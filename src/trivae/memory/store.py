"""独立派生的 SQLite 记忆存储（trivae.memory.sqlite3），与 Canonical Store 解耦且单事务原子写入。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Iterator, Literal

from trivae.data.storage.sqlite_pragmas import configure_sqlite_connection
from trivae.memory import contracts as _c
from trivae.memory import readonly as _ro
from trivae.memory.readonly import ensure_separate_memory_database, list_entries_readonly, search_active_readonly

__all__ = ["SQLiteMemoryStore", "ensure_separate_memory_database", "list_entries_readonly", "search_active_readonly"]

_SCHEMA_SQL = _ro.MEMORY_SCHEMA_SQL

_build_fts_text = _ro.build_fts_text
_serialize_discussion = _ro.serialize_discussion
_entry_snapshot_json = _ro.entry_snapshot_json
beijing_now_iso = _c.beijing_now_iso
build_fts_or_query = _ro.build_fts_or_query
deserialize_discussion = _ro.deserialize_discussion
hydrate_entry = _ro.hydrate_entry
list_watermarks_on_conn = _ro.list_watermarks_on_conn
DistillRunSummary = _c.DistillRunSummary
MemoryEntry = _c.MemoryEntry
MemoryOperation = _c.MemoryOperation
MemoryRevision = _c.MemoryRevision
MemoryStatus = _c.MemoryStatus
MessageCursor = _c.MessageCursor
SessionWatermark = _c.SessionWatermark


class SQLiteMemoryStore:
    """按群隔离的长期记忆 SQLite 存储，所有写操作在单事务内原子提交。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        configure_sqlite_connection(self.connection)
        self.connection.executescript(_SCHEMA_SQL)

    @contextmanager
    def _write_tx(self) -> Iterator[None]:
        """以 BEGIN IMMEDIATE 获取写锁后再读校验并写库，防止跨连接并发覆盖与审计失真。"""

        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.connection.execute("COMMIT")
        except BaseException:
            if self.connection.in_transaction:
                self.connection.execute("ROLLBACK")
            raise

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> SQLiteMemoryStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _row_to_entry(self, row: sqlite3.Row) -> MemoryEntry:
        return hydrate_entry(self.connection, row)

    def get_entry(self, entry_id: str) -> MemoryEntry | None:
        row = self.connection.execute("SELECT * FROM memory_entries WHERE entry_id = ?", (entry_id,)).fetchone()
        return None if row is None else self._row_to_entry(row)

    def list_entries(
        self, *, session_id: str | None = None, status: MemoryStatus | None = None, limit: int = 50
    ) -> tuple[MemoryEntry, ...]:
        conditions: list[str] = []
        params: list[object] = []
        if session_id is not None:
            conditions.append("session_id = ?")
            params.append(session_id)
        if status is not None:
            conditions.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        rows = self.connection.execute(
            f"SELECT * FROM memory_entries {where} ORDER BY as_of DESC, updated_at DESC LIMIT ?",
            [*params, limit],
        ).fetchall()
        return tuple(self._row_to_entry(row) for row in rows)

    def search_active(self, session_id: str, query: str, *, limit: int = 5) -> tuple[MemoryEntry, ...]:
        """严格按 session_id 隔离召回同群 active 卡片。"""

        fts_query = build_fts_or_query(query)
        if fts_query is None:
            return self.list_entries(session_id=session_id, status="active", limit=limit)
        rows = self.connection.execute(
            "SELECT e.* FROM memory_entries_fts AS f JOIN memory_entries AS e ON e.entry_id = f.entry_id "
            "WHERE f.search_text MATCH ? AND e.session_id = ? AND e.status = 'active' "
            "ORDER BY bm25(memory_entries_fts) ASC, e.as_of DESC LIMIT ?",
            (fts_query, session_id, limit),
        ).fetchall()
        return tuple(self._row_to_entry(row) for row in rows)

    def _sync_fts(self, entry_id: str, session_id: str, search_text: str | None) -> None:
        self.connection.execute("DELETE FROM memory_entries_fts WHERE entry_id = ?", (entry_id,))
        if search_text is not None:
            self.connection.execute(
                "INSERT INTO memory_entries_fts(entry_id, session_id, search_text) VALUES (?, ?, ?)",
                (entry_id, session_id, search_text),
            )

    def _replace_sources(self, entry_id: str, source_message_ids: tuple[str, ...]) -> None:
        self.connection.execute("DELETE FROM memory_entry_sources WHERE entry_id = ?", (entry_id,))
        self.connection.executemany(
            "INSERT INTO memory_entry_sources(entry_id, internal_message_id) VALUES (?, ?)",
            [(entry_id, msg_id) for msg_id in sorted(set(source_message_ids))],
        )

    def _record_revision(
        self, entry_id: str, session_id: str, action: str, summary: str, before: str | None, after: str | None, ts: str
    ) -> None:
        self.connection.execute(
            "INSERT INTO memory_revisions(entry_id, session_id, action, summary, before_json, after_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (entry_id, session_id, action, summary, before, after, ts),
        )

    def _insert_entry(self, op: MemoryOperation, *, status: Literal["active", "draft"], ts: str) -> MemoryEntry:
        entry_id = f"mem_{uuid.uuid4().hex[:12]}"
        self.connection.execute(
            "INSERT INTO memory_entries(entry_id, session_id, kind, title, conclusion, points_json, discussion_json, "
            "as_of, may_expire, ttl_days, status, superseded_by, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
            (
                entry_id, op.session_id, op.kind, op.title, op.conclusion,
                json.dumps(list(op.points), ensure_ascii=False), _serialize_discussion(op.discussion),
                op.as_of, 1 if op.may_expire else 0, op.ttl_days, status, ts, ts,
            ),
        )
        self._replace_sources(entry_id, op.source_message_ids)
        self._sync_fts(
            entry_id, op.session_id,
            _build_fts_text(op.title, op.conclusion, op.points, op.discussion) if status == "active" else None,
        )
        created = self.get_entry(entry_id)
        assert created is not None
        return created

    def list_watermarks(self) -> dict[str, SessionWatermark]:
        return list_watermarks_on_conn(self.connection)

    def get_watermark(self, session_id: str) -> SessionWatermark | None:
        return self.list_watermarks().get(session_id)

    def _advance_watermark_unlocked(self, session_id: str, cursor: MessageCursor, ts: str) -> SessionWatermark:
        last_ts, last_seq, last_id = cursor
        row = self.connection.execute(
            "SELECT last_timestamp, last_seq, last_message_id, updated_at FROM memory_session_watermarks WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is not None:
            existing: MessageCursor = (int(row["last_timestamp"]), int(row["last_seq"]), str(row["last_message_id"]))
            if cursor <= existing:
                return SessionWatermark(session_id, existing[0], existing[1], existing[2], str(row["updated_at"]))
        self.connection.execute(
            "INSERT OR REPLACE INTO memory_session_watermarks(session_id, last_timestamp, last_seq, last_message_id, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (session_id, last_ts, last_seq, last_id, ts),
        )
        return SessionWatermark(session_id, last_ts, last_seq, last_id, ts)

    def advance_watermark(self, session_id: str, cursor: MessageCursor, *, now_iso: str | None = None) -> SessionWatermark:
        """在 BEGIN IMMEDIATE 写事务内单调推进分群水位线，绝不回退。"""

        ts = now_iso or beijing_now_iso()
        with self._write_tx():
            return self._advance_watermark_unlocked(session_id, cursor, ts)

    def list_completed_batches(self, session_id: str) -> frozenset[str]:
        return _ro.list_completed_batches_on_conn(self.connection, session_id)

    def _apply_batch_progress_unlocked(
        self, session_id: str, advance_cursor: MessageCursor | None, mark_completed_batch: str | None, clear_completed: bool, ts: str
    ) -> None:
        if advance_cursor is not None:
            self._advance_watermark_unlocked(session_id, advance_cursor, ts)
        if clear_completed:
            self.connection.execute("DELETE FROM memory_completed_batches WHERE session_id = ?", (session_id,))
        elif mark_completed_batch is not None:
            self.connection.execute(
                "INSERT OR REPLACE INTO memory_completed_batches(session_id, batch_id, created_at) VALUES (?, ?, ?)",
                (session_id, mark_completed_batch, ts),
            )

    def record_batch_progress(
        self, session_id: str, *, advance_cursor: MessageCursor | None = None,
        mark_completed_batch: str | None = None, clear_completed: bool = False, now_iso: str | None = None,
    ) -> None:
        """在 BEGIN IMMEDIATE 写事务内原子更新水位线与跨批拆分子进度。"""
        with self._write_tx():
            self._apply_batch_progress_unlocked(
                session_id, advance_cursor, mark_completed_batch, clear_completed, now_iso or beijing_now_iso()
            )

    def apply_operations(
        self,
        operations: tuple[MemoryOperation, ...],
        *,
        initial_status: Literal["active", "draft"] = "active",
        now_iso: str | None = None,
        advance_watermark: tuple[str, MessageCursor] | None = None,
        mark_completed_batch: tuple[str, str] | None = None,
        clear_completed_session: str | None = None,
    ) -> tuple[str, ...]:
        """单事务原子落地 create/update/supersede、溯源、FTS、审计快照与水位/子批次进度。"""

        ts = now_iso or beijing_now_iso()
        touched_ids: list[str] = []
        with self._write_tx():
            for op in operations:
                if op.action == "create":
                    created = self._insert_entry(op, status=initial_status, ts=ts)
                    self._record_revision(
                        created.entry_id, op.session_id, "create", op.change_summary,
                        None, _entry_snapshot_json(created), ts,
                    )
                    touched_ids.append(created.entry_id)
                elif op.action == "update":
                    if op.target_entry_id is None:
                        raise ValueError("update operation requires target_entry_id")
                    existing = self.get_entry(op.target_entry_id)
                    if existing is None or existing.session_id != op.session_id:
                        raise ValueError(f"target entry not found in session: {op.target_entry_id}")
                    merged_sources = tuple(sorted(set(existing.source_message_ids) | set(op.source_message_ids)))
                    if initial_status == "draft" and existing.status == "active":
                        # 草稿模式严禁改写现有 active 卡片，仅新增待审 draft 候选。
                        draft_op = MemoryOperation(
                            action="create", session_id=op.session_id, kind=op.kind, title=op.title,
                            conclusion=op.conclusion, points=op.points, discussion=op.discussion,
                            as_of=max(existing.as_of, op.as_of), may_expire=op.may_expire, ttl_days=op.ttl_days,
                            source_message_ids=merged_sources, change_summary=op.change_summary,
                        )
                        draft = self._insert_entry(draft_op, status="draft", ts=ts)
                        self._record_revision(
                            draft.entry_id, op.session_id, "draft_update",
                            f"草稿更新 {existing.entry_id}: {op.change_summary}", None, _entry_snapshot_json(draft), ts,
                        )
                        touched_ids.append(draft.entry_id)
                        continue
                    before_json = _entry_snapshot_json(existing)
                    self.connection.execute(
                        "UPDATE memory_entries SET kind=?, title=?, conclusion=?, points_json=?, discussion_json=?, "
                        "as_of=?, may_expire=?, ttl_days=?, updated_at=? WHERE entry_id=?",
                        (
                            op.kind, op.title, op.conclusion, json.dumps(list(op.points), ensure_ascii=False),
                            _serialize_discussion(op.discussion), max(existing.as_of, op.as_of),
                            1 if op.may_expire else 0, op.ttl_days, ts, existing.entry_id,
                        ),
                    )
                    self._replace_sources(existing.entry_id, merged_sources)
                    self._sync_fts(
                        existing.entry_id, existing.session_id,
                        _build_fts_text(op.title, op.conclusion, op.points, op.discussion)
                        if existing.status == "active" else None,
                    )
                    updated = self.get_entry(existing.entry_id)
                    assert updated is not None
                    self._record_revision(
                        existing.entry_id, existing.session_id, "update", op.change_summary,
                        before_json, _entry_snapshot_json(updated), ts,
                    )
                    touched_ids.append(existing.entry_id)
                elif op.action == "supersede":
                    if op.target_entry_id is None:
                        raise ValueError("supersede operation requires target_entry_id")
                    existing = self.get_entry(op.target_entry_id)
                    if existing is None or existing.session_id != op.session_id:
                        raise ValueError(f"target entry not found in session: {op.target_entry_id}")
                    new_entry = self._insert_entry(op, status=initial_status, ts=ts)
                    if initial_status == "draft":
                        # 草稿替代不提前下架既有 active 卡片，保持线上检索集合不变。
                        self._record_revision(
                            new_entry.entry_id, op.session_id, "draft_supersede",
                            f"草稿替代 {existing.entry_id}: {op.change_summary}",
                            None, _entry_snapshot_json(new_entry), ts,
                        )
                        touched_ids.append(new_entry.entry_id)
                        continue
                    before_old = _entry_snapshot_json(existing)
                    self.connection.execute(
                        "UPDATE memory_entries SET status='superseded', superseded_by=?, updated_at=? WHERE entry_id=?",
                        (new_entry.entry_id, ts, existing.entry_id),
                    )
                    self._sync_fts(existing.entry_id, existing.session_id, None)
                    old_entry = self.get_entry(existing.entry_id)
                    assert old_entry is not None
                    self._record_revision(
                        new_entry.entry_id, op.session_id, "create",
                        f"替代 {existing.entry_id}: {op.change_summary}", None, _entry_snapshot_json(new_entry), ts,
                    )
                    self._record_revision(
                        existing.entry_id, existing.session_id, "supersede",
                        f"被 {new_entry.entry_id} 替代: {op.change_summary}",
                        before_old, _entry_snapshot_json(old_entry), ts,
                    )
                    touched_ids.append(new_entry.entry_id)
            target_sid = (
                advance_watermark[0] if advance_watermark is not None
                else clear_completed_session if clear_completed_session is not None
                else mark_completed_batch[0] if mark_completed_batch is not None
                else None
            )
            if target_sid is not None:
                self._apply_batch_progress_unlocked(
                    target_sid,
                    None if advance_watermark is None else advance_watermark[1],
                    None if mark_completed_batch is None else mark_completed_batch[1],
                    clear_completed_session is not None,
                    ts,
                )
        return tuple(touched_ids)

    def record_run(self, summary: DistillRunSummary, *, now_iso: str | None = None) -> None:
        ts = now_iso or beijing_now_iso()
        with self._write_tx():
            self.connection.execute(
                "INSERT INTO memory_distill_runs(run_id, session_id, start_timestamp, end_timestamp, "
                "scanned_messages, candidate_episodes, processed_episodes, created_count, updated_count, "
                "superseded_count, skipped_count, rejected_count, input_tokens, output_tokens, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    summary.run_id, summary.session_id, summary.start_timestamp, summary.end_timestamp,
                    summary.scanned_messages, summary.candidate_episodes, summary.processed_episodes,
                    summary.created, summary.updated, summary.superseded, summary.skipped, summary.rejected,
                    summary.input_tokens, summary.output_tokens, ts,
                ),
            )

    def list_revisions(self, *, entry_id: str | None = None, limit: int = 20) -> tuple[MemoryRevision, ...]:
        where, params = ("", [limit]) if entry_id is None else ("WHERE entry_id = ?", [entry_id, limit])
        rows = self.connection.execute(
            f"SELECT * FROM memory_revisions {where} ORDER BY revision_id DESC LIMIT ?", params
        ).fetchall()
        return tuple(
            MemoryRevision(
                int(r["revision_id"]), str(r["entry_id"]), str(r["session_id"]), str(r["action"]),
                str(r["summary"]), None if r["before_json"] is None else str(r["before_json"]),
                None if r["after_json"] is None else str(r["after_json"]), str(r["created_at"]),
            )
            for r in rows
        )

    def rollback_revision(self, revision_id: int, *, now_iso: str | None = None) -> MemoryEntry | None:
        """在 BEGIN IMMEDIATE 写事务内原子校验与回滚，同步下架替代卡并拒绝冲突回滚。"""

        ts = now_iso or beijing_now_iso()
        with self._write_tx():
            row = self.connection.execute("SELECT * FROM memory_revisions WHERE revision_id = ?", (revision_id,)).fetchone()
            if row is None:
                raise ValueError(f"revision not found: {revision_id}")
            entry_id, session_id, action = str(row["entry_id"]), str(row["session_id"]), str(row["action"])
            current = self.get_entry(entry_id)
            if current is None:
                raise ValueError(f"entry not found for revision {revision_id}: {entry_id}")
            before_raw, after_raw, current_json = row["before_json"], row["after_json"], _entry_snapshot_json(current)

            if action != "supersede" and current.status == "superseded":
                raise ValueError(
                    f"cannot roll back revision #{revision_id}: entry {entry_id} is superseded by {current.superseded_by}; "
                    "roll back the supersede revision first"
                )
            if before_raw is None:
                superseded_old = self.connection.execute(
                    "SELECT entry_id FROM memory_entries WHERE superseded_by = ? AND status = 'superseded'", (entry_id,)
                ).fetchone()
                if superseded_old is not None:
                    raise ValueError(f"cannot roll back replacement creation directly; roll back supersede on {superseded_old['entry_id']}")

            replacement_to_archive: MemoryEntry | None = None
            if action == "supersede" and after_raw is not None:
                rep_id = json.loads(str(after_raw)).get("superseded_by")
                if isinstance(rep_id, str):
                    rev_cnt = int(self.connection.execute(
                        "SELECT COUNT(*) FROM memory_revisions WHERE entry_id = ?", (rep_id,)
                    ).fetchone()[0])
                    if rev_cnt > 1:
                        raise ValueError(f"cannot roll back supersede: replacement entry {rep_id} has subsequent revisions")
                    replacement_to_archive = self.get_entry(rep_id)

            if before_raw is None:
                self.connection.execute("UPDATE memory_entries SET status='archived', updated_at=? WHERE entry_id=?", (ts, entry_id))
                self._sync_fts(entry_id, session_id, None)
            else:
                before = json.loads(str(before_raw))
                disc = None if before.get("discussion") is None else deserialize_discussion(json.dumps(before["discussion"], ensure_ascii=False))
                pts, st = tuple(str(p) for p in before["points"]), str(before["status"])
                self.connection.execute(
                    "UPDATE memory_entries SET kind=?, title=?, conclusion=?, points_json=?, discussion_json=?, "
                    "as_of=?, may_expire=?, ttl_days=?, status=?, superseded_by=?, updated_at=? WHERE entry_id=?",
                    (
                        str(before["kind"]), str(before["title"]), str(before["conclusion"]),
                        json.dumps(list(pts), ensure_ascii=False), _serialize_discussion(disc),
                        str(before["as_of"]), 1 if before["may_expire"] else 0, before.get("ttl_days"),
                        st, before.get("superseded_by"), ts, entry_id,
                    ),
                )
                self._replace_sources(entry_id, tuple(str(s) for s in before["source_message_ids"]))
                self._sync_fts(entry_id, session_id, _build_fts_text(str(before["title"]), str(before["conclusion"]), pts, disc) if st == "active" else None)
            if replacement_to_archive is not None:
                rep_before = _entry_snapshot_json(replacement_to_archive)
                self.connection.execute("UPDATE memory_entries SET status='archived', updated_at=? WHERE entry_id=?", (ts, replacement_to_archive.entry_id))
                self._sync_fts(replacement_to_archive.entry_id, replacement_to_archive.session_id, None)
                rep_after = self.get_entry(replacement_to_archive.entry_id)
                assert rep_after is not None
                self._record_revision(
                    replacement_to_archive.entry_id, replacement_to_archive.session_id, "rollback",
                    f"随 {entry_id} 的 revision #{revision_id} 回滚一并归档", rep_before, _entry_snapshot_json(rep_after), ts,
                )
            restored = self.get_entry(entry_id)
            assert restored is not None
            self._record_revision(entry_id, session_id, "rollback", f"回滚到 revision #{revision_id} 之前", current_json, _entry_snapshot_json(restored), ts)
            return restored

    def expire_stale_entries(self, *, today: date | None = None, now_iso: str | None = None) -> int:
        """全量扫描所有带 ttl_days 的 active 卡片并过期超期条目，不设固定行上限。"""

        ts = now_iso or beijing_now_iso()
        expired_count = 0
        with self._write_tx():
            rows = self.connection.execute(
                "SELECT * FROM memory_entries WHERE status = 'active' AND ttl_days IS NOT NULL ORDER BY as_of ASC"
            ).fetchall()
            for row in rows:
                entry = hydrate_entry(self.connection, row)
                if not entry.is_stale(today=today):
                    continue
                before_json = _entry_snapshot_json(entry)
                self.connection.execute("UPDATE memory_entries SET status='expired', updated_at=? WHERE entry_id=?", (ts, entry.entry_id))
                self._sync_fts(entry.entry_id, entry.session_id, None)
                updated = self.get_entry(entry.entry_id)
                assert updated is not None
                self._record_revision(
                    entry.entry_id, entry.session_id, "expire", f"超过 {entry.ttl_days} 天保鲜期自动过期",
                    before_json, _entry_snapshot_json(updated), ts,
                )
                expired_count += 1
        return expired_count

    def set_entry_status(
        self, entry_id: str, status: Literal["active", "archived"], *, now_iso: str | None = None
    ) -> MemoryEntry:
        """在 BEGIN IMMEDIATE 写事务内校验状态迁移并更新 FTS 与审计快照。"""

        ts = now_iso or beijing_now_iso()
        with self._write_tx():
            current = self.get_entry(entry_id)
            if current is None:
                raise ValueError(f"entry not found: {entry_id}")
            # 严禁通过归档再发布绕过替代保护，也禁止直接发布带目标卡的 draft_update / draft_supersede 草稿。
            if current.status == "superseded" or (status == "active" and current.superseded_by is not None):
                raise ValueError(f"cannot change status of superseded entry {entry_id}; roll back its supersede revision")
            if status == "active":
                first_rev = self.connection.execute(
                    "SELECT action FROM memory_revisions WHERE entry_id = ? ORDER BY revision_id ASC LIMIT 1",
                    (entry_id,),
                ).fetchone()
                if first_rev is not None and str(first_rev["action"]) in {"draft_update", "draft_supersede"}:
                    raise ValueError(
                        f"cannot publish {first_rev['action']} draft {entry_id} directly as a standalone active entry"
                    )
            if current.status == status:
                return current
            before_json = _entry_snapshot_json(current)
            self.connection.execute(
                "UPDATE memory_entries SET status=?, updated_at=? WHERE entry_id=?", (status, ts, entry_id)
            )
            self._sync_fts(
                entry_id,
                current.session_id,
                _build_fts_text(current.title, current.conclusion, current.points, current.discussion)
                if status == "active"
                else None,
            )
            updated = self.get_entry(entry_id)
            assert updated is not None
            action = "publish" if status == "active" else "archive"
            summary = "管理后台发布生效" if status == "active" else "管理后台停用归档"
            self._record_revision(
                entry_id, current.session_id, action, summary, before_json, _entry_snapshot_json(updated), ts
            )
            return updated
