from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from trivae.observability.contracts import NormalizedQueryEvent
from trivae.query.evidence import ToolResultRecord
from trivae.query.runtime.contracts import SEARCH_TOOL_NAMES, RuntimeEvent

QueryStreamEventType = Literal[
    "query.started",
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
    "answer.completed",
    "query.completed",
    "query.failed",
    "query.aborted",
    "usage.updated",
]

ThinkingVisibility = Literal["public_summary", "provider_reasoning"]
ThinkingVisibilityPolicy = frozenset[ThinkingVisibility]
DEFAULT_THINKING_VISIBILITY_POLICY: ThinkingVisibilityPolicy = frozenset({"public_summary"})

WEB_TOOL_RESULT_MAX_ITEMS = 40


@dataclass(frozen=True)
class QueryStreamEvent:
    type: QueryStreamEventType
    sequence: int
    trace_id: str | None = None
    content: str | None = None
    thinking_visibility: ThinkingVisibility | None = None
    tool_name: str | None = None
    tool_call_id: str | None = None
    arguments: Mapping[str, object] | None = None
    result_summary: Mapping[str, object] | None = None
    result_projection: Mapping[str, object] | None = None
    provisional: bool = False
    error_code: str | None = None
    error_message: str | None = None
    duration_ms: float | None = None
    usage: Mapping[str, int | float] | None = None
    source_operation: str | None = None
    source_sequence: int | None = None
    parent_operation_id: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)
    resolved_time_range: Mapping[str, object] | None = None
    retrieval_coverage: Mapping[str, object] | None = None


QueryStreamEventHandler = Callable[[QueryStreamEvent], None]


def project_tool_result_structure(record: ToolResultRecord) -> dict[str, object]:
    total_message_items = len(record.message_items)
    primary_structured = tuple(
        item for item in record.structured_items if item.locator_kind != "field"
    )
    budget = WEB_TOOL_RESULT_MAX_ITEMS
    items: list[dict[str, object]] = []

    for item in record.message_items:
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
    if record.tool_name == "get_recent_messages":
        query_snapshot = record.query_scope_snapshot
        result["total_hits"] = query_snapshot.get("total_hits")
        result["retrieved_count"] = query_snapshot.get("retrieved_count", total_message_items)
        result["has_more"] = query_snapshot.get("has_more", "retrieval_partial" in record.limitations)
        result["coverage"] = query_snapshot.get("coverage")
        result["next_cursor"] = query_snapshot.get("next_cursor")
    if record.tool_name == "get_recent_messages" or "resolved_time_range" in record.query_scope_snapshot:
        result["resolved_time_range"] = record.query_scope_snapshot.get("resolved_time_range")
    return {
        "tool_call_id": record.tool_call_id,
        "tool_name": record.tool_name,
        "tool_result_id": record.tool_result_id,
        "status": record.status,
        "result": result,
    }


class _AnswerDeltaTextFilter:
    def __init__(self) -> None:
        self._started = False
        self._trailing_whitespace: list[str] = []

    def feed(self, chunk: str) -> str:
        if not isinstance(chunk, str):
            raise TypeError("answer delta chunk must be a string")
        if not self._started:
            chunk = chunk.lstrip()
            if not chunk:
                return ""
            self._started = True
        body = chunk.rstrip()
        if not body:
            self._trailing_whitespace.append(chunk)
            return ""
        content = "".join(self._trailing_whitespace) + body
        self._trailing_whitespace.clear()
        if len(body) < len(chunk):
            self._trailing_whitespace.append(chunk[len(body):])
        return content


