"""SQLite FTS5 词法索引就绪校验与命中查询。"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable, Sequence
from dataclasses import replace
from itertools import zip_longest

from trivae.data.ingestion.qq_forward import FORWARD_PROJECTION_VERSION, split_forward_message_id
from trivae.data.storage.sqlite_lexical_text import (
    FTS_TOKENIZER_STRATEGY_ID,
    is_single_han_term,
)
from trivae.data.storage.sqlite_pragmas import read_snapshot as _read_snapshot
from trivae.data.storage.sqlite_read_helpers import (
    PROJECTION_COLUMNS,
    _fts_match_expression,
    _row_to_forward_tree,
    _where_clause,
)
from trivae.retrieval.structured import (
    LexicalIndexError,
    LexicalQuery,
    MessageHit,
    MessageProjection,
    RetrievalError,
    ScopeFilters,
)

LexicalReadyCacheEntry = tuple[int, int, tuple[object, ...]]

_REQUIRED_LEXICAL_TABLES = frozenset({
    "messages_fts",
    "messages_han_fts",
    "forwarded_messages",
    "trivae_derived_meta",
})


def _connection_data_version(connection: sqlite3.Connection) -> int:
    row = connection.execute("PRAGMA data_version").fetchone()
    return 0 if row is None else int(row[0])


def _connection_schema_version(connection: sqlite3.Connection) -> int:
    row = connection.execute("PRAGMA schema_version").fetchone()
    return 0 if row is None else int(row[0])


def _lexical_ready_fingerprint(
    connection: sqlite3.Connection,
    get_canonical_revision: Callable[[], int],
    *,
    schema_version: int,
) -> tuple[object, ...] | None:
    """用 O(1) schema_version 与元数据指纹验证派生词法索引未变，避免 trace/会话写入触发全表 COUNT(*)。"""

    tables = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('messages_fts', 'messages_han_fts', 'forwarded_messages', 'trivae_derived_meta')"
        ).fetchall()
    }
    if tables != _REQUIRED_LEXICAL_TABLES:
        return None
    metadata = {
        str(row["key"]): str(row["value"])
        for row in connection.execute(
            "SELECT key, value FROM trivae_derived_meta "
            "WHERE key LIKE 'lexical_%' OR key IN ('canonical_message_count', 'canonical_message_count_revision')"
        ).fetchall()
    }
    try:
        canonical_revision = get_canonical_revision()
    except RetrievalError:
        return None
    return (
        schema_version,
        canonical_revision,
        metadata.get("lexical_tokenizer_strategy"),
        metadata.get("lexical_forward_projection"),
        metadata.get("lexical_canonical_revision"),
        metadata.get("lexical_canonical_count"),
        metadata.get("lexical_forwarded_count"),
        metadata.get("canonical_message_count"),
        metadata.get("canonical_message_count_revision"),
    )


def _is_verified_incremental_advance(
    cached_fp: tuple[object, ...],
    current_fp: tuple[object, ...],
) -> bool:
    """同 schema 下若词法水位与触发器计数同步单调推进，免重跑三表全量 COUNT(*)。"""

    if len(cached_fp) < 9 or len(current_fp) < 9:
        return False
    cached_schema, cached_rev, cached_strategy, cached_proj, _, _, cached_fwd, _, _ = cached_fp[:9]
    (
        cur_schema,
        cur_rev,
        cur_strategy,
        cur_proj,
        cur_lex_rev,
        cur_lex_count,
        cur_fwd,
        cur_msg_count,
        cur_msg_count_rev,
    ) = current_fp[:9]
    if not isinstance(cached_rev, int) or not isinstance(cur_rev, int):
        return False
    if not (
        isinstance(cached_fwd, str)
        and cached_fwd.isdigit()
        and isinstance(cur_fwd, str)
        and cur_fwd.isdigit()
        and int(cur_fwd) >= int(cached_fwd)
    ):
        return False
    return (
        cur_schema == cached_schema
        and cur_strategy == cached_strategy
        and cur_proj == cached_proj
        and cur_rev >= cached_rev
        and cur_lex_rev == str(cur_rev)
        and cur_msg_count_rev == str(cur_rev)
        and cur_msg_count is not None
        and cur_lex_count == cur_msg_count
    )


def _count_fts_rows(connection: sqlite3.Connection) -> int:
    """读取 FTS5 shadow docsize 表计数（避免虚拟表全量解包正文），缺失时回退虚拟表计数。"""

    try:
        row = connection.execute("SELECT COUNT(*) AS total FROM messages_fts_docsize").fetchone()
    except sqlite3.OperationalError:
        row = connection.execute("SELECT COUNT(*) AS total FROM messages_fts").fetchone()
    if row is None:
        raise RetrievalError("Lexical readiness check returned no scalar row")
    return int(row["total"])


def ensure_lexical_ready(
    connection: sqlite3.Connection,
    *,
    get_canonical_revision: Callable[[], int],
    ready_cache: list[LexicalReadyCacheEntry | None] | None = None,
    shared_fingerprint: list[tuple[object, ...] | None] | None = None,
    shared_lock: threading.Lock | None = None,
) -> None:
    """显式区分 index 缺失、stale 与 canonical data 问题，不做 LIKE 降级。"""

    data_version = _connection_data_version(connection) if ready_cache is not None else 0
    total_changes = connection.total_changes if ready_cache is not None else 0
    schema_version = _connection_schema_version(connection) if ready_cache is not None else 0
    if ready_cache is not None and ready_cache[0] is not None:
        cached_dv, cached_changes, cached_fp = ready_cache[0]
        if cached_changes == total_changes:
            if cached_dv == data_version:
                try:
                    if get_canonical_revision() == cached_fp[1]:
                        return
                except RetrievalError:
                    pass
            else:
                current_fp = _lexical_ready_fingerprint(
                    connection, get_canonical_revision, schema_version=schema_version
                )
                if current_fp is not None and (
                    current_fp == cached_fp or _is_verified_incremental_advance(cached_fp, current_fp)
                ):
                    ready_cache[0] = (data_version, total_changes, current_fp)
                    if shared_fingerprint is not None and shared_lock is not None:
                        with shared_lock:
                            shared_fingerprint[0] = current_fp
                    return
    elif shared_fingerprint is not None and shared_lock is not None:
        with shared_lock:
            shared_fp = shared_fingerprint[0]
        if shared_fp is not None:
            current_fp = _lexical_ready_fingerprint(
                connection, get_canonical_revision, schema_version=schema_version
            )
            if current_fp is not None and (
                current_fp == shared_fp or _is_verified_incremental_advance(shared_fp, current_fp)
            ):
                if ready_cache is not None:
                    ready_cache[0] = (data_version, total_changes, current_fp)
                with shared_lock:
                    shared_fingerprint[0] = current_fp
                return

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
            "SELECT key, value FROM trivae_derived_meta "
            "WHERE key LIKE 'lexical_%' OR key IN ('canonical_message_count', 'canonical_message_count_revision')"
        ).fetchall()
    }
    if metadata.get("lexical_forward_projection") != FORWARD_PROJECTION_VERSION:
        raise LexicalIndexError("messages_fts forward projection is stale; rebuild the derived index")
    projection_table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'forwarded_messages'"
    ).fetchone()
    if projection_table is None:
        raise LexicalIndexError("Forward occurrence projection is unavailable; rebuild the derived index")
    canonical_revision = get_canonical_revision()
    if metadata.get("lexical_canonical_revision") != str(canonical_revision):
        raise LexicalIndexError("messages_fts canonical revision is stale; rebuild the derived index")

    fts_total = _count_fts_rows(connection)
    meta_msg_count = metadata.get("canonical_message_count")
    if (
        metadata.get("canonical_message_count_revision") == str(canonical_revision)
        and meta_msg_count is not None
        and meta_msg_count.isdigit()
    ):
        canonical_count = int(meta_msg_count)
    else:
        canonical_count_row = connection.execute("SELECT COUNT(*) AS total FROM messages").fetchone()
        if canonical_count_row is None:
            raise RetrievalError("Lexical readiness check returned no scalar row")
        canonical_count = int(canonical_count_row["total"])
    forward_count_row = connection.execute("SELECT COUNT(*) AS total FROM forwarded_messages").fetchone()
    if forward_count_row is None:
        raise RetrievalError("Lexical readiness check returned no scalar row")
    forward_count = int(forward_count_row["total"])
    if (
        metadata.get("lexical_canonical_count") != str(canonical_count)
        or metadata.get("lexical_forwarded_count") != str(forward_count)
        or fts_total != canonical_count + forward_count
    ):
        raise LexicalIndexError("messages_fts is stale; rebuild the derived index")

    fingerprint: tuple[object, ...] = (
        schema_version,
        canonical_revision,
        metadata.get("lexical_tokenizer_strategy"),
        metadata.get("lexical_forward_projection"),
        metadata.get("lexical_canonical_revision"),
        metadata.get("lexical_canonical_count"),
        metadata.get("lexical_forwarded_count"),
        metadata.get("canonical_message_count"),
        metadata.get("canonical_message_count_revision"),
    )
    if ready_cache is not None:
        # 校验期间若并发写推高了 data_version，记 -1 强制下次走 O(1) 指纹复核而不重跑全表扫描。
        cached_dv = data_version if _connection_data_version(connection) == data_version else -1
        ready_cache[0] = (cached_dv, total_changes, fingerprint)
    if shared_fingerprint is not None and shared_lock is not None:
        with shared_lock:
            shared_fingerprint[0] = fingerprint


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


def _searches(query: LexicalQuery) -> tuple[LexicalQuery, ...]:
    extra = query.discussion.extra_keywords if query.discussion else ()
    return (query, *(replace(query, keyword=word, discussion=None) for word in extra))


def count_lexical_hits(
    connection: sqlite3.Connection,
    query: LexicalQuery,
    *,
    get_canonical_revision: Callable[[], int],
    ready_cache: list[LexicalReadyCacheEntry | None] | None = None,
    shared_fingerprint: list[tuple[object, ...] | None] | None = None,
    shared_lock: threading.Lock | None = None,
) -> int:
    """统计普通消息与各转发位置的命中，重复转发不会被正文或 source ID 合并。"""

    with _read_snapshot(connection):
        ensure_lexical_ready(
            connection,
            get_canonical_revision=get_canonical_revision,
            ready_cache=ready_cache,
            shared_fingerprint=shared_fingerprint,
            shared_lock=shared_lock,
        )
        parts = [lexical_match_union(q, scored=False) for q in _searches(query)]
        union_sql = " UNION ".join(f"SELECT * FROM ({sql})" for sql, _ in parts)
        parameters = [value for _, values in parts for value in values]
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
    ready_cache: list[LexicalReadyCacheEntry | None] | None = None,
    shared_fingerprint: list[tuple[object, ...] | None] | None = None,
    shared_lock: threading.Lock | None = None,
) -> tuple[MessageHit, ...]:
    """FTS 只提供候选 ID/score，所有证据正文重新从 canonical root JSON 恢复。"""

    with _read_snapshot(connection):
        ensure_lexical_ready(
            connection,
            get_canonical_revision=get_canonical_revision,
            ready_cache=ready_cache,
            shared_fingerprint=shared_fingerprint,
            shared_lock=shared_lock,
        )
        searches = _searches(query)
        batches = []
        for search in searches:
            sql, params = lexical_match_union(search, scored=True)
            batches.append(connection.execute(
                sql + " ORDER BY lexical_score ASC, timestamp ASC, missing_seq ASC, order_seq ASC, internal_message_id ASC LIMIT ?",
                [*params, search.limit],
            ).fetchall())
        # BM25 分数不能跨查询直接比较。按各路名次轮流取，水合前去重并应用同一个 limit。
        rows: list[sqlite3.Row] = []
        matched: dict[str, tuple[str, ...]] = {}
        for group in zip_longest(*batches):
            for search, candidate in zip(searches, group, strict=True):
                if candidate is None or (mid := str(candidate["internal_message_id"])) in matched:
                    continue
                rows.append(candidate)
                matched[mid] = search.terms
                if len(rows) == query.limit:
                    break
            if len(rows) == query.limit:
                break
        hits: list[MessageHit] = []
        # 批量水合普通消息（每批 400 条），消除高达 1,000–2,000 次 N+1 单行 SELECT。
        ordinary_ids = [
            str(row["internal_message_id"])
            for row in rows
            if split_forward_message_id(str(row["internal_message_id"])) is None
        ]
        hydrated: dict[str, MessageProjection] = {}
        for start in range(0, len(ordinary_ids), 400):
            batch = ordinary_ids[start : start + 400]
            placeholders = ", ".join("?" for _ in batch)
            batch_rows = connection.execute(
                f"""
                SELECT {PROJECTION_COLUMNS}
                FROM messages AS m
                INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
                WHERE m.internal_message_id IN ({placeholders})
                """,
                batch,
            ).fetchall()
            for b_row in batch_rows:
                tree = _row_to_forward_tree(b_row)
                hydrated[tree.root.internal_message_id] = tree.root
        for row in rows:
            mid = str(row["internal_message_id"])
            message = hydrated.get(mid) if mid in hydrated else read_message_by_id(mid)
            if message is None or message.session_id != row["session_id"]:
                raise LexicalIndexError("Lexical candidate cannot be recovered from its canonical source")
            hits.append(
                MessageHit(
                    message=message,
                    matched_terms=matched[mid],
                    score=float(row["lexical_score"]),
                    score_type="fts5_bm25",
                )
            )
        return tuple(hits)


def count_direct_replies_for_messages(
    connection: sqlite3.Connection,
    messages: Sequence[MessageProjection],
    scope: ScopeFilters,
) -> dict[str, int]:
    """用已有覆盖索引 idx_messages_session_reply 批量统计原生消息的直接回复数。"""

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
