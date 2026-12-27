from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from trivae.capabilities.contracts import (
    CapabilityContractError,
    CapabilityScopeError,
    ExecutionScope,
    FindMembersInput,
    GetRecentMessagesInput,
    HybridSearchInput,
    RelativeTimeRange,
    ResolvedTimeRange,
    SearchMessagesInput,
    SemanticSearchInput,
    format_timestamp_utc,
)
from trivae.retrieval.structured import ScopeFilters

if TYPE_CHECKING:
    from trivae.retrieval.hybrid import HybridRetrieval
    from trivae.retrieval.lexical import LexicalRetrieval
    from trivae.retrieval.semantic.retrieval import SemanticRetrieval

CapabilitySearchInput = SearchMessagesInput | SemanticSearchInput | HybridSearchInput | GetRecentMessagesInput


def scope_filters(scope: ExecutionScope) -> ScopeFilters:
    return ScopeFilters(
        session_ids=scope.allowed_session_ids,
        start_timestamp=scope.start_timestamp,
        end_timestamp=scope.end_timestamp,
    )


class _HasSessionIds(Protocol):
    @property
    def session_ids(self) -> tuple[str, ...] | None: ...


def effective_sessions(request: _HasSessionIds, scope: ExecutionScope) -> tuple[str, ...] | None:
    if scope.allowed_session_ids is None:
        return request.session_ids
    if request.session_ids is None:
        return scope.allowed_session_ids
    allowed = set(scope.allowed_session_ids)
    if not set(request.session_ids).issubset(allowed):
        raise CapabilityScopeError("requested session is outside trusted data access scope")
    return request.session_ids


class _HasTimeBounds(Protocol):
    @property
    def start_timestamp(self) -> int | None: ...
    @property
    def end_timestamp(self) -> int | None: ...
    @property
    def time_range(self) -> object | None: ...


def effective_start(request: _HasTimeBounds, scope: ExecutionScope) -> int | None:
    start = request.start_timestamp if request.start_timestamp is not None else scope.start_timestamp
    if scope.start_timestamp is not None and (start is None or start < scope.start_timestamp):
        raise CapabilityScopeError("requested start timestamp is outside trusted scope")
    return start


def effective_end(request: _HasTimeBounds, scope: ExecutionScope) -> int | None:
    end = request.end_timestamp if request.end_timestamp is not None else scope.end_timestamp
    if scope.end_timestamp is not None and (end is None or end > scope.end_timestamp):
        raise CapabilityScopeError("requested end timestamp is outside trusted scope")
    return end


def absolute_time_range(
    start_timestamp: int | None,
    end_timestamp: int | None,
) -> dict[str, object]:
    result: dict[str, object] = {
        "kind": "absolute",
        "anchor": "request",
        "resolved_start_timestamp": start_timestamp,
        "resolved_end_timestamp": end_timestamp,
    }
    if start_timestamp is not None:
        result["resolved_start_utc"] = format_timestamp_utc(start_timestamp)
    if end_timestamp is not None:
        result["resolved_end_utc"] = format_timestamp_utc(end_timestamp)
    if start_timestamp is not None and end_timestamp is not None:
        result["resolved_interval_utc"] = (
            f"[{format_timestamp_utc(start_timestamp)}, {format_timestamp_utc(end_timestamp)})"
        )
    return result


def search_scope(
    request: SearchMessagesInput | SemanticSearchInput | HybridSearchInput,
    scope: ExecutionScope,
    retrieval: LexicalRetrieval | SemanticRetrieval | HybridRetrieval,
) -> tuple[ScopeFilters, dict[str, object] | None]:
    sessions = effective_sessions(request, scope)
    if request.time_range is None:
        start = effective_start(request, scope)
        end = effective_end(request, scope)
        explicit = request.start_timestamp is not None or request.end_timestamp is not None
        window = absolute_time_range(start, end) if explicit else None
    else:
        anchor_scope = ScopeFilters(
            session_ids=sessions, start_timestamp=scope.start_timestamp, end_timestamp=scope.end_timestamp
        )
        resolved = resolve_relative_time_range(
            request,
            scope,
            latest_timestamp=retrieval.repository.latest_message_timestamp(anchor_scope),
        )
        if resolved is None:
            raise CapabilityContractError("relative time range did not resolve")
        start, end, window = resolved.start_timestamp, resolved.end_timestamp, resolved.to_dict()
    return ScopeFilters(session_ids=sessions, start_timestamp=start, end_timestamp=end), window


def resolve_relative_time_range(
    request: _HasTimeBounds,
    scope: ExecutionScope,
    *,
    latest_timestamp: int | None,
) -> ResolvedTimeRange | None:
    if request.time_range is None:
        return None
    if latest_timestamp is None:
        raise CapabilityContractError("relative time anchor archive_latest is unavailable in the trusted scope")
    time_range = request.time_range
    if not isinstance(time_range, RelativeTimeRange):
        raise CapabilityContractError("relative time range was not normalized")
    if scope.start_timestamp is not None and latest_timestamp < scope.start_timestamp:
        raise CapabilityScopeError("archive latest is outside trusted start timestamp")
    if scope.end_timestamp is not None and latest_timestamp >= scope.end_timestamp:
        raise CapabilityScopeError("archive latest is outside trusted end timestamp")
    return time_range.resolve(
        anchor_timestamp=latest_timestamp,
        scope_start=scope.start_timestamp,
        scope_end=scope.end_timestamp,
    )


def effective_member_sessions(request: FindMembersInput, scope: ExecutionScope) -> tuple[str, ...] | None:
    return effective_sessions(request, scope)
