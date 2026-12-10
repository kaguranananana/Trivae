"""Conversation Store 单 SQL CTE 列表、轻量 scope/context 读取与单行 Artifact 查询辅助。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

from trivae.capabilities.contracts import ExecutionScope
from trivae.query.evidence import AnswerArtifact

from .contracts import (
    ConversationMessage,
    ConversationNotFoundError,
    ConversationPersistenceError,
    ConversationScopeSelector,
    ConversationSummary,
)

MAX_TITLE_OVERRIDE_CHARS = 120
MAX_PREVIEW_CHARS = 160


def scope_identity_predicate(
    selector: ConversationScopeSelector | None,
) -> tuple[str, tuple[object, ...]]:
    """构造 exact scope identity predicate，严格区分 all 与多群集合。"""

    if selector is None:
        return "", ()
    sessions = selector.allowed_session_ids
    if sessions is None:
        return (
            "WHERE scope_snapshot_json IS NOT NULL "
            "AND json_type(scope_snapshot_json, '$.allowed_session_ids') = 'null'",
            (),
        )
    placeholders = ", ".join("?" for _ in sessions)
    return (
        "WHERE scope_snapshot_json IS NOT NULL "
        "AND json_type(scope_snapshot_json, '$.allowed_session_ids') = 'array' "
        "AND (SELECT COUNT(*) FROM json_each(scope_snapshot_json, '$.allowed_session_ids')) = ? "
        "AND NOT EXISTS ("
        "SELECT 1 FROM json_each(scope_snapshot_json, '$.allowed_session_ids') "
        f"WHERE value NOT IN ({placeholders})"
        ")",
        (len(sessions), *sessions),
    )


def format_preview(role: str | None, content: object) -> str | None:
    """格式化会话最后一条消息的 bounded preview。"""

    if not isinstance(content, str):
        return None
    label = "You" if role == "user" else "Assistant"
    text = " ".join(content.split())
    if len(text) > MAX_PREVIEW_CHARS:
        text = text[: MAX_PREVIEW_CHARS - 1] + "…"
    return f"{label}: {text}" if text else None


def query_conversation_summaries(
    connection: sqlite3.Connection,
    *,
    limit: int,
    selector: ConversationScopeSelector | None,
    query: str,
    offset: int,
    archived: bool = False,
    decode_scope: Callable[[object], ExecutionScope | None],
) -> tuple[ConversationSummary, ...]:
    """用单条 CTE SQL 替代 3N+1 查询，批量返回最近会话摘要。"""

    where_clause, selector_params = scope_identity_predicate(selector)
    archive_predicate = "archived_at IS NOT NULL" if archived else "archived_at IS NULL"
    where_clause += (" AND " if where_clause else "WHERE ") + archive_predicate
    trimmed = query.strip()
    if trimmed:
        where_clause += """ AND (
            instr(lower(coalesce(title_override, '')), lower(?)) > 0
            OR EXISTS (
                SELECT 1 FROM conversation_messages AS message
                WHERE message.conversation_id = conversations.conversation_id
                AND instr(lower(message.content), lower(?)) > 0
            )
        )"""
        selector_params = (*selector_params, trimmed, trimmed)

    rows = connection.execute(
        f"""
        WITH page AS (
            SELECT rowid AS _rowid, conversation_id, created_at, updated_at,
                   scope_snapshot_json, title_override, archived_at
            FROM conversations
            {where_clause}
            ORDER BY updated_at DESC, rowid DESC
            LIMIT ? OFFSET ?
        ),
        agg AS (
            SELECT cm.conversation_id,
                   COUNT(*) AS message_count,
                   MIN(CASE WHEN cm.role = 'user' THEN cm.ordinal END) AS first_user_ordinal,
                   MAX(cm.ordinal) AS last_ordinal
            FROM conversation_messages AS cm
            INNER JOIN page ON page.conversation_id = cm.conversation_id
            GROUP BY cm.conversation_id
        )
        SELECT page.conversation_id,
               page.created_at,
               page.updated_at,
               page.scope_snapshot_json,
               page.title_override,
               page.archived_at,
               COALESCE(agg.message_count, 0) AS message_count,
               first_u.content AS first_user_content,
               last_m.role AS last_role,
               last_m.content AS last_content
        FROM page
        LEFT JOIN agg ON agg.conversation_id = page.conversation_id
        LEFT JOIN conversation_messages AS first_u
            ON first_u.conversation_id = page.conversation_id
           AND first_u.ordinal = agg.first_user_ordinal
           AND first_u.role = 'user'
        LEFT JOIN conversation_messages AS last_m
            ON last_m.conversation_id = page.conversation_id
           AND last_m.ordinal = agg.last_ordinal
        ORDER BY page.updated_at DESC, page._rowid DESC
        """,
        (*selector_params, limit, offset),
    ).fetchall()

    summaries: list[ConversationSummary] = []
    for row in rows:
        title = "新对话"
        override = row["title_override"]
        if isinstance(override, str) and override.strip():
            title = override.strip()[:MAX_TITLE_OVERRIDE_CHARS]
        elif isinstance(row["first_user_content"], str) and row["first_user_content"].strip():
            title = row["first_user_content"].strip()[:MAX_TITLE_OVERRIDE_CHARS] or title
        summaries.append(
            ConversationSummary(
                conversation_id=row["conversation_id"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                title=title,
                message_count=int(row["message_count"]),
                scope=decode_scope(row["scope_snapshot_json"]),
                preview=format_preview(row["last_role"], row["last_content"]),
                archived_at=row["archived_at"],
            )
        )
    return tuple(summaries)


def query_single_summary(
    connection: sqlite3.Connection,
    conversation_id: str,
    *,
    decode_scope: Callable[[object], ExecutionScope | None],
) -> ConversationSummary:
    """按主键单次 SQL 读取单条会话摘要，供 stream.end / rename 局部更新。"""

    row = connection.execute(
        """
        WITH agg AS (
            SELECT COUNT(*) AS message_count,
                   MIN(CASE WHEN role = 'user' THEN ordinal END) AS first_user_ordinal,
                   MAX(ordinal) AS last_ordinal
            FROM conversation_messages
            WHERE conversation_id = ?
        )
        SELECT c.conversation_id, c.created_at, c.updated_at,
               c.scope_snapshot_json, c.title_override, c.archived_at,
               COALESCE(agg.message_count, 0) AS message_count,
               first_u.content AS first_user_content,
               last_m.role AS last_role,
               last_m.content AS last_content
        FROM conversations AS c
        CROSS JOIN agg
        LEFT JOIN conversation_messages AS first_u
            ON first_u.conversation_id = c.conversation_id
           AND first_u.ordinal = agg.first_user_ordinal
           AND first_u.role = 'user'
        LEFT JOIN conversation_messages AS last_m
            ON last_m.conversation_id = c.conversation_id
           AND last_m.ordinal = agg.last_ordinal
        WHERE c.conversation_id = ?
        """,
        (conversation_id, conversation_id),
    ).fetchone()
    if row is None:
        raise ConversationNotFoundError(f"conversation not found: {conversation_id}")
    title = "新对话"
    override = row["title_override"]
    if isinstance(override, str) and override.strip():
        title = override.strip()[:MAX_TITLE_OVERRIDE_CHARS]
    elif isinstance(row["first_user_content"], str) and row["first_user_content"].strip():
        title = row["first_user_content"].strip()[:MAX_TITLE_OVERRIDE_CHARS] or title
    return ConversationSummary(
        conversation_id=row["conversation_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        title=title,
        message_count=int(row["message_count"]),
        scope=decode_scope(row["scope_snapshot_json"]),
        preview=format_preview(row["last_role"], row["last_content"]),
        archived_at=row["archived_at"],
    )


def query_conversation_scope(
    connection: sqlite3.Connection,
    conversation_id: str,
    *,
    decode_scope: Callable[[object], ExecutionScope | None],
) -> ExecutionScope | None:
    """只读单行 scope 快照，不加载历史消息与 AnswerArtifact。"""

    row = connection.execute(
        "SELECT scope_snapshot_json FROM conversations WHERE conversation_id = ?",
        (conversation_id,),
    ).fetchone()
    if row is None:
        raise ConversationNotFoundError(f"conversation not found: {conversation_id}")
    return decode_scope(row["scope_snapshot_json"])


def query_conversation_message(
    connection: sqlite3.Connection,
    conversation_id: str,
    ordinal: int,
    *,
    decode_scope: Callable[[object], ExecutionScope | None],
    deserialize_artifact: Callable[[str], AnswerArtifact],
) -> tuple[ExecutionScope | None, ConversationMessage | None]:
    """O(1) 读取单条消息及其 AnswerArtifact，避免源消息上下文检查全量反序列化会话。"""

    scope = query_conversation_scope(connection, conversation_id, decode_scope=decode_scope)
    row = connection.execute(
        """
        SELECT message_id, conversation_id, ordinal, role, content, created_at,
               answer_artifact_json, trace_id
        FROM conversation_messages
        WHERE conversation_id = ? AND ordinal = ?
        """,
        (conversation_id, ordinal),
    ).fetchone()
    if row is None:
        return scope, None
    artifact: AnswerArtifact | None = None
    raw_artifact = row["answer_artifact_json"]
    if raw_artifact is not None:
        if not isinstance(raw_artifact, str):
            raise ConversationPersistenceError("answer_artifact_json must be text")
        artifact = deserialize_artifact(raw_artifact)
    return scope, ConversationMessage(
        message_id=row["message_id"],
        conversation_id=row["conversation_id"],
        ordinal=row["ordinal"],
        role=row["role"],
        content=row["content"],
        created_at=row["created_at"],
        answer_artifact=artifact,
        trace_id=row["trace_id"],
    )
