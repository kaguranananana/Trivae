"""SQLite Canonical Read 的 SQL 常量、Authorizer、行投影与成员匹配辅助函数。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Literal

from trivae.data.ingestion.qq_forward import ForwardMessageTree, project_forward_tree
from trivae.data.storage.sqlite_forward import FORWARD_CONTENT_PREDICATE
from trivae.data.storage.sqlite_lexical_text import normalize_lexical_query_term
from trivae.retrieval.identity import (
    MemberCandidate,
    MemberMatch,
    MemberMatchField,
    MemberMatchKind,
    MemberSession,
)
from trivae.retrieval.sql import (
    SQLReadOnlyViolation,
    SQLSchemaViolation,
    SQLScopeViolation,
)
from trivae.retrieval.structured import (
    LexicalQuery,
    MessageProjection,
    RetrievalError,
    ScopeFilters,
)

# 只允许这些 canonical 列穿过 data/storage 到 Retrieval projection。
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

# 显式把 NULL seq 分到有 seq 之后；不能依赖 SQLite 的默认 NULL 排序。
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

# Agent-facing SQL 只暴露 canonical 的公共表和列；raw payload、导入诊断、source provenance
# 以及 lexical/semantic derived tables 继续留在内部 read boundary 之外。
PUBLIC_SQL_COLUMNS: dict[str, tuple[str, ...]] = {
    "chat_sessions": (
        "session_id",
        "platform",
        "external_chat_id",
        "name",
        "chat_type",
        "first_message_timestamp",
        "last_message_timestamp",
    ),
    "users": (
        "user_id",
        "platform",
        "platform_user_id",
        "platform_uin",
        "display_name",
        "nickname",
        "remark",
        "last_seen_timestamp",
    ),
    "memberships": (
        "session_id",
        "user_id",
        "display_name",
        "nickname",
        "group_card",
        "remark",
        "first_seen_timestamp",
        "last_seen_timestamp",
    ),
    "messages": (
        "internal_message_id",
        "session_id",
        "platform",
        "source_message_id",
        "seq",
        "timestamp",
        "message_type",
        "content_text",
        "sender_user_id",
        "sender_platform_id",
        "sender_uin",
        "sender_name",
        "reply_to_source_message_id",
        "recalled",
        "system",
    ),
}
PUBLIC_SQL_TABLES = tuple(PUBLIC_SQL_COLUMNS)


def _sql_literal_string(value: str) -> str:
    """将受信任的 scope 字符串转为只读 TEMP VIEW 常量字面量，拒绝 NUL 字节。"""

    if not isinstance(value, str) or "\x00" in value:
        raise RetrievalError("SQL scope literal must be a string without NUL bytes")
    return "'" + value.replace("'", "''") + "'"


def _sql_literal_int(value: int) -> str:
    """将受信任的整数时间边界转为只读 TEMP VIEW 常量字面量。"""

    if isinstance(value, bool) or not isinstance(value, int):
        raise RetrievalError("SQL scope timestamp must be an integer")
    return str(value)


def _sql_scope_clause(scope: ScopeFilters, alias: str) -> str:
    """为只读 TEMP VIEW 生成只含受信任常量谓词的 scope 子句，让 SQLite 直接复用主表索引。"""

    clauses: list[str] = []
    if scope.session_ids is not None:
        if not scope.session_ids:
            return "1 = 0"
        literals = ", ".join(_sql_literal_string(sid) for sid in scope.session_ids)
        clauses.append(f"{alias}.session_id IN ({literals})")
    if scope.start_timestamp is not None:
        clauses.append(f"{alias}.timestamp >= {_sql_literal_int(scope.start_timestamp)}")
    if scope.end_timestamp is not None:
        clauses.append(f"{alias}.timestamp < {_sql_literal_int(scope.end_timestamp)}")
    return " AND ".join(clauses) if clauses else "1 = 1"


def _membership_scope_clause(scope: ScopeFilters, alias: str) -> str:
    """按 Membership 的观察区间生成只读 TEMP VIEW 谓词，避免身份查询暴露越界群聊。"""

    clauses: list[str] = []
    if scope.session_ids is not None:
        if not scope.session_ids:
            return "1 = 0"
        literals = ", ".join(_sql_literal_string(sid) for sid in scope.session_ids)
        clauses.append(f"{alias}.session_id IN ({literals})")
    if scope.start_timestamp is not None:
        clauses.append(
            f"({alias}.last_seen_timestamp IS NULL OR {alias}.last_seen_timestamp >= {_sql_literal_int(scope.start_timestamp)})"
        )
    if scope.end_timestamp is not None:
        clauses.append(
            f"({alias}.first_seen_timestamp IS NULL OR {alias}.first_seen_timestamp < {_sql_literal_int(scope.end_timestamp)})"
        )
    return " AND ".join(clauses) if clauses else "1 = 1"


def _qualified_columns(table: str, alias: str) -> str:
    """只从静态 public column map 生成 SELECT 列表，不接受模型 SQL 片段。"""

    return ", ".join(f"{alias}.{column}" for column in PUBLIC_SQL_COLUMNS[table])


def _requires_scoped_materialization(scope: ScopeFilters) -> bool:
    """只有非全量 session/time scope 才需要建立隔离的 temporary public tables。"""

    return scope.session_ids is not None or scope.start_timestamp is not None or scope.end_timestamp is not None


def _unique_column_names(description: tuple[object, ...] | None) -> tuple[str, ...]:
    """为 JOIN 中重复列名建立稳定后缀，避免 dict 覆盖结果列。"""

    names: list[str] = []
    counts: dict[str, int] = {}
    for index, item in enumerate(description or ()):
        raw_name = item[0] if isinstance(item, tuple) and item else None
        base = str(raw_name) if isinstance(raw_name, str) and raw_name else f"column_{index + 1}"
        count = counts.get(base, 0) + 1
        counts[base] = count
        names.append(base if count == 1 else f"{base}_{count}")
    return tuple(names)


def _sql_scalar(value: object) -> bool | float | int | str | None:
    """将 SQLite scalar 投影为 Evidence/JSON 可承载的有限值。"""

    if value is None or isinstance(value, (bool, float, int, str)):
        return value
    # 当前 public canonical projection 没有 BLOB；不把未知二进制值偷偷转换成 Evidence 文本。
    raise SQLSchemaViolation(f"SQL returned unsupported value type: {type(value).__name__}")


def _sql_authorizer(
    action: int,
    first: str | None,
    second: str | None,
    database: str | None,
    source: str | None,
    state: dict[str, str],
    allow_main: bool,
    scoped_internal_views: dict[str, str] | None = None,
) -> int:
    """在 SQLite driver 层阻止写操作、内部表访问和 scoped data escape。"""

    write_actions = {
        sqlite3.SQLITE_ALTER_TABLE,
        sqlite3.SQLITE_ANALYZE,
        sqlite3.SQLITE_ATTACH,
        sqlite3.SQLITE_CREATE_INDEX,
        sqlite3.SQLITE_CREATE_TABLE,
        sqlite3.SQLITE_CREATE_TEMP_INDEX,
        sqlite3.SQLITE_CREATE_TEMP_TABLE,
        sqlite3.SQLITE_CREATE_TEMP_TRIGGER,
        sqlite3.SQLITE_CREATE_TEMP_VIEW,
        sqlite3.SQLITE_CREATE_TRIGGER,
        sqlite3.SQLITE_CREATE_VIEW,
        sqlite3.SQLITE_CREATE_VTABLE,
        sqlite3.SQLITE_DELETE,
        sqlite3.SQLITE_DETACH,
        sqlite3.SQLITE_DROP_INDEX,
        sqlite3.SQLITE_DROP_TABLE,
        sqlite3.SQLITE_DROP_TEMP_INDEX,
        sqlite3.SQLITE_DROP_TEMP_TABLE,
        sqlite3.SQLITE_DROP_TEMP_TRIGGER,
        sqlite3.SQLITE_DROP_TEMP_VIEW,
        sqlite3.SQLITE_DROP_TRIGGER,
        sqlite3.SQLITE_DROP_VIEW,
        sqlite3.SQLITE_DROP_VTABLE,
        sqlite3.SQLITE_INSERT,
        sqlite3.SQLITE_REINDEX,
        sqlite3.SQLITE_SAVEPOINT,
        sqlite3.SQLITE_TRANSACTION,
        sqlite3.SQLITE_UPDATE,
    }
    if action in write_actions:
        state["code"] = SQLReadOnlyViolation.error_code
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA:
        state["code"] = SQLSchemaViolation.error_code
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION:
        function_name = (second or first or "").lower()
        if function_name in {"eval", "load_extension", "writefile"} or function_name.startswith("pragma_"):
            state["code"] = SQLSchemaViolation.error_code
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    if action in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE}:
        return sqlite3.SQLITE_OK
    if action != sqlite3.SQLITE_READ:
        return sqlite3.SQLITE_OK

    table = first or ""
    column = second or ""
    internal_views = scoped_internal_views or {}
    # 内部作用域视图仅用于从公开 temp view 转发到 main，禁止模型直接按名读取，且仅允许其自身读取 main。
    if table in internal_views:
        base_table = internal_views[table]
        allowed_internal_columns = PUBLIC_SQL_COLUMNS[base_table]
        if column and column not in allowed_internal_columns:
            state["code"] = SQLSchemaViolation.error_code
            return sqlite3.SQLITE_DENY
        if database in {"temp", None} and (source or "").lower() in PUBLIC_SQL_TABLES:
            return sqlite3.SQLITE_OK
        state["code"] = SQLScopeViolation.error_code
        return sqlite3.SQLITE_DENY

    allowed_columns = PUBLIC_SQL_COLUMNS.get(table)
    # SQLite 用空列名表示 COUNT(*)/EXISTS 等只需要读取表行的操作；仍要求表本身 public。
    if allowed_columns is None or (column and column not in allowed_columns):
        state["code"] = SQLSchemaViolation.error_code
        return sqlite3.SQLITE_DENY
    # partial scope 下通过每连接随机不可预测命名的内部 temp view 承接 main 读取：
    # 顶层语句、子查询及与公开表同名的 CTE（SQLite 会把 CTE 名作为 source）均无法命中内部视图名，
    # 同时公开 temp view 展开后由内部视图名作为 source，保留大小写不敏感表名与主表索引下推。
    if database == "main" and not allow_main:
        if source in internal_views:
            return sqlite3.SQLITE_OK
        state["code"] = SQLScopeViolation.error_code
        return sqlite3.SQLITE_DENY
    if database not in {"main", "temp", None}:
        state["code"] = SQLScopeViolation.error_code
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _readonly_uri(database_path: Path) -> str:
    """使用 SQLite mode=ro，避免 Retrieval 意外创建/修改 canonical 文件。"""

    return f"{database_path.resolve().as_uri()}?mode=ro"


def _where_clause(scope: ScopeFilters, alias: str = "m") -> tuple[str, list[object]]:
    """集中生成 scope predicates；所有外部值都进入 parameter binding。"""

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
        # 复用 canonical ordering 的四元组做严格小于比较，保证同 timestamp/NULL seq 不重不漏。
        cursor_seq_present = 1 if before_cursor.seq is None else 0
        cursor_seq = before_cursor.seq if before_cursor.seq is not None else 0
        clauses.append(
            f"({alias}.timestamp, "
            f"CASE WHEN {alias}.seq IS NULL THEN 1 ELSE 0 END, "
            f"COALESCE({alias}.seq, 0), {alias}.internal_message_id) "
            "< (?, ?, ?, ?)"
        )
        parameters.extend(
            (
                before_cursor.timestamp,
                cursor_seq_present,
                cursor_seq,
                before_cursor.internal_message_id,
            )
        )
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
    """canonical root 是唯一事实来源；JSON 只在 storage 边界内参与子消息恢复。"""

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
    """把限定列转换为 retrieval-owned projection，不返回 sqlite3.Row 或 raw JSON。"""

    return _row_to_forward_tree(row).root


def _fts_match_expression(query: LexicalQuery, *, terms: tuple[str, ...] | None = None) -> str:
    """把关键词转换为 literal AND 查询，禁止用户输入改变 SQL 结构。

    每个 term 先经过与 rebuild 一致的 CJK bigram 归一化，再把归一化结果整体
    作为单个 quoted phrase：多个 bigram token 保序匹配等价于 Han run 子串
    命中；纯 ASCII term 归一化后不变，unicode61 exact 语义保持原样。
    """

    # FTS5 的 MATCH 文本仍作为参数绑定；双引号只用于 literal token 语义。
    return " AND ".join(
        f'"{normalize_lexical_query_term(term).replace(chr(34), chr(34) * 2)}"'
        for term in (query.terms if terms is None else terms)
    )


def _member_where_clause(scope: ScopeFilters) -> tuple[str, list[object]]:
    """生成 Membership scope predicates，不让模型输入改变 SQL 结构。"""

    clauses: list[str] = []
    parameters: list[object] = []
    if scope.session_ids is not None:
        placeholders = ", ".join("?" for _ in scope.session_ids)
        clauses.append(f"m.session_id IN ({placeholders})")
        parameters.extend(scope.session_ids)
    if scope.start_timestamp is not None:
        # Membership 的观察区间与查询范围有交集时，才把候选暴露给 Agent。
        clauses.append("(m.last_seen_timestamp IS NULL OR m.last_seen_timestamp >= ?)")
        parameters.append(scope.start_timestamp)
    if scope.end_timestamp is not None:
        clauses.append("(m.first_seen_timestamp IS NULL OR m.first_seen_timestamp < ?)")
        parameters.append(scope.end_timestamp)
    return (" AND ".join(clauses) if clauses else "1 = 1"), parameters


def _escape_like(value: str) -> str:
    """把身份查询中的通配符当作普通字符，避免模型改变 LIKE 语义。"""

    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _member_match_clause(query: str) -> tuple[str, list[object]]:
    """在稳定 UserIdentity 与局部 Membership 字段上执行 exact/contains 候选筛选。"""

    fields = (
        "u.platform_user_id",
        "u.platform_uin",
        "u.display_name",
        "u.nickname",
        "u.remark",
        "m.display_name",
        "m.nickname",
        "m.group_card",
        "m.remark",
    )
    escaped = _escape_like(query)
    clauses: list[str] = []
    parameters: list[object] = []
    for field in fields:
        # exact 命中优先由 Python 侧排序，SQL 同时保留 contains 以支持局部昵称查询。
        clauses.append(
            f"(lower(COALESCE({field}, '')) = lower(?) "
            f"OR lower(COALESCE({field}, '')) LIKE lower(?) ESCAPE '\\')"
        )
        parameters.extend((query, f"%{escaped}%"))
    return " OR ".join(clauses), parameters


def _member_match(value: object, query: str) -> tuple[MemberMatchKind, str] | None:
    """计算单个显示字段的 exact/partial 匹配种类。"""

    if not isinstance(value, str) or not value:
        return None
    normalized_value = value.casefold()
    normalized_query = query.casefold()
    if normalized_value == normalized_query:
        return "exact", value
    if normalized_query in normalized_value:
        return "partial", value
    return None


def _member_candidates_from_rows(
    rows: list[sqlite3.Row],
    query: str,
) -> tuple[MemberCandidate, ...]:
    """将多条 session membership row 合并成稳定 UserIdentity 候选。"""

    candidates: dict[str, dict[str, object]] = {}
    field_specs: tuple[tuple[MemberMatchField, Literal["user", "membership"], str], ...] = (
        ("platform_user_id", "user", "platform_user_id"),
        ("platform_uin", "user", "platform_uin"),
        ("display_name", "user", "user_display_name"),
        ("nickname", "user", "user_nickname"),
        ("remark", "user", "user_remark"),
        ("display_name", "membership", "membership_display_name"),
        ("nickname", "membership", "membership_nickname"),
        ("group_card", "membership", "group_card"),
        ("remark", "membership", "membership_remark"),
    )
    for row in rows:
        user_id = str(row["user_id"])
        state = candidates.setdefault(
            user_id,
            {
                "user_id": user_id,
                "platform": str(row["platform"]),
                "platform_user_id": str(row["platform_user_id"]),
                "platform_uin": row["platform_uin"],
                "display_name": row["user_display_name"],
                "nickname": row["user_nickname"],
                "remark": row["user_remark"],
                "memberships": [],
                "matches": [],
            },
        )
        memberships = state["memberships"]
        if not isinstance(memberships, list):
            raise RetrievalError("Member candidate membership projection is invalid")
        memberships.append(
            MemberSession(
                session_id=str(row["session_id"]),
                session_display=str(row["session_display"] or ""),
                display_name=row["membership_display_name"],
                nickname=row["membership_nickname"],
                group_card=row["group_card"],
                remark=row["membership_remark"],
                first_seen_timestamp=(
                    None if row["first_seen_timestamp"] is None else int(row["first_seen_timestamp"])
                ),
                last_seen_timestamp=(
                    None if row["last_seen_timestamp"] is None else int(row["last_seen_timestamp"])
                ),
            )
        )
        matches = state["matches"]
        if not isinstance(matches, list):
            raise RetrievalError("Member candidate match projection is invalid")
        for field, owner, column in field_specs:
            matched = _member_match(row[column], query)
            if matched is None:
                continue
            kind, value = matched
            match = MemberMatch(field=field, owner=owner, kind=kind, value=value)
            if not any(
                existing.field == match.field
                and existing.owner == match.owner
                and existing.kind == match.kind
                and existing.value == match.value
                for existing in matches
            ):
                matches.append(match)

    output: list[MemberCandidate] = []
    for state in candidates.values():
        memberships = state["memberships"]
        matches = state["matches"]
        if not isinstance(memberships, list) or not isinstance(matches, list):
            raise RetrievalError("Member candidate projection cannot be materialized")
        output.append(
            MemberCandidate(
                user_id=str(state["user_id"]),
                platform=str(state["platform"]),
                platform_user_id=str(state["platform_user_id"]),
                platform_uin=state["platform_uin"] if isinstance(state["platform_uin"], str) else None,
                display_name=state["display_name"] if isinstance(state["display_name"], str) else None,
                nickname=state["nickname"] if isinstance(state["nickname"], str) else None,
                remark=state["remark"] if isinstance(state["remark"], str) else None,
                memberships=tuple(memberships),
                matches=tuple(matches),
            )
        )
    return tuple(output)
