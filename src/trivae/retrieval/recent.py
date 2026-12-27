from __future__ import annotations

from dataclasses import dataclass, replace
from time import perf_counter
from typing import Mapping

from trivae.config.limits import DEFAULT_RECENT_MESSAGES_LIMIT, MAX_RECENT_MESSAGES_LIMIT
from trivae.retrieval.structured import (
    ORDERING_DESCRIPTION,
    AggregateQuery,
    CanonicalReadRepository,
    Coverage,
    InvalidRetrievalQuery,
    MessageProjection,
    MessageQuery,
    RetrievalError,
    RetrievalMetadata,
    ScopeFilters,
    StructuredAggregateResult,
    StructuredMessageResult,
    _normalize_filter,
    _validate_limit,
)


@dataclass(frozen=True)
class RecentMessagesCursor:
    timestamp: int
    seq: int | None
    internal_message_id: str
    start_timestamp: int | None
    end_timestamp: int | None
    session_ids: tuple[str, ...] | None = None
    resolved_time_range: Mapping[str, object] | None = None
    sender_user_ids: tuple[str, ...] | None = None
    min_chars: int | None = None

    def __post_init__(self) -> None:
        if isinstance(self.timestamp, bool) or not isinstance(self.timestamp, int):
            raise InvalidRetrievalQuery("recent cursor timestamp must be an integer")
        if self.seq is not None and (isinstance(self.seq, bool) or not isinstance(self.seq, int)):
            raise InvalidRetrievalQuery("recent cursor seq must be an integer or None")
        if not isinstance(self.internal_message_id, str) or not self.internal_message_id:
            raise InvalidRetrievalQuery("recent cursor internal_message_id must be non-empty")
        for name, value in (("start_timestamp", self.start_timestamp), ("end_timestamp", self.end_timestamp)):
            if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
                raise InvalidRetrievalQuery(f"recent cursor {name} must be an integer")
        if (
            self.start_timestamp is not None
            and self.end_timestamp is not None
            and self.start_timestamp > self.end_timestamp
        ):
            raise InvalidRetrievalQuery("recent cursor window is reversed")
        if self.session_ids is not None:
            if (
                isinstance(self.session_ids, str)
                or not self.session_ids
                or any(not isinstance(value, str) or not value for value in self.session_ids)
            ):
                raise InvalidRetrievalQuery("recent cursor session_ids must contain non-empty strings")
            object.__setattr__(self, "session_ids", tuple(self.session_ids))
        object.__setattr__(self, "sender_user_ids", _normalize_filter("sender_user_ids", self.sender_user_ids))
        if self.resolved_time_range is not None and not isinstance(self.resolved_time_range, Mapping):
            raise InvalidRetrievalQuery("recent cursor resolved_time_range must be a mapping or None")
        if self.min_chars is not None and (
            isinstance(self.min_chars, bool) or not isinstance(self.min_chars, int) or self.min_chars <= 0
        ):
            raise InvalidRetrievalQuery("recent cursor min_chars must be a positive integer or None")

    @classmethod
    def from_value(cls, value: object) -> RecentMessagesCursor:
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise InvalidRetrievalQuery("recent cursor must be an object")
        try:
            session_ids = value.get("session_ids")
            if session_ids is not None:
                if isinstance(session_ids, str):
                    raise InvalidRetrievalQuery("recent cursor session_ids must be an array")
                session_ids = tuple(session_ids)
            return cls(
                timestamp=value["timestamp"],
                seq=value.get("seq"),
                internal_message_id=value["internal_message_id"],
                start_timestamp=value["start_timestamp"],
                end_timestamp=value["end_timestamp"],
                session_ids=session_ids,
                resolved_time_range=value.get("resolved_time_range"),
                sender_user_ids=value.get("sender_user_ids"),
                min_chars=value.get("min_chars"),
            )
        except KeyError as exc:
            raise InvalidRetrievalQuery(f"recent cursor is missing {exc.args[0]}") from exc
        except (TypeError, ValueError) as exc:
            raise InvalidRetrievalQuery("recent cursor has invalid fields") from exc

    @classmethod
    def from_message(
        cls,
        message: MessageProjection,
        *,
        start_timestamp: int | None,
        end_timestamp: int | None,
        session_ids: tuple[str, ...] | None,
        sender_user_ids: tuple[str, ...] | None = None,
        resolved_time_range: Mapping[str, object] | None = None,
        min_chars: int | None = None,
    ) -> RecentMessagesCursor:
        return cls(
            timestamp=message.timestamp, seq=message.seq, internal_message_id=message.internal_message_id,
            start_timestamp=start_timestamp, end_timestamp=end_timestamp, session_ids=session_ids,
            resolved_time_range=resolved_time_range, sender_user_ids=sender_user_ids, min_chars=min_chars,
        )

    def with_resolved_time_range(self, resolved_time_range: Mapping[str, object] | None) -> RecentMessagesCursor:
        return replace(self, resolved_time_range=resolved_time_range)

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "timestamp": self.timestamp, "seq": self.seq, "internal_message_id": self.internal_message_id,
            "start_timestamp": self.start_timestamp, "end_timestamp": self.end_timestamp,
            "session_ids": self.session_ids, "sender_user_ids": self.sender_user_ids,
            "resolved_time_range": None if self.resolved_time_range is None else dict(self.resolved_time_range),
        }
        if self.min_chars is not None:
            result["min_chars"] = self.min_chars
        return result


