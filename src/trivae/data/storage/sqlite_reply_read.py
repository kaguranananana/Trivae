"""批量读取命中消息的上游被回复目标消息，复用会话/来源索引并严守转发容器与 scope 边界。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

from trivae.data.ingestion.qq_forward import ForwardMessageTree
from trivae.data.storage.sqlite_forward import OWN_CONTENT_SQL
from trivae.data.storage.sqlite_read_helpers import (
    ORDER_BY_SQL,
    PROJECTION_COLUMNS,
    _row_to_projection,
    _where_clause,
)
from trivae.retrieval.structured import MessageProjection, ScopeFilters, message_sort_key


def read_reply_targets_for_anchors(
    connection: sqlite3.Connection,
    anchors: tuple[MessageProjection, ...],
    scope: ScopeFilters,
    limit: int,
    *,
    read_forward_anchor: Callable[[str, str], tuple[ForwardMessageTree, MessageProjection]],
    projection_in_scope: Callable[[MessageProjection, ScopeFilters], bool],
) -> tuple[MessageProjection, ...]:
    """批量查找 anchors 通过 reply_to_source_message_id 指向的上游原消息（不重复返回锚点自身）。"""

    if not anchors or limit <= 0:
        return ()

    anchor_ids = {anchor.internal_message_id for anchor in anchors}
    ordinary = sorted(
        {
            (anchor.session_id, anchor.reply_to_source_message_id)
            for anchor in anchors
            if anchor.forward is None and anchor.reply_to_source_message_id is not None
        }
    )
    targets_found: dict[str, MessageProjection] = {}
    if ordinary:
        values = ", ".join("(?, ?)" for _ in ordinary)
        parameters = [value for pair in ordinary for value in pair]
        excluded = ", ".join("?" for _ in anchor_ids)
        scope_sql, scope_parameters = _where_clause(scope)
        rows = connection.execute(
            f"""
            WITH parent_keys(session_id, source_message_id) AS (VALUES {values})
            SELECT {PROJECTION_COLUMNS}
            FROM parent_keys AS target
            INNER JOIN messages AS m ON m.session_id = target.session_id
                AND m.source_message_id = target.source_message_id
            INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
            WHERE {scope_sql} AND m.internal_message_id NOT IN ({excluded})
            ORDER BY {ORDER_BY_SQL}
            LIMIT ?
            """,
            [*parameters, *scope_parameters, *sorted(anchor_ids), limit],
        ).fetchall()
        for row in rows:
            projection = _row_to_projection(row)
            targets_found[projection.internal_message_id] = projection

    forward_roots: dict[tuple[str, str], list[MessageProjection]] = {}
    for anchor in anchors:
        if anchor.forward is not None and anchor.reply_to_source_message_id is not None:
            forward_roots.setdefault((anchor.session_id, anchor.forward.root_message_id), []).append(anchor)
    for (session_id, _root), root_anchors in forward_roots.items():
        tree, _ = read_forward_anchor(session_id, root_anchors[0].internal_message_id)
        wanted = {
            (anchor.forward.parent_message_id, anchor.forward.container_path, anchor.reply_to_source_message_id)
            for anchor in root_anchors
            if anchor.forward is not None and anchor.reply_to_source_message_id is not None
        }
        for message in tree.messages:
            if (
                message.forward is not None
                and message.internal_message_id not in anchor_ids
                and message.source_message_id is not None
                and (message.forward.parent_message_id, message.forward.container_path, message.source_message_id)
                in wanted
                and projection_in_scope(message, scope)
            ):
                targets_found[message.internal_message_id] = message

    return tuple(sorted(targets_found.values(), key=message_sort_key))[:limit]


def read_sender_followups(
    connection: sqlite3.Connection,
    anchors: tuple[MessageProjection, ...],
    scope: ScopeFilters,
    per_hit: int,
) -> tuple[MessageProjection, ...]:
    """用群聊时间索引批读一分钟内的同人补充。时间相邻不等于有回复关系。"""

    # 仅普通消息使用群聊时钟。转发子消息的时间、发送者和容器属于原对话。
    ids = [m.internal_message_id for m in anchors if m.forward is None and m.sender_user_id]
    scope_sql, parameters = _where_clause(scope)
    messages: dict[str, MessageProjection] = {}
    for offset in range(0, len(ids), 256):
        batch = ids[offset:offset + 256]
        # 从命中 ID 出发，每个锚点只索引查找同群的短时间段；先筛 ID 再提取正文。
        rows = connection.execute(
            f"""
            WITH following AS (
                SELECT m.internal_message_id,
                       row_number() OVER (PARTITION BY a.internal_message_id ORDER BY {ORDER_BY_SQL}) AS pos
                FROM messages a CROSS JOIN messages m
                WHERE a.internal_message_id IN ({','.join('?' for _ in batch)})
                  AND m.session_id = a.session_id AND m.sender_user_id = a.sender_user_id
                  AND m.timestamp BETWEEN a.timestamp AND a.timestamp + 60000
                  AND (m.timestamp, m.seq IS NULL, COALESCE(m.seq, 0), m.internal_message_id)
                    > (a.timestamp, a.seq IS NULL, COALESCE(a.seq, 0), a.internal_message_id)
                  AND m.recalled = 0 AND m.system = 0 AND {OWN_CONTENT_SQL} != ''
                  AND (m.reply_to_source_message_id IS NULL OR m.reply_to_source_message_id = a.source_message_id
                       OR m.reply_to_source_message_id = a.reply_to_source_message_id)
                  AND {scope_sql}
            )
            SELECT {PROJECTION_COLUMNS}
            FROM messages m JOIN chat_sessions s ON s.session_id = m.session_id
            WHERE m.internal_message_id IN (SELECT internal_message_id FROM following WHERE pos <= ?)
            """,
            [*batch, *parameters, per_hit],
        )
        for row in rows:
            message = _row_to_projection(row)
            messages[message.internal_message_id] = message
    return tuple(messages.values())
