from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from typing import Literal

from trivae.data.ingestion.qq_forward import ForwardMessageTree, split_forward_message_id
from trivae.data.storage.sqlite_forward import OWN_CONTENT_SQL
from trivae.data.storage.sqlite_projection import (
    ORDER_BY_SQL,
    ORDER_BY_SQL_DESC,
    PROJECTION_COLUMNS,
    _row_to_forward_tree,
    _row_to_projection,
    _where_clause,
    projection_in_scope,
)
from trivae.retrieval.structured import MessageProjection, RetrievalError, ScopeFilters, message_sort_key


def order_boundary(
    alias: str,
    operator: str,
    timestamp: int,
    missing_seq: int,
    seq: int,
    internal_message_id: str,
) -> tuple[str, list[object]]:
    if operator not in ("<", ">", "<=", ">="):
        raise ValueError(f"Unsupported order boundary operator: {operator}")
    inclusive = ">=" if operator in (">", ">=") else "<="
    boundary = (
        f"({alias}.timestamp {inclusive} ? AND "
        f"({alias}.timestamp, CASE WHEN {alias}.seq IS NULL THEN 1 ELSE 0 END, "
        f"COALESCE({alias}.seq, 0), {alias}.internal_message_id) {operator} (?, ?, ?, ?))"
    )
    return boundary, [timestamp, timestamp, missing_seq, seq, internal_message_id]


def read_forward_anchor(
    connection: sqlite3.Connection,
    session_id: str,
    internal_message_id: str,
) -> tuple[ForwardMessageTree, MessageProjection]:
    locator = split_forward_message_id(internal_message_id)
    if locator is None:
        raise RetrievalError(f"Not a forward occurrence: {internal_message_id}")
    row = connection.execute(
        f"""
        SELECT {PROJECTION_COLUMNS}
        FROM messages AS m
        INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
        WHERE m.session_id = ? AND m.internal_message_id = ?
        """,
        (session_id, locator[0]),
    ).fetchone()
    if row is None:
        raise RetrievalError(f"Forward root not found: {session_id}/{locator[0]}")
    tree = _row_to_forward_tree(row)
    anchor = next((m for m in tree.messages if m.internal_message_id == internal_message_id), None)
    if anchor is None:
        raise RetrievalError(f"Forward occurrence not found: {session_id}/{internal_message_id}")
    return tree, anchor


def read_message_context(
    connection: sqlite3.Connection,
    *,
    session_id: str,
    internal_message_id: str,
    before: int,
    after: int,
    scope: ScopeFilters | None,
) -> tuple[MessageProjection, ...]:
    if isinstance(before, bool) or not isinstance(before, int) or before < 0:
        raise ValueError("context before must be non-negative")
    if isinstance(after, bool) or not isinstance(after, int) or after < 0:
        raise ValueError("context after must be non-negative")

    if split_forward_message_id(internal_message_id) is not None:
        tree, anchor = read_forward_anchor(connection, session_id, internal_message_id)
        peers = tuple(
            m for m in tree.messages
            if m.forward is not None and anchor.forward is not None
            and m.forward.parent_message_id == anchor.forward.parent_message_id
            and m.forward.container_path == anchor.forward.container_path
            and projection_in_scope(m, scope)
        )
        if anchor not in peers:
            raise RetrievalError(f"Context anchor is outside scope: {session_id}/{internal_message_id}")
        pos = peers.index(anchor)
        return peers[max(0, pos - before) : pos + after + 1]

    scope_sql, scope_params = ("1 = 1", []) if scope is None else _where_clause(scope)
    anchor_row = connection.execute(
        f"""
        SELECT {PROJECTION_COLUMNS}
        FROM messages AS m
        INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
        WHERE m.session_id = ? AND m.internal_message_id = ? AND {scope_sql}
        """,
        [session_id, internal_message_id, *scope_params],
    ).fetchone()
    if anchor_row is None:
        raise RetrievalError(f"Context anchor not found: {session_id}/{internal_message_id}")
    anchor = _row_to_projection(anchor_row)
    anchor_missing_seq = 1 if anchor.seq is None else 0
    anchor_seq = 0 if anchor.seq is None else anchor.seq

    def _fetch_neighbors(operator: str, order_by: str, limit: int, *, reverse: bool) -> tuple[MessageProjection, ...]:
        if not limit:
            return ()
        boundary_sql, boundary_params = order_boundary(
            "m", operator, anchor.timestamp, anchor_missing_seq, anchor_seq, internal_message_id
        )
        rows = connection.execute(
            f"""
            SELECT {PROJECTION_COLUMNS}
            FROM messages AS m
            INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
            WHERE m.session_id = ? AND {scope_sql} AND {boundary_sql}
            ORDER BY {order_by}
            LIMIT ?
            """,
            [session_id, *scope_params, *boundary_params, limit],
        ).fetchall()
        return tuple(_row_to_projection(row) for row in (reversed(rows) if reverse else rows))

    return (
        *_fetch_neighbors("<", ORDER_BY_SQL_DESC, before, reverse=True),
        anchor,
        *_fetch_neighbors(">", ORDER_BY_SQL, after, reverse=False),
    )


