"""批量读取搜索命中的原消息和邻居，限制会话、时间与转发容器。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable

from trivae.data.ingestion.qq_forward import ForwardMessageTree
from trivae.data.storage.sqlite_forward import OWN_CONTENT_SQL
from trivae.data.storage.sqlite_read_helpers import (
    ORDER_BY_SQL,
    ORDER_BY_SQL_DESC,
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


def read_search_neighbors(
    connection: sqlite3.Connection,
    anchors: tuple[MessageProjection, ...],
    scope: ScopeFilters,
    before: int,
    after: int,
    limit: int,
) -> tuple[MessageProjection, ...]:
    """按群时间索引逐锚点限量取 ID，合并重叠窗口后只加载能进入候选集的正文。"""

    ids = {a.internal_message_id for a in anchors}
    if not ids or limit <= 0:
        return ()
    scope_sql, params = _where_clause(scope)
    ranks: dict[str, tuple[int, int]] = {}
    for offset in range(0, len(anchors), 256):
        batch = anchors[offset : offset + 256]
        positions = {a.internal_message_id: offset + i for i, a in enumerate(batch)}
        for count, operator, ordering in ((before, "<", ORDER_BY_SQL_DESC), (after, ">", ORDER_BY_SQL)):
            if not count:
                continue
            # 时间戳只用于定位索引区间，同行再按 canonical 顺序比较；空转发预览不占窗口。
            rows = connection.execute(
                f"""
                SELECT a.internal_message_id, (
                    SELECT json_group_array(n.internal_message_id)
                    FROM (
                        SELECT m.internal_message_id
                        FROM messages m
                        WHERE m.session_id = a.session_id AND m.timestamp {operator}= a.timestamp
                          AND (m.timestamp, m.seq IS NULL, COALESCE(m.seq, 0), m.internal_message_id)
                            {operator} (a.timestamp, a.seq IS NULL, COALESCE(a.seq, 0), a.internal_message_id)
                          AND {scope_sql} AND m.recalled = 0 AND m.system = 0 AND {OWN_CONTENT_SQL} != ''
                        ORDER BY {ordering} LIMIT ?
                    ) n
                )
                FROM messages a WHERE a.internal_message_id IN ({",".join("?" for _ in batch)})
                """,
                [*params, count, *positions],
            )
            for anchor_id, neighbors in rows:
                for distance, mid in enumerate(json.loads(neighbors)):
                    if mid not in ids:
                        # 先覆盖各命中的最近一圈，剩余空间再向外延伸。发言人不决定话题归属。
                        rank = (distance, positions[anchor_id])
                        if mid not in ranks or rank < ranks[mid]:
                            ranks[mid] = rank
    selected = sorted(ranks, key=lambda mid: (ranks[mid], mid))[:limit]
    if not selected:
        return ()
    # 单群过滤时 SQLite 可能为 IN 选择整群扫描。以去重后的候选为外层，逐 ID 回读并复核 scope。
    rows = connection.execute(
        f"""SELECT {PROJECTION_COLUMNS}
            FROM json_each(?) AS chosen CROSS JOIN messages m ON m.internal_message_id = chosen.value
            JOIN chat_sessions s ON s.session_id = m.session_id
            WHERE {scope_sql}""",
        [json.dumps(selected), *params],
    )
    return tuple(
        sorted(map(_row_to_projection, rows), key=lambda m: (ranks[m.internal_message_id], m.internal_message_id))
    )
