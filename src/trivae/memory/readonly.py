"""长期记忆只读查询、安全路径校验与行水合辅助（绝不建库、绝不拿写锁）。"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import cast

from trivae.data.storage.sqlite_lexical_text import normalize_lexical_index_text
from trivae.memory.contracts import (
    DiscussionSide,
    DiscussionSummary,
    MemoryEntry,
    MemoryKind,
    MemoryRevision,
    MemoryStatus,
    SessionWatermark,
)

_QUERY_TOKEN_RE = re.compile(r"[A-Za-z0-9_.-]{2,}|[\u3400-\u9fff\uf900-\ufaff]{2,}")

MEMORY_SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS memory_entries (
    entry_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, kind TEXT NOT NULL,
    title TEXT NOT NULL, conclusion TEXT NOT NULL, points_json TEXT NOT NULL,
    discussion_json TEXT, as_of TEXT NOT NULL, may_expire INTEGER NOT NULL,
    ttl_days INTEGER, status TEXT NOT NULL, superseded_by TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    FOREIGN KEY(superseded_by) REFERENCES memory_entries(entry_id)
);
CREATE INDEX IF NOT EXISTS idx_memory_entries_session_status ON memory_entries(session_id, status, as_of DESC);
CREATE TABLE IF NOT EXISTS memory_entry_sources (
    entry_id TEXT NOT NULL, internal_message_id TEXT NOT NULL,
    PRIMARY KEY(entry_id, internal_message_id),
    FOREIGN KEY(entry_id) REFERENCES memory_entries(entry_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS memory_revisions (
    revision_id INTEGER PRIMARY KEY AUTOINCREMENT, entry_id TEXT NOT NULL, session_id TEXT NOT NULL,
    action TEXT NOT NULL, summary TEXT NOT NULL, before_json TEXT, after_json TEXT, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_revisions_entry ON memory_revisions(entry_id, revision_id DESC);
CREATE VIRTUAL TABLE IF NOT EXISTS memory_entries_fts USING fts5(
    entry_id UNINDEXED, session_id UNINDEXED, search_text, tokenize='unicode61'
);
CREATE TABLE IF NOT EXISTS memory_distill_runs (
    run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, start_timestamp INTEGER NOT NULL,
    end_timestamp INTEGER NOT NULL, scanned_messages INTEGER NOT NULL, candidate_episodes INTEGER NOT NULL,
    processed_episodes INTEGER NOT NULL, created_count INTEGER NOT NULL, updated_count INTEGER NOT NULL,
    superseded_count INTEGER NOT NULL, skipped_count INTEGER NOT NULL, rejected_count INTEGER NOT NULL,
    input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_session_watermarks (
    session_id TEXT PRIMARY KEY, last_timestamp INTEGER NOT NULL, last_seq INTEGER NOT NULL,
    last_message_id TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_completed_batches (
    session_id TEXT NOT NULL, batch_id TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY(session_id, batch_id)
);
"""


def ensure_separate_memory_database(canonical_database: Path, memory_database: Path) -> Path:
    """拒绝派生记忆库指向 Canonical 库（含符号链接与硬链接），守住只读与独立回滚边界。"""

    resolved_canonical = canonical_database.resolve()
    resolved_memory = memory_database.resolve()
    if resolved_memory == resolved_canonical:
        raise ValueError("memory database must use a separate path from canonical database")
    if canonical_database.exists() and memory_database.exists() and os.path.samefile(canonical_database, memory_database):
        raise ValueError("memory database must not reference the same file as canonical database")
    return resolved_memory


def deserialize_discussion(raw: str | None) -> DiscussionSummary | None:
    if raw is None:
        return None
    payload = json.loads(raw)
    sides = tuple(
        DiscussionSide(label=str(item["label"]), reasons=tuple(str(r) for r in item["reasons"]))
        for item in payload["sides"]
    )
    return DiscussionSummary(sides=sides, consensus=str(payload.get("consensus", "")))


def serialize_discussion(discussion: DiscussionSummary | None) -> str | None:
    return None if discussion is None else json.dumps(discussion.to_dict(), ensure_ascii=False)