@dataclass(frozen=True)
class RecentMessagesQuery(MessageQuery):
    limit: int | None = DEFAULT_RECENT_MESSAGES_LIMIT
    before_cursor: RecentMessagesCursor | None = None
    min_chars: int | None = None

    def __post_init__(self) -> None:
        ScopeFilters.__post_init__(self)
        _validate_limit("limit", self.limit)
        if self.limit is not None and self.limit > MAX_RECENT_MESSAGES_LIMIT:
            raise InvalidRetrievalQuery(f"recent message limit must not exceed {MAX_RECENT_MESSAGES_LIMIT}")
        if self.min_chars is not None and (
            isinstance(self.min_chars, bool) or not isinstance(self.min_chars, int) or self.min_chars <= 0
        ):
            raise InvalidRetrievalQuery("min_chars must be a positive integer or None")
        if self.before_cursor is not None and not isinstance(self.before_cursor, RecentMessagesCursor):
            raise InvalidRetrievalQuery("before_cursor must be a RecentMessagesCursor or None")
        if self.before_cursor is not None and self.before_cursor.sender_user_ids != self.sender_user_ids:
            raise InvalidRetrievalQuery("recent cursor sender_user_ids do not match query")
        if self.before_cursor is not None and self.before_cursor.min_chars != self.min_chars:
            raise InvalidRetrievalQuery("recent cursor min_chars does not match query")

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            **self.scope_dict(),
            "limit": self.limit,
            "before_cursor": None if self.before_cursor is None else self.before_cursor.to_dict(),
        }
        if self.min_chars is not None:
            result["min_chars"] = self.min_chars
        return result


class StructuredRetrieval:
    def __init__(self, repository: CanonicalReadRepository) -> None:
        self.repository = repository

    def retrieve_messages(self, query: MessageQuery) -> StructuredMessageResult:
        started = perf_counter()
        total_hits = self.repository.count_messages(query)
        messages = self.repository.read_messages(query)
        return StructuredMessageResult(
            query=query, strategy="structured", messages=messages, total_hits=total_hits,
            returned_count=len(messages), coverage=Coverage(status="complete", basis="canonical_store"),
            partial=False, truncated=total_hits > len(messages),
            metadata=RetrievalMetadata(
                filters=query.to_dict(), ordering=ORDERING_DESCRIPTION, latency_ms=(perf_counter() - started) * 1000,
            ),
        )

    def retrieve_recent_messages(self, query: MessageQuery) -> StructuredMessageResult:
        started = perf_counter()
        recent_query = (
            query
            if isinstance(query, RecentMessagesQuery)
            else RecentMessagesQuery(
                session_ids=query.session_ids, start_timestamp=query.start_timestamp,
                end_timestamp=query.end_timestamp, sender_user_ids=query.sender_user_ids,
                message_types=query.message_types, source_message_id=query.source_message_id,
                reply_to_source_message_id=query.reply_to_source_message_id, limit=query.limit,
            )
        )
        total_hits = self.repository.count_messages(replace(recent_query, before_cursor=None))
        remaining_hits = total_hits if recent_query.before_cursor is None else self.repository.count_messages(recent_query)
        messages = self.repository.read_recent_messages(recent_query)
        if len(messages) > remaining_hits:
            raise RetrievalError("recent message page returned more rows than its remaining count")
        has_more = remaining_hits > len(messages)
        covered_units = total_hits - remaining_hits + len(messages)
        next_cursor = None
        if has_more:
            if not messages:
                raise RetrievalError("recent message page reports more rows but returned no messages")
            next_cursor = RecentMessagesCursor.from_message(
                messages[0], start_timestamp=recent_query.start_timestamp, end_timestamp=recent_query.end_timestamp,
                session_ids=recent_query.session_ids, sender_user_ids=recent_query.sender_user_ids,
                min_chars=recent_query.min_chars,
            ).to_dict()
        return StructuredMessageResult(
            query=recent_query, strategy="structured", messages=messages,
            total_hits=total_hits, returned_count=len(messages),
            coverage=Coverage(
                status="partial" if has_more else "complete", basis="canonical_store",
                covered_units=covered_units, eligible_units=total_hits, unit="message",
            ),
            partial=has_more, truncated=has_more,
            metadata=RetrievalMetadata(
                filters=recent_query.to_dict(),
                ordering="latest-limit selection (timestamp DESC), returned chronologically; " + ORDERING_DESCRIPTION,
                latency_ms=(perf_counter() - started) * 1000,
                details={
                    "selection": "latest_limit", "has_more": has_more, "retrieved_count": len(messages),
                    "covered_units": covered_units, "eligible_units": total_hits,
                    "before_cursor": None if recent_query.before_cursor is None else recent_query.before_cursor.to_dict(),
                    "next_cursor": next_cursor,
                },
            ),
        )

    def aggregate_messages(self, query: AggregateQuery) -> StructuredAggregateResult:
        started = perf_counter()
        data = self.repository.aggregate_messages(query)
        return StructuredAggregateResult(
            query=query, strategy="structured", total_count=data.total_count, buckets=data.buckets,
            coverage=Coverage(status="complete", basis="canonical_store"), partial=False, truncated=False,
            metadata=RetrievalMetadata(
                filters=query.to_dict(), ordering="group key ASC", latency_ms=(perf_counter() - started) * 1000,
            ),
        )
