from __future__ import annotations

import json
import threading
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from trivae.config.runtime_control import effective_ingest_group_ids, is_group_ingest_enabled
from trivae.config.runtime_control_store import RuntimeControlStore
from trivae.data.ingestion.onebot_segments import (
    ONEBOT_MESSAGE_ID_PREFIX,
    POSITIVE_INT_RE,
    normalize_segments,
    optional_non_negative_int,
    optional_text,
    require_message_id,
    require_positive_id,
    require_timestamp_ms,
)
from trivae.data.ingestion.qq_export import QQExportParser
from trivae.data.model import (
    CanonicalMessage,
    ChatSession,
    RecordValidationError,
    SourceDescriptor,
)
from trivae.data.storage.sqlite import SQLiteCanonicalStore
from trivae.data.storage.sqlite_lexical import (
    sync_lexical_enriched_forward_message,
    sync_lexical_inserted_message,
    sync_lexical_metadata_revision,
)

ONEBOT_ADAPTER = "onebot11"
ONEBOT_FORMAT_VERSION = "11"
ONEBOT_PLATFORM = "qq"


@dataclass(frozen=True)
class OneBotIngestOutcome:
    status: Literal["inserted", "duplicate", "conflict", "recalled", "ignored"]
    reason: str | None = None
    session_id: str | None = None
    internal_message_id: str | None = None
    lexical_synced: bool = False
    enriched: bool = False


@dataclass(frozen=True)
class _ResolvedSender:
    user_id: str
    platform_user_id: str | None
    remark: str | None


