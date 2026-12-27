from __future__ import annotations

import secrets
import sqlite3
from collections.abc import Callable
from pathlib import Path
from time import perf_counter

from trivae.data.storage.sqlite_pragmas import _readonly_uri, configure_sqlite_connection
from trivae.retrieval.sql import (
    SchemaColumn,
    SchemaForeignKey,
    SchemaResult,
    SchemaTable,
    SQLExecutionTimeout,
    SQLMalformedError,
    SQLQuery,
    SQLQueryResult,
    SQLReadOnlyViolation,
    SQLSchemaViolation,
    SQLScopeViolation,
    StructuredSQLError,
)
from trivae.retrieval.structured import Coverage, RetrievalError, RetrievalMetadata, ScopeFilters

PUBLIC_SQL_COLUMNS: dict[str, tuple[str, ...]] = {
    "chat_sessions": (
        "session_id", "platform", "external_chat_id", "name", "chat_type",
        "first_message_timestamp", "last_message_timestamp",
    ),
    "users": (
        "user_id", "platform", "platform_user_id", "platform_uin",
        "display_name", "nickname", "remark", "last_seen_timestamp",
    ),
    "memberships": (
        "session_id", "user_id", "display_name", "nickname",
        "group_card", "remark", "first_seen_timestamp", "last_seen_timestamp",
    ),
    "messages": (
        "internal_message_id", "session_id", "platform", "source_message_id", "seq", "timestamp",
        "message_type", "content_text", "sender_user_id", "sender_platform_id", "sender_uin",
        "sender_name", "reply_to_source_message_id", "recalled", "system",
    ),
}
PUBLIC_SQL_TABLES = tuple(PUBLIC_SQL_COLUMNS)

_WRITE_ACTIONS = frozenset({
    sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_ANALYZE, sqlite3.SQLITE_ATTACH,
    sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_CREATE_TEMP_INDEX,
    sqlite3.SQLITE_CREATE_TEMP_TABLE, sqlite3.SQLITE_CREATE_TEMP_TRIGGER, sqlite3.SQLITE_CREATE_TEMP_VIEW,
    sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_CREATE_VIEW, sqlite3.SQLITE_CREATE_VTABLE,
    sqlite3.SQLITE_DELETE, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_DROP_TABLE,
    sqlite3.SQLITE_DROP_TEMP_INDEX, sqlite3.SQLITE_DROP_TEMP_TABLE, sqlite3.SQLITE_DROP_TEMP_TRIGGER,
    sqlite3.SQLITE_DROP_TEMP_VIEW, sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_DROP_VIEW,
    sqlite3.SQLITE_DROP_VTABLE, sqlite3.SQLITE_INSERT, sqlite3.SQLITE_REINDEX,
    sqlite3.SQLITE_SAVEPOINT, sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_UPDATE,
})


def _sql_literal_string(value: str) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise RetrievalError("SQL scope literal must be a string without NUL bytes")
    return "'" + value.replace("'", "''") + "'"


def _sql_literal_int(value: int) -> str:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RetrievalError("SQL scope timestamp must be an integer")
    return str(value)


def _sql_scope_clause(scope: ScopeFilters, alias: str) -> str:
    clauses: list[str] = []
    if scope.session_ids is not None:
        if not scope.session_ids:
            return "1 = 0"
        clauses.append(f"{alias}.session_id IN ({', '.join(_sql_literal_string(s) for s in scope.session_ids)})")
    if scope.start_timestamp is not None:
        clauses.append(f"{alias}.timestamp >= {_sql_literal_int(scope.start_timestamp)}")
    if scope.end_timestamp is not None:
        clauses.append(f"{alias}.timestamp < {_sql_literal_int(scope.end_timestamp)}")
    return " AND ".join(clauses) if clauses else "1 = 1"


def _membership_scope_clause(scope: ScopeFilters, alias: str) -> str:
    clauses: list[str] = []
    if scope.session_ids is not None:
        if not scope.session_ids:
            return "1 = 0"
        clauses.append(f"{alias}.session_id IN ({', '.join(_sql_literal_string(s) for s in scope.session_ids)})")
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
    return ", ".join(f"{alias}.{col}" for col in PUBLIC_SQL_COLUMNS[table])


def _requires_scoped_materialization(scope: ScopeFilters) -> bool:
    return scope.session_ids is not None or scope.start_timestamp is not None or scope.end_timestamp is not None


