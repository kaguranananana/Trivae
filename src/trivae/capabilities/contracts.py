"""Capability / Tool 的最小业务 contract。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Mapping, Sequence, TypeGuard

from trivae.config.limits import (
    DEFAULT_CONTEXT_WINDOW,
    DEFAULT_LEXICAL_RESULT_LIMIT,
    DEFAULT_MEMBER_RESULT_LIMIT,
    DEFAULT_RECENT_MESSAGES_LIMIT,
    DEFAULT_SEMANTIC_RESULT_LIMIT,
    DEFAULT_TRUSTED_RESULT_LIMIT,
    MAX_MESSAGE_CONTENT_PAGE_CHARS,
    MAX_RECENT_MESSAGES_LIMIT,
    MAX_TRUSTED_RESULT_LIMIT,
    RECENT_MESSAGES_DEFAULT_AMOUNT,
)
from trivae.memory.contracts import SearchMemoryResult
from trivae.retrieval.context import MAX_CONTEXT_EXPANSION_MESSAGES, MessageContextResult
from trivae.retrieval.discussion import DiscussionSearch
from trivae.retrieval.hybrid import HybridRetrievalResult
from trivae.retrieval.identity import FindMembersResult
from trivae.retrieval.semantic.contracts import SemanticRetrievalResult
from trivae.retrieval.sql import SchemaResult, SQLQueryResult
from trivae.retrieval.structured import (
    InvalidRetrievalQuery,
    RecentMessagesCursor,
    RetrievalMetadata,
    RetrievalResult,
    StructuredAggregateResult,
    StructuredMessageResult,
)
from trivae.web_search.client import WebFetchResult, WebSearchResult

ToolData = (
    RetrievalResult
    | SemanticRetrievalResult
    | HybridRetrievalResult
    | StructuredMessageResult
    | StructuredAggregateResult
    | MessageContextResult
    | FindMembersResult
    | SchemaResult
    | SQLQueryResult
    | SearchMemoryResult
    | WebSearchResult
    | WebFetchResult
)


class CapabilityContractError(Exception):
    """调用输入或 trusted execution scope 违反 Capability contract。"""

    error_code = "INVALID_ARGUMENT"


class CapabilityScopeError(CapabilityContractError):
    """调用方试图读取 trusted data access scope 之外的数据。"""

    error_code = "SCOPE_VIOLATION"


RelativeTimeUnit = Literal["hour", "day", "week", "month"]
_RELATIVE_UNIT_MS: dict[str, int] = {
    "hour": 60 * 60 * 1_000,
    "day": 24 * 60 * 60 * 1_000,
    "week": 7 * 24 * 60 * 60 * 1_000,
    "month": 30 * 24 * 60 * 60 * 1_000,
}


def _is_strict_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_positive_int(value: object, message: str) -> None:
    if not _is_strict_int(value) or value <= 0:
        raise CapabilityContractError(message)


def _require_non_negative_ints(*pairs: tuple[str, object]) -> None:
    for name, value in pairs:
        if not _is_strict_int(value) or value < 0:
            raise CapabilityContractError(f"{name} must be non-negative")


def _normalize_non_empty_strings(name: str, values: Sequence[str] | None) -> tuple[str, ...] | None:
    if values is None:
        return None
    if isinstance(values, str):
        raise CapabilityContractError(f"{name} must be a sequence of non-empty strings")
    normalized = tuple(values)
    if not normalized or any(not isinstance(value, str) or not value for value in normalized):
        raise CapabilityContractError(f"{name} must contain non-empty strings")
    return normalized


def _validate_optional_timestamp(name: str, value: int | None) -> None:
    if value is not None and not _is_strict_int(value):
        raise CapabilityContractError(f"{name} must be an integer timestamp or None")


def _validate_time_bounds(
    start_timestamp: int | None,
    end_timestamp: int | None,
    time_range: RelativeTimeRange | None,
    *,
    reversed_message: str = "query time scope is reversed",
) -> None:
    if time_range is not None and (start_timestamp is not None or end_timestamp is not None):
        raise CapabilityContractError("time_range cannot be combined with absolute timestamps")
    if start_timestamp is not None and end_timestamp is not None and start_timestamp > end_timestamp:
        raise CapabilityContractError(reversed_message)


def _normalize_required_identifier(name: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CapabilityContractError(f"{name} must be a non-empty string")
    return value.strip()


def _normalize_optional_identifier(name: str, value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise CapabilityContractError(f"{name} must be a non-empty string or None")
    return value.strip()


def _metadata_dict(metadata: RetrievalMetadata) -> dict[str, object]:
    return {
        "filters": dict(metadata.filters),
        "ordering": metadata.ordering,
        "latency_ms": metadata.latency_ms,
        "details": dict(metadata.details),
    }


BEIJING_TIMEZONE = timezone(timedelta(hours=8))


def format_timestamp_utc(timestamp: int) -> str:
    """把 canonical 整数毫秒格式化为唯一的 UTC ISO-8601 文本。"""

    if not _is_strict_int(timestamp):
        raise CapabilityContractError("canonical timestamp must be an integer")
    return datetime.fromtimestamp(timestamp / 1_000, tz=timezone.utc).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def format_timestamp_beijing(timestamp: int, *, include_ms: bool = False) -> str:
    """把 canonical 整数毫秒格式化为北京时间（UTC+8）可读文本。"""
    if not _is_strict_int(timestamp):
        raise CapabilityContractError("canonical timestamp must be an integer")
    dt = datetime.fromtimestamp(timestamp / 1_000, tz=BEIJING_TIMEZONE)
    base = dt.strftime("%Y-%m-%d %H:%M:%S")
    return f"{base}.{dt.microsecond // 1_000:03d}" if include_ms else base


@dataclass(frozen=True)
class RelativeTimeRange:
    """模型只表达相对时间意图，绝对时间由 Host 根据 archive latest 计算。"""

    kind: Literal["relative"]
    amount: int
    unit: RelativeTimeUnit
    anchor: Literal["archive_latest"]

    def __post_init__(self) -> None:
        if self.kind != "relative":
            raise CapabilityContractError("relative time kind must be relative")
        _require_positive_int(self.amount, "relative time amount must be a positive integer")
        if self.unit not in _RELATIVE_UNIT_MS:
            raise CapabilityContractError("relative time unit is invalid")
        if self.anchor != "archive_latest":
            raise CapabilityContractError("relative time anchor must be archive_latest")

    @classmethod
    def from_value(cls, value: object) -> RelativeTimeRange | None:
        if value is None:
            return None
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise CapabilityContractError("time_range must be a relative time object or None")
        try:
            return cls(
                kind=value["kind"],
                amount=value["amount"],
                unit=value["unit"],
                anchor=value["anchor"],
            )
        except KeyError as exc:
            raise CapabilityContractError(f"time_range is missing {exc.args[0]}") from exc
        except (TypeError, ValueError) as exc:
            raise CapabilityContractError("time_range has invalid fields") from exc

    def to_dict(self) -> dict[str, object]:
        return {"kind": self.kind, "amount": self.amount, "unit": self.unit, "anchor": self.anchor}

    def resolve(
        self,
        *,
        anchor_timestamp: int,
        scope_start: int | None,
        scope_end: int | None,
    ) -> ResolvedTimeRange:
        start_timestamp = anchor_timestamp - self.amount * _RELATIVE_UNIT_MS[self.unit]
        if scope_start is not None:
            start_timestamp = max(start_timestamp, scope_start)
        end_timestamp = anchor_timestamp + 1
        if scope_end is not None:
            end_timestamp = min(end_timestamp, scope_end)
        if start_timestamp > end_timestamp:
            raise CapabilityContractError("resolved relative time range is empty")
        return ResolvedTimeRange(
            requested=self,
            anchor_timestamp=anchor_timestamp,
            start_timestamp=start_timestamp,
            end_timestamp=end_timestamp,
        )


@dataclass(frozen=True)
class ResolvedTimeRange:
    """可写入 Trace/query snapshot 的 Host-owned 相对时间解析结果。"""

    requested: RelativeTimeRange
    anchor_timestamp: int
    start_timestamp: int
    end_timestamp: int

    def to_dict(self) -> dict[str, object]:
        start_utc = format_timestamp_utc(self.start_timestamp)
        end_utc = format_timestamp_utc(self.end_timestamp)
        return {
            **self.requested.to_dict(),
            "anchor_timestamp": self.anchor_timestamp,
            "resolved_start_timestamp": self.start_timestamp,
            "resolved_end_timestamp": self.end_timestamp,
            "anchor_utc": format_timestamp_utc(self.anchor_timestamp),
            "resolved_start_utc": start_utc,
            "resolved_end_utc": end_utc,
            "resolved_interval_utc": f"[{start_utc}, {end_utc})",
        }


@dataclass(frozen=True)
class ExecutionScope:
    """由 Application/Runtime 派生的 trusted data access scope。"""

    allowed_session_ids: tuple[str, ...] | None = None
    start_timestamp: int | None = None
    end_timestamp: int | None = None
    max_results: int = DEFAULT_TRUSTED_RESULT_LIMIT

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "allowed_session_ids", _normalize_non_empty_strings("session scope", self.allowed_session_ids)
        )
        _validate_optional_timestamp("start_timestamp", self.start_timestamp)
        _validate_optional_timestamp("end_timestamp", self.end_timestamp)
        _validate_time_bounds(
            self.start_timestamp, self.end_timestamp, None, reversed_message="trusted time scope is reversed"
        )
        _require_positive_int(self.max_results, "trusted max_results must be positive")
        if self.max_results > MAX_TRUSTED_RESULT_LIMIT:
            raise CapabilityContractError(f"trusted max_results must not exceed {MAX_TRUSTED_RESULT_LIMIT}")


@dataclass(frozen=True)
class SearchMessagesInput:
    """search_messages 的输入字段；sender_user_ids 必须是 canonical users.user_id。"""

    keyword: str
    session_ids: tuple[str, ...] | None = None
    start_timestamp: int | None = None
    end_timestamp: int | None = None
    sender_user_ids: tuple[str, ...] | None = None
    message_types: tuple[str, ...] | None = None
    limit: int = DEFAULT_LEXICAL_RESULT_LIMIT
    context_before: int = 2
    context_after: int = 2
    time_range: RelativeTimeRange | Mapping[str, object] | None = None
    discussion: DiscussionSearch | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.keyword, str):
            raise CapabilityContractError("keyword must be a string")
        object.__setattr__(self, "session_ids", _normalize_non_empty_strings("session scope", self.session_ids))
        object.__setattr__(self, "sender_user_ids", _normalize_non_empty_strings("sender_user_ids", self.sender_user_ids))
        object.__setattr__(self, "message_types", _normalize_non_empty_strings("message_types", self.message_types))
        _validate_optional_timestamp("start_timestamp", self.start_timestamp)
        _validate_optional_timestamp("end_timestamp", self.end_timestamp)
        normalized_time_range = RelativeTimeRange.from_value(self.time_range)
        object.__setattr__(self, "time_range", normalized_time_range)
        _validate_time_bounds(self.start_timestamp, self.end_timestamp, normalized_time_range)
        _require_positive_int(self.limit, "limit must be positive")
        _require_non_negative_ints(("context_before", self.context_before), ("context_after", self.context_after))


@dataclass(frozen=True)
class GetRecentMessagesInput:
    """get_recent_messages 的 temporal browsing 输入；时间窗决定候选集合。"""

    time_range: RelativeTimeRange | Mapping[str, object] | None = None
    start_timestamp: int | None = None
    end_timestamp: int | None = None
    session_ids: tuple[str, ...] | None = None
    limit: int = DEFAULT_RECENT_MESSAGES_LIMIT
    cursor: RecentMessagesCursor | Mapping[str, object] | None = None
    sender_user_ids: tuple[str, ...] | None = None
    min_chars: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "session_ids", _normalize_non_empty_strings("session scope", self.session_ids))
        object.__setattr__(self, "sender_user_ids", _normalize_non_empty_strings("sender_user_ids", self.sender_user_ids))
        _validate_optional_timestamp("start_timestamp", self.start_timestamp)
        _validate_optional_timestamp("end_timestamp", self.end_timestamp)
        normalized_time_range = RelativeTimeRange.from_value(self.time_range)
        try:
            normalized_cursor = None if self.cursor is None else RecentMessagesCursor.from_value(self.cursor)
        except (InvalidRetrievalQuery, TypeError, ValueError) as exc:
            raise CapabilityContractError(f"cursor has invalid fields: {exc}") from exc
        if normalized_cursor is not None:
            if normalized_time_range is not None:
                raise CapabilityContractError("cursor cannot be combined with time_range")
            for name in ("start_timestamp", "end_timestamp"):
                requested_value = getattr(self, name)
                cursor_value = getattr(normalized_cursor, name)
                if requested_value is not None and requested_value != cursor_value:
                    raise CapabilityContractError(f"cursor {name} does not match the request")
                object.__setattr__(self, name, cursor_value)
            if self.session_ids is not None and self.session_ids != normalized_cursor.session_ids:
                raise CapabilityContractError("cursor session_ids do not match the request")
            if self.sender_user_ids is not None and self.sender_user_ids != normalized_cursor.sender_user_ids:
                raise CapabilityContractError("cursor sender_user_ids do not match the request")
            if self.min_chars is not None and self.min_chars != normalized_cursor.min_chars:
                raise CapabilityContractError("cursor min_chars does not match the request")
            object.__setattr__(self, "session_ids", normalized_cursor.session_ids)
            object.__setattr__(self, "sender_user_ids", normalized_cursor.sender_user_ids)
            object.__setattr__(self, "min_chars", normalized_cursor.min_chars)
            normalized_time_range = None
        elif normalized_time_range is None and self.start_timestamp is None and self.end_timestamp is None:
            normalized_time_range = RelativeTimeRange(
                kind="relative",
                amount=RECENT_MESSAGES_DEFAULT_AMOUNT,
                unit="day",
                anchor="archive_latest",
            )
        object.__setattr__(self, "time_range", normalized_time_range)
        object.__setattr__(self, "cursor", normalized_cursor)
        _validate_time_bounds(self.start_timestamp, self.end_timestamp, normalized_time_range)
        _require_positive_int(self.limit, "limit must be positive")
        if self.limit > MAX_RECENT_MESSAGES_LIMIT:
            raise CapabilityContractError(f"limit must not exceed {MAX_RECENT_MESSAGES_LIMIT}")
        if self.min_chars is not None:
            _require_positive_int(self.min_chars, "min_chars must be positive")


@dataclass(frozen=True)
class SemanticSearchInput:
    """semantic_search 的独立输入；sender_user_ids 必须是 canonical users.user_id。"""

    query: str
    session_ids: tuple[str, ...] | None = None
    start_timestamp: int | None = None
    end_timestamp: int | None = None
    sender_user_ids: tuple[str, ...] | None = None
    message_types: tuple[str, ...] | None = None
    source_message_id: str | None = None
    reply_to_source_message_id: str | None = None
    limit: int = DEFAULT_SEMANTIC_RESULT_LIMIT
    context_before: int = 2
    context_after: int = 2
    dense_top_k: int = 40
    time_range: RelativeTimeRange | Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "query", _normalize_required_identifier("query", self.query))
        object.__setattr__(self, "session_ids", _normalize_non_empty_strings("session scope", self.session_ids))
        object.__setattr__(self, "sender_user_ids", _normalize_non_empty_strings("sender_user_ids", self.sender_user_ids))
        object.__setattr__(self, "message_types", _normalize_non_empty_strings("message_types", self.message_types))
        _validate_optional_timestamp("start_timestamp", self.start_timestamp)
        _validate_optional_timestamp("end_timestamp", self.end_timestamp)
        normalized_time_range = RelativeTimeRange.from_value(self.time_range)
        object.__setattr__(self, "time_range", normalized_time_range)
        _validate_time_bounds(self.start_timestamp, self.end_timestamp, normalized_time_range)
        object.__setattr__(
            self, "source_message_id", _normalize_optional_identifier("source_message_id", self.source_message_id)
        )
        object.__setattr__(
            self,
            "reply_to_source_message_id",
            _normalize_optional_identifier("reply_to_source_message_id", self.reply_to_source_message_id),
        )
        _require_positive_int(self.limit, "limit must be positive")
        _require_non_negative_ints(
            ("context_before", self.context_before), ("context_after", self.context_after), ("dense_top_k", self.dense_top_k),
        )
        if self.dense_top_k == 0:
            raise CapabilityContractError("dense_top_k must be positive")


@dataclass(frozen=True)
class HybridSearchInput:
    """hybrid_search 的输入：自然语言 query（语义）+ 可选精确 keyword（词法）。"""

    query: str
    keyword: str | None = None
    session_ids: tuple[str, ...] | None = None
    start_timestamp: int | None = None
    end_timestamp: int | None = None
    sender_user_ids: tuple[str, ...] | None = None
    message_types: tuple[str, ...] | None = None
    limit: int = DEFAULT_LEXICAL_RESULT_LIMIT
    context_before: int = 0
    context_after: int = 0
    dense_top_k: int = 40
    time_range: RelativeTimeRange | Mapping[str, object] | None = None
    discussion: DiscussionSearch | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "query", _normalize_required_identifier("query", self.query))
        if self.keyword is not None:
            object.__setattr__(self, "keyword", _normalize_required_identifier("keyword", self.keyword))
        object.__setattr__(self, "session_ids", _normalize_non_empty_strings("session scope", self.session_ids))
        object.__setattr__(self, "sender_user_ids", _normalize_non_empty_strings("sender_user_ids", self.sender_user_ids))
        object.__setattr__(self, "message_types", _normalize_non_empty_strings("message_types", self.message_types))
        _validate_optional_timestamp("start_timestamp", self.start_timestamp)
        _validate_optional_timestamp("end_timestamp", self.end_timestamp)
        normalized_time_range = RelativeTimeRange.from_value(self.time_range)
        object.__setattr__(self, "time_range", normalized_time_range)
        _validate_time_bounds(self.start_timestamp, self.end_timestamp, normalized_time_range)
        _require_positive_int(self.limit, "limit must be positive")
        _require_non_negative_ints(
            ("context_before", self.context_before), ("context_after", self.context_after), ("dense_top_k", self.dense_top_k),
        )
        if self.dense_top_k == 0:
            raise CapabilityContractError("dense_top_k must be positive")


@dataclass(frozen=True)
class GetMessageContextInput:
    """get_message_context 的稳定 message locator 与 bounded 窗口字段。"""

    message_id: str
    context_before: int = DEFAULT_CONTEXT_WINDOW
    context_after: int = DEFAULT_CONTEXT_WINDOW
    include_replies: bool = False
    content_offset: int = 0
    content_limit: int = MAX_MESSAGE_CONTENT_PAGE_CHARS

    def __post_init__(self) -> None:
        object.__setattr__(self, "message_id", _normalize_required_identifier("message_id", self.message_id))
        if not isinstance(self.include_replies, bool):
            raise CapabilityContractError("include_replies must be a boolean")
        _require_non_negative_ints(
            ("context_before", self.context_before),
            ("context_after", self.context_after),
            ("content_offset", self.content_offset),
        )
        if self.context_before + self.context_after + 1 > MAX_CONTEXT_EXPANSION_MESSAGES:
            raise CapabilityContractError(
                f"requested context exceeds {MAX_CONTEXT_EXPANSION_MESSAGES} message bound"
            )
        if not _is_strict_int(self.content_limit):
            raise CapabilityContractError("content_limit must be an integer")
        if not 1 <= self.content_limit <= MAX_MESSAGE_CONTENT_PAGE_CHARS:
            raise CapabilityContractError(f"content_limit must be between 1 and {MAX_MESSAGE_CONTENT_PAGE_CHARS}")


@dataclass(frozen=True)
class FindMembersInput:
    """find_members 的名称/身份查询与可选 session filter。"""

    query: str
    session_ids: tuple[str, ...] | None = None
    limit: int = DEFAULT_MEMBER_RESULT_LIMIT

    def __post_init__(self) -> None:
        object.__setattr__(self, "query", _normalize_required_identifier("query", self.query))
        object.__setattr__(self, "session_ids", _normalize_non_empty_strings("session scope", self.session_ids))
        _require_positive_int(self.limit, "limit must be positive")


@dataclass(frozen=True)
class GetSchemaInput:
    """get_schema 的无参数 typed request，保持 Tool Registry 统一入口。"""


@dataclass(frozen=True)
class ExecuteSQLInput:
    """execute_sql 的原始 read-only SQL 与可选返回行上限。"""

    sql: str
    max_rows: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "sql", _normalize_required_identifier("sql", self.sql))
        if self.max_rows is not None:
            _require_positive_int(self.max_rows, "max_rows must be a positive integer or None")


@dataclass(frozen=True)
class CapabilityMetadata:
    """Agent-facing capability metadata，不绑定 SDK 类型。"""

    name: str
    description: str
    bounded: bool
    input_fields: tuple[str, ...]


@dataclass(frozen=True)
class ToolError:
    """统一 Tool envelope 的可见错误。"""

    code: str
    message: str


@dataclass(frozen=True)
class ToolEnvelope:
    """统一表达 ok/partial/error 与 truncation 的薄 envelope。"""

    status: Literal["ok", "partial", "error"]
    data: ToolData | None
    meta: Mapping[str, object]
    error: ToolError | None

    def to_dict(self) -> dict[str, object]:
        data: object | None
        if self.data is None:
            data = None
        elif isinstance(self.data, (RetrievalResult, SemanticRetrievalResult, HybridRetrievalResult)):
            hits = (
                [
                    {
                        "message": asdict(hit.message),
                        "matched_terms": hit.matched_terms,
                        "score": hit.score,
                        "score_type": hit.score_type,
                    }
                    for hit in self.data.hits
                ]
                if isinstance(self.data, (RetrievalResult, HybridRetrievalResult))
                else [asdict(hit) for hit in self.data.hits]
            )
            data = {
                "strategy": self.data.strategy,
                "query": self.data.query.to_dict(),
                "filters": dict(self.data.filters),
                "hits": hits,
                "expanded_messages": [asdict(message) for message in self.data.expanded_messages],
                "total_hits": self.data.total_hits,
                "returned_messages": self.data.returned_messages,
                "coverage": self.data.coverage.to_dict(),
                "partial": self.data.partial,
                "truncated": self.data.truncated,
                "metadata": _metadata_dict(self.data.metadata),
            }
        elif isinstance(self.data, StructuredMessageResult):
            data = {
                "strategy": self.data.strategy,
                "query": self.data.query.to_dict(),
                "messages": [asdict(message) for message in self.data.messages],
                "total_hits": self.data.total_hits,
                "returned_count": self.data.returned_count,
                "coverage": self.data.coverage.to_dict(),
                "partial": self.data.partial,
                "truncated": self.data.truncated,
                "metadata": _metadata_dict(self.data.metadata),
            }
        elif isinstance(
            self.data,
            (MessageContextResult, FindMembersResult, SchemaResult, SQLQueryResult, SearchMemoryResult, WebSearchResult, WebFetchResult),
        ):
            data = self.data.to_dict()
        else:
            data = {
                "strategy": self.data.strategy,
                "query": self.data.query.to_dict(),
                "total_count": self.data.total_count,
                "buckets": [asdict(bucket) for bucket in self.data.buckets],
                "coverage": self.data.coverage.to_dict(),
                "partial": self.data.partial,
                "truncated": self.data.truncated,
                "metadata": _metadata_dict(self.data.metadata),
            }
        return {
            "status": self.status,
            "data": data,
            "meta": dict(self.meta),
            "error": None if self.error is None else asdict(self.error),
        }
