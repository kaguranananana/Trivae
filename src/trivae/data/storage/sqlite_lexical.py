"""SQLite词法主索引、独立Han单字索引与合并转发投影的事务重建边界。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from trivae.data.ingestion.qq_forward import FORWARD_PROJECTION_VERSION, _own_content_text, project_forward_tree
from trivae.data.model import CanonicalMessage
from trivae.data.storage.sqlite_forward import (
    FORWARD_CONTENT_PREDICATE,
    FORWARDED_SCHEMA_SQL,
    ensure_canonical_revision,
)
from trivae.data.storage.sqlite_lexical_text import (
    FTS_TOKENIZER_STRATEGY_ID,
    normalize_lexical_index_text,
    normalize_lexical_unigram_text,
)
from trivae.data.storage.sqlite_pragmas import configure_sqlite_connection
from trivae.data.storage.sqlite_read import ORDER_BY_SQL, PROJECTION_COLUMNS, _row_to_forward_tree
from trivae.retrieval.structured import LexicalIndexError, MessageProjection


@dataclass(frozen=True)
class LexicalIndexStats:
    """一次 derived rebuild 的摘要；canonical 与内部 occurrence 单独计数。"""

    indexed_messages: int
    rebuild_latency_ms: float
    fts5_available: bool
    canonical_messages: int = 0
    forwarded_messages: int = 0
    unexpanded_forward_nodes: int = 0


class SQLiteLexicalIndex:
    """只拥有 FTS 与转发投影，不向 canonical messages 插入内部子消息。"""

    def __init__(self, database_path: Path) -> None:
        self._connection = sqlite3.connect(str(database_path), check_same_thread=False)
        configure_sqlite_connection(self._connection, readonly=False)

    def close(self) -> None:
        """关闭 derived-index connection。"""

        self._connection.close()

    def probe_fts5(self) -> bool:
        """实际探测当前 SQLite runtime，而不是凭版本号猜测能力。"""

        try:
            self._connection.execute("CREATE VIRTUAL TABLE temp.trivae_fts5_probe USING fts5(content)")
            self._connection.execute("DROP TABLE temp.trivae_fts5_probe")
            return True
        except sqlite3.OperationalError:
            return False

    def rebuild(self) -> LexicalIndexStats:
        """在一个事务中替换投影、FTS 和版本；任何解析/写入失败保留旧索引。"""

        if not self.probe_fts5():
            raise LexicalIndexError("Current SQLite runtime does not provide FTS5")
        started = perf_counter()
        self._connection.execute("BEGIN")
        try:
            ensure_canonical_revision(self._connection)
            # writer 事务内读取 revision，期间 canonical 写入无法交叉提交。
            revision_row = self._connection.execute(
                "SELECT value FROM trivae_derived_meta WHERE key = 'canonical_revision'"
            ).fetchone()
            canonical_row = self._connection.execute("SELECT COUNT(*) AS total FROM messages").fetchone()
            if revision_row is None or canonical_row is None:
                raise LexicalIndexError("Canonical revision/count is unavailable")
            canonical_count = int(canonical_row["total"])
            self._connection.execute("DROP TABLE IF EXISTS messages_fts")
            self._connection.execute("DROP TABLE IF EXISTS messages_han_fts")
            self._connection.execute("DROP TABLE IF EXISTS forwarded_messages")
            self._connection.execute(FORWARDED_SCHEMA_SQL)
            self._connection.execute(
                "CREATE INDEX idx_forwarded_session_time ON forwarded_messages(session_id, timestamp, seq)"
            )
            # 两种查询各有自己的主索引；单字频次不改变原bigram文档长度和BM25。
            for table in ("messages_fts", "messages_han_fts"):
                self._connection.execute(
                    f"CREATE VIRTUAL TABLE {table} USING fts5("
                    "internal_message_id UNINDEXED, session_id UNINDEXED, "
                    "source_message_id UNINDEXED, content_text, tokenize='unicode61')"
                )
            self._connection.create_function("trivae_han_unigrams", 1, normalize_lexical_unigram_text)
            self._connection.create_function("trivae_normalize_lexical_text", 1, normalize_lexical_index_text)
            self._connection.create_function(
                "trivae_forward_own_text", 1, lambda content: _own_content_text(json.loads(content))
            )
            # 普通消息沿用原正文；forward 容器只索引真实 text element，不索引 preview。
            self._connection.execute(
                f"""
                INSERT INTO messages_fts(internal_message_id, session_id, source_message_id, content_text)
                SELECT m.internal_message_id, m.session_id, m.source_message_id,
                       trivae_normalize_lexical_text(
                           CASE WHEN {FORWARD_CONTENT_PREDICATE}
                           THEN trivae_forward_own_text(m.content_json) ELSE m.content_text END
                       )
                FROM messages AS m
                """
            )
            # 单字索引仅保存含Han正文的消息，空文本/英文无需重复占用索引空间。
            self._connection.execute(
                f"""
                WITH source AS MATERIALIZED (
                    SELECT m.internal_message_id, m.session_id, m.source_message_id,
                           trivae_han_unigrams(CASE WHEN {FORWARD_CONTENT_PREDICATE}
                           THEN trivae_forward_own_text(m.content_json) ELSE m.content_text END) AS chars
                    FROM messages AS m
                )
                INSERT INTO messages_han_fts
                SELECT internal_message_id, session_id, source_message_id, chars FROM source
                WHERE chars <> ''
                """
            )
            cursor = self._connection.execute(
                f"""
                SELECT {PROJECTION_COLUMNS}
                FROM messages AS m
                INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
                WHERE {FORWARD_CONTENT_PREDICATE}
                ORDER BY m.session_id ASC, {ORDER_BY_SQL}
                """
            )
            forwarded_count = 0
            missing_count = 0
            while rows := cursor.fetchmany(256):
                for row in rows:
                    tree = _row_to_forward_tree(row)
                    missing_count += len(tree.root.unexpanded_forward_paths)
                    for message in tree.messages:
                        _insert_forwarded_projection(self._connection, message)
                        forwarded_count += 1
            indexed_row = self._connection.execute("SELECT COUNT(*) AS total FROM messages_fts").fetchone()
            if indexed_row is None or int(indexed_row["total"]) != canonical_count + forwarded_count:
                raise LexicalIndexError("FTS5 rebuild count does not match canonical plus forward occurrences")
            # 索引版本与精确 revision 必须一起提交，不能让读取端接受半完成的新投影。
            self._connection.executemany(
                """
                INSERT INTO trivae_derived_meta(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (
                    ("lexical_tokenizer_strategy", FTS_TOKENIZER_STRATEGY_ID),
                    ("lexical_forward_projection", FORWARD_PROJECTION_VERSION),
                    ("lexical_canonical_revision", str(revision_row["value"])),
                    ("lexical_canonical_count", str(canonical_count)),
                    ("lexical_forwarded_count", str(forwarded_count)),
                    ("lexical_unexpanded_forward_nodes", str(missing_count)),
                ),
            )
            self._connection.commit()
        except Exception:
            # DROP/CREATE、投影与 FTS 内容都受同一事务保护，失败不损坏原来的可用索引。
            self._connection.rollback()
            raise
        return LexicalIndexStats(
            indexed_messages=canonical_count + forwarded_count,
            rebuild_latency_ms=(perf_counter() - started) * 1000,
            fts5_available=True,
            canonical_messages=canonical_count,
            forwarded_messages=forwarded_count,
            unexpanded_forward_nodes=missing_count,
        )

    def drop(self) -> None:
        """只删除可重建的数据，保留单调 canonical revision 及其触发器。"""

        self._connection.execute("DROP TABLE IF EXISTS messages_fts")
        self._connection.execute("DROP TABLE IF EXISTS messages_han_fts")
        self._connection.execute("DROP TABLE IF EXISTS forwarded_messages")
        self._connection.execute("DELETE FROM trivae_derived_meta WHERE key LIKE 'lexical_%'")
        self._connection.commit()


