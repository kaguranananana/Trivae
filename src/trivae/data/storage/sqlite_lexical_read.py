"""SQLite FTS5 词法索引就绪校验与命中查询。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

from trivae.data.ingestion.qq_forward import FORWARD_PROJECTION_VERSION
from trivae.data.storage.sqlite_lexical_text import (
    FTS_TOKENIZER_STRATEGY_ID,
    is_single_han_term,
)
from trivae.data.storage.sqlite_read_helpers import _fts_match_expression, _where_clause
from trivae.retrieval.structured import (
    LexicalIndexError,
    LexicalQuery,
    MessageHit,
    MessageProjection,
    RetrievalError,
)


def ensure_lexical_ready(
    connection: sqlite3.Connection,
    *,
    get_canonical_revision: Callable[[], int],
) -> None:
    """显式区分 index 缺失、stale 与 canonical data 问题，不做 LIKE 降级。"""

    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'messages_fts'"
    ).fetchone()
    if table is None:
        raise LexicalIndexError("messages_fts is unavailable; rebuild the derived index first")

    # rebuild 归一化 strategy 必须与 read 侧完全一致；不一致说明索引是旧策略
    # 产物（例如未做 CJK bigram 的 unicode61 原文索引），必须显式要求 rebuild。
    meta_table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'trivae_derived_meta'"
    ).fetchone()
    if meta_table is None:
        raise LexicalIndexError(
            "messages_fts tokenizer strategy is unrecorded; rebuild the derived index"
        )
    strategy_row = connection.execute(
        "SELECT value FROM trivae_derived_meta WHERE key = 'lexical_tokenizer_strategy'"
    ).fetchone()
    if strategy_row is None or strategy_row["value"] != FTS_TOKENIZER_STRATEGY_ID:
        observed = None if strategy_row is None else str(strategy_row["value"])
        raise LexicalIndexError(
            "messages_fts tokenizer strategy is stale; rebuild the derived index"
            f" (expected {FTS_TOKENIZER_STRATEGY_ID}, found {observed})"
        )

    # 策略版本承诺单字索引存在；缺失时显式要求重建，不能静默返回假零条。
    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'messages_han_fts'"
    ).fetchone() is None:
        raise LexicalIndexError("Han unigram index is unavailable; rebuild the derived index")

    metadata = {
        str(row["key"]): str(row["value"])
        for row in connection.execute(
            "SELECT key, value FROM trivae_derived_meta WHERE key LIKE 'lexical_%'"
        ).fetchall()
    }
    if metadata.get("lexical_forward_projection") != FORWARD_PROJECTION_VERSION:
        raise LexicalIndexError("messages_fts forward projection is stale; rebuild the derived index")
    projection_table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'forwarded_messages'"
    ).fetchone()
    if projection_table is None:
        raise LexicalIndexError("Forward occurrence projection is unavailable; rebuild the derived index")
    if metadata.get("lexical_canonical_revision") != str(get_canonical_revision()):
        raise LexicalIndexError("messages_fts canonical revision is stale; rebuild the derived index")
    fts_count_row = connection.execute("SELECT COUNT(*) AS total FROM messages_fts").fetchone()
    canonical_count_row = connection.execute("SELECT COUNT(*) AS total FROM messages").fetchone()
    forward_count_row = connection.execute("SELECT COUNT(*) AS total FROM forwarded_messages").fetchone()
    if fts_count_row is None or canonical_count_row is None or forward_count_row is None:
        raise RetrievalError("Lexical readiness check returned no scalar row")
    canonical_count = int(canonical_count_row["total"])
    forward_count = int(forward_count_row["total"])
    if (
        metadata.get("lexical_canonical_count") != str(canonical_count)
        or metadata.get("lexical_forwarded_count") != str(forward_count)
        or int(fts_count_row["total"]) != canonical_count + forward_count
    ):
        raise LexicalIndexError("messages_fts is stale; rebuild the derived index")


def lexical_match_union(query: LexicalQuery, *, scored: bool) -> tuple[str, list[object]]:
    """按查询形态选择主索引；普通/转发共用既有Scope SQL与事实恢复。"""

    # 每个独立单字 term 都在既有 Han 索引匹配；其他词仍使用原短语及 BM25。
    han_terms = tuple(term for term in query.terms if is_single_han_term(term))
    regular_terms = tuple(term for term in query.terms if not is_single_han_term(term))
    index_table = "messages_fts" if regular_terms else "messages_han_fts"
    match = _fts_match_expression(query, terms=regular_terms or han_terms)
    han_filter = ""
    match_parameters: list[object] = [match]
    if regular_terms and han_terms:
        # 先按常规词排序，再用同一消息身份求交；不在零命中后补查或改变其他词的排序。
        han_filter = (
            "AND f.internal_message_id IN (SELECT internal_message_id FROM messages_han_fts "
            "WHERE messages_han_fts MATCH ?)"
        )
        match_parameters.append(_fts_match_expression(query, terms=han_terms))
    where_sql, parameters = _where_clause(query)
    columns = "m.internal_message_id AS internal_message_id, m.session_id AS session_id"
    if scored:
        columns += (
            ", m.timestamp, CASE WHEN m.seq IS NULL THEN 1 ELSE 0 END AS missing_seq, "
            f"COALESCE(m.seq, 0) AS order_seq, bm25({index_table}) AS lexical_score"
        )
    branches = []
    for table in ("messages", "forwarded_messages"):
        # 表名来自内部固定枚举；query、scope 和 ID 始终使用参数绑定。
        branches.append(
            f"""
            SELECT {columns}
            FROM {index_table} AS f
            INNER JOIN {table} AS m
              ON m.internal_message_id = f.internal_message_id AND m.session_id = f.session_id
            WHERE {index_table} MATCH ? {han_filter} AND {where_sql}
            """
        )
    bound = [*match_parameters, *parameters]
    return " UNION ALL ".join(branches), [*bound, *bound]


def count_lexical_hits(
    connection: sqlite3.Connection,
    query: LexicalQuery,
    *,
    get_canonical_revision: Callable[[], int],
) -> int:
    """统计普通消息与各转发位置的命中，重复转发不会被正文或 source ID 合并。"""

    ensure_lexical_ready(connection, get_canonical_revision=get_canonical_revision)
    union_sql, parameters = lexical_match_union(query, scored=False)
    row = connection.execute(f"SELECT COUNT(*) AS total FROM ({union_sql})", parameters).fetchone()
    if row is None:
        raise RetrievalError("Lexical count returned no scalar row")
    return int(row["total"])


def read_lexical_hits(
    connection: sqlite3.Connection,
    query: LexicalQuery,
    *,
    get_canonical_revision: Callable[[], int],
    read_message_by_id: Callable[[str], MessageProjection | None],
) -> tuple[MessageHit, ...]:
    """FTS 只提供候选 ID/score，所有证据正文重新从 canonical root JSON 恢复。"""

    ensure_lexical_ready(connection, get_canonical_revision=get_canonical_revision)
    union_sql, parameters = lexical_match_union(query, scored=True)
    rows = connection.execute(
        f"""
        {union_sql}
        ORDER BY lexical_score ASC, timestamp ASC, missing_seq ASC, order_seq ASC, internal_message_id ASC
        LIMIT ?
        """,
        [*parameters, query.limit],
    ).fetchall()
    hits: list[MessageHit] = []
    for row in rows:
        message = read_message_by_id(str(row["internal_message_id"]))
        if message is None or message.session_id != row["session_id"]:
            raise LexicalIndexError("Lexical candidate cannot be recovered from its canonical source")
        hits.append(
            MessageHit(
                message=message,
                matched_terms=query.terms,
                score=float(row["lexical_score"]),
                score_type="fts5_bm25",
            )
        )
    return tuple(hits)