def normalize_onebot_group_event(
    event: Mapping[str, Any],
    *,
    record_index: int,
    resolved_sender: _ResolvedSender | None = None,
) -> tuple[SourceDescriptor, ChatSession, CanonicalMessage, str | None]:
    group_id = require_positive_id(event.get("group_id"), "group_id")
    sender_uin = require_positive_id(event.get("user_id"), "user_id")
    self_uin = optional_text(event.get("self_id"))
    timestamp_ms = require_timestamp_ms(event.get("time"))
    raw_message_id = require_message_id(event.get("message_id"))
    seq = optional_non_negative_int(event.get("message_seq"))

    explicit_group_name = optional_text(event.get("group_name"))
    chat_name_for_insert = explicit_group_name or group_id

    sender_obj = event.get("sender")
    if sender_obj is not None and not isinstance(sender_obj, Mapping):
        raise RecordValidationError("OneBot event.sender must be an object")
    sender_map: Mapping[str, Any] = sender_obj if isinstance(sender_obj, Mapping) else {}
    sender_nickname = optional_text(sender_map.get("nickname"))
    sender_group_card = optional_text(sender_map.get("card"))
    sender_name = sender_group_card or sender_nickname or sender_uin

    if resolved_sender is not None:
        sender_user_id = resolved_sender.user_id
        sender_platform_id = resolved_sender.platform_user_id
        sender_remark = resolved_sender.remark
    else:
        sender_user_id = f"{ONEBOT_PLATFORM}:uin:{sender_uin}"
        sender_platform_id = None
        sender_remark = None

    elements, content_text, reply_target = normalize_segments(
        event.get("message"),
        event.get("raw_message"),
    )
    message_type = QQExportParser._canonical_message_type({"system": False}, elements)

    source_id = f"{ONEBOT_ADAPTER}:{ONEBOT_PLATFORM}:{group_id}"
    source = SourceDescriptor(
        source_id=source_id,
        file_name=f"{ONEBOT_ADAPTER}://{ONEBOT_PLATFORM}/{group_id}",
        adapter=ONEBOT_ADAPTER,
        format_version=ONEBOT_FORMAT_VERSION,
        platform=ONEBOT_PLATFORM,
        external_chat_id=group_id,
        chat_name=chat_name_for_insert,
        chat_type="group",
        self_uid=None,
        self_uin=self_uin,
    )
    session = ChatSession(
        platform=ONEBOT_PLATFORM,
        external_chat_id=group_id,
        name=chat_name_for_insert,
        chat_type="group",
        self_uid=None,
        self_uin=self_uin,
    )

    source_message_id = f"{ONEBOT_MESSAGE_ID_PREFIX}{raw_message_id}"
    internal_message_id = f"{session.session_id}:{source_message_id}"
    content_payload = {"text": content_text, "elements": elements}
    content_json = json.dumps(content_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    raw_payload_json = json.dumps(dict(event), ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    message = CanonicalMessage(
        internal_message_id=internal_message_id,
        session_id=session.session_id,
        platform=ONEBOT_PLATFORM,
        source_message_id=source_message_id,
        fallback_identity_key=None,
        seq=seq,
        timestamp=timestamp_ms,
        message_type=message_type,
        content_text=content_text,
        content_json=content_json,
        raw_payload_json=raw_payload_json,
        sender_user_id=sender_user_id,
        sender_platform_id=sender_platform_id,
        sender_uin=sender_uin,
        sender_name=sender_name,
        sender_nickname=sender_nickname,
        sender_group_card=sender_group_card,
        sender_remark=sender_remark,
        reply_to_source_message_id=reply_target,
        recalled=False,
        system=False,
        canonical_source_id=source_id,
        canonical_source_record_index=record_index,
    )
    return source, session, message, explicit_group_name


class OneBotIngestService:
    def __init__(
        self,
        database_path: Path,
        *,
        allowed_group_ids: Collection[str] | None = None,
        control_store: RuntimeControlStore | None = None,
    ) -> None:
        normalized_groups: frozenset[str] = frozenset()
        if allowed_group_ids is not None:
            parsed: set[str] = set()
            for raw_group_id in allowed_group_ids:
                candidate = str(raw_group_id).strip()
                if not POSITIVE_INT_RE.fullmatch(candidate):
                    raise ValueError(f"Invalid OneBot group ID in allowlist: {raw_group_id!r}")
                parsed.add(candidate)
            if not parsed:
                raise ValueError("OneBot allowed_group_ids cannot be empty when explicitly configured")
            normalized_groups = frozenset(parsed)
        self._store = SQLiteCanonicalStore(database_path)
        self._allowed_group_ids = normalized_groups
        self._control_store = control_store
        self._lock = threading.Lock()

    def close(self) -> None:
        with self._lock:
            self._store.close()

    def __enter__(self) -> OneBotIngestService:
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()

    @property
    def startup_group_ids(self) -> frozenset[str]:
        return self._allowed_group_ids

    @property
    def allowed_group_ids(self) -> frozenset[str]:
        return effective_ingest_group_ids(
            control_store=self._control_store,
            startup_allowed_group_ids=self._allowed_group_ids,
        )

    def latest_group_timestamp_ms(self, group_id: str) -> int | None:
        session_id = f"{ONEBOT_PLATFORM}:{group_id}"
        with self._lock:
            row = self._store.connection.execute(
                "SELECT MAX(timestamp) AS latest_ts FROM messages WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if row is None or row["latest_ts"] is None:
            return None
        return int(row["latest_ts"])

    def list_unresolved_forward_events(
        self,
        *,
        limit: int = 200,
        since_ts_ms: int | None = None,
        group_id: str | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        params: list[Any] = []
        clauses = [
            "m.canonical_source_id LIKE 'onebot11:%'",
            "instr(m.content_json, '\"type\":\"forward\"') > 0",
            "NOT EXISTS (SELECT 1 FROM forwarded_messages f WHERE f.root_message_id = m.internal_message_id)",
        ]
        if since_ts_ms is not None:
            clauses.append("m.timestamp >= ?")
            params.append(since_ts_ms)
        if group_id is not None:
            clauses.append("m.session_id = ?")
            params.append(f"{ONEBOT_PLATFORM}:{group_id}")
        params.append(max(1, limit))

        sql = f"""
            SELECT m.internal_message_id, m.raw_payload_json
            FROM messages m
            WHERE {' AND '.join(clauses)}
            ORDER BY m.timestamp DESC
            LIMIT ?
        """
        with self._lock:
            fetched = self._store.connection.execute(sql, params).fetchall()
        rows: list[tuple[str, dict[str, Any]]] = []
        for row in fetched:
            try:
                payload = json.loads(row["raw_payload_json"])
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict):
                rows.append((str(row["internal_message_id"]), payload))
        return rows

    def ingest_event(self, event: Mapping[str, Any]) -> OneBotIngestOutcome:
        if not isinstance(event, Mapping):
            raise RecordValidationError("OneBot event must be a JSON object")

        post_type = event.get("post_type")
        if post_type in {"message", "message_sent"}:
            if event.get("message_type") != "group":
                return OneBotIngestOutcome(status="ignored", reason=f"message_type:{event.get('message_type')}")
            return self._ingest_group_message(event)

        if post_type == "notice" and event.get("notice_type") == "group_recall":
            return self._ingest_group_recall(event)

        return OneBotIngestOutcome(status="ignored", reason=f"post_type:{post_type}")

    def _is_group_allowed(self, group_id: str) -> bool:
        return is_group_ingest_enabled(
            group_id,
            control_store=self._control_store,
            startup_allowed_group_ids=self._allowed_group_ids,
        )

    def _current_revision(self) -> int:
        row = self._store.connection.execute(
            "SELECT value FROM trivae_derived_meta WHERE key = 'canonical_revision'"
        ).fetchone()
        return 0 if row is None else int(row[0])

    def _resolve_existing_sender(
        self,
        sender_uin: str,
        *,
        session_id: str,
        source_message_id: str,
    ) -> _ResolvedSender | None:
        existing_msg = self._store.connection.execute(
            """
            SELECT m.sender_user_id, m.sender_platform_id, COALESCE(u.remark, m.sender_remark) AS remark
            FROM messages AS m
            LEFT JOIN users AS u ON u.user_id = m.sender_user_id
            WHERE m.session_id = ? AND m.source_message_id = ? AND m.sender_uin = ?
            LIMIT 1
            """,
            (session_id, source_message_id, sender_uin),
        ).fetchone()
        if existing_msg is not None and existing_msg["sender_user_id"] is not None:
            raw_msg_platform_id = (
                None if existing_msg["sender_platform_id"] is None else str(existing_msg["sender_platform_id"])
            )
            return _ResolvedSender(
                user_id=str(existing_msg["sender_user_id"]),
                platform_user_id=raw_msg_platform_id,
                remark=None if existing_msg["remark"] is None else str(existing_msg["remark"]),
            )

        row = self._store.connection.execute(
            """
            SELECT user_id, platform_user_id, remark
            FROM users
            WHERE platform = ? AND platform_uin = ?
            ORDER BY CASE
                WHEN user_id LIKE 'qq:uid:%' THEN 0
                ELSE 1
            END ASC, user_id ASC
            LIMIT 1
            """,
            (ONEBOT_PLATFORM, sender_uin),
        ).fetchone()
        if row is None:
            return None
        raw_platform_id = None if row["platform_user_id"] is None else str(row["platform_user_id"])
        platform_user_id = None if raw_platform_id is None or raw_platform_id.startswith("uin:") else raw_platform_id
        return _ResolvedSender(
            user_id=str(row["user_id"]),
            platform_user_id=platform_user_id,
            remark=None if row["remark"] is None else str(row["remark"]),
        )

    def _next_source_record_index(self, source_id: str) -> int:
        row = self._store.connection.execute(
            "SELECT COALESCE(MAX(source_record_index), -1) + 1 FROM message_sources WHERE source_id = ?",
            (source_id,),
        ).fetchone()
        return 0 if row is None else int(row[0])

    def _ingest_group_message(self, event: Mapping[str, Any]) -> OneBotIngestOutcome:
        group_id = require_positive_id(event.get("group_id"), "group_id")
        if not self._is_group_allowed(group_id):
            return OneBotIngestOutcome(
                status="ignored",
                reason="group_not_allowed",
                session_id=f"{ONEBOT_PLATFORM}:{group_id}",
            )
        sender_uin = require_positive_id(event.get("user_id"), "user_id")
        raw_message_id = require_message_id(event.get("message_id"))
        session_id = f"{ONEBOT_PLATFORM}:{group_id}"
        source_message_id = f"{ONEBOT_MESSAGE_ID_PREFIX}{raw_message_id}"
        source_id = f"{ONEBOT_ADAPTER}:{ONEBOT_PLATFORM}:{group_id}"

        with self._lock:
            self._store.connection.execute("BEGIN IMMEDIATE")
            try:
                revision_before = self._current_revision()
                resolved_sender = self._resolve_existing_sender(
                    sender_uin,
                    session_id=session_id,
                    source_message_id=source_message_id,
                )
                record_index = self._next_source_record_index(source_id)
                source, session, message, explicit_group_name = normalize_onebot_group_event(
                    event,
                    record_index=record_index,
                    resolved_sender=resolved_sender,
                )
                self._store.upsert_source(source)
                self._store.upsert_session(source, session)
                self._store.observe_message_metadata(message, chat_name=explicit_group_name)
                result = self._store.write_message(message)
                lexical_synced = False
                if result.inserted:
                    lexical_synced = sync_lexical_inserted_message(
                        self._store.connection,
                        message,
                        revision_before=revision_before,
                    )
                elif result.enriched:
                    lexical_synced = sync_lexical_enriched_forward_message(
                        self._store.connection,
                        message,
                        revision_before=revision_before,
                    )
                elif self._current_revision() != revision_before:
                    lexical_synced = sync_lexical_metadata_revision(
                        self._store.connection,
                        revision_before=revision_before,
                    )
                self._store.commit()
            except Exception:
                self._store.rollback()
                raise

        if result.inserted:
            status: Literal["inserted", "duplicate", "conflict"] = "inserted"
        elif result.conflict:
            status = "conflict"
        else:
            status = "duplicate"
        return OneBotIngestOutcome(
            status=status,
            session_id=session.session_id,
            internal_message_id=message.internal_message_id,
            lexical_synced=lexical_synced,
            enriched=result.enriched,
        )

    def _ingest_group_recall(self, event: Mapping[str, Any]) -> OneBotIngestOutcome:
        group_id = require_positive_id(event.get("group_id"), "group_id")
        if not self._is_group_allowed(group_id):
            return OneBotIngestOutcome(
                status="ignored",
                reason="group_not_allowed",
                session_id=f"{ONEBOT_PLATFORM}:{group_id}",
            )
        raw_message_id = require_message_id(event.get("message_id"))
        session_id = f"{ONEBOT_PLATFORM}:{group_id}"
        source_message_id = f"{ONEBOT_MESSAGE_ID_PREFIX}{raw_message_id}"
        internal_message_id = f"{session_id}:{source_message_id}"

        with self._lock:
            self._store.connection.execute("BEGIN IMMEDIATE")
            try:
                revision_before = self._current_revision()
                cursor = self._store.connection.execute(
                    """
                    UPDATE messages
                    SET recalled = 1
                    WHERE session_id = ? AND source_message_id = ? AND recalled = 0
                    """,
                    (session_id, source_message_id),
                )
                updated = cursor.rowcount > 0
                lexical_synced = False
                if updated:
                    lexical_synced = sync_lexical_metadata_revision(
                        self._store.connection,
                        revision_before=revision_before,
                    )
                self._store.commit()
            except Exception:
                self._store.rollback()
                raise

        if not updated:
            return OneBotIngestOutcome(
                status="ignored",
                reason="recall_target_not_found",
                session_id=session_id,
                internal_message_id=internal_message_id,
            )
        return OneBotIngestOutcome(
            status="recalled",
            session_id=session_id,
            internal_message_id=internal_message_id,
            lexical_synced=lexical_synced,
        )