def _unique_column_names(description: tuple[object, ...] | None) -> tuple[str, ...]:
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
    if value is None or isinstance(value, (bool, float, int, str)):
        return value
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
    if action in _WRITE_ACTIONS:
        state["code"] = SQLReadOnlyViolation.error_code
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA:
        state["code"] = SQLSchemaViolation.error_code
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION:
        fn = (second or first or "").lower()
        if fn in {"eval", "load_extension", "writefile"} or fn.startswith("pragma_"):
            state["code"] = SQLSchemaViolation.error_code
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    if action in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE} or action != sqlite3.SQLITE_READ:
        return sqlite3.SQLITE_OK

    table, column = first or "", second or ""
    internal_views = scoped_internal_views or {}
    if table in internal_views:
        allowed_internal = PUBLIC_SQL_COLUMNS[internal_views[table]]
        if column and column not in allowed_internal:
            state["code"] = SQLSchemaViolation.error_code
            return sqlite3.SQLITE_DENY
        if database in {"temp", None} and (source or "").lower() in PUBLIC_SQL_TABLES:
            return sqlite3.SQLITE_OK
        state["code"] = SQLScopeViolation.error_code
        return sqlite3.SQLITE_DENY

    allowed_columns = PUBLIC_SQL_COLUMNS.get(table)
    if allowed_columns is None or (column and column not in allowed_columns):
        state["code"] = SQLSchemaViolation.error_code
        return sqlite3.SQLITE_DENY
    if database == "main" and not allow_main:
        if source in internal_views:
            return sqlite3.SQLITE_OK
        state["code"] = SQLScopeViolation.error_code
        return sqlite3.SQLITE_DENY
    if database not in {"main", "temp", None}:
        state["code"] = SQLScopeViolation.error_code
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def read_public_schema(
    connection: sqlite3.Connection,
    *,
    clock: Callable[[], float] = perf_counter,
) -> SchemaResult:
    started = clock()
    tables: list[SchemaTable] = []
    for table_name in PUBLIC_SQL_TABLES:
        table_info = connection.execute(f'PRAGMA table_info("{table_name}")').fetchall()
        if not table_info:
            raise RetrievalError(f"public SQL table is missing: {table_name}")
        allowed = set(PUBLIC_SQL_COLUMNS[table_name])
        columns = tuple(
            SchemaColumn(
                name=str(row["name"]), data_type=str(row["type"] or ""),
                nullable=not bool(row["notnull"]), primary_key=bool(row["pk"]),
                default_value=None if row["dflt_value"] is None else str(row["dflt_value"]),
            )
            for row in table_info if str(row["name"]) in allowed
        )
        foreign_keys = tuple(
            SchemaForeignKey(column=str(row["from"]), referenced_table=str(row["table"]), referenced_column=str(row["to"]))
            for row in connection.execute(f'PRAGMA foreign_key_list("{table_name}")').fetchall()
            if str(row["from"]) in allowed and str(row["table"]) in PUBLIC_SQL_COLUMNS
        )
        tables.append(SchemaTable(table_name, columns, foreign_keys))
    return SchemaResult(
        strategy="schema", tables=tuple(tables),
        coverage=Coverage(status="complete", basis="canonical_physical_schema_public_projection"),
        partial=False, truncated=False,
        metadata=RetrievalMetadata(
            filters={"tables": PUBLIC_SQL_TABLES},
            ordering="public table declaration order, physical column order",
            latency_ms=(clock() - started) * 1000,
            details={"exposed_tables": PUBLIC_SQL_TABLES, "hidden_table_policy": "canonical_public_tables_only"},
        ),
    )


