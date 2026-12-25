from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Mapping, Protocol

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from trivae.config.limits import MAX_STRUCTURED_RESULT_ITEMS
from trivae.retrieval.structured import Coverage, RetrievalError, RetrievalMetadata, ScopeFilters

SQLScalar = bool | float | int | str | None

MAX_SQL_RESULT_ROWS = MAX_STRUCTURED_RESULT_ITEMS
SQL_QUERY_TIMEOUT_SECONDS = 5.0


class StructuredSQLError(RetrievalError):
    error_code = "SQL_EXECUTION_ERROR"


class SQLMalformedError(StructuredSQLError):
    error_code = "SQL_MALFORMED"


class SQLExecutionTimeout(StructuredSQLError):
    error_code = "SQL_EXECUTION_TIMEOUT"


class SQLReadOnlyViolation(StructuredSQLError):
    error_code = "SQL_READ_ONLY_VIOLATION"


class SQLScopeViolation(StructuredSQLError):
    error_code = "SQL_SCOPE_VIOLATION"


class SQLSchemaViolation(StructuredSQLError):
    error_code = "SQL_SCHEMA_VIOLATION"


@dataclass(frozen=True)
class SQLQuery:
    sql: str
    max_rows: int

    def __post_init__(self) -> None:
        if not isinstance(self.sql, str) or not self.sql.strip():
            raise ValueError("sql must be a non-empty string")
        object.__setattr__(self, "sql", self.sql.strip())
        if isinstance(self.max_rows, bool) or not isinstance(self.max_rows, int) or self.max_rows <= 0:
            raise ValueError("sql max_rows must be positive")
        if self.max_rows > MAX_SQL_RESULT_ROWS:
            raise ValueError(f"sql max_rows must not exceed {MAX_SQL_RESULT_ROWS}")

    def to_dict(self) -> dict[str, object]:
        return {"sql": self.sql, "max_rows": self.max_rows}


@dataclass(frozen=True)
class SchemaColumn:
    name: str
    data_type: str
    nullable: bool
    primary_key: bool
    default_value: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "data_type": self.data_type,
            "nullable": self.nullable,
            "primary_key": self.primary_key,
            "default_value": self.default_value,
        }


@dataclass(frozen=True)
class SchemaForeignKey:
    column: str
    referenced_table: str
    referenced_column: str

    def to_dict(self) -> dict[str, str]:
        return {
            "column": self.column,
            "referenced_table": self.referenced_table,
            "referenced_column": self.referenced_column,
        }


@dataclass(frozen=True)
class SchemaTable:
    name: str
    columns: tuple[SchemaColumn, ...]
    foreign_keys: tuple[SchemaForeignKey, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "columns": [column.to_dict() for column in self.columns],
            "foreign_keys": [foreign_key.to_dict() for foreign_key in self.foreign_keys],
        }


@dataclass(frozen=True)
class SchemaResult:
    strategy: Literal["schema"]
    tables: tuple[SchemaTable, ...]
    coverage: Coverage
    partial: bool
    truncated: bool
    metadata: RetrievalMetadata

    def __post_init__(self) -> None:
        if self.strategy != "schema":
            raise ValueError("schema result strategy must be schema")

    def to_dict(self) -> dict[str, object]:
        return {
            "strategy": self.strategy,
            "tables": [table.to_dict() for table in self.tables],
            "returned_tables": len(self.tables),
            "coverage": {"status": self.coverage.status, "basis": self.coverage.basis},
            "partial": self.partial,
            "truncated": self.truncated,
            "metadata": {
                "filters": dict(self.metadata.filters),
                "ordering": self.metadata.ordering,
                "latency_ms": self.metadata.latency_ms,
                "details": dict(self.metadata.details),
            },
        }


@dataclass(frozen=True)
class SQLQueryResult:
    query: SQLQuery
    strategy: Literal["sql"]
    columns: tuple[str, ...]
    rows: tuple[Mapping[str, SQLScalar], ...]
    returned_rows: int
    coverage: Coverage
    partial: bool
    truncated: bool
    metadata: RetrievalMetadata

    def __post_init__(self) -> None:
        if self.strategy != "sql":
            raise ValueError("SQL result strategy must be sql")
        if self.returned_rows != len(self.rows):
            raise ValueError("SQL returned_rows must match rows length")
        if any(tuple(row.keys()) != self.columns for row in self.rows):
            raise ValueError("SQL row columns must match result columns")

    def to_dict(self) -> dict[str, object]:
        return {
            "strategy": self.strategy,
            "query": self.query.to_dict(),
            "columns": list(self.columns),
            "rows": [dict(row) for row in self.rows],
            "returned_rows": self.returned_rows,
            "coverage": {"status": self.coverage.status, "basis": self.coverage.basis},
            "partial": self.partial,
            "truncated": self.truncated,
            "metadata": {
                "filters": dict(self.metadata.filters),
                "ordering": self.metadata.ordering,
                "latency_ms": self.metadata.latency_ms,
                "details": dict(self.metadata.details),
            },
        }


class StructuredSQLRepository(Protocol):
    def read_schema(self) -> SchemaResult:
        ...

    def execute_readonly_sql(self, query: SQLQuery, scope: ScopeFilters) -> SQLQueryResult:
        ...


def is_auxiliary_message_statistic(sql: str, row: Mapping[str, object]) -> bool:
    try:
        statements = [
            stmt for stmt in sqlglot.parse(sql, read="sqlite")
            if stmt is not None and not isinstance(stmt, exp.Semicolon)
        ]
    except SqlglotError:
        return False
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        return False
    query = statements[0]
    allowed = {"expressions", "from_", "where", "order", "limit", "offset", "distinct"}
    if any(value for key, value in query.args.items() if key not in allowed):
        return False
    source = query.args.get("from_")
    if not source or not isinstance(source.this, exp.Table) or source.this.name.lower() != "messages":
        return False
    if not row or len(query.selects) != len(row):
        return False
    filtered = query.args.get("where") is not None
    for projection, value in zip(query.selects, row.values(), strict=True):
        aggregate = projection.unalias()
        if not isinstance(aggregate, (exp.Count, exp.Min, exp.Max)) or aggregate.expressions:
            return False
        argument = aggregate.this
        if isinstance(argument, exp.Distinct):
            if not all(isinstance(column, exp.Column) for column in argument.expressions):
                return False
        elif not isinstance(argument, (exp.Star, exp.Column, exp.Literal)):
            return False
        if value is not None and type(value) not in (int, float):
            return False
        if filtered:
            empty_value = 0 if isinstance(aggregate, exp.Count) else None
            if value != empty_value:
                return False
    return True