_REQUIRED_LEXICAL_TABLES = frozenset({
    "messages_fts",
    "messages_han_fts",
    "forwarded_messages",
    "trivae_derived_meta",
})


def _insert_forwarded_projection(connection: sqlite3.Connection, message: MessageProjection) -> None:
    """将单条转发子消息写入 forwarded_messages 与双词法索引；rebuild 与实时入库共用。"""

    provenance = message.forward
    if provenance is None:
        raise LexicalIndexError("Forward projection is missing its canonical locator")
    connection.execute(
        """
        INSERT INTO forwarded_messages VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        )
        """,
        (
            message.internal_message_id, message.session_id, message.source_message_id,
            message.sender_user_id, message.sender_platform_id, message.sender_uin,
            message.sender_name, message.timestamp, message.seq, message.message_type,
            message.normalized_content, message.reply_to_source_message_id,
            int(message.recalled), int(message.system), provenance.root_message_id,
            provenance.parent_message_id, provenance.path, provenance.original_timestamp,
            provenance.source_file, provenance.source_record_index,
            json.dumps(message.unexpanded_forward_paths, ensure_ascii=False),
        ),
    )
    connection.execute(
        "INSERT INTO messages_fts(internal_message_id, session_id, source_message_id, content_text) VALUES (?, ?, ?, ?)",
        (
            message.internal_message_id, message.session_id, message.source_message_id,
            normalize_lexical_index_text(message.normalized_content),
        ),
    )
    unigrams = normalize_lexical_unigram_text(message.normalized_content)
    if unigrams:
        connection.execute(
            "INSERT INTO messages_han_fts(internal_message_id, session_id, source_message_id, content_text) VALUES (?, ?, ?, ?)",
            (message.internal_message_id, message.session_id, message.source_message_id, unigrams),
        )


