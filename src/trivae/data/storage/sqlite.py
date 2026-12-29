from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from trivae.data.ingestion.qq_forward import classify_forward_change
from trivae.data.ingestion.weflow_chatlab import ADAPTER as WEFLOW_ADAPTER
from trivae.data.model import (
    CanonicalMessage,
    ChatSession,
    ImportBatchSummary,
    IngestionError,
    SourceDescriptor,
)
from trivae.data.storage.sqlite_pragmas import configure_sqlite_connection
from trivae.data.storage.sqlite_schema import SCHEMA_SQL, ensure_canonical_revision


@dataclass(frozen=True)
class MessageWriteResult:
    inserted: bool
    conflict: bool
    enriched: bool = False


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def is_weflow_store(connection: sqlite3.Connection) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='weflow_sources'"
    ).fetchone() is not None


class SQLiteCanonicalStore:
    _weflow_only = False

    def __init__(self, database_path: Path) -> None:
        database_path.parent.mkdir(parents=True, exist_ok=True)
        self.database_path = database_path
        self.connection = sqlite3.connect(str(database_path), check_same_thread=False)
        # 在自动导入登记原路径、失败批次或任何迁移之前拦住误选的专库。
        if is_weflow_store(self.connection) != self._weflow_only:
            self.connection.close()
            raise IngestionError("微信专用库需要显式启用，导入请用 import-weflow，问答请用 web --weflow。")
        configure_sqlite_connection(self.connection, readonly=False)
        journal = self.connection.execute("PRAGMA journal_mode = WAL").fetchone()
        if journal is None or str(journal[0]).lower() != "wal":
            self.connection.close()
            raise IngestionError("Canonical Store requires WAL for concurrent scheduled imports")
        self.connection.executescript(SCHEMA_SQL)
        batch_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(import_batches)")}
        if "enriched_count" not in batch_columns:
            self.connection.execute("ALTER TABLE import_batches ADD COLUMN enriched_count INTEGER NOT NULL DEFAULT 0")
        ensure_canonical_revision(self.connection)
        self.connection.commit()

    def __enter__(self) -> SQLiteCanonicalStore:
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()

    def close(self) -> None:
        self.connection.close()

    def begin(self) -> None:
        self.connection.execute("BEGIN")

    def commit(self) -> None:
        self.connection.commit()

    def rollback(self) -> None:
        self.connection.rollback()

    def create_batch(
        self,
        source_file: str,
        session_id: str | None,
        source_id: str | None,
        status: str = "running",
        error_message: str | None = None,
    ) -> str:
        batch_id = uuid.uuid4().hex
        self.connection.execute(
            """
            INSERT INTO import_batches(
                batch_id, source_id, session_id, source_file, started_at, status, error_message
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (batch_id, source_id, session_id, source_file, utc_now(), status, error_message),
        )
        return batch_id

    def finish_batch(
        self,
        batch_id: str,
        received_count: int,
        inserted_count: int,
        duplicate_count: int,
        conflict_count: int,
        error_count: int,
        status: str,
        error_message: str | None = None,
        enriched_count: int = 0,
    ) -> ImportBatchSummary:
        row = self.connection.execute(
            """
            UPDATE import_batches
            SET finished_at = ?, received_count = ?, inserted_count = ?, duplicate_count = ?,
                conflict_count = ?, error_count = ?, status = ?, error_message = ?, enriched_count = ?
            WHERE batch_id = ?
            RETURNING source_file, session_id
            """,
            (
                utc_now(), received_count, inserted_count, duplicate_count,
                conflict_count, error_count, status, error_message, enriched_count, batch_id,
            ),
        ).fetchone()
        if row is None:
            raise IngestionError(f"ImportBatch disappeared before completion: {batch_id}")
        return ImportBatchSummary(
            batch_id=batch_id, source_file=row["source_file"], session_id=row["session_id"],
            received_count=received_count, inserted_count=inserted_count, duplicate_count=duplicate_count,
            conflict_count=conflict_count, error_count=error_count, status=status,
            error_message=error_message, enriched_count=enriched_count,
        )

    def record_file_failure(
        self, source_file: str, error_code: str, error_message: str,
    ) -> ImportBatchSummary:
        self.begin()
        try:
            batch_id = self.create_batch(
                source_file=source_file, session_id=None, source_id=None,
                status="failed", error_message=error_message,
            )
            self.connection.execute(
                """
                INSERT INTO import_errors(
                    batch_id, source_id, source_record_index, error_code, error_message, raw_locator
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (batch_id, None, None, error_code, error_message, source_file),
            )
            summary = self.finish_batch(
                batch_id=batch_id, received_count=0, inserted_count=0, duplicate_count=0,
                conflict_count=0, error_count=1, status="failed", error_message=error_message,
            )
            self.commit()
            return summary
        except Exception:
            self.rollback()
            raise

    @property
    def requires_snapshot(self) -> bool:
        return self._weflow_only

    def upsert_source(self, source: SourceDescriptor) -> None:
        if (source.platform == "wechat") != self._weflow_only or (source.adapter == WEFLOW_ADAPTER) != self._weflow_only:
            raise IngestionError("微信来源和普通库不能混用。")
        existing = self.connection.execute(
            "SELECT * FROM sources WHERE file_name = ?", (source.file_name,),
        ).fetchone()
        if existing is not None:
            for field_name in ("source_id", "platform", "external_chat_id", "format_version"):
                incoming, stored = getattr(source, field_name), existing[field_name]
                if incoming != stored:
                    raise IngestionError(
                        f"Source file identity changed for {source.file_name}: {field_name}={stored!r} -> {incoming!r}"
                    )
            return
        self.connection.execute(
            """
            INSERT INTO sources(
                source_id, file_name, adapter, format_version, platform,
                external_chat_id, chat_name, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source.source_id, source.file_name, source.adapter, source.format_version,
                source.platform, source.external_chat_id, source.chat_name, utc_now(),
            ),
        )

    def upsert_session(self, source: SourceDescriptor, session: ChatSession) -> None:
        _ = source
        existing = self.connection.execute(
            "SELECT platform, external_chat_id FROM chat_sessions WHERE session_id = ?",
            (session.session_id,),
        ).fetchone()
        if existing is None:
            self.connection.execute(
                """
                INSERT INTO chat_sessions(
                    session_id, platform, external_chat_id, name, chat_type, self_uid, self_uin
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session.session_id, session.platform, session.external_chat_id,
                    session.name, session.chat_type, session.self_uid, session.self_uin,
                ),
            )
            return
        if existing["platform"] != session.platform or existing["external_chat_id"] != session.external_chat_id:
            raise IngestionError(f"Session identity conflict: {session.session_id}")

    def observe_message_metadata(self, message: CanonicalMessage, chat_name: str | None = None) -> None:
        ts = message.timestamp
        cursor = self.connection.execute(
            """
            UPDATE chat_sessions
            SET name = CASE WHEN last_message_timestamp IS NULL OR ? >= last_message_timestamp
                            THEN COALESCE(?, name) ELSE name END,
                first_message_timestamp = CASE WHEN first_message_timestamp IS NULL OR ? < first_message_timestamp
                                               THEN ? ELSE first_message_timestamp END,
                last_message_timestamp = CASE WHEN last_message_timestamp IS NULL OR ? > last_message_timestamp
                                              THEN ? ELSE last_message_timestamp END
            WHERE session_id = ?
            """,
            (ts, chat_name, ts, ts, ts, ts, message.session_id),
        )
        if cursor.rowcount == 0:
            raise IngestionError(f"Message references missing session: {message.session_id}")
        if message.sender_user_id is None:
            return

        platform_user_id = message.sender_platform_id or f"uin:{message.sender_uin}"
        self.connection.execute(
            """
            INSERT INTO users(
                user_id, platform, platform_user_id, platform_uin,
                display_name, nickname, remark, last_seen_timestamp
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                platform_user_id = excluded.platform_user_id,
                platform_uin = excluded.platform_uin,
                display_name = excluded.display_name,
                nickname = excluded.nickname,
                remark = excluded.remark,
                last_seen_timestamp = excluded.last_seen_timestamp
            WHERE users.last_seen_timestamp IS NULL OR excluded.last_seen_timestamp >= users.last_seen_timestamp
            """,
            (
                message.sender_user_id, message.platform, platform_user_id, message.sender_uin,
                message.sender_name, message.sender_nickname, message.sender_remark, ts,
            ),
        )
        self.connection.execute(
            """
            INSERT INTO memberships(
                session_id, user_id, display_name, nickname, group_card, remark,
                first_seen_timestamp, last_seen_timestamp
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id, user_id) DO UPDATE SET
                display_name = CASE WHEN memberships.last_seen_timestamp IS NULL OR excluded.last_seen_timestamp >= memberships.last_seen_timestamp
                                    THEN excluded.display_name ELSE memberships.display_name END,
                nickname = CASE WHEN memberships.last_seen_timestamp IS NULL OR excluded.last_seen_timestamp >= memberships.last_seen_timestamp
                                THEN excluded.nickname ELSE memberships.nickname END,
                group_card = CASE WHEN memberships.last_seen_timestamp IS NULL OR excluded.last_seen_timestamp >= memberships.last_seen_timestamp
                                  THEN excluded.group_card ELSE memberships.group_card END,
                remark = CASE WHEN memberships.last_seen_timestamp IS NULL OR excluded.last_seen_timestamp >= memberships.last_seen_timestamp
                              THEN excluded.remark ELSE memberships.remark END,
                first_seen_timestamp = CASE WHEN memberships.first_seen_timestamp IS NULL OR excluded.first_seen_timestamp < memberships.first_seen_timestamp
                                            THEN excluded.first_seen_timestamp ELSE memberships.first_seen_timestamp END,
                last_seen_timestamp = CASE WHEN memberships.last_seen_timestamp IS NULL OR excluded.last_seen_timestamp > memberships.last_seen_timestamp
                                           THEN excluded.last_seen_timestamp ELSE memberships.last_seen_timestamp END
            """,
            (
                message.session_id, message.sender_user_id, message.sender_name, message.sender_nickname,
                message.sender_group_card, message.sender_remark, ts, ts,
            ),
        )

    def write_message(self, message: CanonicalMessage) -> MessageWriteResult:
        projection_json = json.dumps(
            message.canonical_projection(), ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        existing = self._find_existing_message(message)
        if existing is None:
            self.connection.execute(
                """
                INSERT INTO messages(
                    internal_message_id, session_id, platform, source_message_id,
                    fallback_identity_key, seq, timestamp, message_type, content_text,
                    content_json, raw_payload_json, canonical_projection_json,
                    sender_user_id, sender_platform_id, sender_uin, sender_name,
                    sender_nickname, sender_group_card, sender_remark,
                    reply_to_source_message_id, recalled, system,
                    canonical_source_id, canonical_source_record_index
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message.internal_message_id, message.session_id, message.platform,
                    message.source_message_id, message.fallback_identity_key, message.seq,
                    message.timestamp, message.message_type, message.content_text,
                    message.content_json, message.raw_payload_json, projection_json,
                    message.sender_user_id, message.sender_platform_id, message.sender_uin,
                    message.sender_name, message.sender_nickname, message.sender_group_card,
                    message.sender_remark, message.reply_to_source_message_id,
                    int(message.recalled), int(message.system),
                    message.canonical_source_id, message.canonical_source_record_index,
                ),
            )
            self._record_message_source(
                message.internal_message_id, message.canonical_source_id, message.canonical_source_record_index, True,
            )
            return MessageWriteResult(inserted=True, conflict=False)

        existing_message_id = existing["internal_message_id"]
        self._record_message_source(
            existing_message_id, message.canonical_source_id, message.canonical_source_record_index, False,
        )
        conflict = existing["canonical_projection_json"] != projection_json
        forward_change = "equal"
        if existing["content_json"] != message.content_json and (
            '"type":"forward"' in existing["content_json"] or '"type":"forward"' in message.content_json
        ):
            previous_core, incoming_core = json.loads(existing["canonical_projection_json"]), message.canonical_projection()
            previous_core.pop("content_text")
            incoming_core.pop("content_text")
            if previous_core == incoming_core:
                forward_change = classify_forward_change(
                    message, json.loads(existing["content_json"]), json.loads(message.content_json),
                )
        if forward_change == "enriched":
            self._record_message_variant(
                existing_message_id, existing["canonical_source_id"], existing["canonical_source_record_index"],
                "superseded_forward", existing["canonical_projection_json"], existing["raw_payload_json"],
            )
            self.connection.execute(
                """UPDATE messages SET content_text=?, content_json=?, raw_payload_json=?,
                   canonical_projection_json=?, canonical_source_id=?, canonical_source_record_index=?
                   WHERE internal_message_id=?""",
                (
                    message.content_text, message.content_json, message.raw_payload_json, projection_json,
                    message.canonical_source_id, message.canonical_source_record_index, existing_message_id,
                ),
            )
            self.connection.execute(
                "UPDATE message_sources SET is_canonical=0 WHERE internal_message_id=?", (existing_message_id,),
            )
            self.connection.execute(
                "UPDATE message_sources SET is_canonical=1 WHERE internal_message_id=? AND source_id=? "
                "AND source_record_index=?",
                (existing_message_id, message.canonical_source_id, message.canonical_source_record_index),
            )
            return MessageWriteResult(inserted=False, conflict=False, enriched=True)
        conflict = conflict or forward_change == "conflict"
        is_same_canonical_occurrence = (
            existing["canonical_source_id"] == message.canonical_source_id
            and existing["canonical_source_record_index"] == message.canonical_source_record_index
        )
        if not is_same_canonical_occurrence or forward_change == "conflict":
            self._record_message_variant(
                message_internal_id=existing_message_id,
                source_id=message.canonical_source_id,
                source_record_index=message.canonical_source_record_index,
                variant_kind="conflict" if conflict else "duplicate_equal",
                canonical_projection_json=projection_json,
                raw_payload_json=message.raw_payload_json if conflict else None,
            )
        return MessageWriteResult(inserted=False, conflict=conflict)

    def record_error(
        self,
        batch_id: str,
        source_id: str | None,
        record_index: int,
        error_code: str,
        error_message: str,
        raw_locator: str,
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO import_errors(
                batch_id, source_id, source_record_index, error_code, error_message, raw_locator
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (batch_id, source_id, record_index, error_code, error_message, raw_locator),
        )

    def count(self, table_name: str) -> int:
        allowed_tables = {
            "sources", "chat_sessions", "users", "memberships", "messages",
            "message_sources", "message_variants", "import_batches", "import_errors",
        }
        if table_name not in allowed_tables:
            raise ValueError(f"Unsupported count table: {table_name}")
        row = self.connection.execute(f"SELECT COUNT(*) AS count FROM {table_name}").fetchone()
        return int(row["count"])

    def _find_existing_message(self, message: CanonicalMessage) -> sqlite3.Row | None:
        if message.source_message_id is not None:
            row = self.connection.execute(
                "SELECT * FROM messages WHERE session_id = ? AND source_message_id = ?",
                (message.session_id, message.source_message_id),
            ).fetchone()
            if row is not None:
                return row
        return self.connection.execute(
            "SELECT * FROM messages WHERE internal_message_id = ?", (message.internal_message_id,),
        ).fetchone()

    def _record_message_source(
        self, message_internal_id: str, source_id: str, source_record_index: int, is_canonical: bool,
    ) -> None:
        self.connection.execute(
            """
            INSERT OR IGNORE INTO message_sources(
                internal_message_id, source_id, source_record_index, is_canonical
            ) VALUES (?, ?, ?, ?)
            """,
            (message_internal_id, source_id, source_record_index, int(is_canonical)),
        )

    def _record_message_variant(
        self,
        message_internal_id: str,
        source_id: str,
        source_record_index: int,
        variant_kind: str,
        canonical_projection_json: str,
        raw_payload_json: str | None,
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO message_variants(
                internal_message_id, source_id, source_record_index, variant_kind,
                canonical_projection_json, raw_payload_json
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(internal_message_id, source_id, source_record_index) DO UPDATE SET
                variant_kind=excluded.variant_kind,
                canonical_projection_json=excluded.canonical_projection_json,
                raw_payload_json=excluded.raw_payload_json
            WHERE message_variants.raw_payload_json IS NULL AND excluded.raw_payload_json IS NOT NULL
            """,
            (
                message_internal_id, source_id, source_record_index,
                variant_kind, canonical_projection_json, raw_payload_json,
            ),
        )


__all__ = ["SCHEMA_SQL", "MessageWriteResult", "SQLiteCanonicalStore", "utc_now"]
