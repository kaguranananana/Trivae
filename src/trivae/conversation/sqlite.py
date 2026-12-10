"""SQLite-backed Conversation Store。

该 Store 只拥有 Conversation tables，不修改 Canonical Chat Store，也不向
Retrieval read repository 暴露写入能力。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from trivae.capabilities.contracts import CapabilityContractError, ExecutionScope
from trivae.data.storage.sqlite import utc_now
from trivae.data.storage.sqlite_pragmas import configure_sqlite_connection
from trivae.query.evidence import AnswerArtifact, scope_snapshot

from .contracts import (
    Conversation,
    ConversationMessage,
    ConversationNotFoundError,
    ConversationPersistenceError,
    ConversationScopeSelector,
    ConversationSummary,
)
from .serialization import deserialize_answer_artifact, serialize_answer_artifact
from .sqlite_queries import (
    MAX_TITLE_OVERRIDE_CHARS,
    query_conversation_message,
    query_conversation_scope,
    query_conversation_summaries,
    query_single_summary,
)

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS conversations (
    conversation_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    scope_snapshot_json TEXT,
    archived_at TEXT
);

CREATE TABLE IF NOT EXISTS conversation_messages (
    message_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    answer_artifact_json TEXT,
    UNIQUE(conversation_id, ordinal),
    FOREIGN KEY(conversation_id) REFERENCES conversations(conversation_id),
    CHECK (
        (role = 'user' AND answer_artifact_json IS NULL)
        OR (role = 'assistant' AND answer_artifact_json IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_conversation_messages_order
    ON conversation_messages(conversation_id, ordinal);
CREATE INDEX IF NOT EXISTS idx_conversations_updated
    ON conversations(updated_at DESC, conversation_id DESC);
"""

MAX_PROCESS_PROJECTION_CHARS = 32_000


