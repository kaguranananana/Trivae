from __future__ import annotations

import secrets
import sqlite3
from collections.abc import Callable
from pathlib import Path
from time import perf_counter

from trivae.data.storage.sqlite_pragmas import configure_sqlite_connection
from trivae.data.storage.sqlite_read_helpers import (
    PUBLIC_SQL_COLUMNS,
    PUBLIC_SQL_TABLES,
    _membership_scope_clause,
    _qualified_columns,
    _readonly_uri,
    _requires_scoped_materialization,
    _sql_authorizer,
    _sql_scalar,
    _sql_scope_clause,
    _unique_column_names,
)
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
        allowed_columns = set(PUBLIC_SQL_COLUMNS[table_name])
        columns = tuple(
            SchemaColumn(
                name=str(row["name"]),
                data_type=str(row["type"] or ""),
                nullable=not bool(row["notnull"]),
                primary_key=bool(row["pk"]),
                default_value=None if row["dflt_value"] is None else str(row["dflt_value"]),
            )
            for row in table_info
            if str(row["name"]) in allowed_columns
        )
        foreign_keys = tuple(
            SchemaForeignKey(
                column=str(row["from"]),
                referenced_table=str(row["table"]),
                referenced_column=str(row["to"]),
            )
            for row in connection.execute(f'PRAGMA foreign_key_list("{table_name}")').fetchall()
            if str(row["from"]) in allowed_columns and str(row["table"]) in PUBLIC_SQL_COLUMNS
        )
        tables.append(SchemaTable(table_name, columns, foreign_keys))
    return SchemaResult(
        strategy="schema",
        tables=tuple(tables),
        coverage=Coverage(status="complete", basis="canonical_physical_schema_public_projection"),
        partial=False,
        truncated=False,
        metadata=RetrievalMetadata(
            filters={"tables": PUBLIC_SQL_TABLES},
            ordering="public table declaration order, physical column order",
            latency_ms=(clock() - started) * 1000,
            details={
                "exposed_tables": PUBLIC_SQL_TABLES,
                "hidden_table_policy": "canonical_public_tables_only",
            },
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
                action,
                first,
                second,
                database,
                source,
                state,
                allow_main,
                scoped_internal_views,
            )
        )
        cursor = connection.execute(query.sql)
        columns = _unique_column_names(cursor.description)
        raw_rows = cursor.fetchmany(query.max_rows + 1)
        truncated = len(raw_rows) > query.max_rows
        selected_rows = raw_rows[: query.max_rows]
        rows = tuple(
            {
                column: _sql_scalar(row[index])
                for index, column in enumerate(columns)
            }
            for row in selected_rows
        )
        return SQLQueryResult(
            query=query,
            strategy="sql",
            columns=columns,
            rows=rows,
            returned_rows=len(rows),
            coverage=Coverage(status="complete", basis="canonical_store_execution_scope"),
            partial=False,
            truncated=truncated,
            metadata=RetrievalMetadata(
                filters={"scope": scope.scope_dict()},
                ordering="SQLite statement ordering",
                latency_ms=(clock() - started) * 1000,
                details={
                    "result_bound": query.max_rows,
                    "rows_observed": len(raw_rows),
                    "scope_enforcement": (
                        "scope_filtered_temp_views_and_sqlite_authorizer"
                        if not allow_main
                        else "sqlite_authorizer_full_canonical_scope"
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
    connection.execute(
        f"CREATE TEMP VIEW {internal['messages']} AS SELECT {_qualified_columns('messages', 'm')} "
        f"FROM main.messages AS m WHERE {message_scope}"
    )
    connection.execute(
        f"CREATE TEMP VIEW {internal['chat_sessions']} AS "
        f"SELECT {_qualified_columns('chat_sessions', 's')} FROM main.chat_sessions AS s "
        f"WHERE EXISTS (SELECT 1 FROM main.messages AS m WHERE m.session_id = s.session_id AND {message_scope})"
    )
    membership_scope = _membership_scope_clause(scope, "m")
    connection.execute(
        f"CREATE TEMP VIEW {internal['memberships']} AS SELECT {_qualified_columns('memberships', 'm')} "
        f"FROM main.memberships AS m WHERE {membership_scope}"
    )
    connection.execute(
        f"CREATE TEMP VIEW {internal['users']} AS SELECT {_qualified_columns('users', 'u')} FROM main.users AS u "
        f"WHERE EXISTS (SELECT 1 FROM main.memberships AS m WHERE m.user_id = u.user_id AND {membership_scope})"
    )
    for table in PUBLIC_SQL_TABLES:
        connection.execute(
            f"CREATE TEMP VIEW {table} AS SELECT {_qualified_columns(table, 'v')} FROM temp.{internal[table]} AS v"
        )
    return {view_name: table for table, view_name in internal.items()}


def _raise_sql_error(
    exc: sqlite3.Error,
    state: dict[str, str],
    *,
    timeout_seconds: float,
) -> None:
    code = state.get("code")
    message = str(exc).strip() or "SQLite rejected the statement"
    if code == SQLExecutionTimeout.error_code:
        raise SQLExecutionTimeout(
            f"read-only SQL execution exceeded the {timeout_seconds:g}s time limit"
        ) from exc
    if code == SQLReadOnlyViolation.error_code:
        raise SQLReadOnlyViolation("read-only SQL statement was rejected") from exc
    if code == SQLScopeViolation.error_code:
        raise SQLScopeViolation("SQL attempted to access data outside the trusted scope") from exc
    if code == SQLSchemaViolation.error_code:
        raise SQLSchemaViolation("SQL accessed a table, column, function, or pragma outside the public schema") from exc
    if isinstance(exc, (sqlite3.OperationalError, sqlite3.ProgrammingError)):
        schema_error_prefixes = ("no such table:", "no such column:", "no such function:")
        if message.lower().startswith(schema_error_prefixes):
            raise SQLSchemaViolation("SQL referenced a table, column, or function outside the public schema") from exc
        raise SQLMalformedError(message) from exc
    raise StructuredSQLError("read-only SQL execution failed") from exc