def execute_readonly_sql(
    database_path: Path,
    query: SQLQuery,
    scope: ScopeFilters,
    *,
    timeout_seconds: float,
    clock: Callable[[], float] = perf_counter,
) -> SQLQueryResult:
    started = clock()
    connection = sqlite3.connect(_readonly_uri(database_path), uri=True)
    configure_sqlite_connection(connection, readonly=True, cache_kb=32_768)
    connection.execute("PRAGMA query_only = OFF")
    state: dict[str, str] = {}
    deadline = started + timeout_seconds

    def interrupt_expired_query() -> int:
        if clock() >= deadline:
            state["code"] = SQLExecutionTimeout.error_code
            return 1
        return 0

    connection.set_progress_handler(interrupt_expired_query, 1000)
    allow_main = not _requires_scoped_materialization(scope)
    scoped_internal_views: dict[str, str] = {}
    try:
        if not allow_main:
            scoped_internal_views = _prepare_scoped_sql_connection(connection, scope)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA query_only = ON")
        connection.set_authorizer(
            lambda action, first, second, database, source: _sql_authorizer(
                action, first, second, database, source, state, allow_main, scoped_internal_views,
            )
        )
        cursor = connection.execute(query.sql)
        columns = _unique_column_names(cursor.description)
        raw_rows = cursor.fetchmany(query.max_rows + 1)
        truncated = len(raw_rows) > query.max_rows
        rows = tuple(
            {col: _sql_scalar(row[i]) for i, col in enumerate(columns)}
            for row in raw_rows[: query.max_rows]
        )
        return SQLQueryResult(
            query=query, strategy="sql", columns=columns, rows=rows, returned_rows=len(rows),
            coverage=Coverage(status="complete", basis="canonical_store_execution_scope"),
            partial=False, truncated=truncated,
            metadata=RetrievalMetadata(
                filters={"scope": scope.scope_dict()}, ordering="SQLite statement ordering",
                latency_ms=(clock() - started) * 1000,
                details={
                    "result_bound": query.max_rows, "rows_observed": len(raw_rows),
                    "scope_enforcement": (
                        "scope_filtered_temp_views_and_sqlite_authorizer"
                        if not allow_main else "sqlite_authorizer_full_canonical_scope"
                    ),
                    "sql_rewritten": False,
                },
            ),
        )
    except sqlite3.Error as exc:
        _raise_sql_error(exc, state, timeout_seconds=timeout_seconds)
        raise AssertionError("_raise_sql_error must always raise")
    finally:
        connection.close()


def _prepare_scoped_sql_connection(connection: sqlite3.Connection, scope: ScopeFilters) -> dict[str, str]:
    token = secrets.token_hex(16)
    internal = {table: f"_trivae_scope_{token}_{table}" for table in PUBLIC_SQL_TABLES}
    message_scope = _sql_scope_clause(scope, "m")
    membership_scope = _membership_scope_clause(scope, "m")
    connection.execute(
        f"CREATE TEMP VIEW {internal['messages']} AS SELECT {_qualified_columns('messages', 'm')} "
        f"FROM main.messages AS m WHERE {message_scope}"
    )
    connection.execute(
        f"CREATE TEMP VIEW {internal['chat_sessions']} AS SELECT {_qualified_columns('chat_sessions', 's')} "
        f"FROM main.chat_sessions AS s WHERE EXISTS (SELECT 1 FROM main.messages AS m WHERE m.session_id = s.session_id AND {message_scope})"
    )
    connection.execute(
        f"CREATE TEMP VIEW {internal['memberships']} AS SELECT {_qualified_columns('memberships', 'm')} "
        f"FROM main.memberships AS m WHERE {membership_scope}"
    )
    connection.execute(
        f"CREATE TEMP VIEW {internal['users']} AS SELECT {_qualified_columns('users', 'u')} "
        f"FROM main.users AS u WHERE EXISTS (SELECT 1 FROM main.memberships AS m WHERE m.user_id = u.user_id AND {membership_scope})"
    )
    for table in PUBLIC_SQL_TABLES:
        connection.execute(
            f"CREATE TEMP VIEW {table} AS SELECT {_qualified_columns(table, 'v')} FROM temp.{internal[table]} AS v"
        )
    return {view_name: table for table, view_name in internal.items()}


def _raise_sql_error(exc: sqlite3.Error, state: dict[str, str], *, timeout_seconds: float) -> None:
    code = state.get("code")
    message = str(exc).strip() or "SQLite rejected the statement"
    if code == SQLExecutionTimeout.error_code:
        raise SQLExecutionTimeout(f"read-only SQL execution exceeded the {timeout_seconds:g}s time limit") from exc
    if code == SQLReadOnlyViolation.error_code:
        raise SQLReadOnlyViolation("read-only SQL statement was rejected") from exc
    if code == SQLScopeViolation.error_code:
        raise SQLScopeViolation("SQL attempted to access data outside the trusted scope") from exc
    if code == SQLSchemaViolation.error_code:
        raise SQLSchemaViolation("SQL accessed a table, column, function, or pragma outside the public schema") from exc
    if isinstance(exc, (sqlite3.OperationalError, sqlite3.ProgrammingError)):
        if message.lower().startswith(("no such table:", "no such column:", "no such function:")):
            raise SQLSchemaViolation("SQL referenced a table, column, or function outside the public schema") from exc
        raise SQLMalformedError(message) from exc
    raise StructuredSQLError("read-only SQL execution failed") from exc
