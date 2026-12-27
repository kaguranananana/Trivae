from __future__ import annotations

import json
import sqlite3

from trivae.data.ingestion.qq_forward import ForwardMessageTree, project_forward_tree
from trivae.data.storage.sqlite_forward import FORWARD_CONTENT_PREDICATE
from trivae.retrieval.structured import MessageProjection, ScopeFilters

PROJECTION_COLUMNS = f"""
    m.internal_message_id,
    m.session_id,
    s.name AS session_display,
    m.source_message_id,
    m.sender_user_id,
    m.sender_platform_id,
    m.sender_uin,
    m.sender_name,
    m.timestamp,
    m.seq,
    m.message_type,
    m.content_text,
    m.reply_to_source_message_id,
    m.recalled,
    m.system,
    CASE WHEN {FORWARD_CONTENT_PREDICATE} THEN m.content_json END AS forward_content_json,
    CASE WHEN {FORWARD_CONTENT_PREDICATE} THEN (
        SELECT file_name FROM sources WHERE source_id = m.canonical_source_id
    ) END AS forward_source_file,
    m.canonical_source_record_index AS forward_source_record_index
"""

ORDER_BY_SQL = """
    m.timestamp ASC,
    CASE WHEN m.seq IS NULL THEN 1 ELSE 0 END ASC,
    COALESCE(m.seq, 0) ASC,
    m.internal_message_id ASC
"""
ORDER_BY_SQL_DESC = """
    m.timestamp DESC,
    CASE WHEN m.seq IS NULL THEN 1 ELSE 0 END DESC,
    COALESCE(m.seq, 0) DESC,
    m.internal_message_id DESC
"""


def _where_clause(scope: ScopeFilters, alias: str = "m") -> tuple[str, list[object]]:
    clauses: list[str] = []
    parameters: list[object] = []

    if scope.session_ids is not None:
        placeholders = ", ".join("?" for _ in scope.session_ids)
        clauses.append(f"{alias}.session_id IN ({placeholders})")
        parameters.extend(scope.session_ids)
    if scope.start_timestamp is not None:
        clauses.append(f"{alias}.timestamp >= ?")
        parameters.append(scope.start_timestamp)
    if scope.end_timestamp is not None:
        clauses.append(f"{alias}.timestamp < ?")
        parameters.append(scope.end_timestamp)
    before_cursor = getattr(scope, "before_cursor", None)
    if before_cursor is not None:
        clauses.append(
            f"({alias}.timestamp, "
            f"CASE WHEN {alias}.seq IS NULL THEN 1 ELSE 0 END, "
            f"COALESCE({alias}.seq, 0), {alias}.internal_message_id) < (?, ?, ?, ?)"
        )
        parameters.extend((
            before_cursor.timestamp,
            1 if before_cursor.seq is None else 0,
            before_cursor.seq if before_cursor.seq is not None else 0,
            before_cursor.internal_message_id,
        ))
    if scope.sender_user_ids is not None:
        placeholders = ", ".join("?" for _ in scope.sender_user_ids)
        clauses.append(f"{alias}.sender_user_id IN ({placeholders})")
        parameters.extend(scope.sender_user_ids)
    min_chars = getattr(scope, "min_chars", None)
    if min_chars is not None:
        clauses.append(f"length(COALESCE({alias}.content_text, '')) >= ?")
        parameters.append(min_chars)
    if scope.message_types is not None:
        placeholders = ", ".join("?" for _ in scope.message_types)
        clauses.append(f"{alias}.message_type IN ({placeholders})")
        parameters.extend(scope.message_types)
    if scope.source_message_id is not None:
        clauses.append(f"{alias}.source_message_id = ?")
        parameters.append(scope.source_message_id)
    if scope.reply_to_source_message_id is not None:
        clauses.append(f"{alias}.reply_to_source_message_id = ?")
        parameters.append(scope.reply_to_source_message_id)

    return (" AND ".join(clauses) if clauses else "1 = 1"), parameters


def _row_to_forward_tree(row: sqlite3.Row) -> ForwardMessageTree:
    projection = MessageProjection(
        internal_message_id=str(row["internal_message_id"]),
        session_id=str(row["session_id"]),
        session_display=str(row["session_display"] or ""),
        source_message_id=row["source_message_id"],
        sender_user_id=row["sender_user_id"],
        sender_platform_id=row["sender_platform_id"],
        sender_uin=row["sender_uin"],
        sender_name=row["sender_name"],
        timestamp=int(row["timestamp"]),
        seq=None if row["seq"] is None else int(row["seq"]),
        message_type=str(row["message_type"]),
        normalized_content=str(row["content_text"]),
        reply_to_source_message_id=row["reply_to_source_message_id"],
        recalled=bool(row["recalled"]),
        system=bool(row["system"]),
    )
    if row["forward_content_json"] is None:
        return ForwardMessageTree(root=projection, messages=())
    return project_forward_tree(
        projection,
        json.loads(row["forward_content_json"]),
        source_file=row["forward_source_file"],
        source_record_index=int(row["forward_source_record_index"]),
    )


def _row_to_projection(row: sqlite3.Row) -> MessageProjection:
    return _row_to_forward_tree(row).root


def projection_in_scope(message: MessageProjection, scope: ScopeFilters | None) -> bool:
    if scope is None:
        return True
    return (
        (scope.session_ids is None or message.session_id in scope.session_ids)
        and (scope.start_timestamp is None or message.timestamp >= scope.start_timestamp)
        and (scope.end_timestamp is None or message.timestamp < scope.end_timestamp)
        and (scope.sender_user_ids is None or message.sender_user_id in scope.sender_user_ids)
        and (scope.message_types is None or message.message_type in scope.message_types)
        and (scope.source_message_id is None or message.source_message_id == scope.source_message_id)
        and (
            scope.reply_to_source_message_id is None
            or message.reply_to_source_message_id == scope.reply_to_source_message_id
        )
    )
