"""合并转发派生投影的 schema 与 canonical 变更版本，不拥有原始消息事实。"""

from __future__ import annotations

import json
import sqlite3
from bisect import bisect_left, bisect_right
from heapq import merge

from trivae.data.ingestion.qq_forward import _own_content_text
from trivae.data.storage.sqlite_pragmas import read_snapshot as _read_snapshot
from trivae.retrieval.structured import RetrievalError

# Canonical parser 固定采用紧凑 JSON；按 element type 扫描，不能依赖外层 message_type。
FORWARD_CONTENT_PREDICATE = """instr(m.content_json, '"type":"forward"') > 0"""

# 词法索引和补读都以发言者实际写下的正文为准，转发预览不占后文名额。
OWN_CONTENT_SQL = f"""CASE WHEN {FORWARD_CONTENT_PREDICATE}
    THEN trivae_forward_own_text(m.content_json) ELSE m.content_text END"""


def register_forward_own_text(connection: sqlite3.Connection) -> None:
    connection.create_function("trivae_forward_own_text", 1, lambda content: _own_content_text(json.loads(content)))


FORWARDED_SCHEMA_SQL = """
CREATE TABLE forwarded_messages (
    internal_message_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    source_message_id TEXT,
    sender_user_id TEXT,
    sender_platform_id TEXT,
    sender_uin TEXT,
    sender_name TEXT,
    timestamp INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    message_type TEXT NOT NULL,
    content_text TEXT NOT NULL,
    reply_to_source_message_id TEXT,
    recalled INTEGER NOT NULL,
    system INTEGER NOT NULL,
    root_message_id TEXT NOT NULL,
    parent_message_id TEXT NOT NULL,
    path TEXT NOT NULL,
    original_timestamp INTEGER,
    source_file TEXT,
    source_record_index INTEGER,
    unexpanded_forward_paths_json TEXT NOT NULL
)
"""


def _normalize_sql(sql: str) -> str:
    return " ".join(sql.split())


def _ensure_trigger(connection: sqlite3.Connection, name: str, create_sql: str) -> bool:
    """仅在触发器缺失或定义变更时重建，避免每次启动触发排他锁与 schema_version 递增；返回是否发生了重建。"""

    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = ?",
        (name,),
    ).fetchone()
    if row is not None and isinstance(row[0], str) and _normalize_sql(row[0]) == _normalize_sql(create_sql):
        return False
    connection.execute(f"DROP TRIGGER IF EXISTS {name}")
    connection.execute(create_sql)
    return True


def _count_meta_in_sync(connection: sqlite3.Connection) -> bool:
    rows = dict(
        connection.execute(
            """SELECT key, value FROM trivae_derived_meta
               WHERE key IN ('canonical_revision', 'canonical_message_count', 'canonical_message_count_revision')"""
        ).fetchall()
    )
    return (
        "canonical_message_count" in rows
        and "canonical_revision" in rows
        and rows.get("canonical_message_count_revision") == rows.get("canonical_revision")
    )


def _session_counts_in_sync(connection: sqlite3.Connection) -> bool:
    rows = dict(
        connection.execute(
            """SELECT key, value FROM trivae_derived_meta
               WHERE key IN ('canonical_revision', 'session_message_counts_revision')"""
        ).fetchall()
    )
    return (
        "canonical_revision" in rows
        and rows.get("session_message_counts_revision") == rows.get("canonical_revision")
    )


