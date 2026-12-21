"""Canonical Tool Result 归档与 provenance 构建。"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import Any, Literal, Mapping

from trivae.capabilities.contracts import ExecutionScope, ToolEnvelope
from trivae.config.limits import MAX_MESSAGE_CONTENT_PAGE_CHARS, MAX_TOOL_RESULT_MESSAGE_ITEMS
from trivae.memory.contracts import SearchMemoryResult
from trivae.query.evidence.models import AnswerArtifact, RecentRetrievalWindow
from trivae.query.evidence.types import (
    MAX_SAFE_EXCERPT_CHARS,
    MAX_SOURCE_URL_CHARS,
    MAX_SOURCE_URLS,
    MAX_TOOL_RESULT_STRUCTURED_ITEMS,
    AnswerContractError,
    StructuredLocatorKind,
    ToolResultProjectionError,
    ToolResultStatus,
    _check_bounded_value,
    _is_int,
    _limitations,
    _model_error,
    _normalize_retrieval_coverage,
    _normalize_time_range_snapshot,
    _require,
    _set_texts,
    _text,
    _text_tuple,
    _validate_content_range,
    extract_urls,
    scope_snapshot,
)
from trivae.query.evidence.web_evidence import build_web_tool_items, structured_handle_prefix
from trivae.retrieval.context import MessageContextResult
from trivae.retrieval.hybrid import HybridRetrievalResult
from trivae.retrieval.identity import FindMembersResult
from trivae.retrieval.semantic.contracts import SemanticRetrievalResult
from trivae.retrieval.sql import SchemaResult, SQLQueryResult
from trivae.retrieval.structured import (
    Coverage,
    MessageProjection,
    RetrievalResult,
    StructuredAggregateResult,
    StructuredMessageResult,
)

ReplyKey = tuple[str, str | None, str | None, str]


def reply_key(message: MessageProjection, source_message_id: str) -> ReplyKey:
    fwd = message.forward
    return (
        message.session_id,
        None if fwd is None else fwd.parent_message_id,
        None if fwd is None else fwd.container_path,
        source_message_id,
    )


@dataclass(frozen=True)
class ToolMessageItem:
    """Tool Result 中一个可引用的 bounded canonical message projection。"""

    result_item_id: str
    message: MessageProjection
    content_truncated: bool = False
    urls: tuple[str, ...] = ()
    is_hit: bool = True
    content_offset: int = 0
    content_total_chars: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "result_item_id", _text("result_item_id", self.result_item_id, max_chars=512))
        _require(isinstance(self.message, MessageProjection), "message must be a MessageProjection")
        _require(isinstance(self.message.normalized_content, str), "message normalized_content must be text")
        _require(len(self.message.normalized_content) <= MAX_MESSAGE_CONTENT_PAGE_CHARS, "tool message content must be bounded")
        _validate_content_range(self.content_offset, self.content_total_chars)
        _require(isinstance(self.content_truncated, bool), "content_truncated must be a boolean")
        _require(isinstance(self.is_hit, bool), "is_hit must be a boolean")
        object.__setattr__(self, "urls", _text_tuple(self.urls, "tool message urls", maximum=MAX_SOURCE_URLS, max_chars=MAX_SOURCE_URL_CHARS))


@dataclass(frozen=True)
class ToolStructuredItem:
    """Tool Result 中一个可引用的 structured locator/value projection。"""

    locator_kind: StructuredLocatorKind
    locator: str
    value_snapshot: object

    def __post_init__(self) -> None:
        object.__setattr__(self, "locator", _text("structured locator", self.locator, max_chars=512))
        _require(self.locator_kind in ("scalar", "row", "field", "aggregate"), "structured locator kind is invalid")
        _check_bounded_value("structured value_snapshot", self.value_snapshot)

    @property
    def source_id(self) -> str:
        return f"{self.locator_kind}:{self.locator}"


@dataclass(frozen=True)
class ToolResultRecord:
    """当前 Run 取得的一个 Tool Result 的最小 provenance 和 bounded 内容。"""

    run_id: str
    tool_call_id: str
    tool_result_id: str
    tool_name: str
    status: ToolResultStatus
    scope_snapshot: Mapping[str, object]
    query_scope_snapshot: Mapping[str, object]
    message_items: tuple[ToolMessageItem, ...] = ()
    structured_items: tuple[ToolStructuredItem, ...] = ()
    limitations: tuple[str, ...] = ()
    # SDK 完成预算裁剪后冻结可见集合。非模型调用没有投影，直接使用原有结果。
    projected_message_handles: frozenset[str] | None = None
    # Only handles displaying the entire body in one projection, excluding dedup pointers.
    full_message_handles: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        _set_texts(self, ("run_id", "tool_call_id", "tool_result_id", "tool_name"), max_chars=512)
        _require(self.status in ("ok", "partial", "error"), "tool result status is invalid")
        _require(isinstance(self.scope_snapshot, Mapping) and isinstance(self.query_scope_snapshot, Mapping), "tool result scope snapshots must be mappings")
        _check_bounded_value("scope_snapshot", self.scope_snapshot)
        _check_bounded_value("query_scope_snapshot", self.query_scope_snapshot)
        _require(isinstance(self.message_items, tuple) and isinstance(self.structured_items, tuple), "tool result items must be tuples")
        _require(all(isinstance(i, ToolMessageItem) for i in self.message_items), "message_items must contain ToolMessageItem values")
        _require(all(isinstance(i, ToolStructuredItem) for i in self.structured_items), "structured_items must contain ToolStructuredItem values")
        _require(len(self.message_items) <= MAX_TOOL_RESULT_MESSAGE_ITEMS, f"tool result message items exceeds {MAX_TOOL_RESULT_MESSAGE_ITEMS}")
        _require(len(self.structured_items) <= MAX_TOOL_RESULT_STRUCTURED_ITEMS, f"tool result structured items exceeds {MAX_TOOL_RESULT_STRUCTURED_ITEMS}")
        _require(self.status != "error" or not (self.message_items or self.structured_items), "error tool results cannot contain source items")
        _require(len({i.result_item_id for i in self.message_items}) == len(self.message_items), "tool result message item IDs must be unique")
        _require(len({(i.locator_kind, i.locator) for i in self.structured_items}) == len(self.structured_items), "tool result structured locators must be unique")
        object.__setattr__(self, "limitations", _limitations("tool result limitations", self.limitations))

    @property
    def model_scope_id(self) -> str:
        return self.tool_call_id.rsplit("/", 1)[-1]

    def model_messages(self) -> Iterator[tuple[str, ToolMessageItem]]:
        prefix = f"m{self.model_scope_id}-"
        for index, item in enumerate(self.message_items, start=1):
            handle = f"{prefix}{index}"
            if self.projected_message_handles is None or handle in self.projected_message_handles:
                yield handle, item

    def message_source_handle(self, item: ToolMessageItem) -> str:
        try:
            return f"m{self.model_scope_id}-{self.message_items.index(item) + 1}"
        except ValueError as exc:
            raise AnswerContractError("message item does not belong to the tool result") from exc

    def structured_source_handle(self, item: ToolStructuredItem) -> str:
        try:
            prefix = structured_handle_prefix(self.tool_name)
            return f"{prefix}{self.model_scope_id}-{self.structured_items.index(item) + 1}"
        except ValueError as exc:
            raise AnswerContractError("structured item does not belong to the tool result") from exc

    def resolve_source_handle(
        self, source_id: str
    ) -> tuple[Literal["message", "structured"], ToolMessageItem | ToolStructuredItem] | None:
        """编号是原始元组的一基位置，裁剪后仍须通过可见性检查。"""

        prefix, _, position = source_id.rpartition("-")
        if not position or len(position) > len(str(MAX_TOOL_RESULT_MESSAGE_ITEMS)) or position[0] == "0":
            return None
        if not position.isascii() or not position.isdecimal():
            return None
        index = int(position) - 1
        if prefix == f"m{self.model_scope_id}" and index < len(self.message_items):
            if self.projected_message_handles is None or source_id in self.projected_message_handles:
                return "message", self.message_items[index]
        struct_prefix = structured_handle_prefix(self.tool_name)
        if prefix == f"{struct_prefix}{self.model_scope_id}" and index < len(self.structured_items):
            return "structured", self.structured_items[index]
        return None

    def to_model_provenance(self, *, source_ids: set[str] | None = None) -> dict[str, object]:
        scope_id = self.model_scope_id
        struct_prefix = structured_handle_prefix(self.tool_name)
        provenance: dict[str, object] = {"tool_result_scope": scope_id}
        structured_sources = [
            {"type": "structured", "source_id": sid, "locator_kind": item.locator_kind, "locator": item.locator}
            for index, item in enumerate(self.structured_items, start=1)
            for sid in (f"{struct_prefix}{scope_id}-{index}",)
            if source_ids is None or sid in source_ids
        ]
        if structured_sources:
            provenance["structured_sources"] = structured_sources
        return provenance


def _message_items(
    messages: tuple[MessageProjection, ...],
    *,
    hit_ids: set[str] | None = None,
    content_limit: int = MAX_SAFE_EXCERPT_CHARS,
    content_page: Mapping[str, Any] | None = None,
) -> tuple[ToolMessageItem, ...]:
    items: list[ToolMessageItem] = []
    seen: set[str] = set()
    for message in messages:
        if message.internal_message_id in seen:
            continue
        seen.add(message.internal_message_id)
        content = message.normalized_content
        maximum, offset, total_chars = content_limit, 0, len(content)
        if content_page is not None and message.internal_message_id == content_page["message_id"]:
            maximum, offset, total_chars = MAX_MESSAGE_CONTENT_PAGE_CHARS, content_page["offset"], content_page["total_chars"]
        bounded = replace(message, normalized_content=content[:maximum])
        items.append(ToolMessageItem(
            f"message/{message.internal_message_id}",
            bounded,
            offset + len(bounded.normalized_content) < total_chars,
            extract_urls(content),
            hit_ids is None or message.internal_message_id in hit_ids,
            content_offset=offset,
            content_total_chars=total_chars,
        ))
    return tuple(items)


def _semantic_literal_ids(data: SemanticRetrievalResult) -> set[str]:
    literal_ids = data.metadata.details.get("literal_message_ids", ())
    if not isinstance(literal_ids, (tuple, list)):
        raise ToolResultProjectionError("semantic literal message identities must be a sequence")
    return set(literal_ids) & set(data.primary_message_ids)


def _retrieval_limitations(status: ToolResultStatus, data: object | None, error_code: str | None) -> tuple[str, ...]:
    limitations: list[str] = []
    if status == "partial":
        limitations.append("tool_result_partial")
    if status == "error" and error_code:
        limitations.append(f"tool_error:{error_code}")
    if data is not None:
        if bool(getattr(data, "partial", False)):
            limitations.append("retrieval_partial")
        if bool(getattr(data, "truncated", False)):
            limitations.append("retrieval_truncated")
        coverage = getattr(data, "coverage", None)
        if isinstance(coverage, Coverage):
            if coverage.status != "complete":
                limitations.append(f"coverage:{coverage.status}")
            if "unexpanded_forward_content" in coverage.known_gaps:
                limitations.append("unexpanded_forward_content")
    return tuple(limitations)


def _record_time_range(record: ToolResultRecord) -> dict[str, object] | None:
    if record.tool_name != "get_recent_messages":
        return None
    raw_range = record.query_scope_snapshot.get("resolved_time_range")
    if raw_range is None:
        return None
    if not isinstance(raw_range, Mapping):
        raise _model_error("TIME_RANGE_MISMATCH", "recent tool result has an invalid resolved time range")
    time_range = _normalize_time_range_snapshot("tool result resolved_time_range", raw_range)
    assert time_range is not None
    for boundary in ("start_timestamp", "end_timestamp"):
        if boundary in record.query_scope_snapshot and record.query_scope_snapshot[boundary] != time_range[f"resolved_{boundary}"]:
            raise _model_error("TIME_RANGE_MISMATCH", "recent resolved window disagrees with its query boundary")
    return time_range


def _recent_time_range_key(time_range: Mapping[str, object]) -> tuple[object, object]:
    return (time_range.get("resolved_start_timestamp"), time_range.get("resolved_end_timestamp"))


def _recent_window_group_key(time_range: Mapping[str, object], record: ToolResultRecord) -> tuple[object, ...]:
    """区分同一时间窗下不同候选集筛选条件（session/sender/min_chars），避免误判 COVERAGE_MISMATCH。"""

    snapshot = record.query_scope_snapshot
    raw_sessions = snapshot.get("session_ids")
    raw_senders = snapshot.get("sender_user_ids")
    sessions = frozenset(raw_sessions) if isinstance(raw_sessions, (list, tuple)) else raw_sessions
    senders = frozenset(raw_senders) if isinstance(raw_senders, (list, tuple)) else raw_senders
    return (*_recent_time_range_key(time_range), sessions, senders, snapshot.get("min_chars"))


def _group_recent_records(
    tool_results: tuple[ToolResultRecord, ...],
) -> tuple[tuple[dict[str, object], tuple[ToolResultRecord, ...]], ...]:
    observed: dict[tuple[object, ...], tuple[dict[str, object], list[ToolResultRecord]]] = {}
    unknown_with_facts = False
    for record in tool_results:
        if record.tool_name != "get_recent_messages":
            continue
        time_range = _record_time_range(record)
        if time_range is None:
            unknown_with_facts = unknown_with_facts or bool(record.message_items)
            continue
        observed.setdefault(_recent_window_group_key(time_range, record), (time_range, []))[1].append(record)
    if observed and unknown_with_facts:
        raise _model_error("TIME_RANGE_MISMATCH", "recent results mix a resolved window with an unresolved message window")
    return tuple((time_range, tuple(records)) for time_range, records in observed.values())


def _recent_record_coverage(record: ToolResultRecord) -> dict[str, object] | None:
    if record.tool_name != "get_recent_messages":
        return None
    raw_coverage = record.query_scope_snapshot.get("coverage")
    if raw_coverage is None:
        if record.message_items:
            raise _model_error("COVERAGE_MISMATCH", "recent message result has messages but no coverage snapshot")
        return None
    if not isinstance(raw_coverage, Mapping):
        raise _model_error("COVERAGE_MISMATCH", "recent message coverage snapshot is invalid")
    snapshot = record.query_scope_snapshot
    if any(name not in snapshot for name in ("total_hits", "retrieved_count", "has_more")):
        raise _model_error("COVERAGE_MISMATCH", "recent message result is missing page coverage facts")
    retrieved_count, total_hits, has_more = snapshot["retrieved_count"], snapshot["total_hits"], snapshot["has_more"]
    if not _is_int(retrieved_count) or retrieved_count != len(record.message_items):
        raise _model_error("COVERAGE_MISMATCH", "recent retrieved_count does not match message items")
    if not _is_int(total_hits) or total_hits < 0:
        raise _model_error("COVERAGE_MISMATCH", "recent total_hits is invalid")
    if not isinstance(has_more, bool):
        raise _model_error("COVERAGE_MISMATCH", "recent has_more is invalid")
    normalized = {**raw_coverage, "retrieved_count": retrieved_count, "has_more": has_more}
    if normalized.get("eligible_units") != total_hits:
        raise _model_error("COVERAGE_MISMATCH", "recent coverage eligible_units disagrees with total_hits")
    try:
        return _normalize_retrieval_coverage("recent retrieval coverage", normalized)
    except AnswerContractError as exc:
        raise _model_error("COVERAGE_MISMATCH", str(exc)) from exc


def _recent_window_coverage(tool_results: tuple[ToolResultRecord, ...]) -> dict[str, object] | None:
    observed: list[dict[str, object]] = []
    message_ids: set[str] = set()
    for record in tool_results:
        if (coverage := _recent_record_coverage(record)) is None:
            continue
        observed.append(coverage)
        message_ids.update(item.message.internal_message_id for item in record.message_items)
    if not observed:
        return None
    first = observed[0]
    for item in observed[1:]:
        if any(item[f] != first[f] for f in ("basis", "unit", "eligible_units")):
            raise _model_error("COVERAGE_MISMATCH", "recent pages disagree on coverage scope")
    strongest = observed[0]
    for item in observed[1:]:
        assert isinstance(item["covered_units"], int) and isinstance(strongest["covered_units"], int)
        if item["covered_units"] >= strongest["covered_units"]:
            strongest = item
    try:
        return _normalize_retrieval_coverage("retrieval_coverage", {**strongest, "retrieved_count": len(message_ids)})
    except AnswerContractError as exc:
        raise _model_error("COVERAGE_MISMATCH", str(exc)) from exc


def _attach_execution_facts(artifact: AnswerArtifact, tool_results: tuple[ToolResultRecord, ...]) -> AnswerArtifact:
    """把当前 Run 的窗口与 retrieval limitation 编译进最终 Artifact。"""

    windows = tuple(RecentRetrievalWindow(tr, _recent_window_coverage(recs)) for tr, recs in _group_recent_records(tool_results))
    resolved_time_range = windows[0].resolved_time_range if len(windows) == 1 else None
    retrieval_coverage = windows[0].retrieval_coverage if len(windows) == 1 else None
    if artifact.retrieval_windows and artifact.retrieval_windows != windows:
        raise _model_error("TIME_RANGE_MISMATCH", "answer retrieval windows do not match Host tool windows")
    if len(windows) > 1 and artifact.resolved_time_range is not None:
        raise _model_error("TIME_RANGE_MISMATCH", "multi-window answer cannot claim a single resolved window")
    if len(windows) > 1 and artifact.retrieval_coverage is not None:
        raise _model_error("COVERAGE_MISMATCH", "multi-window answer cannot claim aggregate coverage")
    if artifact.resolved_time_range is not None and resolved_time_range is not None and _recent_time_range_key(artifact.resolved_time_range) != _recent_time_range_key(resolved_time_range):
        raise _model_error("TIME_RANGE_MISMATCH", "answer time range does not match the Host-resolved tool window", "resolved_time_range")
    if artifact.retrieval_coverage is not None and retrieval_coverage is not None and dict(artifact.retrieval_coverage) != retrieval_coverage:
        raise _model_error("COVERAGE_MISMATCH", "answer retrieval coverage does not match Host retrieval facts", "retrieval_coverage")
    merged = tuple(dict.fromkeys((*artifact.limitations, *(lim for rec in tool_results for lim in rec.limitations))))
    try:
        return replace(
            artifact,
            limitations=merged,
            resolved_time_range=resolved_time_range if resolved_time_range is not None else artifact.resolved_time_range,
            retrieval_coverage=retrieval_coverage if retrieval_coverage is not None else artifact.retrieval_coverage,
            retrieval_windows=windows,
        )
    except AnswerContractError as exc:
        raise _model_error("INVALID_ANSWER_ARTIFACT", str(exc)) from exc


def _assert_message_matches_recent_window(record: ToolResultRecord, message: MessageProjection, source_path: str) -> None:
    if (time_range := _record_time_range(record)) is None:
        return
    start, end = time_range["resolved_start_timestamp"], time_range["resolved_end_timestamp"]
    if _is_int(start) and message.timestamp < start:
        raise _model_error("TIME_RANGE_MISMATCH", "message citation is before the resolved recent window", source_path)
    if _is_int(end) and message.timestamp >= end:
        raise _model_error("TIME_RANGE_MISMATCH", "message citation is after the resolved recent window", source_path)


def build_tool_result_record(
    *,
    run_id: str,
    tool_call_id: str,
    tool_result_id: str,
    tool_name: str,
    envelope: ToolEnvelope,
    scope: ExecutionScope,
) -> ToolResultRecord:
    """把既有 ToolEnvelope 转换为 bounded current-run provenance record。"""

    data = envelope.data
    message_items: tuple[ToolMessageItem, ...] = ()
    structured_items: tuple[ToolStructuredItem, ...] = ()
    query_snapshot: Mapping[str, object] = {}

    if isinstance(data, (RetrievalResult, HybridRetrievalResult)):
        message_items = _message_items(
            tuple(hit.message for hit in data.hits) + data.expanded_messages,
            hit_ids={hit.message.internal_message_id for hit in data.hits},
            content_limit=MAX_MESSAGE_CONTENT_PAGE_CHARS if data.query.discussion else MAX_SAFE_EXCERPT_CHARS,
        )
        query_snapshot = data.query.to_dict()
    elif isinstance(data, SemanticRetrievalResult):
        preferred_ids = _semantic_literal_ids(data)
        by_id = {m.internal_message_id: m for m in data.expanded_messages}
        preferred = tuple(by_id[mid] for mid in data.primary_message_ids if mid in preferred_ids)
        message_items = _message_items(preferred + data.expanded_messages, hit_ids=set(data.primary_message_ids))
        query_snapshot = data.query.to_dict()
    elif isinstance(data, StructuredMessageResult):
        message_items = _message_items(data.messages)
        details = data.metadata.details
        query_snapshot = {
            **data.query.to_dict(),
            "resolved_time_range": details.get("resolved_time_range"),
            "retrieved_count": details.get("retrieved_count", data.returned_count),
            "total_hits": data.total_hits,
            "returned_count": data.returned_count,
            "coverage": data.coverage.to_dict(),
            "partial": data.partial,
            "truncated": data.truncated,
            "has_more": details.get("has_more", data.partial),
            "next_cursor": details.get("next_cursor"),
        }
    elif isinstance(data, MessageContextResult):
        content_page = data.metadata.details.get("content_page")
        message_items = _message_items(data.messages, content_page=content_page if isinstance(content_page, Mapping) else None)
        raw_scope = data.metadata.filters.get("scope", {})
        query_snapshot = {
            "message_id": data.message_id,
            "session_id": data.session_id,
            "requested_before": data.requested_before,
            "requested_after": data.requested_after,
            "include_replies": data.metadata.details.get("include_replies", False),
            "content_page": content_page,
            "scope": dict(raw_scope) if isinstance(raw_scope, Mapping) else {},
        }
    elif isinstance(data, FindMembersResult):
        structured_items = tuple(ToolStructuredItem("row", f"candidates[{i}]", c.to_dict()) for i, c in enumerate(data.candidates))
        query_snapshot = data.query.to_dict()
    elif isinstance(data, SearchMemoryResult):
        structured_items = tuple(ToolStructuredItem("row", f"memories[{i}]", m.to_dict()) for i, m in enumerate(data.memories))
        query_snapshot = data.query_snapshot()
    elif isinstance(data, StructuredAggregateResult):
        query_snapshot = data.query.to_dict()
        structured_items = _aggregate_items(data)
    elif isinstance(data, SchemaResult):
        query_snapshot = {"schema_tables": tuple(t.name for t in data.tables), "scope": dict(data.metadata.filters)}
        structured_items = tuple(ToolStructuredItem("row", f"tables[{i}]", t.to_dict()) for i, t in enumerate(data.tables))
    elif isinstance(data, SQLQueryResult):
        query_snapshot = {"query": data.query.to_dict(), "scope": dict(data.metadata.filters)}
        structured_items = tuple(ToolStructuredItem("row", f"rows[{i}]", dict(r)) for i, r in enumerate(data.rows))
    elif (web_built := build_web_tool_items(data)) is not None:
        structured_items, query_snapshot = web_built

    limitations = _retrieval_limitations(envelope.status, data, envelope.error.code if envelope.error is not None else None)
    if "unexpanded_forward_content" not in limitations and any(i.message.unexpanded_forward_paths for i in message_items):
        limitations = (*limitations, "unexpanded_forward_content")
    return ToolResultRecord(
        run_id=run_id,
        tool_call_id=tool_call_id,
        tool_result_id=tool_result_id,
        tool_name=tool_name,
        status=envelope.status,
        scope_snapshot=scope_snapshot(scope),
        query_scope_snapshot=query_snapshot,
        message_items=message_items,
        structured_items=structured_items,
        limitations=limitations,
    )


def _aggregate_items(result: StructuredAggregateResult) -> tuple[ToolStructuredItem, ...]:
    items = [ToolStructuredItem("aggregate", "total_count", result.total_count)]
    for i, b in enumerate(result.buckets):
        loc = f"buckets[{i}]"
        items.extend((
            ToolStructuredItem("row", loc, {"group_key": b.group_key, "count": b.count}),
            ToolStructuredItem("field", f"{loc}.group_key", b.group_key),
            ToolStructuredItem("field", f"{loc}.count", b.count),
        ))
    return tuple(items)
