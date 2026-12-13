"""在同一快照内处理 sqlite-vec 按物理顺序截断的并列候选。"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence

from trivae.data.storage.sqlite_pragmas import read_snapshot

_COLUMNS = """c.chunk_id, c.parent_id, c.session_id, c.parent_start_message_id, c.parent_end_message_id,
              c.start_message_id, c.end_message_id, c.start_timestamp, c.end_timestamp,
              c.message_count, c.effective_chars"""
_VEC0_MAX_K = 4096


def ranked_vector_rows(
    connection: sqlite3.Connection, table: str, vector: bytes, limit: int, *,
    session_ids: Sequence[str] | None, start_timestamp: int | None, end_timestamp: int | None,
) -> list[sqlite3.Row]:
    """先限制群与时间，再按距离和稳定 chunk ID 选 Top-K。"""

    clauses = []
    params: list[object] = []
    if session_ids is not None:
        if not session_ids:
            return []
        clauses.append(f"session_id IN ({', '.join('?' for _ in session_ids)})")
        params.extend(session_ids)
    if start_timestamp is not None:
        clauses.append("end_timestamp >= ?")
        params.append(start_timestamp)
    if end_timestamp is not None:
        clauses.append("start_timestamp < ?")
        params.append(end_timestamp)
    scope = " AND ".join(clauses)
    restriction = f"AND v.vector_id IN (SELECT vector_id FROM semantic_chunks WHERE {scope})" if scope else ""
    with read_snapshot(connection):
        # 多取少量候选吸收小规模并列。只有末名仍与第 K 名并列且池已满时才可能遗漏更小的 chunk ID。
        k = min(limit + 8, _VEC0_MAX_K)
        rows = connection.execute(
            f"""SELECT {_COLUMNS}, v.distance FROM {table} v
                JOIN semantic_chunks c ON c.vector_id = v.vector_id
                WHERE v.embedding MATCH ? AND v.k = ? {restriction}
                ORDER BY v.distance NULLS LAST, c.chunk_id""",
            (vector, k, *params),
        ).fetchall()
        if len(rows) < k or (
            limit < k and rows[-1]["distance"] is not None and rows[limit - 1]["distance"] != rows[-1]["distance"]
        ):
            return rows[:limit]
        # vec0 已在 SQL ORDER BY 前截断。仅这个边界需要在同一范围用相同的 cosine 函数完整排序。
        return connection.execute(
            f"""SELECT {_COLUMNS}, vec_distance_cosine(v.embedding, ?) AS distance
                FROM {table} v JOIN semantic_chunks c ON c.vector_id = v.vector_id
                WHERE {scope or '1'} ORDER BY distance NULLS LAST, c.chunk_id LIMIT ?""",
            (vector, *params, limit),
        ).fetchall()