def _synced_lexical_counts(
    connection: sqlite3.Connection,
    *,
    revision_before: int,
) -> tuple[int, int, int] | None:
    """确认派生词法索引在本次写入前已完整且同步；未同步时绝不伪造就绪水位。"""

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
        str(row[0]): str(row[1])
        for row in connection.execute(
            "SELECT key, value FROM trivae_derived_meta WHERE key LIKE 'lexical_%'"
        ).fetchall()
    }
    if (
        metadata.get("lexical_tokenizer_strategy") != FTS_TOKENIZER_STRATEGY_ID
        or metadata.get("lexical_forward_projection") != FORWARD_PROJECTION_VERSION
        or metadata.get("lexical_canonical_revision") != str(revision_before)
    ):
        return None
    raw_count = metadata.get("lexical_canonical_count")
    raw_forwarded = metadata.get("lexical_forwarded_count")
    if (
        raw_count is None
        or not raw_count.isdigit()
        or raw_forwarded is None
        or not raw_forwarded.isdigit()
    ):
        return None
    raw_unexpanded = metadata.get("lexical_unexpanded_forward_nodes", "0")
    unexpanded = int(raw_unexpanded) if raw_unexpanded.isdigit() else 0
    return int(raw_count), int(raw_forwarded), unexpanded


