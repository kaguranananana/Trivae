from __future__ import annotations

import json
import sqlite3
from bisect import bisect_left, bisect_right
from heapq import merge

from trivae.data.ingestion.qq_forward import _own_content_text
from trivae.data.storage.sqlite_pragmas import read_snapshot as _read_snapshot
from trivae.data.storage.sqlite_schema import ensure_canonical_revision
from trivae.retrieval.structured import RetrievalError

FORWARD_CONTENT_PREDICATE = """instr(m.content_json, '"type":"forward"') > 0"""

OWN_CONTENT_SQL = f"""CASE WHEN {FORWARD_CONTENT_PREDICATE}
    THEN trivae_forward_own_text(m.content_json) ELSE m.content_text END"""


def register_forward_own_text(connection: sqlite3.Connection) -> None:
    connection.create_function("trivae_forward_own_text", 1, lambda content: _own_content_text(json.loads(content)))


FORWARDED_SCHEMA_SQL = """
CREATE TABLE forwarded_messages (
    internal_message_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    source_message_id TEXT,
    sender_user_id TEXT,
    sender_platform_id TEXT,
    sender_uin TEXT,
    sender_name TEXT,
    timestamp INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    message_type TEXT NOT NULL,
    content_text TEXT NOT NULL,
    reply_to_source_message_id TEXT,
    recalled INTEGER NOT NULL,
    system INTEGER NOT NULL,
    root_message_id TEXT NOT NULL,
    parent_message_id TEXT NOT NULL,
    path TEXT NOT NULL,
    original_timestamp INTEGER,
    source_file TEXT,
    source_record_index INTEGER,
    unexpanded_forward_paths_json TEXT NOT NULL
)
"""

__all__ = [
    "FORWARDED_SCHEMA_SQL",
    "FORWARD_CONTENT_PREDICATE",
    "OWN_CONTENT_SQL",
    "ensure_canonical_revision",
    "read_semantic_change_ranges",
    "read_session_change_min_timestamps",
    "register_forward_own_text",
]


def _semantic_connected_boundary(
    connection: sqlite3.Connection,
    session_id: str,
    anchor: int,
    mutations: list[int],
    gap_seconds: int,
    *,
    reverse: bool,
) -> int:
    operator, ordering = ("<=", "DESC") if reverse else (">=", "ASC")
    cursor = connection.execute(
        f"""SELECT DISTINCT timestamp FROM messages
            WHERE session_id = ? AND timestamp {operator} ? ORDER BY timestamp {ordering}""",
        (session_id, anchor),
    )
    virtual = (
        reversed(mutations[: bisect_right(mutations, anchor)])
        if reverse
        else iter(mutations[bisect_left(mutations, anchor) :])
    )
    boundary = anchor
    try:
        for timestamp in merge((int(row[0]) for row in cursor), virtual, reverse=reverse):
            if abs(timestamp - boundary) > gap_seconds * 1000:
                break
            boundary = timestamp
    finally:
        cursor.close()
    return boundary


def read_semantic_change_ranges(
    connection: sqlite3.Connection,
    get_canonical_revision: object,
    since_revision: int,
    gap_seconds: int,
) -> tuple[tuple[str, int | None, int | None], ...]:
    if isinstance(since_revision, bool) or not isinstance(since_revision, int) or since_revision < 0:
        raise ValueError("since_revision must be non-negative")
    if isinstance(gap_seconds, bool) or not isinstance(gap_seconds, int) or gap_seconds < 0:
        raise ValueError("gap_seconds must be non-negative")
    assert callable(get_canonical_revision)
    with _read_snapshot(connection):
        revision = int(get_canonical_revision())
        try:
            baseline = connection.execute(
                "SELECT value FROM trivae_derived_meta WHERE key = 'semantic_changes_baseline_revision'"
            ).fetchone()
            rows = connection.execute(
                "SELECT * FROM canonical_message_changes WHERE revision > ? AND revision <= ? ORDER BY revision",
                (since_revision, revision),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            raise RetrievalError(f"Semantic mutation history is unavailable; rebuild the index: {exc}") from exc
        if (
            baseline is None
            or since_revision < int(baseline["value"])
            or since_revision > revision
            or len(rows) != revision - since_revision
        ):
            raise RetrievalError("Semantic mutation history does not cover the indexed revision; rebuild the index")
        dirty: dict[str, set[int]] = {}
        whole_sessions: set[str] = set()
        for row in rows:
            for prefix in ("old", "new"):
                session = row[f"{prefix}_session_id"]
                timestamp = row[f"{prefix}_timestamp"]
                if session is None:
                    continue
                if timestamp is None:
                    whole_sessions.add(str(session))
                else:
                    dirty.setdefault(str(session), set()).add(int(timestamp))
        ranges: list[tuple[str, int | None, int | None]] = []
        for session in sorted(dirty.keys() | whole_sessions):
            if session in whole_sessions:
                ranges.append((session, None, None))
                continue
            timestamps = sorted(dirty[session])
            covered_end: int | None = None
            for timestamp in timestamps:
                if covered_end is not None and timestamp <= covered_end:
                    continue
                start = _semantic_connected_boundary(connection, session, timestamp, timestamps, gap_seconds, reverse=True)
                end = _semantic_connected_boundary(connection, session, timestamp, timestamps, gap_seconds, reverse=False)
                ranges.append((session, start, end))
                covered_end = end
        if int(get_canonical_revision()) != revision:
            raise RetrievalError("Canonical messages changed while reading semantic mutation ranges")
        return tuple(ranges)


def read_session_change_min_timestamps(
    connection: sqlite3.Connection,
    since_revision: int,
    current_revision: int,
) -> dict[str, int] | None:
    if since_revision < 0 or current_revision <= since_revision:
        return None
    try:
        baseline = connection.execute(
            "SELECT value FROM trivae_derived_meta WHERE key = 'semantic_changes_baseline_revision'"
        ).fetchone()
        if baseline is None or since_revision < int(baseline[0]):
            return None
        summary = connection.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(
                       CASE
                           WHEN (old_session_id IS NOT NULL AND old_timestamp IS NULL)
                             OR (new_session_id IS NOT NULL AND new_timestamp IS NULL)
                           THEN 1 ELSE 0
                       END
                   ) AS whole_session_changes
            FROM canonical_message_changes
            WHERE revision > ? AND revision <= ?
            """,
            (since_revision, current_revision),
        ).fetchone()
        expected = current_revision - since_revision
        if summary is None or int(summary[0]) != expected or int(summary[1] or 0) > 0:
            return None
        rows = connection.execute(
            """
            SELECT session_id, MIN(ts) FROM (
                SELECT old_session_id AS session_id, old_timestamp AS ts
                FROM canonical_message_changes
                WHERE revision > ? AND revision <= ? AND old_session_id IS NOT NULL
                UNION ALL
                SELECT new_session_id AS session_id, new_timestamp AS ts
                FROM canonical_message_changes
                WHERE revision > ? AND revision <= ? AND new_session_id IS NOT NULL
            )
            GROUP BY session_id
            """,
            (since_revision, current_revision, since_revision, current_revision),
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    return {str(row[0]): int(row[1]) for row in rows}