class SQLiteConversationStore:
    """拥有 Conversation SQLite connection、schema 和 atomic turn transaction。"""

    def __init__(self, database_path: Path) -> None:
        # Conversation Store 自己打开连接，避免把 Canonical Store 的写权限传播到上层组件。
        database_path.parent.mkdir(parents=True, exist_ok=True)
        self.database_path = database_path
        self._lock = threading.RLock()
        self.connection = sqlite3.connect(str(database_path), check_same_thread=False)
        configure_sqlite_connection(self.connection, readonly=False, cache_kb=16_384, mmap_bytes=0)
        self.connection.executescript(SCHEMA_SQL)
        self._ensure_additive_columns()
        self.connection.commit()
        self._closed = False

    def close(self) -> None:
        """关闭 Conversation connection；重复 close 不产生额外副作用。"""

        with self._lock:
            if self._closed:
                return
            self._closed = True
            self.connection.close()

    @contextmanager
    def _transaction(self, error_message: str, *, immediate: bool = False) -> Iterator[None]:
        with self._lock:
            self._ensure_open()
            try:
                if immediate:
                    self.connection.execute("BEGIN IMMEDIATE")
                yield
                self.connection.commit()
            except sqlite3.Error as exc:
                self.connection.rollback()
                raise ConversationPersistenceError(error_message) from exc
            except Exception:
                self.connection.rollback()
                raise

    def create_conversation(self, scope: ExecutionScope | None = None) -> Conversation:
        """创建并立即提交一个带可选 scope 快照的空 conversation。"""

        with self._lock:
            self._ensure_open()
            if scope is not None and not isinstance(scope, ExecutionScope):
                raise ConversationPersistenceError("conversation scope must be an ExecutionScope or None")
            conversation_id = uuid.uuid4().hex
            timestamp = utc_now()
            scope_json = self._encode_scope(scope)
            with self._transaction("conversation creation failed"):
                self.connection.execute(
                    """
                    INSERT INTO conversations(
                        conversation_id, created_at, updated_at, scope_snapshot_json
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (conversation_id, timestamp, timestamp, scope_json),
                )
            return Conversation(conversation_id, timestamp, timestamp, scope=scope)

    def get_conversation(self, conversation_id: str) -> Conversation:
        """按稳定 ordinal 读取 conversation，不重新 hydrate 历史 Evidence。"""

        with self._lock:
            self._ensure_open()
            return self._load_conversation(conversation_id)

    def get_conversation_scope(self, conversation_id: str) -> ExecutionScope | None:
        """只读单行 scope 快照，供前置校验使用。"""

        with self._lock:
            self._ensure_open()
            normalized_id = self._normalize_identity(conversation_id, "conversation_id")
            return query_conversation_scope(self.connection, normalized_id, decode_scope=self._decode_scope)

    def get_summary(self, conversation_id: str) -> ConversationSummary:
        """按主键单次 SQL 读取单条会话摘要。"""

        with self._lock:
            self._ensure_open()
            normalized_id = self._normalize_identity(conversation_id, "conversation_id")
            return query_single_summary(self.connection, normalized_id, decode_scope=self._decode_scope)

    def get_message_with_scope(
        self, conversation_id: str, ordinal: int
    ) -> tuple[ExecutionScope | None, ConversationMessage | None]:
        """O(1) 读取指定 ordinal 的单条消息，供源消息上下文检查复用。"""

        with self._lock:
            self._ensure_open()
            normalized_id = self._normalize_identity(conversation_id, "conversation_id")
            return query_conversation_message(
                self.connection,
                normalized_id,
                ordinal,
                decode_scope=self._decode_scope,
                deserialize_artifact=deserialize_answer_artifact,
            )

    def list_summaries(
        self,
        limit: int = 20,
        selector: ConversationScopeSelector | None = None,
        *,
        query: str = "",
        offset: int = 0,
        archived: bool = False,
    ) -> tuple[ConversationSummary, ...]:
        """用单条 CTE SQL 批量读取最近 conversation 摘要，彻底消除 3N+1 查询风暴。"""

        with self._lock:
            self._ensure_open()
            if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0 or limit > 100:
                raise ConversationPersistenceError("conversation history limit must be between 1 and 100")
            if selector is not None and not isinstance(selector, ConversationScopeSelector):
                raise ConversationPersistenceError("conversation scope selector has an unexpected type")
            if offset < 0:
                raise ConversationPersistenceError("conversation history offset must be non-negative")
            return query_conversation_summaries(
                self.connection,
                limit=limit,
                selector=selector,
                query=query,
                offset=offset,
                archived=archived,
                decode_scope=self._decode_scope,
            )

    def commit_turn_fast(
        self,
        conversation_id: str,
        user_content: str,
        answer_artifact: AnswerArtifact,
        *,
        trace_id: str | None = None,
        process_projection: Mapping[str, object] | None = None,
    ) -> int:
        """原子提交本轮消息并直接返回 assistant ordinal，避免无谓全量重载整个会话。"""

        with self._lock:
            self._ensure_open()
            if not isinstance(answer_artifact, AnswerArtifact):
                raise ConversationPersistenceError("only an AnswerArtifact can be committed")
            artifact_json = serialize_answer_artifact(answer_artifact)
            normalized_user_content = self._normalize_identity(user_content, "user_content")
            normalized_trace_id = None if trace_id is None else self._normalize_identity(trace_id, "trace_id")
            projection_json = self._encode_process_projection(process_projection)
            with self._transaction("conversation turn transaction failed", immediate=True):
                conversation_row = self.connection.execute(
                    "SELECT conversation_id, created_at, updated_at FROM conversations WHERE conversation_id = ?",
                    (conversation_id,),
                ).fetchone()
                if conversation_row is None:
                    raise ConversationNotFoundError(f"conversation not found: {conversation_id}")
                next_ordinal = self._next_ordinal(conversation_id)
                timestamp = utc_now()
                user_message = ConversationMessage(
                    message_id=uuid.uuid4().hex,
                    conversation_id=conversation_id,
                    ordinal=next_ordinal,
                    role="user",
                    content=normalized_user_content,
                    created_at=timestamp,
                )
                assistant_message = ConversationMessage(
                    message_id=uuid.uuid4().hex,
                    conversation_id=conversation_id,
                    ordinal=next_ordinal + 1,
                    role="assistant",
                    content=answer_artifact.answer_text,
                    created_at=timestamp,
                    answer_artifact=answer_artifact,
                )
                self._insert_message(user_message, None, trace_id=None, projection_json=None)
                self._insert_message(
                    assistant_message,
                    artifact_json,
                    trace_id=normalized_trace_id,
                    projection_json=projection_json,
                )
                self.connection.execute(
                    "UPDATE conversations SET updated_at = ? WHERE conversation_id = ?",
                    (timestamp, conversation_id),
                )
            return assistant_message.ordinal

    def commit_turn(
        self,
        conversation_id: str,
        user_content: str,
        answer_artifact: AnswerArtifact,
        *,
        trace_id: str | None = None,
        process_projection: Mapping[str, object] | None = None,
    ) -> Conversation:
        """在同一 transaction 中追加 User 与 validated Assistant message。"""

        with self._lock:
            self.commit_turn_fast(
                conversation_id,
                user_content,
                answer_artifact,
                trace_id=trace_id,
                process_projection=process_projection,
            )
            return self._load_conversation(conversation_id)

    def rename_conversation(self, conversation_id: str, title: str) -> Conversation:
        """显式 rename 覆盖 title；不触碰消息、scope 或 updated_at 排序事实。"""

        with self._lock:
            self._ensure_open()
            normalized_id = self._normalize_identity(conversation_id, "conversation_id")
            if not isinstance(title, str) or not title.strip():
                raise ConversationPersistenceError("conversation title must be a non-empty string")
            normalized_title = title.strip()[:MAX_TITLE_OVERRIDE_CHARS]
            with self._transaction("conversation rename failed"):
                cursor = self.connection.execute(
                    "UPDATE conversations SET title_override = ? WHERE conversation_id = ?",
                    (normalized_title, normalized_id),
                )
            if cursor.rowcount == 0:
                raise ConversationNotFoundError(f"conversation not found: {normalized_id}")
            return self._load_conversation(normalized_id)

    def set_archived(self, conversation_id: str, archived: bool) -> Conversation:
        """归档或取消归档 conversation，不改变消息、scope 或 updated_at。"""

        with self._lock:
            self._ensure_open()
            normalized_id = self._normalize_identity(conversation_id, "conversation_id")
            archived_at = utc_now() if archived else None
            with self._transaction("conversation archive update failed"):
                cursor = self.connection.execute(
                    "UPDATE conversations SET archived_at = ? WHERE conversation_id = ?",
                    (archived_at, normalized_id),
                )
            if cursor.rowcount == 0:
                raise ConversationNotFoundError(f"conversation not found: {normalized_id}")
            return self._load_conversation(normalized_id)

    def delete_conversation(self, conversation_id: str) -> None:
        """只删除 AI conversation 聚合；canonical chat 表不属于本 Store 的 ownership。"""

        self._ensure_open()
        normalized_id = self._normalize_identity(conversation_id, "conversation_id")
        with self._transaction("conversation deletion failed", immediate=True):
            cursor = self.connection.execute(
                "SELECT conversation_id FROM conversations WHERE conversation_id = ?",
                (normalized_id,),
            ).fetchone()
            if cursor is None:
                raise ConversationNotFoundError(f"conversation not found: {normalized_id}")
            # 先删子行再删父行；FK 开启且无 cascade，顺序颠倒会违反约束。
            self.connection.execute(
                "DELETE FROM conversation_messages WHERE conversation_id = ?",
                (normalized_id,),
            )
            self.connection.execute(
                "DELETE FROM conversations WHERE conversation_id = ?",
                (normalized_id,),
            )

    def _insert_message(
        self,
        message: ConversationMessage,
        artifact_json: str | None,
        *,
        trace_id: str | None,
        projection_json: str | None,
    ) -> None:
        """集中持久化 message，保留可测试的 transaction 中间边界。"""

        self.connection.execute(
            """
            INSERT INTO conversation_messages(
                message_id, conversation_id, ordinal, role, content, created_at,
                answer_artifact_json, trace_id, process_projection_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message.message_id,
                message.conversation_id,
                message.ordinal,
                message.role,
                message.content,
                message.created_at,
                artifact_json,
                trace_id,
                projection_json,
            ),
        )

    def _next_ordinal(self, conversation_id: str) -> int:
        """在已持有写锁时读取下一个 conversation-local ordinal。"""

        row = self.connection.execute(
            "SELECT COALESCE(MAX(ordinal), -1) + 1 AS next_ordinal "
            "FROM conversation_messages WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()
        if row is None or not isinstance(row["next_ordinal"], int):
            raise ConversationPersistenceError("conversation ordinal could not be allocated")
        return row["next_ordinal"]

    def _load_conversation(self, conversation_id: str) -> Conversation:
        """在 Store 内部按聚合结构读取 rows，并通过领域构造函数校验一致性。"""

        normalized_id = self._normalize_identity(conversation_id, "conversation_id")
        row = self.connection.execute(
            """
            SELECT conversation_id, created_at, updated_at, scope_snapshot_json, archived_at
            FROM conversations
            WHERE conversation_id = ?
            """,
            (normalized_id,),
        ).fetchone()
        if row is None:
            raise ConversationNotFoundError(f"conversation not found: {normalized_id}")

        message_rows = self.connection.execute(
            """
            SELECT message_id, conversation_id, ordinal, role, content, created_at,
                   answer_artifact_json, trace_id, process_projection_json
            FROM conversation_messages
            WHERE conversation_id = ?
            ORDER BY ordinal ASC
            """,
            (normalized_id,),
        ).fetchall()
        messages = tuple(self._row_to_message(message_row) for message_row in message_rows)
        return Conversation(
            conversation_id=row["conversation_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            messages=messages,
            scope=self._decode_scope(row["scope_snapshot_json"]),
            archived_at=row["archived_at"],
        )

    def _ensure_additive_columns(self) -> None:
        """为旧版 Conversation 表执行 nullable additive migration。"""

        migrations = (
            ("conversations", ("scope_snapshot_json", "title_override", "archived_at")),
            ("conversation_messages", ("trace_id", "process_projection_json")),
        )
        for table, required_columns in migrations:
            existing = {
                row["name"]
                for row in self.connection.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for column in required_columns:
                if column not in existing:
                    self.connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")

    @staticmethod
    def _encode_scope(scope: ExecutionScope | None) -> str | None:
        """将 trusted scope 编码为可审计 JSON；旧 conversation 保留 NULL。"""

        if scope is None:
            return None
        return json.dumps(scope_snapshot(scope), ensure_ascii=False, sort_keys=True)

    @staticmethod
    def _decode_scope(value: object) -> ExecutionScope | None:
        """严格恢复 scope 快照，损坏数据不猜测默认权限。"""

        if value is None:
            return None
        if not isinstance(value, str):
            raise ConversationPersistenceError("conversation scope snapshot is not text")
        try:
            payload = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ConversationPersistenceError("conversation scope snapshot is invalid JSON") from exc
        if not isinstance(payload, dict):
            raise ConversationPersistenceError("conversation scope snapshot must be an object")
        allowed = payload.get("allowed_session_ids")
        if allowed is not None:
            if not isinstance(allowed, list) or any(not isinstance(item, str) for item in allowed):
                raise ConversationPersistenceError("conversation scope session snapshot is invalid")
            allowed_sessions = tuple(allowed)
        else:
            allowed_sessions = None
        max_results = payload.get("max_results")
        if isinstance(max_results, bool) or not isinstance(max_results, int):
            raise ConversationPersistenceError("conversation scope max_results snapshot is invalid")
        try:
            return ExecutionScope(
                allowed_session_ids=allowed_sessions,
                start_timestamp=payload.get("start_timestamp"),
                end_timestamp=payload.get("end_timestamp"),
                max_results=max_results,
            )
        except (CapabilityContractError, TypeError, ValueError) as exc:
            raise ConversationPersistenceError("conversation scope snapshot violates its contract") from exc

    def _row_to_message(self, row: sqlite3.Row) -> ConversationMessage:
        """把 SQL row 解码为领域 message，损坏数据显式失败。"""

        role = row["role"]
        artifact_json = row["answer_artifact_json"]
        trace_id = row["trace_id"] if "trace_id" in row.keys() else None
        projection_json = row["process_projection_json"] if "process_projection_json" in row.keys() else None
        if role == "user":
            if artifact_json is not None:
                raise ConversationPersistenceError("user message unexpectedly contains an artifact")
            artifact = None
        elif role == "assistant":
            if not isinstance(artifact_json, str):
                raise ConversationPersistenceError("assistant message is missing its artifact JSON")
            try:
                artifact = deserialize_answer_artifact(artifact_json)
            except ConversationPersistenceError:
                raise
            except Exception as exc:
                raise ConversationPersistenceError("assistant artifact could not be restored") from exc
        else:
            raise ConversationPersistenceError("conversation message has an invalid role")
        process_projection = None
        if projection_json is not None:
            try:
                decoded_projection = json.loads(projection_json)
            except json.JSONDecodeError as exc:
                raise ConversationPersistenceError("process projection is invalid JSON") from exc
            if not isinstance(decoded_projection, dict):
                raise ConversationPersistenceError("process projection must be a JSON object")
            process_projection = decoded_projection

        try:
            return ConversationMessage(
                message_id=row["message_id"],
                conversation_id=row["conversation_id"],
                ordinal=row["ordinal"],
                role=role,
                content=row["content"],
                created_at=row["created_at"],
                answer_artifact=artifact,
                trace_id=trace_id if isinstance(trace_id, str) and trace_id else None,
                process_projection=process_projection,
            )
        except (TypeError, ValueError) as exc:
            raise ConversationPersistenceError("conversation message violates its domain contract") from exc

    @staticmethod
    def _normalize_identity(value: str, name: str) -> str:
        """Store 入口只接受非空 identity，不把空值映射成默认 conversation。"""

        if not isinstance(value, str) or not value.strip():
            raise ConversationPersistenceError(f"{name} must be a non-empty string")
        return value.strip()

    @staticmethod
    def _encode_process_projection(process_projection: Mapping[str, object] | None) -> str | None:
        """把 bounded 过程摘要编码为 JSON；超限显式失败，不静默截断回放数据。"""

        if process_projection is None:
            return None
        if not isinstance(process_projection, Mapping):
            raise ConversationPersistenceError("process projection must be a mapping")
        try:
            encoded = json.dumps(process_projection, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError) as exc:
            raise ConversationPersistenceError(f"process projection is not JSON serializable: {exc}") from exc
        if len(encoded) > MAX_PROCESS_PROJECTION_CHARS:
            raise ConversationPersistenceError(
                f"process projection exceeds {MAX_PROCESS_PROJECTION_CHARS} characters"
            )
        return encoded

    def _ensure_open(self) -> None:
        """关闭后拒绝静默重建连接，保持 Application lifecycle 显式。"""

        if self._closed:
            raise ConversationPersistenceError("conversation store is closed")