def _read_message_order(
    connection: sqlite3.Connection, session_id: str, internal_message_id: str, label: str,
) -> tuple[int, int, int, str]:
    row = connection.execute(
        "SELECT timestamp, seq FROM messages WHERE session_id = ? AND internal_message_id = ?",
        (session_id, internal_message_id),
    ).fetchone()
    if row is None:
        raise RetrievalError(f"{label} not found: {session_id}/{internal_message_id}")
    return int(row["timestamp"]), 1 if row["seq"] is None else 0, 0 if row["seq"] is None else int(row["seq"]), internal_message_id


def read_message_range(
    connection: sqlite3.Connection,
    session_id: str,
    start_message_id: str,
    end_message_id: str,
    limit: int,
) -> tuple[MessageProjection, ...]:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("message range limit must be positive")
    if split_forward_message_id(start_message_id) is not None or split_forward_message_id(end_message_id) is not None:
        tree, start_msg = read_forward_anchor(connection, session_id, start_message_id)
        end_msg = next((m for m in tree.messages if m.internal_message_id == end_message_id), None)
        if (
            end_msg is None or start_msg.forward is None or end_msg.forward is None
            or start_msg.forward.parent_message_id != end_msg.forward.parent_message_id
            or start_msg.forward.container_path != end_msg.forward.container_path
        ):
            raise RetrievalError("Forward range must stay within one root, direct parent, and forward container")
        if start_msg.seq is None or end_msg.seq is None or start_msg.seq > end_msg.seq:
            raise RetrievalError(f"Forward range is reversed: {start_message_id}:{end_message_id}")
        return tuple(
            m for m in tree.messages
            if m.forward is not None
            and m.forward.parent_message_id == start_msg.forward.parent_message_id
            and m.forward.container_path == start_msg.forward.container_path
            and m.seq is not None and start_msg.seq <= m.seq <= end_msg.seq
        )[:limit]
    start = _read_message_order(connection, session_id, start_message_id, "range start")
    end = _read_message_order(connection, session_id, end_message_id, "range end")
    if start > end:
        raise RetrievalError(f"Message range is reversed: {session_id}/{start_message_id}:{end_message_id}")
    start_sql, start_params = order_boundary("m", ">=", *start)
    end_sql, end_params = order_boundary("m", "<=", *end)
    rows = connection.execute(
        f"""
        SELECT {PROJECTION_COLUMNS}
        FROM messages AS m
        INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
        WHERE m.session_id = ? AND {start_sql} AND {end_sql}
        ORDER BY {ORDER_BY_SQL}
        LIMIT ?
        """,
        [session_id, *start_params, *end_params, limit],
    ).fetchall()
    return tuple(_row_to_projection(row) for row in rows)


