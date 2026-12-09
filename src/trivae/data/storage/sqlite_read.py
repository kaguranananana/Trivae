"""SQLite Canonical Store 的 Retrieval read adapter。"""

from __future__ import annotations

import sqlite3
from bisect import bisect_left, bisect_right
from collections.abc import Iterator, Sequence
from heapq import merge
from pathlib import Path
from time import perf_counter

from trivae.data.ingestion.qq_forward import ForwardMessageTree, split_forward_message_id
from trivae.data.model import ChatSession
from trivae.data.storage.sqlite_forward import FORWARD_CONTENT_PREDICATE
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
from trivae.data.storage.sqlite_reply_read import read_reply_targets_for_anchors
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


class SQLiteCanonicalReadRepository(CanonicalReadRepository):
    """只读读取 adapter，集中承载 Structured、Lexical 和 Context SQL。"""

    def __init__(self, database_path: Path) -> None:
        # 保存 resolved path，execute_sql 为每次 scope 建立隔离 read connection。
        self._database_path = database_path.resolve()
        self._connection = sqlite3.connect(_readonly_uri(self._database_path), uri=True)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA query_only = ON")
        self._connection.execute("PRAGMA foreign_keys = ON")
        # 只缓存缺失路径与计数，不缓存消息正文；canonical revision 或派生元数据改变即失效。
        self._forward_inventory: tuple[int, int, tuple[tuple[str, int, str], ...]] | None = None
        self._lexical_ready_cache: list[LexicalReadyCacheEntry | None] = [None]
        self._unfiltered_count_cache: tuple[int, int, int | None, int] | None = None

    def close(self) -> None:
        """释放独立 read connection；Application 负责调用此生命周期方法。"""

        self._connection.close()

    def list_sessions(self) -> tuple[ChatSession, ...]:
        """读取 Canonical Store 中实际存在的 session metadata。"""

        # 只读取群聊选择所需的 canonical 字段，不把 sqlite row 暴露给上层。
        rows = self._connection.execute(
            """
            SELECT session_id, platform, external_chat_id, name, chat_type, self_uid, self_uin
            FROM chat_sessions
            ORDER BY name COLLATE NOCASE ASC, session_id ASC
            """
        ).fetchall()
        # 复用 Canonical ChatSession 模型，保证展示用名称和 Query scope 使用同一 session identity。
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
        """读取 public Physical SQLite schema，不把内部 ingestion/derived 表交给 Agent。"""

        return _read_public_schema(self._connection, clock=perf_counter)

    def execute_readonly_sql(self, query: SQLQuery, scope: ScopeFilters) -> SQLQueryResult:
        """在隔离 SQLite connection 上执行原始 SQL，并用 driver authorizer enforcement scope。"""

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
        """统计同一 scope 的所有 canonical message。"""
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
            row = self._connection.execute("SELECT COUNT(*) AS total FROM messages AS m").fetchone()
            if row is None:
                raise RetrievalError("Structured count returned no scalar row")
            total = int(row["total"])
            self._unfiltered_count_cache = (dv, changes, rev, total)
            return total

    def latest_message_timestamp(self, scope: ScopeFilters) -> int | None:
        """只在 trusted scope 内求 archive latest，不使用 machine current time。"""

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
        """读取限定列，并使用显式 NULL seq ordering 和 bounded LIMIT。"""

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
        """先从时间范围选取最新 limit 条，再按自然聊天阅读顺序返回。

        selection 使用与 canonical ordering 完全镜像的 DESC 语义取窗口尾部，
        随后在 Python 端反转；模型看到的仍是 chronological ASC 阅读顺序。
        """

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
        """按全局稳定 internal message ID 读取限定 canonical projection。"""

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
        # 不查询 forwarded_messages 正文；由 root 的原始 JSON 逐条恢复并核对 occurrence。
        return next((message for message in tree.messages if message.internal_message_id == internal_message_id), None)

    def canonical_revision(self) -> int:
        """动态读取单调版本，索引不能接受缺少变更追踪的数据库。"""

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
        """用持久旧、新位置与当前消息合并连通段，只扫描受影响时间邻域。"""

        if isinstance(since_revision, bool) or not isinstance(since_revision, int) or since_revision < 0:
            raise ValueError("since_revision must be non-negative")
        if isinstance(gap_seconds, bool) or not isinstance(gap_seconds, int) or gap_seconds < 0:
            raise ValueError("gap_seconds must be non-negative")
        revision = self.canonical_revision()
        try:
            baseline = self._connection.execute(
                "SELECT value FROM trivae_derived_meta WHERE key = 'semantic_changes_baseline_revision'"
            ).fetchone()
            rows = self._connection.execute(
                "SELECT * FROM canonical_message_changes WHERE revision > ? AND revision <= ? ORDER BY revision",
                (since_revision, revision),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            raise RetrievalError(f"Semantic mutation history is unavailable; rebuild the index: {exc}") from exc
        # 修订必须逐条连续覆盖，旧库迁移水位之前的变更不能作为安全增量输入。
        if (
            baseline is None
            or since_revision < int(baseline["value"])
            or since_revision > revision
            or len(rows) != revision - since_revision
        ):
            raise RetrievalError("Semantic mutation history does not cover the indexed revision; rebuild the index")
        dirty: dict[str, set[int]] = {}
        whole_sessions: set[str] = set()
        for row in rows:
            for prefix in ("old", "new"):
                session = row[f"{prefix}_session_id"]
                timestamp = row[f"{prefix}_timestamp"]
                if session is None:
                    continue
                if timestamp is None:
                    whole_sessions.add(str(session))
                else:
                    dirty.setdefault(str(session), set()).add(int(timestamp))
        ranges: list[tuple[str, int | None, int | None]] = []
        for session in sorted(dirty.keys() | whole_sessions):
            if session in whole_sessions:
                ranges.append((session, None, None))
                continue
            timestamps = sorted(dirty[session])
            covered_end: int | None = None
            for timestamp in timestamps:
                # 前一连通段已包含此 mutation 时不重复扫描，也不生成重叠发布范围。
                if covered_end is not None and timestamp <= covered_end:
                    continue
                start = self._semantic_connected_boundary(session, timestamp, timestamps, gap_seconds, reverse=True)
                end = self._semantic_connected_boundary(session, timestamp, timestamps, gap_seconds, reverse=False)
                ranges.append((session, start, end))
                covered_end = end
        # 多条只读语句期间发生写入时，范围不再属于同一个 canonical snapshot。
        if self.canonical_revision() != revision:
            raise RetrievalError("Canonical messages changed while reading semantic mutation ranges")
        return tuple(ranges)

    def _semantic_connected_boundary(
        self, session_id: str, anchor: int, mutations: list[int], gap_seconds: int, *, reverse: bool
    ) -> int:
        """将已删除的旧时间戳作为虚拟连接点，避免删除桥接消息后漏掉原 parent 的另一半。"""

        operator, ordering = ("<=", "DESC") if reverse else (">=", "ASC")
        cursor = self._connection.execute(
            f"""SELECT DISTINCT timestamp FROM messages
                WHERE session_id = ? AND timestamp {operator} ? ORDER BY timestamp {ordering}""",
            (session_id, anchor),
        )
        # 两个有序流共同决定连通性；只读取时间，不读取正文或遍历其他会话。
        virtual = (
            reversed(mutations[:bisect_right(mutations, anchor)])
            if reverse else iter(mutations[bisect_left(mutations, anchor):])
        )
        boundary = anchor
        try:
            for timestamp in merge((int(row[0]) for row in cursor), virtual, reverse=reverse):
                # canonical timestamp 使用毫秒；与 chunker 的 gap_seconds × 1000 保持一致。
                if abs(timestamp - boundary) > gap_seconds * 1000:
                    break
                boundary = timestamp
        finally:
            # 在连通段边界提前停止后立即释放 SQLite statement。
            cursor.close()
        return boundary

    def _iter_forward_trees(
        self,
        batch_size: int,
        scope: ScopeFilters | None = None,
    ) -> Iterator[ForwardMessageTree]:
        """只读取包含 forward element 的 canonical roots，并保留 first-wins 来源。"""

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
        """semantic 使用独立 DFS 流；无需先建立 FTS 或信任派生正文。"""

        for tree in self._iter_forward_trees(batch_size, scope):
            yield from tree.messages

    def count_forwarded_messages(self) -> int:
        """统计转发 occurrence；不把它混入普通消息数量与成员事实。"""

        return self._read_forward_inventory()[1]

    def _read_forward_inventory(self) -> tuple[int, int, tuple[tuple[str, int, str], ...]]:
        """一次遍历建立轻量覆盖清单，避免每次检索重新解析全库 JSON。"""

        revision = self.canonical_revision()
        if self._forward_inventory is not None and self._forward_inventory[0] == revision:
            return self._forward_inventory
        count = 0
        gaps: list[tuple[str, int, str]] = []
        for tree in self._iter_forward_trees(256):
            count += len(tree.messages)
            gaps.extend(
                (tree.root.session_id, tree.root.timestamp, f"{tree.root.internal_message_id}:{path}")
                for path in tree.root.unexpanded_forward_paths
            )
        # 版本跨遍历变化意味着无法给出一致覆盖事实，必须让调用方看到失败。
        if self.canonical_revision() != revision:
            raise RetrievalError("Canonical messages changed while reading forward coverage")
        self._forward_inventory = (revision, count, tuple(gaps))
        return self._forward_inventory

    def forward_content_gaps(self, scope: ScopeFilters) -> tuple[str, ...]:
        """按当前群和转发时间表达导出缺失，即使查询零命中也不宣称完整覆盖。"""

        # 缺失正文无法证明发送者或类型，覆盖事实只受已知的外层群聊/时间范围约束。
        return tuple(
            locator
            for session_id, timestamp, locator in self._read_forward_inventory()[2]
            if (scope.session_ids is None or session_id in scope.session_ids)
            and (scope.start_timestamp is None or timestamp >= scope.start_timestamp)
            and (scope.end_timestamp is None or timestamp < scope.end_timestamp)
        )

    def iter_semantic_messages(
        self, batch_size: int, *, scope: ScopeFilters | None = None
    ) -> Iterator[MessageProjection]:
        """以 cursor/fetchmany 流式读取全量 canonical projection，避免 build 一次性载入消息。"""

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
        """执行固定 group mapping；group 名不会作为 SQL 片段拼接。"""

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
        """统计普通消息与各转发位置的命中，重复转发不会被正文或 source ID 合并。"""

        return _count_lexical_hits(
            self._connection,
            query,
            get_canonical_revision=self.canonical_revision,
            ready_cache=self._lexical_ready_cache,
        )

    def read_lexical_hits(self, query: LexicalQuery) -> tuple[MessageHit, ...]:
        """FTS 只提供候选 ID/score，所有证据正文重新从 canonical root JSON 恢复。"""

        return _read_lexical_hits(
            self._connection,
            query,
            get_canonical_revision=self.canonical_revision,
            read_message_by_id=self.read_message_by_id,
            ready_cache=self._lexical_ready_cache,
        )

    def count_direct_replies_for_messages(
        self,
        messages: Sequence[MessageProjection],
        scope: ScopeFilters,
    ) -> dict[str, int]:
        """用覆盖索引批量统计消息的直接回复数，供索引视图提示展开价值。"""

        return _count_direct_replies_for_messages(self._connection, messages, scope)

    def read_message_context(
        self,
        session_id: str,
        internal_message_id: str,
        before: int,
        after: int,
    ) -> tuple[MessageProjection, ...]:
        """使用同 session 的显式 order boundary 读取 anchor 前后消息。"""

        return self._read_message_context(
            session_id=session_id,
            internal_message_id=internal_message_id,
            before=before,
            after=after,
            scope=None,
        )

    def read_message_context_scoped(
        self,
        session_id: str,
        internal_message_id: str,
        before: int,
        after: int,
        scope: ScopeFilters,
    ) -> tuple[MessageProjection, ...]:
        """只读取 trusted Scope 内的同 session context，阻止时间边界外消息进入 Tool。"""

        return self._read_message_context(
            session_id=session_id,
            internal_message_id=internal_message_id,
            before=before,
            after=after,
            scope=scope,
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
        """复用同一排序边界实现普通 context 与 scope-bound context。"""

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
            # 窗口只在同一个直接转发容器内移动，不把原始群普通邻居混成内部讨论。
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
        """直接查回复边，不让中间消息数量限制回复恢复距离。"""

        return self.read_message_replies_for_anchors((anchor,), scope, limit)

    def read_message_replies_for_anchors(
        self, anchors: tuple[MessageProjection, ...], scope: ScopeFilters, limit: int,
    ) -> tuple[MessageProjection, ...]:
        """批量按真实回复边查找，只返回当前原消息集合之外的新增回复。"""

        anchor_ids = {anchor.internal_message_id for anchor in anchors}
        ordinary = sorted({(anchor.session_id, anchor.source_message_id) for anchor in anchors
            if anchor.forward is None and anchor.source_message_id is not None})
        replies: list[MessageProjection] = []
        if ordinary:
            # 一次索引连接完成全部普通消息的关系查询，避免 N 个原消息产生 N 次群聊扫描。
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
            # 同一个 root 只解析一次；原始平台 ID 仍严格在直接 parent/container 内解释。
            tree, _ = self._read_forward_anchor(session_id, root_anchors[0].internal_message_id)
            targets = {(anchor.forward.parent_message_id, anchor.forward.container_path, anchor.source_message_id)
                for anchor in root_anchors if anchor.forward is not None}
            replies.extend(message for message in tree.messages
                if message.forward is not None and message.internal_message_id not in anchor_ids
                and (message.forward.parent_message_id, message.forward.container_path,
                    message.reply_to_source_message_id) in targets
                and self._projection_in_scope(message, scope))
        # 普通消息与转发 occurrence 使用统一稳定排序和同一返回容量。
        return tuple(sorted(replies, key=message_sort_key))[:limit]

    def read_message_reply_targets_for_anchors(
        self, anchors: tuple[MessageProjection, ...], scope: ScopeFilters, limit: int,
    ) -> tuple[MessageProjection, ...]:
        """批量按上游 reply_to_source_message_id 查找原消息，防止短回复脱离原话题被误读。"""

        return read_reply_targets_for_anchors(
            self._connection,
            anchors,
            scope,
            limit,
            read_forward_anchor=self._read_forward_anchor,
            projection_in_scope=self._projection_in_scope,
        )

    def read_member_candidates(self, query: MemberQuery) -> FindMembersResult:
        """读取 UserIdentity 与 scope 内 Membership，并保留每个候选的匹配依据。"""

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
        """按 canonical ordering 恢复 child/parent range，并严格限制返回数量。"""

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
            # 子消息的 ordinal 属于转发树；不能用相同 timestamp 混入外层 canonical 消息。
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
        """根据 occurrence locator 恢复同群 canonical root，派生表不能提供证据正文。"""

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
        """forward scope 只比较恢复后的可信字段，时间明确使用外层转发时间。"""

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
        """读取 context anchor 的限定 projection。"""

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
        """读取 range 边界所需的排序 tuple，不把 raw row 继续向上泄漏。"""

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
        """为 start/end 比较提供与 SQL ORDER BY 完全一致的 Python key。"""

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
        """生成同一排序 tuple 的严格前后边界，避免 Python 全表扫描。"""

        if operator not in ("<", ">", "<=", ">="):
            raise ValueError(f"Unsupported order boundary operator: {operator}")
        # 附加等价的闭区间 timestamp 边界让 SQLite 下推至 idx_messages_session_time，避免顶层 OR 触发整群全扫。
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
