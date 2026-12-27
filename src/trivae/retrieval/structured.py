from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Iterator, Literal, Mapping, Protocol, Sequence

from trivae.config.limits import (
    DEFAULT_LEXICAL_RESULT_LIMIT,
    DEFAULT_STRUCTURED_RESULT_LIMIT,
    MAX_LEXICAL_RESULT_LIMIT,
    MAX_STRUCTURED_RESULT_ITEMS,
    MAX_TOOL_RESULT_MESSAGE_ITEMS,
)
from trivae.retrieval.discussion import DiscussionSearch


class RetrievalError(Exception):
    error_code = "RETRIEVAL_ERROR"


class InvalidRetrievalQuery(RetrievalError, ValueError):
    error_code = "RETRIEVAL_INVALID_QUERY"


class LexicalIndexError(RetrievalError):
    error_code = "RETRIEVAL_LEXICAL_INDEX"


CoverageStatus = Literal["complete", "partial", "none", "unknown", "not_applicable"]
GroupBy = Literal["session", "sender", "month"]

ORDERING_DESCRIPTION = (
    "timestamp ASC, present seq ASC, missing seq after present seq, internal_message_id ASC"
)


def _normalize_filter(name: str, values: Sequence[str] | None) -> tuple[str, ...] | None:
    if values is None:
        return None
    if isinstance(values, str):
        raise InvalidRetrievalQuery(f"{name} must be a sequence of non-empty strings")
    normalized = tuple(values)
    if not normalized or any(not isinstance(value, str) or not value for value in normalized):
        raise InvalidRetrievalQuery(f"{name} must contain non-empty strings")
    return normalized


def _validate_timestamp(name: str, value: int | None) -> None:
    if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
        raise InvalidRetrievalQuery(f"{name} must be an integer timestamp or None")


def _validate_limit(name: str, value: int | None) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise InvalidRetrievalQuery(f"{name} must be a positive bounded integer")


@dataclass(frozen=True)
class ScopeFilters:
    session_ids: tuple[str, ...] | None = None
    start_timestamp: int | None = None
    end_timestamp: int | None = None
    sender_user_ids: tuple[str, ...] | None = None
    message_types: tuple[str, ...] | None = None
    source_message_id: str | None = None
    reply_to_source_message_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "session_ids", _normalize_filter("session_ids", self.session_ids))
        object.__setattr__(self, "sender_user_ids", _normalize_filter("sender_user_ids", self.sender_user_ids))
        object.__setattr__(self, "message_types", _normalize_filter("message_types", self.message_types))
        _validate_timestamp("start_timestamp", self.start_timestamp)
        _validate_timestamp("end_timestamp", self.end_timestamp)

        if (
            self.start_timestamp is not None
            and self.end_timestamp is not None
            and self.start_timestamp > self.end_timestamp
        ):
            raise InvalidRetrievalQuery("start_timestamp must be <= end_timestamp")

        if not self.session_ids and (self.source_message_id is not None or self.reply_to_source_message_id is not None):
            raise InvalidRetrievalQuery("source/reply message IDs require session_ids")
        if self.source_message_id == "" or self.reply_to_source_message_id == "":
            raise InvalidRetrievalQuery("source/reply message IDs must be non-empty")

    def scope_dict(self) -> dict[str, object]:
        return {
            "session_ids": self.session_ids,
            "start_timestamp": self.start_timestamp,
            "end_timestamp": self.end_timestamp,
            "sender_user_ids": self.sender_user_ids,
            "message_types": self.message_types,
            "source_message_id": self.source_message_id,
            "reply_to_source_message_id": self.reply_to_source_message_id,
        }


@dataclass(frozen=True)
class MessageQuery(ScopeFilters):
    limit: int | None = DEFAULT_STRUCTURED_RESULT_LIMIT

    def __post_init__(self) -> None:
        super().__post_init__()
        _validate_limit("limit", self.limit)
        if self.limit is not None and self.limit > MAX_STRUCTURED_RESULT_ITEMS:
            raise InvalidRetrievalQuery(
                f"structured message limit must not exceed {MAX_STRUCTURED_RESULT_ITEMS}"
            )

    def to_dict(self) -> dict[str, object]:
        return {**self.scope_dict(), "limit": self.limit}


@dataclass(frozen=True)
class AggregateQuery(ScopeFilters):
    group_by: GroupBy | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.group_by not in (None, "session", "sender", "month"):
            raise InvalidRetrievalQuery("group_by must be session, sender, month, or None")

    def to_dict(self) -> dict[str, object]:
        return {**self.scope_dict(), "group_by": self.group_by}


@dataclass(frozen=True, kw_only=True)
class SearchScope(ScopeFilters):
    message_limit: int = MAX_TOOL_RESULT_MESSAGE_ITEMS

    def __post_init__(self) -> None:
        super().__post_init__()
        _validate_limit("message_limit", self.message_limit)
        if self.message_limit > MAX_TOOL_RESULT_MESSAGE_ITEMS:
            raise InvalidRetrievalQuery("search message limit exceeds the transport bound")


