from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator, Sequence
from concurrent.futures import Future
from contextlib import AbstractContextManager
from pathlib import Path
from time import perf_counter

from trivae.data.ingestion.qq_forward import ForwardMessageTree, split_forward_message_id
from trivae.data.model import ChatSession
from trivae.data.storage.sqlite_forward import (
    FORWARD_CONTENT_PREDICATE,
    read_semantic_change_ranges,
    read_session_change_min_timestamps,
    register_forward_own_text,
)
from trivae.data.storage.sqlite_lexical_read import (
    LexicalReadyCacheEntry,
    _connection_data_version,
    _read_snapshot,
)
from trivae.data.storage.sqlite_lexical_read import count_lexical_hits as _count_lexical_hits
from trivae.data.storage.sqlite_lexical_read import read_lexical_hits as _read_lexical_hits
from trivae.data.storage.sqlite_member_read import read_member_candidates as _read_member_candidates
from trivae.data.storage.sqlite_pragmas import (
    ThreadLocalReadConnectionPool,
    _readonly_uri,
    configure_sqlite_connection,
)
from trivae.data.storage.sqlite_projection import (
    ORDER_BY_SQL,
    ORDER_BY_SQL_DESC,
    PROJECTION_COLUMNS,
    _row_to_forward_tree,
    _row_to_projection,
    _where_clause,
)
from trivae.data.storage.sqlite_readonly_sql import execute_readonly_sql as _execute_readonly_sql
from trivae.data.storage.sqlite_readonly_sql import read_public_schema as _read_public_schema
from trivae.data.storage.sqlite_window_read import (
    count_direct_replies_for_messages as _count_direct_replies_for_messages,
)
from trivae.data.storage.sqlite_window_read import (
    order_boundary as _order_boundary_fn,
)
from trivae.data.storage.sqlite_window_read import (
    read_message_context as _read_message_context,
)
from trivae.data.storage.sqlite_window_read import (
    read_message_range as _read_message_range,
)
from trivae.data.storage.sqlite_window_read import (
    read_reply_relation as _read_reply_relation,
)
from trivae.data.storage.sqlite_window_read import (
    read_search_neighbors as _read_search_neighbors,
)
from trivae.retrieval.identity import FindMembersResult, MemberQuery
from trivae.retrieval.sql import SQL_QUERY_TIMEOUT_SECONDS, SchemaResult, SQLQuery, SQLQueryResult
from trivae.retrieval.structured import (
    AggregateBucket,
    AggregateData,
    AggregateQuery,
    CanonicalReadRepository,
    LexicalQuery,
    MessageHit,
    MessageProjection,
    MessageQuery,
    RetrievalError,
    ScopeFilters,
)

_ForwardInventory = tuple[int, tuple[str, ...]]
_InventoryKey = tuple[int, ScopeFilters]


