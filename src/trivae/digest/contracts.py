from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from trivae.query.completion import QUOTA_TERMINAL_ERROR_CODES, CompletionProviderError
from trivae.retrieval.structured import MessageProjection

TIMEZONE = ZoneInfo("Asia/Shanghai")
CATEGORIES = {"tools": "项目与资料", "practice": "实操与踩坑经验", "discussion": "可复用方法", "career": "招聘与面试经验"}


@dataclass(frozen=True)
class DigestSnapshot:
    revision: int
    start_timestamp: int
    end_timestamp: int
    root_count: int
    messages: tuple[MessageProjection, ...]
    context_ids: frozenset[str]
    missing_forward_paths: tuple[str, ...]
    after_revision: int | None = None


@dataclass(frozen=True)
class DigestExcerpt:
    handle: str
    message: MessageProjection
    offset: int
    text: str
    context_only: bool

    @property
    def speaker_display(self) -> str:
        return normalize_speaker_name(self.message.sender_name)

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.handle,
            "message_id": self.message.internal_message_id,
            "source_message_id": self.message.source_message_id,
            "group": self.message.session_display,
            "session_id": self.message.session_id,
            "time": local_time(self.message.timestamp),
            "sender": self.speaker_display,
            "reply_to": self.message.reply_to_source_message_id,
            "forward": None if self.message.forward is None else {
                "root_message_id": self.message.forward.root_message_id,
                "original_timestamp": self.message.forward.original_timestamp,
                "path": self.message.forward.path,
            },
            "context_only": self.context_only,
            "content_offset": self.offset,
            "text": self.text,
        }


def local_time(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp / 1000, TIMEZONE).isoformat(timespec="seconds")


def normalize_speaker_name(raw: str | None) -> str:
    if not raw:
        return "未知发言人"
    cleaned = " ".join(raw.split())
    return cleaned or "未知发言人"


def classify_digest_item(
    session_ids: Collection[str],
    *,
    merged: bool,
    priority_session_ids: Collection[str],
) -> tuple[bool, bool, int]:
    unique_sessions = tuple(dict.fromkeys(sid for sid in session_ids if sid))
    is_cross_group = bool(merged) and len(unique_sessions) > 1
    priority_set = (
        priority_session_ids
        if isinstance(priority_session_ids, (set, frozenset))
        else set(priority_session_ids)
    )
    is_priority = (not is_cross_group) and bool(unique_sessions) and all(
        sid in priority_set for sid in unique_sessions
    )
    rank = 0 if is_priority else (1 if is_cross_group else 2)
    return is_cross_group, is_priority, rank


TRANSIENT_RETRY_DELAYS: tuple[float, ...] = (5.0, 15.0, 30.0)
_NON_RETRYABLE_ERROR_CODES = QUOTA_TERMINAL_ERROR_CODES | frozenset({
    "invalid_api_key", "model_not_found", "context_length_exceeded",
})


def is_retryable_provider_error(exc: CompletionProviderError) -> bool:
    if exc.stops_inference:
        return False
    obs = exc.completion_observation
    transport = obs.transport if obs is not None and isinstance(obs.transport, Mapping) else None
    if transport is None:
        return False
    for key in ("error_code", "error_type"):
        value = transport.get(key)
        if isinstance(value, str) and value.strip().casefold() in _NON_RETRYABLE_ERROR_CODES:
            return False
    status_code = transport.get("status_code")
    if isinstance(status_code, int) and not isinstance(status_code, bool):
        if status_code == 429 or status_code >= 500:
            return True
        if 400 <= status_code < 500:
            return False
    return transport.get("stream_completed") is False


def retry_after_seconds(exc: CompletionProviderError) -> float | None:
    response = getattr(exc.__cause__, "response", None)
    headers = getattr(response, "headers", None)
    raw = headers.get("retry-after") if isinstance(headers, Mapping) else None
    if not isinstance(raw, str):
        return None
    try:
        seconds = float(raw.strip())
    except ValueError:
        return None
    return min(max(seconds, 1.0), 60.0) if seconds > 0 else None
