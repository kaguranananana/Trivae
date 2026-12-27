from __future__ import annotations

import sqlite3

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS sources (
    source_id TEXT PRIMARY KEY,
    file_name TEXT NOT NULL UNIQUE,
    adapter TEXT NOT NULL,
    format_version TEXT NOT NULL,
    platform TEXT NOT NULL,
    external_chat_id TEXT NOT NULL,
    chat_name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_sessions (
    session_id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    external_chat_id TEXT NOT NULL,
    name TEXT NOT NULL,
    chat_type TEXT NOT NULL,
    self_uid TEXT,
    self_uin TEXT,
    first_message_timestamp INTEGER,
    last_message_timestamp INTEGER,
    UNIQUE(platform, external_chat_id)
);

CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    platform_user_id TEXT NOT NULL,
    platform_uin TEXT,
    display_name TEXT,
    nickname TEXT,
    remark TEXT,
    last_seen_timestamp INTEGER,
    UNIQUE(platform, platform_user_id)
);

CREATE TABLE IF NOT EXISTS memberships (
    session_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    display_name TEXT,
    nickname TEXT,
    group_card TEXT,
    remark TEXT,
    first_seen_timestamp INTEGER,
    last_seen_timestamp INTEGER,
    PRIMARY KEY(session_id, user_id),
    FOREIGN KEY(session_id) REFERENCES chat_sessions(session_id),
    FOREIGN KEY(user_id) REFERENCES users(user_id)
);

CREATE TABLE IF NOT EXISTS import_batches (
    batch_id TEXT PRIMARY KEY,
    source_id TEXT,
    session_id TEXT,
    source_file TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    received_count INTEGER NOT NULL DEFAULT 0,
    inserted_count INTEGER NOT NULL DEFAULT 0,
    enriched_count INTEGER NOT NULL DEFAULT 0,
    duplicate_count INTEGER NOT NULL DEFAULT 0,
    conflict_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    error_message TEXT,
    FOREIGN KEY(source_id) REFERENCES sources(source_id),
    FOREIGN KEY(session_id) REFERENCES chat_sessions(session_id)
);

CREATE TABLE IF NOT EXISTS messages (
    internal_message_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    source_message_id TEXT,
    fallback_identity_key TEXT,
    seq INTEGER,
    timestamp INTEGER NOT NULL,
    message_type TEXT NOT NULL,
    content_text TEXT NOT NULL,
    content_json TEXT NOT NULL,
    raw_payload_json TEXT NOT NULL,
    canonical_projection_json TEXT NOT NULL,
    sender_user_id TEXT,
    sender_platform_id TEXT,
    sender_uin TEXT,
    sender_name TEXT,
    sender_nickname TEXT,
    sender_group_card TEXT,
    sender_remark TEXT,
    reply_to_source_message_id TEXT,
    recalled INTEGER NOT NULL,
    system INTEGER NOT NULL,
    canonical_source_id TEXT NOT NULL,
    canonical_source_record_index INTEGER NOT NULL,
    UNIQUE(session_id, source_message_id),
    FOREIGN KEY(session_id) REFERENCES chat_sessions(session_id),
    FOREIGN KEY(sender_user_id) REFERENCES users(user_id),
    FOREIGN KEY(canonical_source_id) REFERENCES sources(source_id)
);

CREATE TABLE IF NOT EXISTS message_sources (
    occurrence_id INTEGER PRIMARY KEY AUTOINCREMENT,
    internal_message_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_record_index INTEGER NOT NULL,
    is_canonical INTEGER NOT NULL,
    FOREIGN KEY(internal_message_id) REFERENCES messages(internal_message_id),
    FOREIGN KEY(source_id) REFERENCES sources(source_id),
    UNIQUE(internal_message_id, source_id, source_record_index)
);

CREATE TABLE IF NOT EXISTS message_variants (
    variant_id INTEGER PRIMARY KEY AUTOINCREMENT,
    internal_message_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_record_index INTEGER NOT NULL,
    variant_kind TEXT NOT NULL,
    canonical_projection_json TEXT NOT NULL,
    raw_payload_json TEXT,
    FOREIGN KEY(internal_message_id) REFERENCES messages(internal_message_id),
    FOREIGN KEY(source_id) REFERENCES sources(source_id),
    UNIQUE(internal_message_id, source_id, source_record_index)
);

CREATE TABLE IF NOT EXISTS import_errors (
    error_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    source_id TEXT,
    source_record_index INTEGER,
    error_code TEXT NOT NULL,
    error_message TEXT NOT NULL,
    raw_locator TEXT,
    FOREIGN KEY(batch_id) REFERENCES import_batches(batch_id),
    FOREIGN KEY(source_id) REFERENCES sources(source_id)
);

CREATE INDEX IF NOT EXISTS idx_messages_session_time
    ON messages(session_id, timestamp, seq, internal_message_id);
CREATE INDEX IF NOT EXISTS idx_messages_time
    ON messages(timestamp, seq, internal_message_id);
CREATE INDEX IF NOT EXISTS idx_messages_forward_roots
    ON messages(session_id, timestamp, seq, internal_message_id)
    WHERE instr(content_json, '"type":"forward"') > 0;
CREATE INDEX IF NOT EXISTS idx_messages_session_reply
    ON messages(session_id, reply_to_source_message_id, timestamp, seq, internal_message_id);
CREATE INDEX IF NOT EXISTS idx_message_sources_message
    ON message_sources(internal_message_id);
CREATE INDEX IF NOT EXISTS idx_message_sources_source_record
    ON message_sources(source_id, source_record_index);
CREATE INDEX IF NOT EXISTS idx_import_batches_source
    ON import_batches(source_file, started_at);
"""


def _normalize_sql(sql: str) -> str:
    return " ".join(sql.split())


def _ensure_trigger(connection: sqlite3.Connection, name: str, create_sql: str) -> bool:
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = ?",
        (name,),
    ).fetchone()
    if row is not None and isinstance(row[0], str) and _normalize_sql(row[0]) == _normalize_sql(create_sql):
        return False
    connection.execute(f"DROP TRIGGER IF EXISTS {name}")
    connection.execute(create_sql)
    return True


def _meta_in_sync(connection: sqlite3.Connection, required_keys: tuple[str, ...], rev_key: str) -> bool:
    placeholders = ", ".join("?" for _ in (*required_keys, "canonical_revision", rev_key))
    rows = dict(
        connection.execute(
            f"SELECT key, value FROM trivae_derived_meta WHERE key IN ({placeholders})",
            (*required_keys, "canonical_revision", rev_key),
        ).fetchall()
    )
    return (
        all(k in rows for k in (*required_keys, "canonical_revision"))
        and rows.get(rev_key) == rows.get("canonical_revision")
    )


def ensure_canonical_revision(connection: sqlite3.Connection) -> None:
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
    connection.execute("INSERT OR IGNORE INTO trivae_derived_meta(key, value) VALUES ('canonical_revision', '0')")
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
    columns = [str(row[1]) for row in connection.execute("PRAGMA table_info(messages)")]
    changed = " OR ".join(f'OLD."{column}" IS NOT NEW."{column}"' for column in columns)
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
    session_synced = _meta_in_sync(connection, (), "session_message_counts_revision")
    need_session_backfill = session_counts_table_missing or rebuilt_trigger or not session_synced
    need_global_backfill = rebuilt_trigger or not _meta_in_sync(
        connection, ("canonical_message_count",), "canonical_message_count_revision"
    )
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
        if need_session_backfill or session_synced:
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