def build_fts_text(
    title: str, conclusion: str, points: tuple[str, ...], discussion: DiscussionSummary | None
) -> str:
    parts = [title, conclusion, *points]
    if discussion is not None:
        if discussion.consensus:
            parts.append(discussion.consensus)
        for side in discussion.sides:
            parts.append(side.label)
            parts.extend(side.reasons)
    return normalize_lexical_index_text("\n".join(parts))


def entry_snapshot_json(entry: MemoryEntry) -> str:
    return json.dumps({k: v for k, v in entry.to_dict().items() if k != "stale"}, ensure_ascii=False)


def build_fts_or_query(text: str, *, max_terms: int = 12) -> str | None:
    seen: set[str] = set()
    clauses: list[str] = []
    for match in _QUERY_TOKEN_RE.findall(text):
        normalized = normalize_lexical_index_text(match)
        if not normalized:
            continue
        for token in normalized.split():
            lowered = token.lower()
            if lowered in seen:
                continue
            seen.add(lowered)
            clauses.append('"' + token.replace('"', '""') + '"')
            if len(clauses) >= max_terms:
                return " OR ".join(clauses)
    return " OR ".join(clauses) if clauses else None


def hydrate_entry(connection: sqlite3.Connection, row: sqlite3.Row) -> MemoryEntry:
    entry_id = str(row["entry_id"])
    source_rows = connection.execute(
        "SELECT internal_message_id FROM memory_entry_sources WHERE entry_id = ? ORDER BY internal_message_id",
        (entry_id,),
    ).fetchall()
    ttl_raw = row["ttl_days"]
    return MemoryEntry(
        entry_id=entry_id,
        session_id=str(row["session_id"]),
        kind=cast(MemoryKind, str(row["kind"])),
        title=str(row["title"]),
        conclusion=str(row["conclusion"]),
        points=tuple(str(p) for p in json.loads(str(row["points_json"]))),
        discussion=deserialize_discussion(row["discussion_json"]),
        as_of=str(row["as_of"]),
        may_expire=bool(row["may_expire"]),
        ttl_days=None if ttl_raw is None else int(ttl_raw),
        status=cast(MemoryStatus, str(row["status"])),
        superseded_by=None if row["superseded_by"] is None else str(row["superseded_by"]),
        source_message_ids=tuple(str(r["internal_message_id"]) for r in source_rows),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _filter_clauses(
    *, session_id: str | None, status: MemoryStatus | None, kind: MemoryKind | None, query: str | None
) -> tuple[str, list[object]]:
    conds: list[str] = []
    params: list[object] = []
    if session_id is not None:
        conds.append("e.session_id = ?")
        params.append(session_id)
    if status is not None:
        conds.append("e.status = ?")
        params.append(status)
    if kind is not None:
        conds.append("e.kind = ?")
        params.append(kind)
    cleaned_query = query.strip() if isinstance(query, str) else ""
    if cleaned_query:
        like = f"%{cleaned_query}%"
        conds.append("(e.title LIKE ? OR e.conclusion LIKE ? OR e.points_json LIKE ?)")
        params.extend((like, like, like))
    return (f"WHERE {' AND '.join(conds)}" if conds else ""), params


def list_entries_readonly(
    path: Path,
    *,
    session_id: str | None = None,
    status: MemoryStatus | None = None,
    kind: MemoryKind | None = None,
    query: str | None = None,
    limit: int = 50,
) -> tuple[MemoryEntry, ...]:
    """严格只读列出或关键词筛选记忆卡片，绝不建表或写入。"""

    if not path.is_file():
        return ()
    where, params = _filter_clauses(session_id=session_id, status=status, kind=kind, query=query)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"SELECT e.* FROM memory_entries AS e {where} ORDER BY e.as_of DESC, e.updated_at DESC LIMIT ?",
            [*params, limit],
        ).fetchall()
        return tuple(hydrate_entry(conn, row) for row in rows)


def count_entries_readonly(
    path: Path,
    *,
    session_id: str | None = None,
    status: MemoryStatus | None = None,
    kind: MemoryKind | None = None,
    query: str | None = None,
) -> int:
    """只读返回符合筛选条件的真实总数，供管理后台区分截断条数与总数。"""

    if not path.is_file():
        return 0
    where, params = _filter_clauses(session_id=session_id, status=status, kind=kind, query=query)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        row = conn.execute(f"SELECT COUNT(*) FROM memory_entries AS e {where}", params).fetchone()
        return 0 if row is None else int(row[0])


