from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter
from typing import Any

from trivae.data.storage.sqlite_pragmas import _readonly_uri, configure_sqlite_connection, read_snapshot
from trivae.retrieval.structured import ScopeFilters
from trivae.sandbox.contracts import has_non_ascii_cased_terms, normalize_sandbox_text_contains

_BEIJING_TZ = timezone(timedelta(hours=8))


def _format_timestamp_beijing(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000.0, tz=_BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")

SLICE_SCHEMA_SQL = """
CREATE TABLE chat_sessions (
    session_id TEXT PRIMARY KEY,
    name TEXT,
    chat_type TEXT
);

CREATE TABLE messages (
    internal_message_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    session_name TEXT,
    timestamp INTEGER NOT NULL,
    timestamp_beijing TEXT NOT NULL,
    seq INTEGER,
    message_type TEXT,
    content_text TEXT,
    sender_user_id TEXT,
    sender_name TEXT,
    source_message_id TEXT,
    reply_to_source_message_id TEXT,
    recalled INTEGER NOT NULL,
    system INTEGER NOT NULL
);

CREATE TABLE forwarded_messages (
    internal_message_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    session_name TEXT,
    timestamp INTEGER NOT NULL,
    timestamp_beijing TEXT NOT NULL,
    seq INTEGER NOT NULL,
    message_type TEXT NOT NULL,
    content_text TEXT NOT NULL,
    sender_user_id TEXT,
    sender_name TEXT,
    source_message_id TEXT,
    reply_to_source_message_id TEXT,
    root_message_id TEXT NOT NULL,
    parent_message_id TEXT NOT NULL,
    path TEXT NOT NULL,
    original_timestamp INTEGER,
    recalled INTEGER NOT NULL,
    system INTEGER NOT NULL
);
"""

SLICE_INDEXES_SQL = """
CREATE INDEX idx_slice_messages_time ON messages(timestamp, internal_message_id);
CREATE INDEX idx_slice_messages_session_time ON messages(session_id, timestamp, internal_message_id);
CREATE INDEX idx_slice_messages_reply ON messages(session_id, reply_to_source_message_id);
CREATE INDEX idx_slice_messages_source ON messages(session_id, source_message_id);
CREATE INDEX idx_slice_forwarded_time ON forwarded_messages(timestamp, internal_message_id);
CREATE INDEX idx_slice_forwarded_session_time ON forwarded_messages(session_id, timestamp, internal_message_id);
ANALYZE;
"""


@dataclass(frozen=True)
class ScopedSliceExport:
    slice_path: Path
    exported_messages: int
    total_matching_messages: int
    exported_forwarded_messages: int
    total_matching_forwarded_messages: int
    slice_truncated: bool
    slice_urls: frozenset[str] = frozenset()
    exported_start_beijing: str | None = None
    exported_end_beijing: str | None = None
    export_duration_ms: float = 0.0


def _scope_where(
    scope: ScopeFilters,
    alias: str,
    *,
    text_contains: tuple[str, ...] | None = None,
    use_unicode_casefold: bool = False,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if scope.session_ids is not None:
        if not scope.session_ids:
            return "1 = 0", []
        placeholders = ", ".join("?" for _ in scope.session_ids)
        clauses.append(f"{alias}.session_id IN ({placeholders})")
        params.extend(scope.session_ids)
    if scope.start_timestamp is not None:
        clauses.append(f"{alias}.timestamp >= ?")
        params.append(scope.start_timestamp)
    if scope.end_timestamp is not None:
        clauses.append(f"{alias}.timestamp < ?")
        params.append(scope.end_timestamp)
    if text_contains:
        fold_fn = "trivae_casefold" if use_unicode_casefold else "lower"
        or_clauses = " OR ".join(f"instr({fold_fn}({alias}.content_text), ?) > 0" for _ in text_contains)
        clauses.append(f"({alias}.content_text IS NOT NULL AND ({or_clauses}))")
        params.extend(text_contains)
    return (" AND ".join(clauses) if clauses else "1 = 1"), params


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


def export_scoped_sqlite_slice(
    database_path: Path,
    destination_path: Path,
    scope: ScopeFilters,
    *,
    max_messages: int,
    text_contains: Sequence[str] | None = None,
    url_extractor: Callable[[str], Sequence[str]] | None = None,
) -> ScopedSliceExport:
    started = perf_counter()
    normalized_terms = normalize_sandbox_text_contains(text_contains)
    use_unicode_casefold = normalized_terms is not None and has_non_ascii_cased_terms(normalized_terms)
    where_msg, params_msg = _scope_where(
        scope, "m", text_contains=normalized_terms, use_unicode_casefold=use_unicode_casefold
    )
    where_fwd, params_fwd = _scope_where(
        scope, "f", text_contains=normalized_terms, use_unicode_casefold=use_unicode_casefold
    )

    with closing(sqlite3.connect(_readonly_uri(database_path), uri=True)) as src:
        configure_sqlite_connection(src, readonly=True, cache_kb=16_384)
        if use_unicode_casefold:
            src.create_function(
                "trivae_casefold",
                1,
                lambda val: None if val is None else str(val).casefold(),
                deterministic=True,
            )
        with read_snapshot(src):
            total_messages = int(
                src.execute(f"SELECT COUNT(*) FROM messages m WHERE {where_msg}", params_msg).fetchone()[0]
            )
            raw_messages = src.execute(
                f"""
                SELECT
                    m.internal_message_id,
                    m.session_id,
                    s.name AS session_name,
                    m.timestamp,
                    m.seq,
                    m.message_type,
                    m.content_text,
                    m.sender_user_id,
                    m.sender_name,
                    m.source_message_id,
                    m.reply_to_source_message_id,
                    m.recalled,
                    m.system
                FROM messages m
                LEFT JOIN chat_sessions s ON s.session_id = m.session_id
                WHERE {where_msg}
                ORDER BY m.timestamp DESC,
                         CASE WHEN m.seq IS NULL THEN 1 ELSE 0 END DESC,
                         COALESCE(m.seq, 0) DESC,
                         m.internal_message_id DESC
                LIMIT ?
                """,
                [*params_msg, max_messages],
            ).fetchall()

            total_forwarded = 0
            raw_forwarded: list[sqlite3.Row] = []
            if _has_table(src, "forwarded_messages"):
                total_forwarded = int(
                    src.execute(
                        f"SELECT COUNT(*) FROM forwarded_messages f WHERE {where_fwd}",
                        params_fwd,
                    ).fetchone()[0]
                )
                raw_forwarded = src.execute(
                    f"""
                    SELECT
                        f.internal_message_id,
                        f.session_id,
                        s.name AS session_name,
                        f.timestamp,
                        f.seq,
                        f.message_type,
                        f.content_text,
                        f.sender_user_id,
                        f.sender_name,
                        f.source_message_id,
                        f.reply_to_source_message_id,
                        f.root_message_id,
                        f.parent_message_id,
                        f.path,
                        f.original_timestamp,
                        f.recalled,
                        f.system
                    FROM forwarded_messages f
                    LEFT JOIN chat_sessions s ON s.session_id = f.session_id
                    WHERE {where_fwd}
                    ORDER BY f.timestamp DESC, f.seq DESC, f.internal_message_id DESC
                    LIMIT ?
                    """,
                    [*params_fwd, max_messages],
                ).fetchall()

            session_ids = {str(r["session_id"]) for r in raw_messages} | {
                str(r["session_id"]) for r in raw_forwarded
            }
            if scope.session_ids is not None:
                session_ids |= set(scope.session_ids)
            if session_ids:
                placeholders = ", ".join("?" for _ in session_ids)
                sessions = src.execute(
                    f"SELECT session_id, name, chat_type FROM chat_sessions WHERE session_id IN ({placeholders}) ORDER BY session_id",
                    sorted(session_ids),
                ).fetchall()
            else:
                sessions = []

    ordered_messages = list(reversed(raw_messages))
    ordered_forwarded = list(reversed(raw_forwarded))
    slice_urls: set[str] = set()
    if url_extractor is not None:
        for row in ordered_messages:
            text = row["content_text"]
            if isinstance(text, str) and "http" in text.lower():
                slice_urls.update(url_extractor(text))
        for row in ordered_forwarded:
            text = row["content_text"]
            if isinstance(text, str) and "http" in text.lower():
                slice_urls.update(url_extractor(text))

    with closing(sqlite3.connect(destination_path)) as dst:
        dst.execute("PRAGMA journal_mode = DELETE")
        dst.execute("PRAGMA synchronous = OFF")
        dst.executescript(SLICE_SCHEMA_SQL)
        dst.executemany(
            "INSERT INTO chat_sessions(session_id, name, chat_type) VALUES (?, ?, ?)",
            [(r["session_id"], r["name"], r["chat_type"]) for r in sessions],
        )
        dst.executemany(
            """
            INSERT INTO messages(
                internal_message_id, session_id, session_name, timestamp, timestamp_beijing,
                seq, message_type, content_text, sender_user_id, sender_name,
                source_message_id, reply_to_source_message_id, recalled, system
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    r["internal_message_id"],
                    r["session_id"],
                    r["session_name"],
                    int(r["timestamp"]),
                    _format_timestamp_beijing(int(r["timestamp"])),
                    r["seq"],
                    r["message_type"],
                    r["content_text"],
                    r["sender_user_id"],
                    r["sender_name"],
                    r["source_message_id"],
                    r["reply_to_source_message_id"],
                    int(r["recalled"]),
                    int(r["system"]),
                )
                for r in ordered_messages
            ],
        )
        dst.executemany(
            """
            INSERT INTO forwarded_messages(
                internal_message_id, session_id, session_name, timestamp, timestamp_beijing,
                seq, message_type, content_text, sender_user_id, sender_name,
                source_message_id, reply_to_source_message_id, root_message_id,
                parent_message_id, path, original_timestamp, recalled, system
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    r["internal_message_id"],
                    r["session_id"],
                    r["session_name"],
                    int(r["timestamp"]),
                    _format_timestamp_beijing(int(r["timestamp"])),
                    int(r["seq"]),
                    r["message_type"],
                    r["content_text"],
                    r["sender_user_id"],
                    r["sender_name"],
                    r["source_message_id"],
                    r["reply_to_source_message_id"],
                    r["root_message_id"],
                    r["parent_message_id"],
                    r["path"],
                    r["original_timestamp"],
                    int(r["recalled"]),
                    int(r["system"]),
                )
                for r in ordered_forwarded
            ],
        )
        dst.executescript(SLICE_INDEXES_SQL)
        dst.commit()

    os.chmod(destination_path, 0o444)
    slice_truncated = len(ordered_messages) < total_messages or len(ordered_forwarded) < total_forwarded
    exported_start_beijing = (
        _format_timestamp_beijing(int(ordered_messages[0]["timestamp"])) if ordered_messages else None
    )
    exported_end_beijing = (
        _format_timestamp_beijing(int(ordered_messages[-1]["timestamp"])) if ordered_messages else None
    )
    return ScopedSliceExport(
        slice_path=destination_path,
        exported_messages=len(ordered_messages),
        total_matching_messages=total_messages,
        exported_forwarded_messages=len(ordered_forwarded),
        total_matching_forwarded_messages=total_forwarded,
        slice_truncated=slice_truncated,
        slice_urls=frozenset(slice_urls),
        exported_start_beijing=exported_start_beijing,
        exported_end_beijing=exported_end_beijing,
        export_duration_ms=(perf_counter() - started) * 1000.0,
    )
