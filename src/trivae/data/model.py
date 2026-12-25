from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any, ClassVar

_MEDIA_PLACEHOLDER_RE = re.compile(
    r"\[(?:图片|表情|动画表情|语音|视频|文件|卡片消息|合并转发|转发消息|聊天记录|红包|戳一戳|位置|名片|小程序|音乐|推荐|图片消息|语音消息)\]"
)


def strip_media_placeholders(text: str) -> str:
    return _MEDIA_PLACEHOLDER_RE.sub("", text).strip()


class IngestionError(Exception):
    error_code: ClassVar[str] = "INGESTION_INVALID"


class SourceFormatError(IngestionError):
    error_code: ClassVar[str] = "SOURCE_FORMAT_INVALID"


class SourceIdentityError(IngestionError):
    error_code: ClassVar[str] = "SOURCE_ID_INVALID"


class RecordValidationError(IngestionError):
    error_code: ClassVar[str] = "RECORD_INVALID"


@dataclass(frozen=True)
class SourceDescriptor:
    source_id: str
    file_name: str
    adapter: str
    format_version: str
    platform: str
    external_chat_id: str
    chat_name: str
    chat_type: str
    self_uid: str | None
    self_uin: str | None


@dataclass(frozen=True)
class ChatSession:
    platform: str
    external_chat_id: str
    name: str
    chat_type: str
    self_uid: str | None
    self_uin: str | None

    @property
    def session_id(self) -> str:
        return f"{self.platform}:{self.external_chat_id}"


@dataclass(frozen=True)
class ParsedExport:
    source: SourceDescriptor
    session: ChatSession
    messages: list[dict[str, Any]]


@dataclass(frozen=True)
class CanonicalMessage:
    internal_message_id: str
    session_id: str
    platform: str
    source_message_id: str | None
    fallback_identity_key: str | None
    seq: int | None
    timestamp: int
    message_type: str
    content_text: str
    content_json: str
    raw_payload_json: str
    sender_user_id: str | None
    sender_platform_id: str | None
    sender_uin: str | None
    sender_name: str | None
    sender_nickname: str | None
    sender_group_card: str | None
    sender_remark: str | None
    reply_to_source_message_id: str | None
    recalled: bool
    system: bool
    canonical_source_id: str
    canonical_source_record_index: int

    def canonical_projection(self) -> dict[str, Any]:
        return {
            "source_message_id": self.source_message_id,
            "fallback_identity_key": self.fallback_identity_key,
            "seq": self.seq,
            "timestamp": self.timestamp,
            "message_type": self.message_type,
            "content_text": self.content_text,
            "sender_platform_id": self.sender_platform_id,
            "sender_uin": self.sender_uin,
            "reply_to_source_message_id": self.reply_to_source_message_id,
            "recalled": self.recalled,
            "system": self.system,
        }


@dataclass(frozen=True)
class ImportBatchSummary:
    batch_id: str
    source_file: str
    session_id: str | None
    received_count: int
    inserted_count: int
    duplicate_count: int
    conflict_count: int
    error_count: int
    status: str
    error_message: str | None = None
    enriched_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ImportRunSummary:
    batches: tuple[ImportBatchSummary, ...]

    def to_dict(self) -> dict[str, Any]:
        totals = {
            "files": len(self.batches),
            "received_count": sum(batch.received_count for batch in self.batches),
            "inserted_count": sum(batch.inserted_count for batch in self.batches),
            "enriched_count": sum(batch.enriched_count for batch in self.batches),
            "duplicate_count": sum(batch.duplicate_count for batch in self.batches),
            "conflict_count": sum(batch.conflict_count for batch in self.batches),
            "error_count": sum(batch.error_count for batch in self.batches),
            "failed_batches": sum(batch.status == "failed" for batch in self.batches),
            "partial_batches": sum(batch.status == "partial" for batch in self.batches),
        }
        return {
            "totals": totals,
            "batches": [batch.to_dict() for batch in self.batches],
        }

    @property
    def has_errors(self) -> bool:
        return any(batch.error_count > 0 or batch.status == "failed" for batch in self.batches)
