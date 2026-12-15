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
    MemoryStatus,
)

_QUERY_TOKEN_RE = re.compile(r"[A-Za-z0-9_.-]{2,}|[\u3400-\u9fff\uf900-\ufaff]{2,}")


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


def list_entries_readonly(
    path: Path, *, session_id: str | None = None, status: MemoryStatus | None = None, limit: int = 50
) -> tuple[MemoryEntry, ...]:
    """严格只读列出记忆卡片，绝不建表或写入。"""

    if not path.is_file():
        return ()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conds: list[str] = []
        params: list[object] = []
        if session_id is not None:
            conds.append("session_id = ?")
            params.append(session_id)
        if status is not None:
            conds.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(conds)}" if conds else ""
        rows = conn.execute(
            f"SELECT * FROM memory_entries {where} ORDER BY as_of DESC, updated_at DESC LIMIT ?", [*params, limit]
        ).fetchall()
        return tuple(hydrate_entry(conn, row) for row in rows)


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