def ensure_canonical_revision(connection: sqlite3.Connection) -> None:
    """安装单调版本追踪与 O(1) 全局/分群消息计数；相同消息数量的正文或来源修改也必须使索引失效。"""

    connection.execute(
        "CREATE TABLE IF NOT EXISTS trivae_derived_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    session_counts_table_missing = (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_message_counts'"
        ).fetchone()
        is None
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS session_message_counts (
            session_id TEXT PRIMARY KEY,
            message_count INTEGER NOT NULL
        )"""
    )
    # 只在首次初始化写 0；删除派生索引、重新打开数据库或 rebuild 都不能重置版本。
    connection.execute("INSERT OR IGNORE INTO trivae_derived_meta(key, value) VALUES ('canonical_revision', '0')")
    # 首次安装记录当前水位；旧索引若早于此水位，必须显式重建，不能猜测缺失历史。
    connection.execute(
        """INSERT OR IGNORE INTO trivae_derived_meta(key, value)
           SELECT 'semantic_changes_baseline_revision', value FROM trivae_derived_meta
           WHERE key = 'canonical_revision'"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS canonical_message_changes (
            revision INTEGER PRIMARY KEY,
            old_session_id TEXT,
            old_timestamp INTEGER,
            new_session_id TEXT,
            new_timestamp INTEGER
        )"""
    )
    # UPDATE 只有字段真实变化才推进版本，避免幂等写入制造无用索引义务。
    columns = [str(row[1]) for row in connection.execute("PRAGMA table_info(messages)")]
    changed = " OR ".join(f'OLD."{column}" IS NOT NEW."{column}"' for column in columns)
    # 仅当计数水位与递增前的 canonical_revision 连续对齐时才推进，防止回滚期间旧触发器写入后被群名触发器误标为同步。
    prev_rev_subquery = "(SELECT CAST(value AS INTEGER) - 1 FROM trivae_derived_meta WHERE key = 'canonical_revision')"
    sync_count_rev_stmt = (
        "UPDATE trivae_derived_meta "
        "SET value = (SELECT value FROM trivae_derived_meta WHERE key = 'canonical_revision') "
        "WHERE key IN ('canonical_message_count_revision', 'session_message_counts_revision') "
        f"AND CAST(value AS INTEGER) = {prev_rev_subquery};"
    )
    session_synced_guard = (
        "EXISTS (SELECT 1 FROM trivae_derived_meta "
        "WHERE key = 'session_message_counts_revision' "
        f"AND CAST(value AS INTEGER) = {prev_rev_subquery})"
    )
    session_count_stmts = {
        "INSERT": (
            "INSERT OR IGNORE INTO session_message_counts(session_id, message_count) "
            f"SELECT NEW.session_id, 0 WHERE {session_synced_guard}; "
            "UPDATE session_message_counts SET message_count = message_count + 1 "
            f"WHERE session_id = NEW.session_id AND {session_synced_guard};"
        ),
        "UPDATE": (
            "UPDATE session_message_counts SET message_count = MAX(0, message_count - 1) "
            f"WHERE OLD.session_id IS NOT NEW.session_id AND session_id = OLD.session_id AND {session_synced_guard}; "
            "INSERT OR IGNORE INTO session_message_counts(session_id, message_count) "
            f"SELECT NEW.session_id, 0 WHERE OLD.session_id IS NOT NEW.session_id AND {session_synced_guard}; "
            "UPDATE session_message_counts SET message_count = message_count + 1 "
            f"WHERE OLD.session_id IS NOT NEW.session_id AND session_id = NEW.session_id AND {session_synced_guard};"
        ),
        "DELETE": (
            "UPDATE session_message_counts SET message_count = MAX(0, message_count - 1) "
            f"WHERE session_id = OLD.session_id AND {session_synced_guard};"
        ),
    }
    locations = {
        "INSERT": ("NULL, NULL, NEW.session_id, NEW.timestamp", "+ 1"),
        "UPDATE": ("OLD.session_id, OLD.timestamp, NEW.session_id, NEW.timestamp", None),
        "DELETE": ("OLD.session_id, OLD.timestamp, NULL, NULL", "- 1"),
    }
    rebuilt_trigger = False
    for operation, (location, count_delta) in locations.items():
        # 替换旧版仅计数 trigger；修订、全局/分群计数、同步水位与位置记录始终由同一个 trigger 原子推进。
        trigger = f"trivae_canonical_revision_{operation.lower()}"
        condition = f"WHEN {changed}" if operation == "UPDATE" else ""
        count_stmt = (
            f"UPDATE trivae_derived_meta SET value = CAST(CAST(value AS INTEGER) {count_delta} AS TEXT) "
            "WHERE key = 'canonical_message_count' "
            "AND EXISTS (SELECT 1 FROM trivae_derived_meta "
            "WHERE key = 'canonical_message_count_revision' "
            f"AND CAST(value AS INTEGER) = {prev_rev_subquery});"
            if count_delta is not None
            else ""
        )
        create_sql = f"""
            CREATE TRIGGER {trigger}
            AFTER {operation} ON messages
            {condition}
            BEGIN
                UPDATE trivae_derived_meta SET value = CAST(value AS INTEGER) + 1
                WHERE key = 'canonical_revision';
                {count_stmt}
                {session_count_stmts[operation]}
                {sync_count_rev_stmt}
                INSERT INTO canonical_message_changes
                SELECT CAST(value AS INTEGER), {location}
                FROM trivae_derived_meta WHERE key = 'canonical_revision';
            END
        """
        rebuilt_trigger = _ensure_trigger(connection, trigger, create_sql) or rebuilt_trigger
    # 群名进入 embedding header；时间摘要或相同群名的重复 upsert 不属于语义变更。
    rebuilt_trigger = (
        _ensure_trigger(
            connection,
            "trivae_canonical_session_name",
            f"""CREATE TRIGGER trivae_canonical_session_name
            AFTER UPDATE OF name ON chat_sessions
            WHEN OLD.name IS NOT NEW.name
            BEGIN
                UPDATE trivae_derived_meta SET value = CAST(value AS INTEGER) + 1
                WHERE key = 'canonical_revision';
                {sync_count_rev_stmt}
                INSERT INTO canonical_message_changes
                SELECT CAST(value AS INTEGER), OLD.session_id, NULL, NEW.session_id, NULL
                FROM trivae_derived_meta WHERE key = 'canonical_revision';
            END""",
        )
        or rebuilt_trigger
    )
    need_session_backfill = (
        session_counts_table_missing or rebuilt_trigger or not _session_counts_in_sync(connection)
    )
    need_global_backfill = rebuilt_trigger or not _count_meta_in_sync(connection)
    # 仅在首次建表、触发器变更（含回滚旧版本后重新升级）或计数水位失步时重算 O(1) 计数，且只扫一次索引。
    if need_session_backfill:
        connection.execute("DELETE FROM session_message_counts")
        connection.execute(
            """INSERT INTO session_message_counts(session_id, message_count)
               SELECT session_id, COUNT(*) FROM messages GROUP BY session_id"""
        )
        connection.execute(
            """INSERT OR REPLACE INTO trivae_derived_meta(key, value)
               SELECT 'session_message_counts_revision', value FROM trivae_derived_meta
               WHERE key = 'canonical_revision'"""
        )
    if need_global_backfill:
        if need_session_backfill or _session_counts_in_sync(connection):
            connection.execute(
                """INSERT OR REPLACE INTO trivae_derived_meta(key, value)
                   SELECT 'canonical_message_count', CAST(COALESCE(SUM(message_count), 0) AS TEXT)
                   FROM session_message_counts"""
            )
        else:
            connection.execute(
                """INSERT OR REPLACE INTO trivae_derived_meta(key, value)
                   SELECT 'canonical_message_count', CAST(COUNT(*) AS TEXT) FROM messages"""
            )
        connection.execute(
            """INSERT OR REPLACE INTO trivae_derived_meta(key, value)
               SELECT 'canonical_message_count_revision', value FROM trivae_derived_meta
               WHERE key = 'canonical_revision'"""
        )


def _semantic_connected_boundary(
    connection: sqlite3.Connection,
    session_id: str,
    anchor: int,
    mutations: list[int],
    gap_seconds: int,
    *,
    reverse: bool,
) -> int:
    """将已删除的旧时间戳作为虚拟连接点，避免删除桥接消息后漏掉原 parent 的另一半。"""

    operator, ordering = ("<=", "DESC") if reverse else (">=", "ASC")
    cursor = connection.execute(
        f"""SELECT DISTINCT timestamp FROM messages
            WHERE session_id = ? AND timestamp {operator} ? ORDER BY timestamp {ordering}""",
        (session_id, anchor),
    )
    virtual = (
        reversed(mutations[: bisect_right(mutations, anchor)])
        if reverse
        else iter(mutations[bisect_left(mutations, anchor) :])
    )
    boundary = anchor
    try:
        for timestamp in merge((int(row[0]) for row in cursor), virtual, reverse=reverse):
            if abs(timestamp - boundary) > gap_seconds * 1000:
                break
            boundary = timestamp
    finally:
        cursor.close()
    return boundary


def read_semantic_change_ranges(
    connection: sqlite3.Connection,
    get_canonical_revision: object,
    since_revision: int,
    gap_seconds: int,
) -> tuple[tuple[str, int | None, int | None], ...]:
    """用持久旧、新位置与当前消息合并连通段，只扫描受影响时间邻域。"""

    if isinstance(since_revision, bool) or not isinstance(since_revision, int) or since_revision < 0:
        raise ValueError("since_revision must be non-negative")
    if isinstance(gap_seconds, bool) or not isinstance(gap_seconds, int) or gap_seconds < 0:
        raise ValueError("gap_seconds must be non-negative")
    assert callable(get_canonical_revision)
    with _read_snapshot(connection):
        revision = int(get_canonical_revision())
        try:
            baseline = connection.execute(
                "SELECT value FROM trivae_derived_meta WHERE key = 'semantic_changes_baseline_revision'"
            ).fetchone()
            rows = connection.execute(
                "SELECT * FROM canonical_message_changes WHERE revision > ? AND revision <= ? ORDER BY revision",
                (since_revision, revision),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            raise RetrievalError(f"Semantic mutation history is unavailable; rebuild the index: {exc}") from exc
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
                if covered_end is not None and timestamp <= covered_end:
                    continue
                start = _semantic_connected_boundary(connection, session, timestamp, timestamps, gap_seconds, reverse=True)
                end = _semantic_connected_boundary(connection, session, timestamp, timestamps, gap_seconds, reverse=False)
                ranges.append((session, start, end))
                covered_end = end
        if int(get_canonical_revision()) != revision:
            raise RetrievalError("Canonical messages changed while reading semantic mutation ranges")
        return tuple(ranges)


def read_append_only_session_min_timestamps(
    connection: sqlite3.Connection,
    since_revision: int,
    current_revision: int,
) -> dict[str, int] | None:
    """确认 (since_revision, current_revision] 内全为纯 INSERT 且无日志缺口，并返回各群最小新增时间戳。"""

    if since_revision < 0 or current_revision <= since_revision:
        return None
    try:
        baseline = connection.execute(
            "SELECT value FROM trivae_derived_meta WHERE key = 'semantic_changes_baseline_revision'"
        ).fetchone()
        if baseline is None or since_revision < int(baseline[0]):
            return None
        summary = connection.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(
                       CASE
                           WHEN old_session_id IS NULL AND old_timestamp IS NULL
                                AND new_session_id IS NOT NULL AND new_timestamp IS NOT NULL
                           THEN 1 ELSE 0
                       END
                   ) AS pure_inserts
            FROM canonical_message_changes
            WHERE revision > ? AND revision <= ?
            """,
            (since_revision, current_revision),
        ).fetchone()
        expected = current_revision - since_revision
        if summary is None or int(summary[0]) != expected or int(summary[1] or 0) != expected:
            return None
        rows = connection.execute(
            """
            SELECT new_session_id, MIN(new_timestamp)
            FROM canonical_message_changes
            WHERE revision > ? AND revision <= ?
            GROUP BY new_session_id
            """,
            (since_revision, current_revision),
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    return {str(row[0]): int(row[1]) for row in rows}


def read_session_change_min_timestamps(
    connection: sqlite3.Connection,
    since_revision: int,
    current_revision: int,
) -> dict[str, int] | None:
    """确认 (since_revision, current_revision] 无缺口且无整群改名，返回各群受影响的最小时间戳。"""

    if since_revision < 0 or current_revision <= since_revision:
        return None
    try:
        baseline = connection.execute(
            "SELECT value FROM trivae_derived_meta WHERE key = 'semantic_changes_baseline_revision'"
        ).fetchone()
        if baseline is None or since_revision < int(baseline[0]):
            return None
        summary = connection.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(
                       CASE
                           WHEN (old_session_id IS NOT NULL AND old_timestamp IS NULL)
                             OR (new_session_id IS NOT NULL AND new_timestamp IS NULL)
                           THEN 1 ELSE 0
                       END
                   ) AS whole_session_changes
            FROM canonical_message_changes
            WHERE revision > ? AND revision <= ?
            """,
            (since_revision, current_revision),
        ).fetchone()
        expected = current_revision - since_revision
        if summary is None or int(summary[0]) != expected or int(summary[1] or 0) > 0:
            return None
        rows = connection.execute(
            """
            SELECT session_id, MIN(ts) FROM (
                SELECT old_session_id AS session_id, old_timestamp AS ts
                FROM canonical_message_changes
                WHERE revision > ? AND revision <= ? AND old_session_id IS NOT NULL
                UNION ALL
                SELECT new_session_id AS session_id, new_timestamp AS ts
                FROM canonical_message_changes
                WHERE revision > ? AND revision <= ? AND new_session_id IS NOT NULL
            )
            GROUP BY session_id
            """,
            (since_revision, current_revision, since_revision, current_revision),
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    return {str(row[0]): int(row[1]) for row in rows}