def read_reply_relation(
    connection: sqlite3.Connection,
    anchors: tuple[MessageProjection, ...],
    scope: ScopeFilters,
    limit: int,
    *,
    direction: Literal["replies", "targets"],
) -> tuple[MessageProjection, ...]:
    if not anchors or limit <= 0:
        return ()
    anchor_ids = {a.internal_message_id for a in anchors}
    anchor_attr = "source_message_id" if direction == "replies" else "reply_to_source_message_id"
    join_col = "reply_to_source_message_id" if direction == "replies" else "source_message_id"
    ordinary = sorted({
        (a.session_id, key)
        for a in anchors
        if a.forward is None and (key := getattr(a, anchor_attr)) is not None
    })
    found: dict[str, MessageProjection] = {}
    if ordinary:
        values = ", ".join("(?, ?)" for _ in ordinary)
        parameters = [v for pair in ordinary for v in pair]
        excluded = ", ".join("?" for _ in anchor_ids)
        scope_sql, scope_params = _where_clause(scope)
        rows = connection.execute(
            f"""
            WITH reply_keys(session_id, source_message_id) AS (VALUES {values})
            SELECT {PROJECTION_COLUMNS}
            FROM reply_keys AS target
            INNER JOIN messages AS m ON m.session_id = target.session_id
                AND m.{join_col} = target.source_message_id
            INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
            WHERE {scope_sql} AND m.internal_message_id NOT IN ({excluded})
            ORDER BY {ORDER_BY_SQL}
            LIMIT ?
            """,
            [*parameters, *scope_params, *sorted(anchor_ids), limit],
        ).fetchall()
        for row in rows:
            proj = _row_to_projection(row)
            found[proj.internal_message_id] = proj

    forward_roots: dict[tuple[str, str], list[MessageProjection]] = {}
    for a in anchors:
        if a.forward is not None and getattr(a, anchor_attr) is not None:
            forward_roots.setdefault((a.session_id, a.forward.root_message_id), []).append(a)
    for (session_id, _root), root_anchors in forward_roots.items():
        tree, _ = read_forward_anchor(connection, session_id, root_anchors[0].internal_message_id)
        wanted = {
            (a.forward.parent_message_id, a.forward.container_path, getattr(a, anchor_attr))
            for a in root_anchors
            if a.forward is not None and getattr(a, anchor_attr) is not None
        }
        for m in tree.messages:
            msg_key = getattr(m, join_col)
            if (
                m.forward is not None
                and m.internal_message_id not in anchor_ids
                and msg_key is not None
                and (m.forward.parent_message_id, m.forward.container_path, msg_key) in wanted
                and projection_in_scope(m, scope)
            ):
                found[m.internal_message_id] = m
    return tuple(sorted(found.values(), key=message_sort_key))[:limit]


def read_search_neighbors(
    connection: sqlite3.Connection,
    anchors: tuple[MessageProjection, ...],
    scope: ScopeFilters,
    before: int,
    after: int,
    limit: int,
) -> tuple[MessageProjection, ...]:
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
                        rank = (distance, positions[anchor_id])
                        if mid not in ranks or rank < ranks[mid]:
                            ranks[mid] = rank
    selected = sorted(ranks, key=lambda mid: (ranks[mid], mid))[:limit]
    if not selected:
        return ()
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


def count_direct_replies_for_messages(
    connection: sqlite3.Connection,
    messages: Sequence[MessageProjection],
    scope: ScopeFilters,
) -> dict[str, int]:
    by_session: dict[str, dict[str, list[str]]] = {}
    for message in messages:
        if message.forward is not None or not message.source_message_id:
            continue
        by_session.setdefault(message.session_id, {}).setdefault(message.source_message_id, []).append(
            message.internal_message_id
        )
    if not by_session:
        return {}
    where_sql, base_params = _where_clause(scope)
    counts: dict[str, int] = {}
    for session_id, source_map in by_session.items():
        source_ids = list(source_map.keys())
        for start in range(0, len(source_ids), 200):
            batch = source_ids[start : start + 200]
            placeholders = ", ".join("?" for _ in batch)
            rows = connection.execute(
                f"""
                SELECT m.reply_to_source_message_id AS target_id, COUNT(*) AS total
                FROM messages AS m
                WHERE m.session_id = ? AND m.reply_to_source_message_id IN ({placeholders}) AND {where_sql}
                GROUP BY m.reply_to_source_message_id
                """,
                [session_id, *batch, *base_params],
            ).fetchall()
            for row in rows:
                total = int(row["total"])
                if total <= 0:
                    continue
                for internal_id in source_map.get(str(row["target_id"]), ()):
                    counts[internal_id] = total
    return counts