def get_entry_readonly(path: Path, entry_id: str) -> MemoryEntry | None:
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM memory_entries WHERE entry_id = ?", (entry_id,)).fetchone()
        return None if row is None else hydrate_entry(conn, row)


def list_revisions_readonly(path: Path, *, entry_id: str | None = None, limit: int = 30) -> tuple[MemoryRevision, ...]:
    if not path.is_file():
        return ()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        where, params = ("", [limit]) if entry_id is None else ("WHERE entry_id = ?", [entry_id, limit])
        rows = conn.execute(
            f"SELECT * FROM memory_revisions {where} ORDER BY revision_id DESC LIMIT ?", params
        ).fetchall()
        return tuple(
            MemoryRevision(
                revision_id=int(r["revision_id"]),
                entry_id=str(r["entry_id"]),
                session_id=str(r["session_id"]),
                action=str(r["action"]),
                summary=str(r["summary"]),
                before_json=None if r["before_json"] is None else str(r["before_json"]),
                after_json=None if r["after_json"] is None else str(r["after_json"]),
                created_at=str(r["created_at"]),
            )
            for r in rows
        )


def list_runs_readonly(path: Path, *, limit: int = 10) -> tuple[dict[str, object], ...]:
    if not path.is_file():
        return ()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM memory_distill_runs ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return tuple(dict(row) for row in rows)


def list_watermarks_on_conn(conn: sqlite3.Connection) -> dict[str, SessionWatermark]:
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memory_session_watermarks'"
    ).fetchone()
    if has_table is None:
        return {}
    rows = conn.execute("SELECT * FROM memory_session_watermarks").fetchall()
    return {
        str(r["session_id"]): SessionWatermark(
            session_id=str(r["session_id"]),
            last_timestamp=int(r["last_timestamp"]),
            last_seq=int(r["last_seq"]),
            last_message_id=str(r["last_message_id"]),
            updated_at=str(r["updated_at"]),
        )
        for r in rows
    }


def list_watermarks_readonly(path: Path) -> dict[str, SessionWatermark]:
    """只读读取各群增量水位线；记忆库或水位表尚未初始化时返回空映射，绝不建库。"""

    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        return list_watermarks_on_conn(conn)


def list_completed_batches_on_conn(conn: sqlite3.Connection, session_id: str) -> frozenset[str]:
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memory_completed_batches'"
    ).fetchone()
    if has_table is None:
        return frozenset()
    rows = conn.execute(
        "SELECT batch_id FROM memory_completed_batches WHERE session_id = ?", (session_id,)
    ).fetchall()
    return frozenset(str(r["batch_id"]) for r in rows)


def list_completed_batches_readonly(path: Path, session_id: str) -> frozenset[str]:
    """只读读取指定群已完成但尚未跨过水位线的拆分子批次集合，绝不建库。"""

    if not path.is_file():
        return frozenset()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        return list_completed_batches_on_conn(conn, session_id)


def search_active_readonly(
    path: Path, query: str, *, session_ids: tuple[str, ...] | None = None, limit: int = 5
) -> tuple[MemoryEntry, ...]:
    """以只读 URI 查询已初始化的记忆库，绝不建库、绝不拿写锁，并严格按 session_ids 隔离。"""

    if not path.is_file():
        return ()
    fts_query = build_fts_or_query(query)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        scope_sql = f" AND e.session_id IN ({','.join('?' for _ in session_ids)})" if session_ids is not None else ""
        scope_params: list[object] = list(session_ids) if session_ids is not None else []
        if fts_query is None:
            rows = conn.execute(
                f"SELECT e.* FROM memory_entries AS e WHERE e.status = 'active'{scope_sql} "
                "ORDER BY e.as_of DESC, e.updated_at DESC LIMIT ?", [*scope_params, limit]
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT e.* FROM memory_entries_fts AS f JOIN memory_entries AS e ON e.entry_id = f.entry_id "
                f"WHERE f.search_text MATCH ? AND e.status = 'active'{scope_sql} "
                "ORDER BY bm25(memory_entries_fts) ASC, e.as_of DESC LIMIT ?", [fts_query, *scope_params, limit]
            ).fetchall()
        return tuple(hydrate_entry(conn, row) for row in rows)