@dataclass(frozen=True)
class LexicalQuery(SearchScope):
    keyword: str = ""
    discussion: DiscussionSearch | None = field(default=None, kw_only=True)
    limit: int | None = DEFAULT_LEXICAL_RESULT_LIMIT
    context_before: int = 2
    context_after: int = 2
    resolved_time_range: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        normalized_keyword = self.keyword.strip() if isinstance(self.keyword, str) else ""
        if not normalized_keyword:
            raise InvalidRetrievalQuery("keyword must be non-empty")
        object.__setattr__(self, "keyword", normalized_keyword)
        _validate_limit("limit", self.limit)
        if self.limit is not None and self.limit > min(self.message_limit, MAX_LEXICAL_RESULT_LIMIT):
            raise InvalidRetrievalQuery(f"lexical limit must not exceed {min(self.message_limit, MAX_LEXICAL_RESULT_LIMIT)}")
        for name, value in (("context_before", self.context_before), ("context_after", self.context_after)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise InvalidRetrievalQuery(f"{name} must be a non-negative integer")
        if self.resolved_time_range is not None and not isinstance(self.resolved_time_range, Mapping):
            raise InvalidRetrievalQuery("resolved_time_range must be a mapping or None")

    @property
    def terms(self) -> tuple[str, ...]:
        return tuple(part for part in self.keyword.split() if part)

    def to_dict(self) -> dict[str, object]:
        result = {
            **self.scope_dict(),
            "keyword": self.keyword,
            **({"discussion": self.discussion.to_dict()} if self.discussion else {}),
            "limit": self.limit,
            "context_before": self.context_before,
            "context_after": self.context_after,
        }
        if self.resolved_time_range is not None:
            result["resolved_time_range"] = dict(self.resolved_time_range)
        return result


@dataclass(frozen=True)
class ForwardProvenance:
    root_message_id: str
    parent_message_id: str
    path: str
    original_timestamp: int | None
    root_source_message_id: str | None
    source_file: str | None = None
    source_record_index: int | None = None

    @property
    def container_path(self) -> str:
        return self.path.rpartition(".data.messages[")[0]

    def to_dict(self) -> dict[str, object]:
        return {
            "root_message_id": self.root_message_id,
            "parent_message_id": self.parent_message_id,
            "path": self.path,
            "original_timestamp": self.original_timestamp,
            "root_source_message_id": self.root_source_message_id,
            "source_file": self.source_file,
            "source_record_index": self.source_record_index,
        }


@dataclass(frozen=True)
class MessageProjection:
    internal_message_id: str
    session_id: str
    source_message_id: str | None
    sender_user_id: str | None
    sender_platform_id: str | None
    sender_uin: str | None
    sender_name: str | None
    timestamp: int
    seq: int | None
    message_type: str
    normalized_content: str
    reply_to_source_message_id: str | None
    recalled: bool
    system: bool
    session_display: str = ""
    forward: ForwardProvenance | None = None
    unexpanded_forward_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class MessageHit:
    message: MessageProjection
    matched_terms: tuple[str, ...]
    score: float
    score_type: str


@dataclass(frozen=True)
class Coverage:
    status: CoverageStatus
    basis: str
    covered_units: int | None = None
    eligible_units: int | None = None
    unit: str | None = None
    known_gaps: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.status not in {"complete", "partial", "none", "unknown", "not_applicable"}:
            raise InvalidRetrievalQuery("coverage status is invalid")
        if not isinstance(self.basis, str) or not self.basis:
            raise InvalidRetrievalQuery("coverage basis must be non-empty")
        for name in ("covered_units", "eligible_units"):
            value = getattr(self, name)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
                raise InvalidRetrievalQuery(f"coverage {name} must be a non-negative integer or None")
        if self.covered_units is not None and self.eligible_units is not None:
            if self.covered_units > self.eligible_units:
                raise InvalidRetrievalQuery("coverage covered_units cannot exceed eligible_units")
        if self.unit is not None and (not isinstance(self.unit, str) or not self.unit):
            raise InvalidRetrievalQuery("coverage unit must be non-empty or None")
        if not isinstance(self.known_gaps, tuple) or any(
            not isinstance(value, str) or not value for value in self.known_gaps
        ):
            raise InvalidRetrievalQuery("coverage known_gaps must be a tuple of non-empty strings")

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"status": self.status, "basis": self.basis}
        if self.covered_units is not None:
            payload["covered_units"] = self.covered_units
        if self.eligible_units is not None:
            payload["eligible_units"] = self.eligible_units
        if self.unit is not None:
            payload["unit"] = self.unit
        if self.known_gaps:
            payload["known_gaps"] = list(self.known_gaps)
        return payload


@dataclass(frozen=True)
class RetrievalMetadata:
    filters: Mapping[str, object]
    ordering: str
    latency_ms: float
    details: Mapping[str, object] = field(default_factory=dict)
    context_priority: tuple[str, ...] = ()
    stage_timings_ms: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class AggregateBucket:
    group_key: str | None
    count: int


@dataclass(frozen=True)
class AggregateData:
    total_count: int
    buckets: tuple[AggregateBucket, ...]


