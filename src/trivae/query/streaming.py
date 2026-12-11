"""Query 真实执行事件到接口无关实时事件的薄投影。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from trivae.observability.contracts import NormalizedQueryEvent
from trivae.query.evidence import ToolResultRecord
from trivae.query.runtime.contracts import RuntimeEvent

QueryStreamEventType = Literal[
    "query.started",
    "route.completed",
    "plan.completed",
    "plan.failed",
    "thinking.started",
    "thinking.delta",
    "thinking.completed",
    "tool.started",
    "tool.completed",
    "tool.failed",
    "retrieval.started",
    "retrieval.completed",
    "retrieval.failed",
    "answer.delta",
    "answer.superseded",
    "calibration.started",
    "calibration.completed",
    "answer.completed",
    "query.completed",
    "query.failed",
    "query.aborted",
    "usage.updated",
]

# thinking 的可见性契约：public_summary 只放行 provider 公开 summary（CLI/TUI 保守默认）；
# provider_reasoning 额外放行 provider/SDK 实际下发的 raw reasoning text（Web 可选开启）。
ThinkingVisibility = Literal["public_summary", "provider_reasoning"]
ThinkingVisibilityPolicy = frozenset[ThinkingVisibility]
DEFAULT_THINKING_VISIBILITY_POLICY: ThinkingVisibilityPolicy = frozenset({"public_summary"})

# Web/富 UI 的结构化 Tool Result transport 预算；UI 折叠预算（默认 20 条）由前端自己控制，
# transport 截断与 UI 折叠必须在展示层显式区分。
WEB_TOOL_RESULT_MAX_ITEMS = 40


@dataclass(frozen=True)
class QueryStreamEvent:
    """CLI/UI 共用的 provider-neutral 实时事件。"""

    type: QueryStreamEventType
    sequence: int
    trace_id: str | None = None
    content: str | None = None
    # 只有 Runtime adapter 明确标记的 provider reasoning 才允许进入用户过程展示。
    thinking_visibility: ThinkingVisibility | None = None
    route: str | None = None
    plan: Mapping[str, object] | None = None
    tool_name: str | None = None
    tool_call_id: str | None = None
    arguments: Mapping[str, object] | None = None
    result_summary: Mapping[str, object] | None = None
    result_projection: Mapping[str, object] | None = None
    # provisional=True 表示该 answer delta 尚未越过 Tool 边界确认，可能被 answer.superseded 降级；
    # 仅在 adapter 开启 provisional_answer_streaming 时出现，默认事件保持 False 兼容旧消费者。
    provisional: bool = False
    error_code: str | None = None
    error_message: str | None = None
    duration_ms: float | None = None
    usage: Mapping[str, int | float] | None = None
    source_operation: str | None = None
    source_sequence: int | None = None
    parent_operation_id: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)
    # Host-resolved temporal fact，供富 UI 直接展示，不依赖模型正文中的日期。
    resolved_time_range: Mapping[str, object] | None = None
    # Host-owned coverage fact，供 Web/CLI 回放时区分完整窗口与未遍历完的窗口。
    retrieval_coverage: Mapping[str, object] | None = None


QueryStreamEventHandler = Callable[[QueryStreamEvent], None]


def project_tool_result_structure(record: ToolResultRecord) -> dict[str, object]:
    """把 canonical ToolResultRecord 投影为结构化、有 transport 预算的富 UI 明细。

    保留结构化字段，供 Web 等 interface 渲染真实 message items / structured rows。
    canonical evidence 语义不在此改写：只读取 record 已有 provenance 与 limitation 事实。
    """

    total_message_items = len(record.message_items)
    primary_structured = tuple(
        item for item in record.structured_items if item.locator_kind != "field"
    )
    budget = WEB_TOOL_RESULT_MAX_ITEMS
    items: list[dict[str, object]] = []

    for index, item in enumerate(record.message_items, start=1):
        if len(items) >= budget:
            break
        message = item.message
        items.append(
            {
                "kind": "message",
                "source_handle": record.message_source_handle(item),
                "sender": message.sender_name or message.sender_user_id or message.sender_platform_id or "未知发送者",
                "timestamp": message.timestamp,
                "session": message.session_display or message.session_id,
                "content": message.normalized_content,
                "content_truncated": item.content_truncated,
                "hit": item.is_hit,
                "urls": list(item.urls),
            }
        )

    for structured_item in primary_structured:
        if len(items) >= budget:
            break
        items.append(
            {
                "kind": "structured",
                "source_handle": record.structured_source_handle(structured_item),
                "locator_kind": structured_item.locator_kind,
                "locator": structured_item.locator,
                "value": structured_item.value_snapshot,
            }
        )

    transported = len(items)
    total_items = total_message_items + len(primary_structured)
    hit_count = sum(1 for item in record.message_items if item.is_hit)
    result: dict[str, object] = {
        "items": items,
        "item_kind": (
            "messages"
            if total_message_items
            else "structured"
            if primary_structured
            else "none"
        ),
        "total_items": total_items,
        "message_items": total_message_items,
        "structured_items": len(primary_structured),
        "hit_items": hit_count,
        "limitations": list(record.limitations),
        "transport_truncated": total_items > transported,
        "transport_max_items": budget,
    }
    # recent 的 overview 元数据必须和消息条目一起到达富 UI，避免界面只显示页内样本。
    if record.tool_name == "get_recent_messages":
        query_snapshot = record.query_scope_snapshot
        result["total_hits"] = query_snapshot.get("total_hits")
        result["retrieved_count"] = query_snapshot.get("retrieved_count", total_message_items)
        result["has_more"] = query_snapshot.get("has_more", "retrieval_partial" in record.limitations)
        result["coverage"] = query_snapshot.get("coverage")
        result["next_cursor"] = query_snapshot.get("next_cursor")
        result["resolved_time_range"] = query_snapshot.get("resolved_time_range")
    return {
        "tool_call_id": record.tool_call_id,
        "tool_name": record.tool_name,
        "tool_result_id": record.tool_result_id,
        "status": record.status,
        "result": result,
    }


class _AnswerDeltaTextFilter:
    """增量透传 Markdown 回答正文，跳过首尾空白以对齐 Finalizer 的 strip 语义。"""

    def __init__(self) -> None:
        self._started = False
        self._trailing_whitespace = ""

    def feed(self, chunk: str) -> str:
        if not isinstance(chunk, str):
            raise TypeError("answer delta chunk must be a string")
        output: list[str] = []
        for character in chunk:
            if not self._started:
                if character.isspace():
                    continue
                self._started = True
                output.append(character)
                continue
            if character.isspace():
                self._trailing_whitespace += character
                continue
            if self._trailing_whitespace:
                output.append(self._trailing_whitespace)
                self._trailing_whitespace = ""
            output.append(character)
        return "".join(output)

    def finish(self) -> str:
        self._trailing_whitespace = ""
        return ""


_SEARCH_TOOL_NAMES = frozenset({"search_messages", "lexical_search", "semantic_search", "hybrid_search"})


class QueryStreamAdapter:
    """把同次 Query 的 RuntimeEvent 与 normalized event 合并为单调 live stream。"""

    def __init__(
        self,
        handler: QueryStreamEventHandler,
        *,
        trace_id: str | None = None,
        thinking_visibility_policy: ThinkingVisibilityPolicy = DEFAULT_THINKING_VISIBILITY_POLICY,
        provisional_answer_streaming: bool = False,
    ) -> None:
        self._handler = handler
        self._trace_id = trace_id
        self._thinking_visibility_policy = thinking_visibility_policy
        # False（默认）＝既有保守语义：正文在 turn_completed 后一次 flush，Tool turn 叙述不进入 answer。
        # True（Web）＝content delta 立即以 provisional answer.delta 流出；Tool 边界发 answer.superseded
        # 让消费方把已显示文本降级为过程叙述，避免"答案整块蹦出"同时不误标中间叙述。
        self._provisional_answer_streaming = provisional_answer_streaming
        self._sequence = 0
        self._answer_filter = _AnswerDeltaTextFilter()
        self._saw_content_delta = False
        self._turn_had_tool = False
        self._pending_answer_fragments: list[str] = []
        # Thinking 生命周期由 adapter 显式跟踪，确保每个模型回合形成独立过程段。
        self._thinking_active = False
        # 当前开放段已接收到的 delta 可见性；summary 与 provider reasoning 不合并成同一段。
        self._active_thinking_visibility: ThinkingVisibility | None = None
        # provisional 模式下本回合已流出的正文，供 Tool 边界 superseded 时降级。
        self._provisional_turn_text: list[str] = []
        self._search_hit_message_ids: set[tuple[str, str]] = set()

    def handle_runtime_event(self, event: RuntimeEvent) -> None:
        """投影 reasoning/content/usage；persistent Trace mapper仍独立忽略 token delta。"""

        if event.type == "turn_started":
            # 每个模型 turn 拥有独立输出文档；Tool round 的 provisional output 不能污染最终答案流。
            self._answer_filter = _AnswerDeltaTextFilter()
            self._saw_content_delta = False
            self._turn_had_tool = False
            self._pending_answer_fragments = []
            self._provisional_turn_text = []
            self._start_thinking(event.sequence)
            return
        if event.type in {"tool_started", "tool_completed"}:
            # 模型在发起 Tool 前可能先输出说明文字；这些不是最终答案，先标记后统一丢弃。
            self._complete_thinking(event.sequence)
            self._turn_had_tool = True
            if self._provisional_answer_streaming and self._provisional_turn_text:
                # provisional 模式：本回合正文已经流出，Tool 边界确认它只是叙述，
                # 显式通知消费方降级（Web 把它折进过程组），而不是默默蒸发。
                self._emit(
                    "answer.superseded",
                    content="".join(self._provisional_turn_text),
                    source_sequence=event.sequence,
                )
                self._provisional_turn_text = []
            if event.type == "tool_completed" and event.tool_result is not None:
                projection = project_tool_result_structure(event.tool_result)
                if event.tool_result.tool_name in _SEARCH_TOOL_NAMES:
                    for msg_item in event.tool_result.message_items:
                        if msg_item.is_hit:
                            self._search_hit_message_ids.add(
                                (msg_item.message.session_id, msg_item.message.internal_message_id)
                            )
                    result_obj = projection.get("result")
                    if isinstance(result_obj, dict):
                        result_obj["cumulative_search_hit_messages"] = len(self._search_hit_message_ids)
                self._emit(
                    "tool.completed",
                    tool_name=event.tool_name,
                    tool_call_id=event.tool_call_id,
                    result_projection=projection,
                    source_sequence=event.sequence,
                )
            return
        if event.type == "thinking_delta":
            if event.text and event.thinking_visibility in self._thinking_visibility_policy:
                self._start_thinking(event.sequence, event.thinking_visibility)
                self._emit(
                    "thinking.delta",
                    content=event.text,
                    thinking_visibility=event.thinking_visibility,
                    source_sequence=event.sequence,
                )
            return
        if event.type == "thinking_completed":
            self._complete_thinking(event.sequence)
            return
        if event.type == "content_delta":
            if not event.text:
                return
            self._complete_thinking(event.sequence)
            self._saw_content_delta = True
            content = self._answer_filter.feed(event.text)
            if not content:
                return
            if self._provisional_answer_streaming:
                # 立即流出 provisional 正文；是否成为最终答案由 Tool 边界 / turn 边界裁决。
                self._provisional_turn_text.append(content)
                self._emit(
                    "answer.delta",
                    content=content,
                    provisional=True,
                    source_sequence=event.sequence,
                )
                return
            # 保守模式（CLI/TUI 默认）：只有确认本 turn 没有 Tool 后才把正文交给消费者。
            self._pending_answer_fragments.append(content)
            return
        if event.type == "turn_completed":
            self._complete_thinking(event.sequence)
            self._answer_filter.finish()
            self._flush_answer_turn(event.sequence)
            return
        if event.type == "usage_update" and event.usage:
            self._emit("usage.updated", usage=dict(event.usage), source_sequence=event.sequence)
            return
        if event.type in {"completed", "failed", "aborted"}:
            self._complete_thinking(event.sequence)
            if event.type == "completed" and self._saw_content_delta:
                self._answer_filter.finish()
                # SDK-independent injected runtimes may omit turn_completed；terminal boundary仍需 flush。
                self._flush_answer_turn(event.sequence)

    def _start_thinking(
        self,
        source_sequence: int,
        visibility: ThinkingVisibility | None = None,
    ) -> None:
        """在真实模型回合或放行的 reasoning delta 到达时维护唯一开放段。

        可见性变化（summary ↔ provider reasoning）会切段，避免把两类 reasoning
        合并成同一展示块；初始 turn_started 段没有可见性，由首个 delta 定型。
        """

        if self._thinking_active:
            if visibility is None or visibility == self._active_thinking_visibility or (
                self._active_thinking_visibility is None
            ):
                if visibility is not None and self._active_thinking_visibility is None:
                    self._active_thinking_visibility = visibility
                return
            # 可见性切换：先关闭当前段，再开启新段。
            self._thinking_active = False
            self._emit("thinking.completed", source_sequence=source_sequence)
        self._thinking_active = True
        self._active_thinking_visibility = visibility
        self._emit("thinking.started", source_sequence=source_sequence)

    def _complete_thinking(self, source_sequence: int) -> None:
        """在 Tool、正文或终止边界关闭当前段，避免跨阶段粘连。"""

        if not self._thinking_active:
            return
        self._thinking_active = False
        self._active_thinking_visibility = None
        self._emit("thinking.completed", source_sequence=source_sequence)

    def _flush_answer_turn(self, source_sequence: int) -> None:
        """只提交无 Tool turn 的正文；带 Tool 的模型说明保持在 provisional 边界内。"""

        fragments = self._pending_answer_fragments
        self._pending_answer_fragments = []
        if self._provisional_answer_streaming:
            # provisional 正文已在 content_delta 即时流出：无 Tool 的 turn 视为确认，
            # 不重复发 answer.delta；有 Tool 的 turn 已在 Tool 边界发过 answer.superseded。
            self._provisional_turn_text = []
            return
        if self._turn_had_tool:
            return
        for fragment in fragments:
            self._emit("answer.delta", content=fragment, source_sequence=source_sequence)

    def handle_normalized_event(self, event: NormalizedQueryEvent) -> None:
        """只映射已有真实业务边界；未知 operation 不产生伪造状态。"""

        self._trace_id = event.trace_id
        metadata = self._metadata(event)
        common: dict[str, object] = {
            "trace_id": event.trace_id,
            "duration_ms": event.duration_ms,
            "source_operation": event.operation,
            "source_sequence": event.sequence,
            "parent_operation_id": event.parent_operation_id,
            "metadata": metadata,
        }
        payload = event.payload
        if event.operation == "query.received":
            self._emit("query.started", **common)
        elif event.operation == "router.decision":
            self._emit("route.completed", route=self._text(payload.get("route")), **common)
        elif event.operation == "planner.completed":
            self._emit("plan.completed", plan=dict(payload), **common)
        elif event.operation == "planner.failed":
            self._emit_failure("plan.failed", event, common)
        elif event.operation == "tool.call.started":
            # normalized event 是跨 Runtime 的第二个事实来源，补记当前 turn 的 Tool 边界。
            self._complete_thinking(event.sequence)
            self._turn_had_tool = True
            request = payload.get("request")
            self._emit(
                "tool.started",
                tool_name=self._text(payload.get("tool_name")),
                tool_call_id=event.operation_id,
                arguments=dict(request) if isinstance(request, Mapping) else None,
                **common,
            )
        elif event.operation in {"tool.call.completed", "tool.call.failed"}:
            event_type: QueryStreamEventType = (
                "tool.failed" if event.operation.endswith("failed") else "tool.completed"
            )
            summary = {
                key: payload[key]
                for key in ("status", "error_code")
                if key in payload and payload[key] is not None
            }
            self._emit(
                event_type,
                tool_name=self._text(payload.get("tool_name")),
                tool_call_id=event.operation_id,
                result_summary=summary,
                error_code=self._failure_code(event),
                **common,
            )
        elif event.operation == "retrieval.search.started":
            query = payload.get("query")
            self._emit(
                "retrieval.started",
                tool_call_id=event.parent_operation_id,
                arguments=dict(query) if isinstance(query, Mapping) else None,
                **common,
            )
        elif event.operation == "retrieval.search.completed":
            expansion = payload.get("context_expansion")
            expanded_count = expansion.get("expanded_count") if isinstance(expansion, Mapping) else None
            summary = {
                key: payload[key]
                for key in (
                    "candidate_count",
                    "total_hits",
                    "returned_messages",
                    "retrieved_count",
                    "projected_count",
                    "omitted_messages",
                    "coverage",
                    "partial",
                    "truncated",
                    "has_more",
                    "resolved_time_range",
                    "latency_ms",
                    "query",
                )
                if key in payload
            }
            if expanded_count is not None:
                summary["expanded_count"] = expanded_count
            self._emit(
                "retrieval.completed",
                tool_call_id=event.parent_operation_id,
                result_summary=summary,
                **common,
            )
        elif event.operation in {"retrieval.search.failed", "retrieval.search.skipped"}:
            self._emit_failure(
                "retrieval.failed",
                event,
                {**common, "tool_call_id": event.parent_operation_id},
            )
        elif event.operation == "answer.calibration.started":
            self._complete_thinking(event.sequence)
            self._emit("calibration.started", **common)
        elif event.operation in {
            "answer.calibration.completed",
            "answer.calibration.skipped",
            "answer.calibration.failed",
            "answer.calibration.aborted",
        }:
            self._emit("calibration.completed", **common)
        elif event.operation == "answer.finalization.completed":
            self._complete_thinking(event.sequence)
            self._emit(
                "answer.completed",
                content=self._text(payload.get("answer_text")),
                resolved_time_range=payload.get("resolved_time_range"),
                retrieval_coverage=payload.get("retrieval_coverage"),
                **common,
            )
        elif event.operation in {"query.completed", "query.failed", "query.aborted"}:
            self._complete_thinking(event.sequence)
            terminal_type = cast(
                QueryStreamEventType,
                {
                    "query.completed": "query.completed",
                    "query.failed": "query.failed",
                    "query.aborted": "query.aborted",
                }[event.operation],
            )
            if terminal_type == "query.completed":
                self._emit(terminal_type, **common)
            else:
                self._emit_failure(terminal_type, event, common)

    def _emit_failure(
        self,
        event_type: QueryStreamEventType,
        event: NormalizedQueryEvent,
        common: Mapping[str, object],
    ) -> None:
        """统一从 normalized FailureInfo/payload 读取稳定错误码。"""

        self._emit(
            event_type,
            error_code=self._failure_code(event),
            error_message=self._text(event.payload.get("error_message")),
            **common,
        )

    def _emit(self, event_type: QueryStreamEventType, **kwargs: object) -> None:
        """由单一 writer 分配 query-scope sequence，再同步通知当前 consumer。"""

        self._sequence += 1
        values = {"type": event_type, "sequence": self._sequence, **kwargs}
        self._handler(QueryStreamEvent(**cast(Any, values)))

    @staticmethod
    def _failure_code(event: NormalizedQueryEvent) -> str | None:
        """FailureInfo 是首选 owner；无 FailureInfo 时只读显式 payload error_code。"""

        if event.failure is not None:
            return event.failure.error_code
        return QueryStreamAdapter._text(event.payload.get("error_code"))

    @staticmethod
    def _text(value: object) -> str | None:
        """只接受 normalized boundary 已给出的非空字符串，不做业务猜测。"""

        return value if isinstance(value, str) and value else None

    @staticmethod
    def _metadata(event: NormalizedQueryEvent) -> dict[str, object]:
        """提供 verbose 所需的 bounded normalized metadata，不传 raw SDK object。"""

        metadata: dict[str, object] = {
            "stage": event.stage,
            "phase": event.phase,
            "operation_id": event.operation_id,
            "limitations": event.limitations,
        }
        if event.parent_operation_id is not None:
            metadata["parent_operation_id"] = event.parent_operation_id
        if event.outcome is not None:
            metadata["outcome"] = event.outcome
        # Route/Planner 的结构化诊断只复制已 capture 的普通值，不把 raw SDK payload 带进实时接口。
        for key in (
            "source",
            "confidence",
            "reason",
            "provider",
            "model",
            "completion_request",
            "planner_latency_ms",
            "provider_latency_ms",
            "finish_reason",
            "usage",
            "output_tokens",
            "response_length",
            "parse_stage",
            "failure_detail_code",
            "diagnostic",
            # finalization 诊断沿用 normalized payload，避免 CLI 直接解析 raw event。
            "finalization_status",
            "user_answer_preserved",
            "error_code",
            "error_path",
            "degradation_codes",
            "dropped_field_count",
            "dropped_field_paths",
            "dropped_citation_count",
            "normalization_count",
            "validated_citation_count",
            "resolved_time_range",
            "retrieval_coverage",
        ):
            if key in event.payload:
                metadata[key] = event.payload[key]
        return metadata
