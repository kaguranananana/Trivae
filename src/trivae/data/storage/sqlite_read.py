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
    read_append_only_session_min_timestamps,
    read_semantic_change_ranges,
    read_session_change_min_timestamps,
    register_forward_own_text,
)
from trivae.data.storage.sqlite_lexical_read import (
    LexicalReadyCacheEntry,
    _connection_data_version,
    _read_snapshot,
)
from trivae.data.storage.sqlite_lexical_read import (
    count_direct_replies_for_messages as _count_direct_replies_for_messages,
)
from trivae.data.storage.sqlite_lexical_read import (
    count_lexical_hits as _count_lexical_hits,
)
from trivae.data.storage.sqlite_lexical_read import (
    read_lexical_hits as _read_lexical_hits,
)
from trivae.data.storage.sqlite_pragmas import ThreadLocalReadConnectionPool, configure_sqlite_connection
from trivae.data.storage.sqlite_read_helpers import (
    ORDER_BY_SQL,
    ORDER_BY_SQL_DESC,
    PROJECTION_COLUMNS,
    _member_candidates_from_rows,
    _member_match_clause,
    _member_where_clause,
    _readonly_uri,
    _row_to_forward_tree,
    _row_to_projection,
    _where_clause,
)
from trivae.data.storage.sqlite_readonly_sql import (
    execute_readonly_sql as _execute_readonly_sql,
)
from trivae.data.storage.sqlite_readonly_sql import (
    read_public_schema as _read_public_schema,
)
from trivae.data.storage.sqlite_reply_read import read_reply_targets_for_anchors, read_search_neighbors
from trivae.retrieval.identity import FindMembersResult, MemberQuery
from trivae.retrieval.sql import SQL_QUERY_TIMEOUT_SECONDS, SchemaResult, SQLQuery, SQLQueryResult
from trivae.retrieval.structured import (
    AggregateBucket,
    AggregateData,
    AggregateQuery,
    CanonicalReadRepository,
    Coverage,
    LexicalQuery,
    MessageHit,
    MessageProjection,
    MessageQuery,
    RetrievalError,
    RetrievalMetadata,
    ScopeFilters,
    message_sort_key,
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
                platform=str(row["platform"]),
                external_chat_id=str(row["external_chat_id"]),
                name=str(row["name"]),
                chat_type=str(row["chat_type"]),
                self_uid=row["self_uid"],
                self_uin=row["self_uin"],
            )
            for row in rows
        )


    def read_schema(self) -> SchemaResult:
        return _read_public_schema(self._connection, clock=perf_counter)

    def execute_readonly_sql(self, query: SQLQuery, scope: ScopeFilters) -> SQLQueryResult:
        return _execute_readonly_sql(
            self._database_path,
            query,
            scope,
            timeout_seconds=SQL_QUERY_TIMEOUT_SECONDS,
            clock=perf_counter,
        )

    def _try_canonical_revision(self) -> int | None:
        try:
            return self.canonical_revision()
        except RetrievalError:
            return None

    def count_messages(self, query: MessageQuery) -> int:
        where_sql, parameters = _where_clause(query)
        unfiltered = where_sql == "1 = 1" and not parameters
        if not unfiltered:
            row = self._connection.execute(f"SELECT COUNT(*) AS total FROM messages AS m WHERE {where_sql}", parameters).fetchone()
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
            f"SELECT MAX(m.timestamp) AS latest_timestamp FROM messages AS m WHERE {where_sql}",
            parameters,
        ).fetchone()
        if row is None:
            raise RetrievalError("Archive latest query returned no scalar row")
        value = row["latest_timestamp"]
        return None if value is None else int(value)

    def read_messages(self, query: MessageQuery) -> tuple[MessageProjection, ...]:
        where_sql, parameters = _where_clause(query)
        rows = self._connection.execute(
            f"""
            SELECT {PROJECTION_COLUMNS}
            FROM messages AS m
            INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
            WHERE {where_sql}
            ORDER BY {ORDER_BY_SQL}
            LIMIT ?
            """,
            [*parameters, query.limit],
        ).fetchall()
        return tuple(_row_to_projection(row) for row in rows)

    def read_recent_messages(self, query: MessageQuery) -> tuple[MessageProjection, ...]:
        where_sql, parameters = _where_clause(query)
        rows = self._connection.execute(
            f"""
            SELECT {PROJECTION_COLUMNS}
            FROM messages AS m
            INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
            WHERE {where_sql}
            ORDER BY {ORDER_BY_SQL_DESC}
            LIMIT ?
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
            FROM messages AS m
            INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
            WHERE m.internal_message_id = ?
            """,
            (root_id,),
        ).fetchone()
        if row is None:
            return None
        tree = _row_to_forward_tree(row)
        if locator is None:
            return tree.root
        return next((message for message in tree.messages if message.internal_message_id == internal_message_id), None)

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

    def append_only_session_min_timestamps(self, since_revision: int, current_revision: int) -> dict[str, int] | None:
        return read_append_only_session_min_timestamps(self._connection, since_revision, current_revision)

    def session_change_min_timestamps(self, since_revision: int, current_revision: int) -> dict[str, int] | None:
        return read_session_change_min_timestamps(self._connection, since_revision, current_revision)

    def _iter_forward_trees(
        self,
        batch_size: int,
        scope: ScopeFilters | None = None,
    ) -> Iterator[ForwardMessageTree]:
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError("forward batch_size must be positive")
        where_sql, parameters = _where_clause(scope or ScopeFilters())
        cursor = self._connection.execute(
            f"""
            SELECT {PROJECTION_COLUMNS}
            FROM messages AS m
            INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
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
            session_ids=scope.session_ids,
            start_timestamp=scope.start_timestamp,
            end_timestamp=scope.end_timestamp,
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
            FROM messages AS m
            INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
            WHERE {where_sql}
            ORDER BY m.session_id ASC, {ORDER_BY_SQL}
            """,
            parameters,
        )
        while True:
            rows = cursor.fetchmany(batch_size)
            if not rows:
                return
            for row in rows:
                yield _row_to_projection(row)

    def aggregate_messages(self, query: AggregateQuery) -> AggregateData:
        where_sql, parameters = _where_clause(query)
        total_row = self._connection.execute(
            f"SELECT COUNT(*) AS total FROM messages AS m WHERE {where_sql}",
            parameters,
        ).fetchone()
        if total_row is None:
            raise RetrievalError("Aggregate count returned no scalar row")
        total_count = int(total_row["total"])

        if query.group_by is None:
            return AggregateData(total_count=total_count, buckets=())

        group_expression = {
            "session": "m.session_id",
            "sender": "m.sender_user_id",
            "month": "strftime('%Y-%m', m.timestamp / 1000, 'unixepoch')",
        }[query.group_by]
        rows = self._connection.execute(
            f"""
            SELECT {group_expression} AS group_key, COUNT(*) AS item_count
            FROM messages AS m
            WHERE {where_sql}
            GROUP BY {group_expression}
            ORDER BY group_key IS NOT NULL ASC, group_key ASC
            """,
            parameters,
        ).fetchall()
        buckets = tuple(
            AggregateBucket(
                group_key=None if row["group_key"] is None else str(row["group_key"]),
                count=int(row["item_count"]),
            )
            for row in rows
        )
        return AggregateData(total_count=total_count, buckets=buckets)

    def count_lexical_hits(self, query: LexicalQuery) -> int:
        return _count_lexical_hits(
            self._connection,
            query,
            get_canonical_revision=self.canonical_revision,
            ready_cache=self._lexical_ready_cache,
            shared_fingerprint=self._lexical_shared_fingerprint,
            shared_lock=self._lexical_shared_lock,
        )

    def read_lexical_hits(self, query: LexicalQuery) -> tuple[MessageHit, ...]:
        return _read_lexical_hits(
            self._connection,
            query,
            get_canonical_revision=self.canonical_revision,
            read_message_by_id=self.read_message_by_id,
            ready_cache=self._lexical_ready_cache,
            shared_fingerprint=self._lexical_shared_fingerprint,
            shared_lock=self._lexical_shared_lock,
        )

    def count_direct_replies_for_messages(
        self,
        messages: Sequence[MessageProjection],
        scope: ScopeFilters,
    ) -> dict[str, int]:
        return _count_direct_replies_for_messages(self._connection, messages, scope)

    def read_search_neighbors(
        self, anchors: tuple[MessageProjection, ...], scope: ScopeFilters, before: int, after: int, limit: int,
    ) -> tuple[MessageProjection, ...]:
        return read_search_neighbors(self._connection, anchors, scope, before, after, limit)

    def read_message_context(
        self, session_id: str, internal_message_id: str, before: int, after: int,
    ) -> tuple[MessageProjection, ...]:
        return self._read_message_context(
            session_id=session_id, internal_message_id=internal_message_id, before=before, after=after, scope=None,
        )

    def read_message_context_scoped(
        self, session_id: str, internal_message_id: str, before: int, after: int, scope: ScopeFilters,
    ) -> tuple[MessageProjection, ...]:
        return self._read_message_context(
            session_id=session_id, internal_message_id=internal_message_id, before=before, after=after, scope=scope,
        )

    def _read_message_context(
        self,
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
            tree, anchor = self._read_forward_anchor(session_id, internal_message_id)
            peers = tuple(
                message
                for message in tree.messages
                if message.forward is not None
                and anchor.forward is not None
                and message.forward.parent_message_id == anchor.forward.parent_message_id
                and message.forward.container_path == anchor.forward.container_path
                and self._projection_in_scope(message, scope)
            )
            if anchor not in peers:
                raise RetrievalError(f"Context anchor is outside scope: {session_id}/{internal_message_id}")
            position = peers.index(anchor)
            return peers[max(0, position - before):position + after + 1]

        scope_sql = "1 = 1"
        scope_parameters: list[object] = []
        if scope is not None:
            scope_sql, scope_parameters = _where_clause(scope)

        anchor_row = self._connection.execute(
            f"""
            SELECT timestamp, seq
            FROM messages AS m
            WHERE m.session_id = ? AND m.internal_message_id = ? AND {scope_sql}
            """,
            [session_id, internal_message_id, *scope_parameters],
        ).fetchone()
        if anchor_row is None:
            raise RetrievalError(f"Context anchor not found: {session_id}/{internal_message_id}")

        anchor_timestamp = int(anchor_row["timestamp"])
        anchor_missing_seq = 1 if anchor_row["seq"] is None else 0
        anchor_seq = 0 if anchor_row["seq"] is None else int(anchor_row["seq"])
        anchor = self._read_message_by_id(session_id, internal_message_id)

        def _fetch_neighbors(operator: str, order_by: str, limit: int, *, reverse: bool) -> tuple[MessageProjection, ...]:
            if not limit:
                return ()
            boundary_sql, boundary_parameters = self._order_boundary(
                alias="m",
                operator=operator,
                timestamp=anchor_timestamp,
                missing_seq=anchor_missing_seq,
                seq=anchor_seq,
                internal_message_id=internal_message_id,
            )
            rows = self._connection.execute(
                f"""
                SELECT {PROJECTION_COLUMNS}
                FROM messages AS m
                INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
                WHERE m.session_id = ? AND {scope_sql} AND {boundary_sql}
                ORDER BY {order_by}
                LIMIT ?
                """,
                [session_id, *scope_parameters, *boundary_parameters, limit],
            ).fetchall()
            ordered = reversed(rows) if reverse else rows
            return tuple(_row_to_projection(row) for row in ordered)

        before_messages = _fetch_neighbors("<", ORDER_BY_SQL_DESC, before, reverse=True)
        after_messages = _fetch_neighbors(">", ORDER_BY_SQL, after, reverse=False)
        return (*before_messages, anchor, *after_messages)

    def read_message_replies_scoped(
        self,
        anchor: MessageProjection,
        scope: ScopeFilters,
        limit: int,
    ) -> tuple[MessageProjection, ...]:
        return self.read_message_replies_for_anchors((anchor,), scope, limit)

    def read_message_replies_for_anchors(
        self, anchors: tuple[MessageProjection, ...], scope: ScopeFilters, limit: int,
    ) -> tuple[MessageProjection, ...]:
        anchor_ids = {anchor.internal_message_id for anchor in anchors}
        ordinary = sorted({(anchor.session_id, anchor.source_message_id) for anchor in anchors
            if anchor.forward is None and anchor.source_message_id is not None})
        replies: list[MessageProjection] = []
        if ordinary:
            values = ", ".join("(?, ?)" for _ in ordinary)
            parameters = [value for pair in ordinary for value in pair]
            excluded = ", ".join("?" for _ in anchor_ids)
            scope_sql, scope_parameters = _where_clause(scope)
            rows = self._connection.execute(
                f"""
                WITH reply_targets(session_id, source_message_id) AS (VALUES {values})
                SELECT {PROJECTION_COLUMNS}
                FROM reply_targets AS target
                INNER JOIN messages AS m ON m.session_id = target.session_id
                    AND m.reply_to_source_message_id = target.source_message_id
                INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
                WHERE {scope_sql} AND m.internal_message_id NOT IN ({excluded})
                ORDER BY {ORDER_BY_SQL}
                LIMIT ?
                """,
                [*parameters, *scope_parameters, *sorted(anchor_ids), limit],
            ).fetchall()
            replies.extend(_row_to_projection(row) for row in rows)

        forward_roots: dict[tuple[str, str], list[MessageProjection]] = {}
        for anchor in anchors:
            if anchor.forward is not None and anchor.source_message_id is not None:
                forward_roots.setdefault((anchor.session_id, anchor.forward.root_message_id), []).append(anchor)
        for (session_id, _root), root_anchors in forward_roots.items():
            tree, _ = self._read_forward_anchor(session_id, root_anchors[0].internal_message_id)
            targets = {(anchor.forward.parent_message_id, anchor.forward.container_path, anchor.source_message_id)
                for anchor in root_anchors if anchor.forward is not None}
            replies.extend(message for message in tree.messages
                if message.forward is not None and message.internal_message_id not in anchor_ids
                and (message.forward.parent_message_id, message.forward.container_path,
                    message.reply_to_source_message_id) in targets
                and self._projection_in_scope(message, scope))
        return tuple(sorted(replies, key=message_sort_key))[:limit]

    def read_message_reply_targets_for_anchors(
        self, anchors: tuple[MessageProjection, ...], scope: ScopeFilters, limit: int,
    ) -> tuple[MessageProjection, ...]:
        return read_reply_targets_for_anchors(
            self._connection,
            anchors,
            scope,
            limit,
            read_forward_anchor=self._read_forward_anchor,
            projection_in_scope=self._projection_in_scope,
        )

    def read_member_candidates(self, query: MemberQuery) -> FindMembersResult:
        started = perf_counter()
        where_sql, parameters = _member_where_clause(query.scope)
        match_sql, match_parameters = _member_match_clause(query.query)
        total_row = self._connection.execute(
            f"""
            SELECT COUNT(DISTINCT u.user_id) AS total
            FROM users AS u
            INNER JOIN memberships AS m ON m.user_id = u.user_id
            WHERE {where_sql} AND ({match_sql})
            """,
            [*parameters, *match_parameters],
        ).fetchone()
        if total_row is None:
            raise RetrievalError("Member lookup count returned no scalar row")
        total_candidates = int(total_row["total"])

        rows = self._connection.execute(
            f"""
            WITH matched_users AS (
                SELECT u.user_id
                FROM users AS u
                INNER JOIN memberships AS m ON m.user_id = u.user_id
                WHERE {where_sql} AND ({match_sql})
                GROUP BY u.user_id
                ORDER BY u.user_id ASC
                LIMIT ?
            )
            SELECT
                u.user_id,
                u.platform,
                u.platform_user_id,
                u.platform_uin,
                u.display_name AS user_display_name,
                u.nickname AS user_nickname,
                u.remark AS user_remark,
                m.session_id,
                s.name AS session_display,
                m.display_name AS membership_display_name,
                m.nickname AS membership_nickname,
                m.group_card,
                m.remark AS membership_remark,
                m.first_seen_timestamp,
                m.last_seen_timestamp
            FROM matched_users AS selected
            INNER JOIN users AS u ON u.user_id = selected.user_id
            INNER JOIN memberships AS m ON m.user_id = u.user_id
            INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
            WHERE {where_sql}
            ORDER BY u.user_id ASC, m.session_id ASC
            """,
            [*parameters, *match_parameters, query.limit, *parameters],
        ).fetchall()

        candidates = _member_candidates_from_rows(rows, query.query)
        truncated = total_candidates > len(candidates)
        latency_ms = (perf_counter() - started) * 1000
        return FindMembersResult(
            query=query,
            strategy="identity",
            candidates=candidates,
            total_candidates=total_candidates,
            coverage=Coverage(status="complete", basis="canonical_users_and_memberships"),
            partial=False,
            truncated=truncated,
            metadata=RetrievalMetadata(
                filters=query.to_dict(),
                ordering="user_id ASC, session_id ASC",
                latency_ms=latency_ms,
                details={
                    "returned_candidates": len(candidates),
                    "total_candidates": total_candidates,
                    "ambiguous": len(candidates) > 1,
                },
            ),
        )

    def read_message_range(
        self,
        session_id: str,
        start_message_id: str,
        end_message_id: str,
        limit: int,
    ) -> tuple[MessageProjection, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("message range limit must be positive")
        if split_forward_message_id(start_message_id) is not None or split_forward_message_id(end_message_id) is not None:
            tree, start_message = self._read_forward_anchor(session_id, start_message_id)
            end_message = next(
                (message for message in tree.messages if message.internal_message_id == end_message_id), None
            )
            if (
                end_message is None
                or start_message.forward is None
                or end_message.forward is None
                or start_message.forward.parent_message_id != end_message.forward.parent_message_id
                or start_message.forward.container_path != end_message.forward.container_path
            ):
                raise RetrievalError("Forward range must stay within one root, direct parent, and forward container")
            if start_message.seq is None or end_message.seq is None or start_message.seq > end_message.seq:
                raise RetrievalError(f"Forward range is reversed: {start_message_id}:{end_message_id}")
            return tuple(
                message
                for message in tree.messages
                if message.forward is not None
                and message.forward.parent_message_id == start_message.forward.parent_message_id
                and message.forward.container_path == start_message.forward.container_path
                and message.seq is not None
                and start_message.seq <= message.seq <= end_message.seq
            )[:limit]
        start = self._read_message_order(session_id, start_message_id, "range start")
        end = self._read_message_order(session_id, end_message_id, "range end")
        if self._order_key(start) > self._order_key(end):
            raise RetrievalError(f"Message range is reversed: {session_id}/{start_message_id}:{end_message_id}")

        start_sql, start_parameters = self._order_boundary(
            alias="m",
            operator=">=",
            timestamp=start[0],
            missing_seq=start[1],
            seq=start[2],
            internal_message_id=start[3],
        )
        end_sql, end_parameters = self._order_boundary(
            alias="m",
            operator="<=",
            timestamp=end[0],
            missing_seq=end[1],
            seq=end[2],
            internal_message_id=end[3],
        )
        rows = self._connection.execute(
            f"""
            SELECT {PROJECTION_COLUMNS}
            FROM messages AS m
            INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
            WHERE m.session_id = ? AND {start_sql} AND {end_sql}
            ORDER BY {ORDER_BY_SQL}
            LIMIT ?
            """,
            [session_id, *start_parameters, *end_parameters, limit],
        ).fetchall()
        return tuple(_row_to_projection(row) for row in rows)

    def _read_forward_anchor(
        self,
        session_id: str,
        internal_message_id: str,
    ) -> tuple[ForwardMessageTree, MessageProjection]:
        locator = split_forward_message_id(internal_message_id)
        if locator is None:
            raise RetrievalError(f"Not a forward occurrence: {internal_message_id}")
        row = self._connection.execute(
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
        anchor = next(
            (message for message in tree.messages if message.internal_message_id == internal_message_id), None
        )
        if anchor is None:
            raise RetrievalError(f"Forward occurrence not found: {session_id}/{internal_message_id}")
        return tree, anchor

    @staticmethod
    def _projection_in_scope(message: MessageProjection, scope: ScopeFilters | None) -> bool:
        if scope is None:
            return True
        return (
            (scope.session_ids is None or message.session_id in scope.session_ids)
            and (scope.start_timestamp is None or message.timestamp >= scope.start_timestamp)
            and (scope.end_timestamp is None or message.timestamp < scope.end_timestamp)
            and (scope.sender_user_ids is None or message.sender_user_id in scope.sender_user_ids)
            and (scope.message_types is None or message.message_type in scope.message_types)
            and (scope.source_message_id is None or message.source_message_id == scope.source_message_id)
            and (
                scope.reply_to_source_message_id is None
                or message.reply_to_source_message_id == scope.reply_to_source_message_id
            )
        )

    def _read_message_by_id(self, session_id: str, internal_message_id: str) -> MessageProjection:
        row = self._connection.execute(
            f"""
            SELECT {PROJECTION_COLUMNS}
            FROM messages AS m
            INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
            WHERE m.session_id = ? AND m.internal_message_id = ?
            """,
            (session_id, internal_message_id),
        ).fetchone()
        if row is None:
            raise RetrievalError(f"Context anchor disappeared: {session_id}/{internal_message_id}")
        return _row_to_projection(row)

    def _read_message_order(
        self,
        session_id: str,
        internal_message_id: str,
        label: str,
    ) -> tuple[int, int, int, str]:
        row = self._connection.execute(
            """
            SELECT timestamp, seq
            FROM messages
            WHERE session_id = ? AND internal_message_id = ?
            """,
            (session_id, internal_message_id),
        ).fetchone()
        if row is None:
            raise RetrievalError(f"{label} not found: {session_id}/{internal_message_id}")
        timestamp = int(row["timestamp"])
        missing_seq = 1 if row["seq"] is None else 0
        seq = 0 if row["seq"] is None else int(row["seq"])
        return timestamp, missing_seq, seq, internal_message_id

    @staticmethod
    def _order_key(value: tuple[int, int, int, str]) -> tuple[int, int, int, str]:
        return value

    @staticmethod
    def _order_boundary(
        alias: str,
        operator: str,
        timestamp: int,
        missing_seq: int,
        seq: int,
        internal_message_id: str,
    ) -> tuple[str, list[object]]:
        if operator not in ("<", ">", "<=", ">="):
            raise ValueError(f"Unsupported order boundary operator: {operator}")
        inclusive_operator = ">=" if operator in (">", ">=") else "<="
        prefix_operator = ">" if operator in (">", ">=") else "<"
        missing_expression = f"CASE WHEN {alias}.seq IS NULL THEN 1 ELSE 0 END"
        seq_expression = f"COALESCE({alias}.seq, 0)"
        boundary = (
            f"({alias}.timestamp {inclusive_operator} ? AND ("
            f"{alias}.timestamp {prefix_operator} ? "
            f"OR ({alias}.timestamp = ? AND {missing_expression} {prefix_operator} ?) "
            f"OR ({alias}.timestamp = ? AND {missing_expression} = ? AND {seq_expression} {prefix_operator} ?) "
            f"OR ({alias}.timestamp = ? AND {missing_expression} = ? AND {seq_expression} = ? "
            f"AND {alias}.internal_message_id {operator} ?)))"
        )
        parameters: list[object] = [
            timestamp, timestamp, timestamp, missing_seq,
            timestamp, missing_seq, seq, timestamp, missing_seq, seq, internal_message_id,
        ]
        return boundary, parameters


__all__ = [
    "ORDER_BY_SQL",
    "PROJECTION_COLUMNS",
    "SQL_QUERY_TIMEOUT_SECONDS",
    "SQLiteCanonicalReadRepository",
    "_row_to_forward_tree",
    "perf_counter",
]
