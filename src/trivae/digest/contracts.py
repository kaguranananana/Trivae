"""日报的普通值契约，不依赖邮件客户端或模型 SDK。"""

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
    """同一 Canonical 读事务取得的数据与修订水位。"""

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
    """长原文分段后的模型输入；偏移始终指向原始正文。"""

    handle: str
    message: MessageProjection
    offset: int
    text: str
    context_only: bool

    @property
    def speaker_display(self) -> str:
        """每条片段统一使用自身消息的规范化真实昵称，不跨消息缓存也不暴露内部 user_id。"""

        return normalize_speaker_name(self.message.sender_name)

    def to_dict(self) -> dict[str, object]:
        """保留回复与转发归属，避免把上下文误报为今日的新发言。"""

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
    """邮件统一使用北京时间，不读取执行机器的默认时区。"""

    return datetime.fromtimestamp(timestamp / 1000, TIMEZONE).isoformat(timespec="seconds")


def normalize_speaker_name(raw: str | None) -> str:
    """规范化群发言人展示名：保留真实群昵称，折叠换行与多余空白，缺失时回落占位。"""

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
    """单一真源判定条目归属：(is_cross_group_merged, is_priority_group_item, sort_rank)。"""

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
    """区分可自动退避重试的上游临时限流/5xx/中途断流与不可恢复的鉴权/余额/参数错误。"""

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
    """读取上游 HTTP Retry-After 数值秒数并限制在安全退避区间内。"""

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
