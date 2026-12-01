"""Canonical Tool Result 归档与 provenance 构建。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Literal, Mapping

from trivae.capabilities.contracts import ExecutionScope, ToolEnvelope
from trivae.config.limits import (
    MAX_MESSAGE_CONTENT_PAGE_CHARS,
    MAX_TOOL_RESULT_MESSAGE_ITEMS,
)
from trivae.query.evidence.models import (
    AnswerArtifact,
    RecentRetrievalWindow,
)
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
    _limitations,
    _model_error,
    _normalize_retrieval_coverage,
    _normalize_time_range_snapshot,
    _text,
    _validate_content_range,
    extract_urls,
    scope_snapshot,
)
from trivae.retrieval.context import MessageContextResult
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
        # 读取页与引用摘录分离；record允许有界正文页，搜索仍由builder保留短预览。
        object.__setattr__(self, "result_item_id", _text("result_item_id", self.result_item_id, max_chars=512))
        if not isinstance(self.message, MessageProjection):
            raise AnswerContractError("message must be a MessageProjection")
        if not isinstance(self.message.normalized_content, str):
            raise AnswerContractError("message normalized_content must be text")
        if len(self.message.normalized_content) > MAX_MESSAGE_CONTENT_PAGE_CHARS:
            raise AnswerContractError("tool message content must be bounded")
        _validate_content_range(self.content_offset, self.content_total_chars)
        if not isinstance(self.content_truncated, bool):
            raise AnswerContractError("content_truncated must be a boolean")
        if not isinstance(self.is_hit, bool):
            raise AnswerContractError("is_hit must be a boolean")
        if not isinstance(self.urls, tuple):
            raise AnswerContractError("tool message urls must be a tuple")
        if len(self.urls) > MAX_SOURCE_URLS:
            raise AnswerContractError(f"tool message urls exceeds {MAX_SOURCE_URLS} items")
        object.__setattr__(
            self,
            "urls",
            tuple(
                _text(f"tool message urls[{index}]", url, max_chars=MAX_SOURCE_URL_CHARS)
                for index, url in enumerate(self.urls)
            ),
        )


@dataclass(frozen=True)
class ToolStructuredItem:
    """Tool Result 中一个可引用的 structured locator/value projection。"""

    locator_kind: StructuredLocatorKind
    locator: str
    value_snapshot: object

    def __post_init__(self) -> None:
        object.__setattr__(self, "locator", _text("structured locator", self.locator, max_chars=512))
        if self.locator_kind not in ("scalar", "row", "field", "aggregate"):
            raise AnswerContractError("structured locator kind is invalid")
        _check_bounded_value("structured value_snapshot", self.value_snapshot)

    @property
    def source_id(self) -> str:
        """返回当前 Tool Result 内稳定、短且可复制的 structured source identity。"""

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

    def __post_init__(self) -> None:
        # identity 是 finalizer 建索引的主键，重复 identity 必须在 record 边界暴露。
        for name in ("run_id", "tool_call_id", "tool_result_id", "tool_name"):
            object.__setattr__(self, name, _text(name, getattr(self, name), max_chars=512))
        if self.status not in ("ok", "partial", "error"):
            raise AnswerContractError("tool result status is invalid")
        if not isinstance(self.scope_snapshot, Mapping) or not isinstance(self.query_scope_snapshot, Mapping):
            raise AnswerContractError("tool result scope snapshots must be mappings")
        _check_bounded_value("scope_snapshot", self.scope_snapshot)
        _check_bounded_value("query_scope_snapshot", self.query_scope_snapshot)
        if not isinstance(self.message_items, tuple) or not isinstance(self.structured_items, tuple):
            raise AnswerContractError("tool result items must be tuples")
        if any(not isinstance(item, ToolMessageItem) for item in self.message_items):
            raise AnswerContractError("message_items must contain ToolMessageItem values")
        if any(not isinstance(item, ToolStructuredItem) for item in self.structured_items):
            raise AnswerContractError("structured_items must contain ToolStructuredItem values")
        if len(self.message_items) > MAX_TOOL_RESULT_MESSAGE_ITEMS:
            raise AnswerContractError(
                f"tool result message items exceeds {MAX_TOOL_RESULT_MESSAGE_ITEMS}"
            )
        if len(self.structured_items) > MAX_TOOL_RESULT_STRUCTURED_ITEMS:
            raise AnswerContractError(
                f"tool result structured items exceeds {MAX_TOOL_RESULT_STRUCTURED_ITEMS}"
            )
        if self.status == "error" and (self.message_items or self.structured_items):
            raise AnswerContractError("error tool results cannot contain source items")
        message_ids = [item.result_item_id for item in self.message_items]
        if len(set(message_ids)) != len(message_ids):
            raise AnswerContractError("tool result message item IDs must be unique")
        structured_ids = [(item.locator_kind, item.locator) for item in self.structured_items]
        if len(set(structured_ids)) != len(structured_ids):
            raise AnswerContractError("tool result structured locators must be unique")
        object.__setattr__(self, "limitations", _limitations("tool result limitations", self.limitations))

    @property
    def model_scope_id(self) -> str:
        """从 Trivae-owned tool-call ordinal 生成当前 Tool Result 的短 scope label。"""

        # Runtime 生成的 identity 末段是单调 tool-call ordinal；保留末段即可避免重复父级 JSON。
        return self.tool_call_id.rsplit("/", 1)[-1]

    def message_source_handle(self, item: ToolMessageItem) -> str:
        """为当前 Tool Result 内的 message 生成稳定、短且不跨 run 的 handle。"""

        try:
            index = self.message_items.index(item)
        except ValueError as exc:
            raise AnswerContractError("message item does not belong to the tool result") from exc
        return f"m{self.model_scope_id}-{index + 1}"

    def structured_source_handle(self, item: ToolStructuredItem) -> str:
        """为当前 Tool Result 内的 structured item 生成稳定 source handle。"""

        try:
            index = self.structured_items.index(item)
        except ValueError as exc:
            raise AnswerContractError("structured item does not belong to the tool result") from exc
        return f"s{self.model_scope_id}-{index + 1}"

    def resolve_source_handle(
        self,
        source_id: str,
    ) -> tuple[Literal["message", "structured"], ToolMessageItem | ToolStructuredItem] | None:
        """只在当前 Tool Result scope 内解析 handle，不尝试跨 record 猜测。"""

        # 直接使用 enumerate 生成 ordinal，避免每个候选再次在线性 tuple 中查 index。
        for index, message_item in enumerate(self.message_items):
            if f"m{self.model_scope_id}-{index + 1}" == source_id:
                return "message", message_item
        # structured source 也按同样的 ordinal 规则解析，保持两类 locator 的边界一致。
        for index, structured_item in enumerate(self.structured_items):
            if f"s{self.model_scope_id}-{index + 1}" == source_id:
                return "structured", structured_item
        return None

    def message_item_by_internal_id(self, internal_message_id: str) -> ToolMessageItem:
        """把 canonical message identity 解析为当前 record item，缺失时显式暴露 record bug。"""

        for item in self.message_items:
            if item.message.internal_message_id == internal_message_id:
                return item
        raise ToolResultProjectionError("message projection is missing from the canonical tool record")

    def structured_item_by_locator(self, locator_kind: str, locator: str) -> ToolStructuredItem:
        """把 structured locator 解析为当前 record item，避免模型自行拼 row identity。"""

        for item in self.structured_items:
            if item.locator_kind == locator_kind and item.locator == locator:
                return item
        raise ToolResultProjectionError("structured projection is missing from the canonical tool record")

    def to_model_provenance(self, *, source_ids: set[str] | None = None) -> dict[str, object]:
        """只向模型暴露短 source handle，不重复 full provenance 或 trusted snapshot。"""

        # source_ids 由当前 model data projection 派生；canonical record 仍保留全部 items。
        message_sources = []
        # 使用 enumerate 直接得到稳定 ordinal，避免大结果集下 O(n²) 的 tuple.index。
        for index, _message_item in enumerate(self.message_items):
            source_id = f"m{self.model_scope_id}-{index + 1}"
            if source_ids is None or source_id in source_ids:
                message_sources.append({"type": "message", "source_id": source_id})
        structured_sources = []
        # structured item 同样直接按位置生成 handle，保持 provenance 顺序且不扫描前缀。
        for index, structured_item in enumerate(self.structured_items):
            source_id = f"s{self.model_scope_id}-{index + 1}"
            if source_ids is None or source_id in source_ids:
                structured_sources.append(
                    {
                        "type": "structured",
                        "source_id": source_id,
                        "locator_kind": structured_item.locator_kind,
                        "locator": structured_item.locator,
                    }
                )
        return {
            "tool_result_scope": self.model_scope_id,
            "message_sources": message_sources,
            "structured_sources": structured_sources,
        }


def _message_items(
    messages: tuple[MessageProjection, ...],
    *,
    hit_ids: set[str] | None = None,
    content_page: Mapping[str, Any] | None = None,
) -> tuple[ToolMessageItem, ...]:
    """按 internal identity 去重，并保留 hit/context 角色供模型预算 trimming 使用。"""

    items: list[ToolMessageItem] = []
    seen: set[str] = set()
    for message in messages:
        if message.internal_message_id in seen:
            continue
        seen.add(message.internal_message_id)
        content = message.normalized_content
        urls = extract_urls(content)
        # 显式锚点的页边界由Capability从原文计算；其他消息保持搜索record的1000字边界。
        maximum, offset, total_chars = MAX_SAFE_EXCERPT_CHARS, 0, len(content)
        if content_page is not None and message.internal_message_id == content_page["message_id"]:
            maximum = MAX_MESSAGE_CONTENT_PAGE_CHARS
            offset, total_chars = content_page["offset"], content_page["total_chars"]
        # record只保存原文字符，省略号只在展示层生成，保证下一页偏移不会跨过一个未读字符。
        bounded_message = replace(message, normalized_content=content[:maximum])
        items.append(ToolMessageItem(
            f"message/{message.internal_message_id}", bounded_message,
            offset + len(bounded_message.normalized_content) < total_chars,
            urls, hit_ids is None or message.internal_message_id in hit_ids,
            content_offset=offset, content_total_chars=total_chars,
        ))
    return tuple(items)


def _semantic_literal_ids(data: SemanticRetrievalResult) -> set[str]:
    """只使用 Retrieval 已核验且实际返回的字面命中，统一来源与正文的保留优先级。"""

    literal_ids = data.metadata.details.get("literal_message_ids", ())
    if not isinstance(literal_ids, (tuple, list)):
        raise ToolResultProjectionError("semantic literal message identities must be a sequence")
    return set(literal_ids) & set(data.primary_message_ids)


def _retrieval_limitations(status: ToolResultStatus, data: object | None, error_code: str | None) -> tuple[str, ...]:
    """把 Tool/execution completeness 保留为限制，不折叠为 Evidence sufficiency。"""

    limitations: list[str] = []
    if status == "partial":
        limitations.append("tool_result_partial")
    if status == "error" and error_code:
        limitations.append(f"tool_error:{error_code}")
    if data is not None:
        partial = bool(getattr(data, "partial", False))
        truncated = bool(getattr(data, "truncated", False))
        coverage = getattr(data, "coverage", None)
        if partial:
            limitations.append("retrieval_partial")
        if truncated:
            limitations.append("retrieval_truncated")
        if isinstance(coverage, Coverage) and coverage.status != "complete":
            limitations.append(f"coverage:{coverage.status}")
        if isinstance(coverage, Coverage) and "unexpanded_forward_content" in coverage.known_gaps:
            # 即使命中本身完整，scope 内的其他空转发节点仍是回答完整性的真实限制。
            limitations.append("unexpanded_forward_content")
    return tuple(limitations)


def _record_time_range(record: ToolResultRecord) -> dict[str, object] | None:
    """读取 recent record 的 Host 时间事实，拒绝未经校验的任意映射。"""

    if record.tool_name != "get_recent_messages":
        return None
    raw_range = record.query_scope_snapshot.get("resolved_time_range")
    if raw_range is None:
        return None
    if not isinstance(raw_range, Mapping):
        raise _model_error("TIME_RANGE_MISMATCH", "recent tool result has an invalid resolved time range")
    time_range = _normalize_time_range_snapshot("tool result resolved_time_range", raw_range)
    assert time_range is not None
    # 独立窗口可以不同，但单条记录的解析边界必须与其实际查询边界一致。
    for boundary in ("start_timestamp", "end_timestamp"):
        if boundary in record.query_scope_snapshot and (
            record.query_scope_snapshot[boundary] != time_range[f"resolved_{boundary}"]
        ):
            raise _model_error("TIME_RANGE_MISMATCH", "recent resolved window disagrees with its query boundary")
    return time_range


def _recent_time_range_key(time_range: Mapping[str, object]) -> tuple[object, object]:
    """只按实际半开边界比较窗口，避免 relative/absolute 表示差异造成假冲突。"""

    return (
        time_range.get("resolved_start_timestamp"),
        time_range.get("resolved_end_timestamp"),
    )


def _group_recent_records(
    tool_results: tuple[ToolResultRecord, ...],
) -> tuple[tuple[dict[str, object], tuple[ToolResultRecord, ...]], ...]:
    """按真实半开边界分组，区分同窗分页与独立时间窗口。"""

    observed: dict[tuple[object, object], tuple[dict[str, object], list[ToolResultRecord]]] = {}
    unknown_with_facts = False
    for record in tool_results:
        if record.tool_name != "get_recent_messages":
            continue
        time_range = _record_time_range(record)
        if time_range is None:
            if record.message_items:
                unknown_with_facts = True
            continue
        # 同窗的相对/绝对表示可以不同，只按实际边界决定是否属于同一组。
        key = _recent_time_range_key(time_range)
        if key not in observed:
            observed[key] = (time_range, [])
        # 保留全部页和独立 root，交给已有覆盖汇总逻辑校验。
        observed[key][1].append(record)
    if observed and unknown_with_facts:
        raise _model_error(
            "TIME_RANGE_MISMATCH",
            "recent results mix a resolved window with an unresolved message window",
        )
    return tuple((time_range, tuple(records)) for time_range, records in observed.values())


def _recent_record_coverage(record: ToolResultRecord) -> dict[str, object] | None:
    """把一个 recent record 的页级 coverage 补成最终 Artifact 所需的完整快照。"""

    if record.tool_name != "get_recent_messages":
        return None
    raw_coverage = record.query_scope_snapshot.get("coverage")
    if raw_coverage is None:
        if record.message_items:
            raise _model_error(
                "COVERAGE_MISMATCH",
                "recent message result has messages but no coverage snapshot",
            )
        return None
    if not isinstance(raw_coverage, Mapping):
        raise _model_error("COVERAGE_MISMATCH", "recent message coverage snapshot is invalid")
    snapshot = record.query_scope_snapshot
    required_fields = ("total_hits", "retrieved_count", "has_more")
    if any(field_name not in snapshot for field_name in required_fields):
        raise _model_error(
            "COVERAGE_MISMATCH",
            "recent message result is missing page coverage facts",
        )
    retrieved_count = snapshot["retrieved_count"]
    total_hits = snapshot["total_hits"]
    has_more = snapshot["has_more"]
    if (
        isinstance(retrieved_count, bool)
        or not isinstance(retrieved_count, int)
        or retrieved_count != len(record.message_items)
    ):
        raise _model_error("COVERAGE_MISMATCH", "recent retrieved_count does not match message items")
    if isinstance(total_hits, bool) or not isinstance(total_hits, int) or total_hits < 0:
        raise _model_error("COVERAGE_MISMATCH", "recent total_hits is invalid")
    if not isinstance(has_more, bool):
        raise _model_error("COVERAGE_MISMATCH", "recent has_more is invalid")
    normalized = dict(raw_coverage)
    normalized["retrieved_count"] = retrieved_count
    normalized["has_more"] = has_more
    eligible_units = normalized.get("eligible_units")
    if eligible_units != total_hits:
        raise _model_error("COVERAGE_MISMATCH", "recent coverage eligible_units disagrees with total_hits")
    try:
        return _normalize_retrieval_coverage("recent retrieval coverage", normalized)
    except AnswerContractError as exc:
        raise _model_error("COVERAGE_MISMATCH", str(exc)) from exc


def _recent_window_coverage(
    tool_results: tuple[ToolResultRecord, ...],
) -> dict[str, object] | None:
    """仅在同一时间窗内汇总唯一消息数与最强 coverage 事实。"""

    observed: list[dict[str, object]] = []
    message_ids: set[str] = set()
    for record in tool_results:
        coverage = _recent_record_coverage(record)
        if coverage is None:
            continue
        observed.append(coverage)
        message_ids.update(item.message.internal_message_id for item in record.message_items)
    if not observed:
        return None

    first = observed[0]
    invariant_fields = ("basis", "unit", "eligible_units")
    for item in observed[1:]:
        if any(item[field_name] != first[field_name] for field_name in invariant_fields):
            raise _model_error("COVERAGE_MISMATCH", "recent pages disagree on coverage scope")

    # 同一时间窗允许多条独立 root 查询；后来的小样本不能覆盖此前已证明的完整 coverage。
    strongest_observation = observed[0]
    strongest_covered_units = strongest_observation["covered_units"]
    assert isinstance(strongest_covered_units, int)
    for item in observed[1:]:
        covered_units = item["covered_units"]
        assert isinstance(covered_units, int)
        # 相同 coverage 选择后出现的记录，让合法 continuation 末页仍提供最终状态。
        if covered_units >= strongest_covered_units:
            strongest_observation = item
            strongest_covered_units = covered_units

    strongest = dict(strongest_observation)
    strongest["retrieved_count"] = len(message_ids)
    try:
        return _normalize_retrieval_coverage("retrieval_coverage", strongest)
    except AnswerContractError as exc:
        raise _model_error("COVERAGE_MISMATCH", str(exc)) from exc


def _attach_execution_facts(
    artifact: AnswerArtifact,
    tool_results: tuple[ToolResultRecord, ...],
) -> AnswerArtifact:
    """把当前 Run 的窗口与 retrieval limitation 编译进最终 Artifact。"""

    # 每组独立校验 coverage；多窗不再错误套用同窗 eligible_units 不变式。
    windows = tuple(
        RecentRetrievalWindow(time_range, _recent_window_coverage(records))
        for time_range, records in _group_recent_records(tool_results)
    )
    # 唯一窗口继续使用原单值字段，多窗口通过独立事实列表表达。
    resolved_time_range = windows[0].resolved_time_range if len(windows) == 1 else None
    retrieval_coverage = windows[0].retrieval_coverage if len(windows) == 1 else None
    if artifact.retrieval_windows and artifact.retrieval_windows != windows:
        raise _model_error("TIME_RANGE_MISMATCH", "answer retrieval windows do not match Host tool windows")
    if len(windows) > 1 and artifact.resolved_time_range is not None:
        raise _model_error("TIME_RANGE_MISMATCH", "multi-window answer cannot claim a single resolved window")
    if len(windows) > 1 and artifact.retrieval_coverage is not None:
        raise _model_error("COVERAGE_MISMATCH", "multi-window answer cannot claim aggregate coverage")
    if (
        artifact.resolved_time_range is not None
        and resolved_time_range is not None
        and _recent_time_range_key(artifact.resolved_time_range) != _recent_time_range_key(resolved_time_range)
    ):
        raise _model_error(
            "TIME_RANGE_MISMATCH",
            "answer time range does not match the Host-resolved tool window",
            "resolved_time_range",
        )
    if (
        artifact.retrieval_coverage is not None
        and retrieval_coverage is not None
        and dict(artifact.retrieval_coverage) != retrieval_coverage
    ):
        raise _model_error(
            "COVERAGE_MISMATCH",
            "answer retrieval coverage does not match Host retrieval facts",
            "retrieval_coverage",
        )
    merged_limitations = list(artifact.limitations)
    for record in tool_results:
        for limitation in record.limitations:
            if limitation not in merged_limitations:
                merged_limitations.append(limitation)
    try:
        return replace(
            artifact,
            limitations=tuple(merged_limitations),
            resolved_time_range=resolved_time_range
            if resolved_time_range is not None
            else artifact.resolved_time_range,
            retrieval_coverage=retrieval_coverage if retrieval_coverage is not None else artifact.retrieval_coverage,
            retrieval_windows=windows,
        )
    except AnswerContractError as exc:
        raise _model_error("INVALID_ANSWER_ARTIFACT", str(exc)) from exc


def _assert_message_matches_recent_window(
    record: ToolResultRecord,
    message: MessageProjection,
    source_path: str,
) -> None:
    """确认 recent citation 的 canonical timestamp 落在同一 Host 半开窗口内。"""

    time_range = _record_time_range(record)
    if time_range is None:
        return
    start_timestamp = time_range["resolved_start_timestamp"]
    end_timestamp = time_range["resolved_end_timestamp"]
    if isinstance(start_timestamp, int) and not isinstance(start_timestamp, bool) and message.timestamp < start_timestamp:
        raise _model_error("TIME_RANGE_MISMATCH", "message citation is before the resolved recent window", source_path)
    if isinstance(end_timestamp, int) and not isinstance(end_timestamp, bool) and message.timestamp >= end_timestamp:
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

    if isinstance(data, RetrievalResult):
        # hits 和 expanded context 都是当前 Tool Result 的可见候选；finalizer 仍会重新做 scope 校验。
        messages = tuple(hit.message for hit in data.hits) + data.expanded_messages
        hit_ids = {hit.message.internal_message_id for hit in data.hits}
        message_items = _message_items(messages, hit_ids=hit_ids)
        query_snapshot = data.query.to_dict()
    elif isinstance(data, SemanticRetrievalResult):
        # semantic chunk 只作为 candidate provenance；可引用内容必须是恢复后的 canonical messages。
        # 只前置已被 Retrieval 确认的实际命中，其他正文保持原有时间顺序。
        preferred_ids = _semantic_literal_ids(data)
        messages_by_id = {message.internal_message_id: message for message in data.expanded_messages}
        preferred_messages = tuple(
            messages_by_id[message_id]
            for message_id in data.primary_message_ids
            if message_id in preferred_ids
        )
        # 短 source handle 的优先序随真实命中传递，后续预算不能重新按时间挤掉它。
        message_items = _message_items(
            preferred_messages + data.expanded_messages,
            hit_ids=set(data.primary_message_ids),
        )
        query_snapshot = data.query.to_dict()
    elif isinstance(data, StructuredMessageResult):
        message_items = _message_items(data.messages)
        # recent query 的 resolved range 在 metadata 中，由 Capability 注入后与 continuation 一起保留。
        query_snapshot = {
            **data.query.to_dict(),
            "resolved_time_range": data.metadata.details.get("resolved_time_range"),
            "retrieved_count": data.metadata.details.get("retrieved_count", data.returned_count),
            "total_hits": data.total_hits,
            "returned_count": data.returned_count,
            "coverage": data.coverage.to_dict(),
            "partial": data.partial,
            "truncated": data.truncated,
            "has_more": data.metadata.details.get("has_more", data.partial),
            "next_cursor": data.metadata.details.get("next_cursor"),
        }
    elif isinstance(data, MessageContextResult):
        # Explicit context 的所有消息都属于当前 Tool Result，可继续使用 MessageSource citation。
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
        # 成员候选以 bounded structured row 暴露，复用现有 StructuredSource 校验机制。
        structured_items = _member_items(data)
        query_snapshot = data.query.to_dict()
    elif isinstance(data, StructuredAggregateResult):
        query_snapshot = data.query.to_dict()
        structured_items = _aggregate_items(data)
    elif isinstance(data, SchemaResult):
        # Schema table row 是可验证的 structured source，不伪装成 message citation。
        query_snapshot = {
            "schema_tables": tuple(table.name for table in data.tables),
            "scope": dict(data.metadata.filters),
        }
        structured_items = _schema_items(data)
    elif isinstance(data, SQLQueryResult):
        # SQL 结果保留原始 query、scope 和 bound，finalizer 只接受 record 中的精确 row value。
        query_snapshot = {
            "query": data.query.to_dict(),
            "scope": dict(data.metadata.filters),
        }
        structured_items = _sql_items(data)

    error_code = envelope.error.code if envelope.error is not None else None
    limitations = _retrieval_limitations(envelope.status, data, error_code)
    if "unexpanded_forward_content" not in limitations and any(
        item.message.unexpanded_forward_paths for item in message_items
    ):
        # 缺失正文是来源事实；即使模型漏写限制，也要随当前 Tool Result 进入最终 Artifact。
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
    """为 aggregate 建立 aggregate/row/field 三类确定性 locator。"""

    items: list[ToolStructuredItem] = [
        ToolStructuredItem("aggregate", "total_count", result.total_count),
    ]
    for index, bucket in enumerate(result.buckets):
        row_locator = f"buckets[{index}]"
        row_value = {"group_key": bucket.group_key, "count": bucket.count}
        items.append(ToolStructuredItem("row", row_locator, row_value))
        items.append(ToolStructuredItem("field", f"{row_locator}.group_key", bucket.group_key))
        items.append(ToolStructuredItem("field", f"{row_locator}.count", bucket.count))
    return tuple(items)


def _member_items(result: FindMembersResult) -> tuple[ToolStructuredItem, ...]:
    """为每个成员候选建立可验证的 row locator，并保留完整匹配依据。"""

    return tuple(
        ToolStructuredItem("row", f"candidates[{index}]", candidate.to_dict())
        for index, candidate in enumerate(result.candidates)
    )


def _schema_items(result: SchemaResult) -> tuple[ToolStructuredItem, ...]:
    """为 schema inspection 建立稳定 table row locator。"""

    return tuple(
        ToolStructuredItem("row", f"tables[{index}]", table.to_dict())
        for index, table in enumerate(result.tables)
    )


def _sql_items(result: SQLQueryResult) -> tuple[ToolStructuredItem, ...]:
    """为每一条 bounded SQL row 建立可复核 locator，不把 query 改写成 citation。"""

    return tuple(
        ToolStructuredItem("row", f"rows[{index}]", dict(row))
        for index, row in enumerate(result.rows)
    )