@dataclass(frozen=True)
class StructuredMessageResult:
    query: MessageQuery
    strategy: Literal["structured"]
    messages: tuple[MessageProjection, ...]
    total_hits: int
    returned_count: int
    coverage: Coverage
    partial: bool
    truncated: bool
    metadata: RetrievalMetadata


@dataclass(frozen=True)
class StructuredAggregateResult:
    query: AggregateQuery
    strategy: Literal["structured"]
    total_count: int
    buckets: tuple[AggregateBucket, ...]
    coverage: Coverage
    partial: bool
    truncated: bool
    metadata: RetrievalMetadata


@dataclass(frozen=True)
class RetrievalResult:
    query: LexicalQuery
    filters: Mapping[str, object]
    strategy: Literal["lexical"]
    hits: tuple[MessageHit, ...]
    expanded_messages: tuple[MessageProjection, ...]
    total_hits: int
    returned_messages: int
    coverage: Coverage
    partial: bool
    truncated: bool
    metadata: RetrievalMetadata


class CanonicalReadRepository(Protocol):
    def count_messages(self, query: MessageQuery) -> int:
        ...

    def latest_message_timestamp(self, scope: ScopeFilters) -> int | None:
        ...

    def read_messages(self, query: MessageQuery) -> tuple[MessageProjection, ...]:
        ...

    def read_recent_messages(self, query: MessageQuery) -> tuple[MessageProjection, ...]:
        ...

    def read_message_by_id(self, internal_message_id: str) -> MessageProjection | None:
        ...

    def aggregate_messages(self, query: AggregateQuery) -> AggregateData:
        ...

    def count_lexical_hits(self, query: LexicalQuery) -> int:
        ...

    def read_lexical_hits(self, query: LexicalQuery) -> tuple[MessageHit, ...]:
        ...

    def read_message_context(self, session_id: str, internal_message_id: str, before: int, after: int) -> tuple[MessageProjection, ...]:
        ...

    def read_message_context_scoped(
        self, session_id: str, internal_message_id: str, before: int, after: int, scope: ScopeFilters,
    ) -> tuple[MessageProjection, ...]:
        ...

    def read_message_replies_scoped(self, anchor: MessageProjection, scope: ScopeFilters, limit: int) -> tuple[MessageProjection, ...]:
        ...

    def read_message_reply_targets_for_anchors(
        self, anchors: tuple[MessageProjection, ...], scope: ScopeFilters, limit: int,
    ) -> tuple[MessageProjection, ...]:
        ...

    def read_search_neighbors(
        self, anchors: tuple[MessageProjection, ...], scope: ScopeFilters, before: int, after: int, limit: int,
    ) -> tuple[MessageProjection, ...]:
        ...

    def read_message_replies_for_anchors(
        self, anchors: tuple[MessageProjection, ...], scope: ScopeFilters, limit: int,
    ) -> tuple[MessageProjection, ...]:
        ...

    def iter_semantic_messages(
        self, batch_size: int, *, scope: ScopeFilters | None = None
    ) -> "Iterator[MessageProjection]":
        ...

    def iter_forwarded_messages(
        self, batch_size: int, *, scope: ScopeFilters | None = None
    ) -> "Iterator[MessageProjection]":
        ...

    def count_forwarded_messages(self) -> int:
        ...

    def read_snapshot(self) -> AbstractContextManager[None]:
        ...

    def canonical_revision(self) -> int:
        ...

    def semantic_change_ranges(
        self, since_revision: int, gap_seconds: int
    ) -> tuple[tuple[str, int | None, int | None], ...]:
        ...

    def session_change_min_timestamps(self, since_revision: int, current_revision: int) -> dict[str, int] | None:
        ...

    def forward_content_gaps(self, scope: ScopeFilters) -> tuple[str, ...]:
        ...

    def read_message_range(
        self, session_id: str, start_message_id: str, end_message_id: str, limit: int,
    ) -> tuple[MessageProjection, ...]:
        ...


def message_sort_key(message: MessageProjection) -> tuple[int, int, int, str]:
    missing_seq = 1 if message.seq is None else 0
    return (message.timestamp, missing_seq, message.seq if message.seq is not None else 0, message.internal_message_id)


from trivae.retrieval.recent import RecentMessagesCursor, RecentMessagesQuery, StructuredRetrieval  # noqa: E402

__all__ = [
    "AggregateBucket",
    "AggregateData",
    "AggregateQuery",
    "CanonicalReadRepository",
    "Coverage",
    "CoverageStatus",
    "ForwardProvenance",
    "GroupBy",
    "InvalidRetrievalQuery",
    "LexicalIndexError",
    "LexicalQuery",
    "MessageHit",
    "MessageProjection",
    "MessageQuery",
    "ORDERING_DESCRIPTION",
    "RecentMessagesCursor",
    "RecentMessagesQuery",
    "RetrievalError",
    "RetrievalMetadata",
    "RetrievalResult",
    "ScopeFilters",
    "SearchScope",
    "StructuredAggregateResult",
    "StructuredMessageResult",
    "StructuredRetrieval",
    "message_sort_key",
]