class SQLiteCanonicalReadRepository(CanonicalReadRepository):
    def __init__(self, database_path: Path) -> None:
        self._database_path = database_path.resolve()
        self._pool = ThreadLocalReadConnectionPool(self._open_readonly_connection)
        self._pool.get()
        self._forward_lock = threading.Lock()
        self._forward_inventories: dict[bool, tuple[_InventoryKey, _ForwardInventory]] = {}
        self._forward_scans: dict[_InventoryKey, Future[_ForwardInventory]] = {}
        self._lexical_shared_lock = threading.Lock()
        self._lexical_shared_fingerprint: list[tuple[object, ...] | None] = [None]

    def _open_readonly_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(_readonly_uri(self._database_path), uri=True, check_same_thread=False)
        configure_sqlite_connection(conn, readonly=True)
        register_forward_own_text(conn)
        return conn

    @property
    def _connection(self) -> sqlite3.Connection:
        return self._pool.get()

    @property
    def _lexical_ready_cache(self) -> list[LexicalReadyCacheEntry | None]:
        state = self._pool.state()
        cache: list[LexicalReadyCacheEntry | None] | None = state.get("lexical_ready_cache")
        if cache is None:
            cache = [None]
            state["lexical_ready_cache"] = cache
        return cache

    @property
    def _unfiltered_count_cache(self) -> tuple[int, int, int | None, int] | None:
        return self._pool.state().get("unfiltered_count_cache")

    @_unfiltered_count_cache.setter
    def _unfiltered_count_cache(self, value: tuple[int, int, int | None, int] | None) -> None:
        self._pool.state()["unfiltered_count_cache"] = value

    def close(self) -> None:
        self._pool.close()

    def list_sessions(self) -> tuple[ChatSession, ...]:
        rows = self._connection.execute(
            """
            SELECT session_id, platform, external_chat_id, name, chat_type, self_uid, self_uin
            FROM chat_sessions
            ORDER BY name COLLATE NOCASE ASC, session_id ASC
            """
        ).fetchall()
        return tuple(
            ChatSession(
                platform=str(row["platform"]), external_chat_id=str(row["external_chat_id"]),
                name=str(row["name"]), chat_type=str(row["chat_type"]),
                self_uid=row["self_uid"], self_uin=row["self_uin"],
            )
            for row in rows
        )

    def read_schema(self) -> SchemaResult:
        return _read_public_schema(self._connection, clock=perf_counter)

    def execute_readonly_sql(self, query: SQLQuery, scope: ScopeFilters) -> SQLQueryResult:
        return _execute_readonly_sql(
            self._database_path, query, scope, timeout_seconds=SQL_QUERY_TIMEOUT_SECONDS, clock=perf_counter,
        )

    def _try_canonical_revision(self) -> int | None:
        try:
            return self.canonical_revision()
        except RetrievalError:
            return None

    def count_messages(self, query: MessageQuery) -> int:
        where_sql, parameters = _where_clause(query)
        if where_sql != "1 = 1" or parameters:
            row = self._connection.execute(
                f"SELECT COUNT(*) AS total FROM messages AS m WHERE {where_sql}", parameters
            ).fetchone()
            if row is None:
                raise RetrievalError("Structured count returned no scalar row")
            return int(row["total"])
        with _read_snapshot(self._connection):
            dv, changes = _connection_data_version(self._connection), self._connection.total_changes
            cached = self._unfiltered_count_cache
            rev = self._try_canonical_revision()
            if cached is not None and cached[1] == changes:
                if (cached[2] is not None and rev == cached[2]) or (cached[2] is None and cached[0] == dv):
                    if cached[0] != dv:
                        self._unfiltered_count_cache = (dv, changes, cached[2], cached[3])
                    return cached[3]
            try:
                meta = dict(
                    self._connection.execute(
                        """SELECT key, value FROM trivae_derived_meta
                           WHERE key IN ('canonical_revision', 'canonical_message_count', 'canonical_message_count_revision')"""
                    ).fetchall()
                )
            except sqlite3.OperationalError:
                meta = {}
            if (
                "canonical_message_count" in meta
                and "canonical_revision" in meta
                and meta.get("canonical_message_count_revision") == meta.get("canonical_revision")
            ):
                total = int(meta["canonical_message_count"])
                self._unfiltered_count_cache = (dv, changes, rev, total)
                return total
            row = self._connection.execute("SELECT COUNT(*) AS total FROM messages AS m").fetchone()
            if row is None:
                raise RetrievalError("Structured count returned no scalar row")
            total = int(row["total"])
            self._unfiltered_count_cache = (dv, changes, rev, total)
            return total

    def latest_message_timestamp(self, scope: ScopeFilters) -> int | None:
        where_sql, parameters = _where_clause(scope)
        row = self._connection.execute(
            f"SELECT MAX(m.timestamp) AS latest_timestamp FROM messages AS m WHERE {where_sql}", parameters,
        ).fetchone()
        if row is None:
            raise RetrievalError("Archive latest query returned no scalar row")
        return None if row["latest_timestamp"] is None else int(row["latest_timestamp"])

    def read_messages(self, query: MessageQuery) -> tuple[MessageProjection, ...]:
        where_sql, parameters = _where_clause(query)
        rows = self._connection.execute(
            f"""
            SELECT {PROJECTION_COLUMNS}
            FROM messages AS m INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
            WHERE {where_sql} ORDER BY {ORDER_BY_SQL} LIMIT ?
            """,
            [*parameters, query.limit],
        ).fetchall()
        return tuple(_row_to_projection(row) for row in rows)

    def read_recent_messages(self, query: MessageQuery) -> tuple[MessageProjection, ...]:
        where_sql, parameters = _where_clause(query)
        rows = self._connection.execute(
            f"""
            SELECT {PROJECTION_COLUMNS}
            FROM messages AS m INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
            WHERE {where_sql} ORDER BY {ORDER_BY_SQL_DESC} LIMIT ?
            """,
            [*parameters, query.limit],
        ).fetchall()
        return tuple(_row_to_projection(row) for row in reversed(rows))

    def read_message_by_id(self, internal_message_id: str) -> MessageProjection | None:
        if not isinstance(internal_message_id, str) or not internal_message_id:
            raise ValueError("internal_message_id must be a non-empty string")
        locator = split_forward_message_id(internal_message_id)
        root_id = internal_message_id if locator is None else locator[0]
        row = self._connection.execute(
            f"""
            SELECT {PROJECTION_COLUMNS}
            FROM messages AS m INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
            WHERE m.internal_message_id = ?
            """,
            (root_id,),
        ).fetchone()
        if row is None:
            return None
        tree = _row_to_forward_tree(row)
        if locator is None:
            return tree.root
        return next((m for m in tree.messages if m.internal_message_id == internal_message_id), None)

    def read_snapshot(self) -> AbstractContextManager[None]:
        return _read_snapshot(self._connection)

    def canonical_revision(self) -> int:
        try:
            row = self._connection.execute(
                "SELECT value FROM trivae_derived_meta WHERE key = 'canonical_revision'"
            ).fetchone()
        except sqlite3.OperationalError as exc:
            raise RetrievalError("Canonical revision is unavailable; initialize the canonical store first") from exc
        if row is None:
            raise RetrievalError("Canonical revision is unavailable; initialize the canonical store first")
        return int(row["value"])

    def semantic_change_ranges(
        self, since_revision: int, gap_seconds: int
    ) -> tuple[tuple[str, int | None, int | None], ...]:
        return read_semantic_change_ranges(self._connection, self.canonical_revision, since_revision, gap_seconds)

    def session_change_min_timestamps(self, since_revision: int, current_revision: int) -> dict[str, int] | None:
        return read_session_change_min_timestamps(self._connection, since_revision, current_revision)

    def _iter_forward_trees(self, batch_size: int, scope: ScopeFilters | None = None) -> Iterator[ForwardMessageTree]:
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError("forward batch_size must be positive")
        where_sql, parameters = _where_clause(scope or ScopeFilters())
        cursor = self._connection.execute(
            f"""
            SELECT {PROJECTION_COLUMNS}
            FROM messages AS m INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
            WHERE {FORWARD_CONTENT_PREDICATE} AND {where_sql}
            ORDER BY m.session_id ASC, {ORDER_BY_SQL}
            """,
            parameters,
        )
        while rows := cursor.fetchmany(batch_size):
            for row in rows:
                yield _row_to_forward_tree(row)

    def iter_forwarded_messages(
        self, batch_size: int, *, scope: ScopeFilters | None = None
    ) -> Iterator[MessageProjection]:
        for tree in self._iter_forward_trees(batch_size, scope):
            yield from tree.messages

    def count_forwarded_messages(self) -> int:
        return self._read_forward_inventory(ScopeFilters())[0]

    def _read_forward_inventory(self, scope: ScopeFilters) -> tuple[int, tuple[str, ...]]:
        with _read_snapshot(self._connection):
            revision = self.canonical_revision()
            scoped = scope != ScopeFilters()
            key = (revision, scope)
            with self._forward_lock:
                cached = self._forward_inventories.get(scoped)
                if cached is not None and cached[0] == key:
                    return cached[1]
                scan = self._forward_scans.get(key)
                owner = scan is None
                if scan is None:
                    scan = self._forward_scans[key] = Future()
            if not owner:
                return scan.result()
            try:
                count = 0
                gaps: list[str] = []
                for tree in self._iter_forward_trees(256, scope if scoped else None):
                    count += len(tree.messages)
                    gaps.extend(f"{tree.root.internal_message_id}:{path}" for path in tree.root.unexpanded_forward_paths)
                if self.canonical_revision() != revision:
                    raise RetrievalError("Canonical messages changed while reading forward coverage")
                result = (count, tuple(gaps))
                with self._forward_lock:
                    self._forward_inventories[scoped] = (key, result)
                scan.set_result(result)
                return result
            except BaseException as exc:
                scan.set_exception(exc)
                raise
            finally:
                with self._forward_lock:
                    del self._forward_scans[key]

    def forward_content_gaps(self, scope: ScopeFilters) -> tuple[str, ...]:
        gap_scope = ScopeFilters(
            session_ids=scope.session_ids, start_timestamp=scope.start_timestamp, end_timestamp=scope.end_timestamp,
        )
        return self._read_forward_inventory(gap_scope)[1]

    def iter_semantic_messages(
        self, batch_size: int, *, scope: ScopeFilters | None = None
    ) -> Iterator[MessageProjection]:
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError("semantic batch_size must be positive")
        where_sql, parameters = _where_clause(scope or ScopeFilters())
        cursor = self._connection.execute(
            f"""
            SELECT {PROJECTION_COLUMNS}
            FROM messages AS m INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
            WHERE {where_sql} ORDER BY m.session_id ASC, {ORDER_BY_SQL}
            """,
            parameters,
        )
        while rows := cursor.fetchmany(batch_size):
            for row in rows:
                yield _row_to_projection(row)

    def aggregate_messages(self, query: AggregateQuery) -> AggregateData:
        where_sql, parameters = _where_clause(query)
        total_row = self._connection.execute(
            f"SELECT COUNT(*) AS total FROM messages AS m WHERE {where_sql}", parameters,
        ).fetchone()
        if total_row is None:
            raise RetrievalError("Aggregate count returned no scalar row")
        total_count = int(total_row["total"])
        if query.group_by is None:
            return AggregateData(total_count=total_count, buckets=())
        group_expr = {
            "session": "m.session_id",
            "sender": "m.sender_user_id",
            "month": "strftime('%Y-%m', m.timestamp / 1000, 'unixepoch')",
        }[query.group_by]
        rows = self._connection.execute(
            f"""
            SELECT {group_expr} AS group_key, COUNT(*) AS item_count
            FROM messages AS m WHERE {where_sql}
            GROUP BY {group_expr} ORDER BY group_key IS NOT NULL ASC, group_key ASC
            """,
            parameters,
        ).fetchall()
        return AggregateData(
            total_count=total_count,
            buckets=tuple(
                AggregateBucket(None if row["group_key"] is None else str(row["group_key"]), int(row["item_count"]))
                for row in rows
            ),
        )

    def count_lexical_hits(self, query: LexicalQuery) -> int:
        return _count_lexical_hits(
            self._connection, query, get_canonical_revision=self.canonical_revision,
            ready_cache=self._lexical_ready_cache, shared_fingerprint=self._lexical_shared_fingerprint,
            shared_lock=self._lexical_shared_lock,
        )

    def read_lexical_hits(self, query: LexicalQuery) -> tuple[MessageHit, ...]:
        return _read_lexical_hits(
            self._connection, query, get_canonical_revision=self.canonical_revision,
            read_message_by_id=self.read_message_by_id, ready_cache=self._lexical_ready_cache,
            shared_fingerprint=self._lexical_shared_fingerprint, shared_lock=self._lexical_shared_lock,
        )

    def count_direct_replies_for_messages(
        self, messages: Sequence[MessageProjection], scope: ScopeFilters,
    ) -> dict[str, int]:
        return _count_direct_replies_for_messages(self._connection, messages, scope)

    def read_search_neighbors(
        self, anchors: tuple[MessageProjection, ...], scope: ScopeFilters, before: int, after: int, limit: int,
    ) -> tuple[MessageProjection, ...]:
        return _read_search_neighbors(self._connection, anchors, scope, before, after, limit)

    def read_message_context(
        self, session_id: str, internal_message_id: str, before: int, after: int,
    ) -> tuple[MessageProjection, ...]:
        return _read_message_context(
            self._connection, session_id=session_id, internal_message_id=internal_message_id,
            before=before, after=after, scope=None,
        )

    def read_message_context_scoped(
        self, session_id: str, internal_message_id: str, before: int, after: int, scope: ScopeFilters,
    ) -> tuple[MessageProjection, ...]:
        return _read_message_context(
            self._connection, session_id=session_id, internal_message_id=internal_message_id,
            before=before, after=after, scope=scope,
        )

    def read_message_replies_scoped(
        self, anchor: MessageProjection, scope: ScopeFilters, limit: int,
    ) -> tuple[MessageProjection, ...]:
        return _read_reply_relation(self._connection, (anchor,), scope, limit, direction="replies")

    def read_message_replies_for_anchors(
        self, anchors: tuple[MessageProjection, ...], scope: ScopeFilters, limit: int,
    ) -> tuple[MessageProjection, ...]:
        return _read_reply_relation(self._connection, anchors, scope, limit, direction="replies")

    def read_message_reply_targets_for_anchors(
        self, anchors: tuple[MessageProjection, ...], scope: ScopeFilters, limit: int,
    ) -> tuple[MessageProjection, ...]:
        return _read_reply_relation(self._connection, anchors, scope, limit, direction="targets")

    def read_member_candidates(self, query: MemberQuery) -> FindMembersResult:
        return _read_member_candidates(self._connection, query)

    def read_message_range(
        self, session_id: str, start_message_id: str, end_message_id: str, limit: int,
    ) -> tuple[MessageProjection, ...]:
        return _read_message_range(self._connection, session_id, start_message_id, end_message_id, limit)

    @staticmethod
    def _order_boundary(
        alias: str, operator: str, timestamp: int, missing_seq: int, seq: int, internal_message_id: str,
    ) -> tuple[str, list[object]]:
        return _order_boundary_fn(alias, operator, timestamp, missing_seq, seq, internal_message_id)


__all__ = [
    "ORDER_BY_SQL",
    "PROJECTION_COLUMNS",
    "SQL_QUERY_TIMEOUT_SECONDS",
    "SQLiteCanonicalReadRepository",
    "_row_to_forward_tree",
    "perf_counter",
]