def sync_lexical_inserted_message(
    connection: sqlite3.Connection,
    message: CanonicalMessage,
    *,
    revision_before: int,
) -> bool:
    """在同一写入事务内将单条新插入消息（含展开后的合并转发子树）增量写入 FTS5。"""

    counts = _synced_lexical_counts(connection, revision_before=revision_before)
    if counts is None:
        return False
    prev_canonical_count, prev_forwarded_count, prev_unexpanded = counts

    forwarded_children: tuple[MessageProjection, ...] = ()
    added_unexpanded = 0
    if '"type":"forward"' in message.content_json:
        content = json.loads(message.content_json)
        if not isinstance(content, dict):
            return False
        own_text = _own_content_text(content)
        source_row = connection.execute(
            "SELECT file_name FROM sources WHERE source_id = ?",
            (message.canonical_source_id,),
        ).fetchone()
        source_file = str(source_row[0]) if source_row is not None and source_row[0] is not None else None
        root = MessageProjection(
            internal_message_id=message.internal_message_id,
            session_id=message.session_id,
            source_message_id=message.source_message_id,
            sender_user_id=message.sender_user_id,
            sender_platform_id=message.sender_platform_id,
            sender_uin=message.sender_uin,
            sender_name=message.sender_name,
            timestamp=message.timestamp,
            seq=message.seq,
            message_type=message.message_type,
            normalized_content=own_text,
            reply_to_source_message_id=message.reply_to_source_message_id,
            recalled=message.recalled,
            system=message.system,
        )
        tree = project_forward_tree(
            root,
            content,
            source_file=source_file,
            source_record_index=message.canonical_source_record_index,
        )
        forwarded_children = tree.messages
        added_unexpanded = len(tree.root.unexpanded_forward_paths)
    else:
        own_text = message.content_text

    connection.execute(
        "INSERT INTO messages_fts(internal_message_id, session_id, source_message_id, content_text) "
        "VALUES (?, ?, ?, ?)",
        (
            message.internal_message_id,
            message.session_id,
            message.source_message_id,
            normalize_lexical_index_text(own_text),
        ),
    )
    unigrams = normalize_lexical_unigram_text(own_text)
    if unigrams:
        connection.execute(
            "INSERT INTO messages_han_fts(internal_message_id, session_id, source_message_id, content_text) "
            "VALUES (?, ?, ?, ?)",
            (
                message.internal_message_id,
                message.session_id,
                message.source_message_id,
                unigrams,
            ),
        )
    for child in forwarded_children:
        _insert_forwarded_projection(connection, child)

    revision_row = connection.execute(
        "SELECT value FROM trivae_derived_meta WHERE key = 'canonical_revision'"
    ).fetchone()
    if revision_row is None:
        return False
    connection.executemany(
        """
        INSERT INTO trivae_derived_meta(key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (
            ("lexical_canonical_revision", str(revision_row[0])),
            ("lexical_canonical_count", str(prev_canonical_count + 1)),
            ("lexical_forwarded_count", str(prev_forwarded_count + len(forwarded_children))),
            ("lexical_unexpanded_forward_nodes", str(prev_unexpanded + added_unexpanded)),
        ),
    )
    return True


def sync_lexical_enriched_forward_message(
    connection: sqlite3.Connection,
    message: CanonicalMessage,
    *,
    revision_before: int,
) -> bool:
    """当既有未展开合并转发收到单调补齐的子树时，增量补写新增子消息并推进词法水位。"""

    counts = _synced_lexical_counts(connection, revision_before=revision_before)
    if counts is None or '"type":"forward"' not in message.content_json:
        return False
    _prev_canonical_count, prev_forwarded_count, _prev_unexpanded = counts
    content = json.loads(message.content_json)
    if not isinstance(content, dict):
        return False
    source_row = connection.execute(
        "SELECT file_name FROM sources WHERE source_id = ?",
        (message.canonical_source_id,),
    ).fetchone()
    source_file = str(source_row[0]) if source_row is not None and source_row[0] is not None else None
    root = MessageProjection(
        internal_message_id=message.internal_message_id,
        session_id=message.session_id,
        source_message_id=message.source_message_id,
        sender_user_id=message.sender_user_id,
        sender_platform_id=message.sender_platform_id,
        sender_uin=message.sender_uin,
        sender_name=message.sender_name,
        timestamp=message.timestamp,
        seq=message.seq,
        message_type=message.message_type,
        normalized_content=_own_content_text(content),
        reply_to_source_message_id=message.reply_to_source_message_id,
        recalled=message.recalled,
        system=message.system,
    )
    tree = project_forward_tree(
        root,
        content,
        source_file=source_file,
        source_record_index=message.canonical_source_record_index,
    )
    existing_ids = {
        str(row[0])
        for row in connection.execute(
            "SELECT internal_message_id FROM forwarded_messages WHERE root_message_id = ?",
            (message.internal_message_id,),
        ).fetchall()
    }
    added = 0
    for child in tree.messages:
        if child.internal_message_id in existing_ids:
            connection.execute(
                "UPDATE forwarded_messages SET seq = ?, unexpanded_forward_paths_json = ? "
                "WHERE internal_message_id = ?",
                (
                    child.seq,
                    json.dumps(child.unexpanded_forward_paths, ensure_ascii=False),
                    child.internal_message_id,
                ),
            )
            continue
        _insert_forwarded_projection(connection, child)
        added += 1
    revision_row = connection.execute(
        "SELECT value FROM trivae_derived_meta WHERE key = 'canonical_revision'"
    ).fetchone()
    if revision_row is None:
        return False
    connection.executemany(
        """
        INSERT INTO trivae_derived_meta(key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (
            ("lexical_canonical_revision", str(revision_row[0])),
            ("lexical_forwarded_count", str(prev_forwarded_count + added)),
        ),
    )
    return True


def sync_lexical_metadata_revision(
    connection: sqlite3.Connection,
    *,
    revision_before: int,
) -> bool:
    """对不改变索引正文的元数据更新（如撤回标记）推进词法 revision 水位。"""

    if _synced_lexical_counts(connection, revision_before=revision_before) is None:
        return False
    revision_row = connection.execute(
        "SELECT value FROM trivae_derived_meta WHERE key = 'canonical_revision'"
    ).fetchone()
    if revision_row is None:
        return False
    connection.execute(
        """
        INSERT INTO trivae_derived_meta(key, value) VALUES ('lexical_canonical_revision', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (str(revision_row[0]),),
    )
    return True
