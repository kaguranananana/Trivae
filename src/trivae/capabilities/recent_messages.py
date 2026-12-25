from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from trivae.capabilities.contracts import (
    CapabilityContractError,
    CapabilityMetadata,
    ExecutionScope,
    GetRecentMessagesInput,
    RelativeTimeRange,
    format_timestamp_utc,
)
from trivae.capabilities.scope import (
    absolute_time_range,
    effective_end,
    effective_sessions,
    effective_start,
    resolve_relative_time_range,
)
from trivae.config.limits import MAX_RECENT_MESSAGES_LIMIT
from trivae.retrieval.structured import (
    RecentMessagesCursor,
    RecentMessagesQuery,
    ScopeFilters,
    StructuredMessageResult,
    StructuredRetrieval,
)


def _canonical_cursor_time_range(
    value: Mapping[str, object] | None,
    *,
    start_timestamp: int | None,
    end_timestamp: int | None,
) -> dict[str, object]:
    if value is None:
        return absolute_time_range(start_timestamp, end_timestamp)
    raw = dict(value)
    if raw.get("kind") == "absolute":
        expected = absolute_time_range(start_timestamp, end_timestamp)
    elif raw.get("kind") == "relative":
        try:
            requested = RelativeTimeRange.from_value(raw)
        except CapabilityContractError as exc:
            raise CapabilityContractError("cursor relative time range is invalid") from exc
        if requested is None:
            raise CapabilityContractError("cursor relative time range is invalid")
        anchor_timestamp = raw.get("anchor_timestamp")
        if isinstance(anchor_timestamp, bool) or not isinstance(anchor_timestamp, int):
            raise CapabilityContractError("cursor relative time range anchor is invalid")
        expected = {
            **requested.to_dict(),
            "anchor_timestamp": anchor_timestamp,
            "resolved_start_timestamp": start_timestamp,
            "resolved_end_timestamp": end_timestamp,
            "anchor_utc": format_timestamp_utc(anchor_timestamp),
            "resolved_start_utc": (
                None if start_timestamp is None else format_timestamp_utc(start_timestamp)
            ),
            "resolved_end_utc": None if end_timestamp is None else format_timestamp_utc(end_timestamp),
            "resolved_interval_utc": (
                None
                if start_timestamp is None or end_timestamp is None
                else f"[{format_timestamp_utc(start_timestamp)}, {format_timestamp_utc(end_timestamp)})"
            ),
        }
    else:
        raise CapabilityContractError("cursor resolved time range kind is invalid")
    if raw != expected:
        raise CapabilityContractError("cursor resolved time range was modified")
    return expected


class RecentMessagesCapability:
    metadata = CapabilityMetadata(
        name="get_recent_messages",
        description=(
            "Read the most recent canonical messages inside a time range for temporal browsing; "
            "sender_user_ids optionally restricts the query to canonical users.user_id values."
        ),
        bounded=True,
        input_fields=(
            "time_range",
            "start_timestamp",
            "end_timestamp",
            "session_ids",
            "sender_user_ids",
            "min_chars",
            "limit",
            "cursor",
        ),
    )

    def __init__(self, retrieval: StructuredRetrieval) -> None:
        self.retrieval = retrieval

    def execute(self, request: GetRecentMessagesInput, scope: ExecutionScope) -> StructuredMessageResult:
        effective_maximum = min(scope.max_results, MAX_RECENT_MESSAGES_LIMIT)
        if request.limit > effective_maximum:
            raise CapabilityContractError(
                f"recent message limit must not exceed trusted maximum {effective_maximum}"
            )
        scoped_sessions = effective_sessions(request, scope)
        cursor = request.cursor
        if cursor is not None and not isinstance(cursor, RecentMessagesCursor):
            raise RuntimeError("GetRecentMessagesInput cursor was not normalized")
        resolved_time_range_details: dict[str, object] | None = None
        if cursor is not None:
            scoped_start = effective_start(request, scope)
            scoped_end = effective_end(request, scope)
            resolved_time_range_details = _canonical_cursor_time_range(
                cursor.resolved_time_range,
                start_timestamp=scoped_start,
                end_timestamp=scoped_end,
            )
        elif request.time_range is None:
            scoped_start = effective_start(request, scope)
            scoped_end = effective_end(request, scope)
            if request.start_timestamp is not None or request.end_timestamp is not None:
                resolved_time_range_details = absolute_time_range(scoped_start, scoped_end)
        else:
            anchor_scope = ScopeFilters(
                session_ids=scoped_sessions,
                start_timestamp=scope.start_timestamp,
                end_timestamp=scope.end_timestamp,
                sender_user_ids=request.sender_user_ids,
            )
            latest_timestamp = self.retrieval.repository.latest_message_timestamp(anchor_scope)
            if latest_timestamp is None:
                empty_window_result = self.retrieval.retrieve_recent_messages(
                    RecentMessagesQuery(
                        session_ids=scoped_sessions,
                        start_timestamp=scope.start_timestamp,
                        end_timestamp=scope.end_timestamp,
                        sender_user_ids=request.sender_user_ids,
                        limit=request.limit,
                    )
                )
                return replace(
                    empty_window_result,
                    metadata=replace(
                        empty_window_result.metadata,
                        details={
                            **empty_window_result.metadata.details,
                            "resolved_time_range": None,
                            "zero_result_note": "trusted scope contains no messages; archive_latest unavailable",
                        },
                    ),
                )
            resolved_time_range = resolve_relative_time_range(
                request,
                scope,
                latest_timestamp=latest_timestamp,
            )
            if resolved_time_range is None:
                raise CapabilityContractError("relative time range did not resolve")
            scoped_start = resolved_time_range.start_timestamp
            scoped_end = resolved_time_range.end_timestamp
            resolved_time_range_details = resolved_time_range.to_dict()

        query = RecentMessagesQuery(
            session_ids=scoped_sessions,
            start_timestamp=scoped_start,
            end_timestamp=scoped_end,
            sender_user_ids=request.sender_user_ids,
            limit=request.limit,
            before_cursor=cursor,
            min_chars=request.min_chars,
        )
        result = self.retrieval.retrieve_recent_messages(query)
        if resolved_time_range_details is not None:
            details = {
                **result.metadata.details,
                "resolved_time_range": resolved_time_range_details,
            }
            next_cursor_value = details.get("next_cursor")
            if next_cursor_value is not None:
                next_cursor = RecentMessagesCursor.from_value(next_cursor_value).with_resolved_time_range(
                    resolved_time_range_details
                )
                details["next_cursor"] = next_cursor.to_dict()
            result = replace(
                result,
                metadata=replace(
                    result.metadata,
                    details=details,
                ),
            )
        return result