class QueryStreamAdapter:
    def __init__(
        self,
        handler: QueryStreamEventHandler,
        *,
        trace_id: str | None = None,
        thinking_visibility_policy: ThinkingVisibilityPolicy = DEFAULT_THINKING_VISIBILITY_POLICY,
        provisional_answer_streaming: bool = False,
    ) -> None:
        self._handler = handler
        self._thinking_visibility_policy = thinking_visibility_policy
        self._provisional_answer_streaming = provisional_answer_streaming
        self._sequence = 0
        self._answer_filter = _AnswerDeltaTextFilter()
        self._turn_had_tool = False
        self._turn_fragments: list[str] = []
        self._thinking_active = False
        self._active_thinking_visibility: ThinkingVisibility | None = None
        self._search_hit_message_ids: set[tuple[str, str]] = set()

    def handle_runtime_event(self, event: RuntimeEvent) -> None:
        if event.type == "turn_started":
            self._answer_filter = _AnswerDeltaTextFilter()
            self._turn_had_tool = False
            self._turn_fragments = []
            self._start_thinking(event.sequence)
            return
        if event.type in {"tool_started", "tool_completed"}:
            self._complete_thinking(event.sequence)
            self._turn_had_tool = True
            if self._provisional_answer_streaming and self._turn_fragments:
                self._emit(
                    "answer.superseded",
                    content="".join(self._turn_fragments),
                    source_sequence=event.sequence,
                )
                self._turn_fragments = []
            if event.type == "tool_completed" and event.tool_result is not None:
                projection = project_tool_result_structure(event.tool_result)
                if event.tool_result.tool_name in SEARCH_TOOL_NAMES:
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
            content = self._answer_filter.feed(event.text)
            if not content:
                return
            self._turn_fragments.append(content)
            if self._provisional_answer_streaming:
                self._emit(
                    "answer.delta",
                    content=content,
                    provisional=True,
                    source_sequence=event.sequence,
                )
            return
        if event.type == "turn_completed":
            self._complete_thinking(event.sequence)
            self._flush_answer_turn(event.sequence)
            return
        if event.type == "usage_update" and event.usage:
            self._emit("usage.updated", usage=dict(event.usage), source_sequence=event.sequence)
            return
        if event.type in {"completed", "failed", "aborted"}:
            self._complete_thinking(event.sequence)
            if event.type == "completed":
                self._flush_answer_turn(event.sequence)

    def _start_thinking(
        self,
        source_sequence: int,
        visibility: ThinkingVisibility | None = None,
    ) -> None:
        if self._thinking_active:
            if visibility is None or visibility == self._active_thinking_visibility or (
                self._active_thinking_visibility is None
            ):
                if visibility is not None and self._active_thinking_visibility is None:
                    self._active_thinking_visibility = visibility
                return
            self._thinking_active = False
            self._emit("thinking.completed", source_sequence=source_sequence)
        self._thinking_active = True
        self._active_thinking_visibility = visibility
        self._emit("thinking.started", source_sequence=source_sequence)

    def _complete_thinking(self, source_sequence: int) -> None:
        if not self._thinking_active:
            return
        self._thinking_active = False
        self._active_thinking_visibility = None
        self._emit("thinking.completed", source_sequence=source_sequence)

    def _flush_answer_turn(self, source_sequence: int) -> None:
        fragments = self._turn_fragments
        self._turn_fragments = []
        if self._provisional_answer_streaming or self._turn_had_tool:
            return
        for fragment in fragments:
            self._emit("answer.delta", content=fragment, source_sequence=source_sequence)

    def handle_normalized_event(self, event: NormalizedQueryEvent) -> None:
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
        elif event.operation == "tool.call.started":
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
        self._emit(
            event_type,
            error_code=self._failure_code(event),
            error_message=self._text(event.payload.get("error_message")),
            **common,
        )

    def _emit(self, event_type: QueryStreamEventType, **kwargs: object) -> None:
        self._sequence += 1
        values = {"type": event_type, "sequence": self._sequence, **kwargs}
        self._handler(QueryStreamEvent(**cast(Any, values)))

    @staticmethod
    def _failure_code(event: NormalizedQueryEvent) -> str | None:
        if event.failure is not None:
            return event.failure.error_code
        return QueryStreamAdapter._text(event.payload.get("error_code"))

    @staticmethod
    def _text(value: object) -> str | None:
        return value if isinstance(value, str) and value else None

    @staticmethod
    def _metadata(event: NormalizedQueryEvent) -> dict[str, object]:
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
        for key in (
            "source",
            "confidence",
            "reason",
            "provider",
            "model",
            "completion_request",
            "provider_latency_ms",
            "finish_reason",
            "usage",
            "output_tokens",
            "response_length",
            "parse_stage",
            "failure_detail_code",
            "diagnostic",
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
