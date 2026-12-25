from __future__ import annotations

from typing import Literal, Mapping

from trivae.query.streaming import QueryStreamEvent

MAX_THINKING_SEGMENT_CHARS = 1_500
MAX_TOOL_ARGUMENT_JSON_CHARS = 1_200
MAX_PROCESS_STEPS = 64


class TurnProcessCollector:
    def __init__(self) -> None:
        self._steps: list[dict[str, object]] = []
        self._tools_by_call_id: dict[str, dict[str, object]] = {}
        self._usage: dict[str, object] | None = None
        self._error: dict[str, object] | None = None
        self._status: Literal["completed", "failed", "aborted"] | None = None
        self._thinking_index: int | None = None
        self._search_hit_messages: int | None = None

    def handle(self, event: QueryStreamEvent) -> None:
        if event.type == "thinking.started":
            if len(self._steps) >= MAX_PROCESS_STEPS:
                return
            self._thinking_index = len(self._steps)
            self._steps.append({"kind": "thinking", "text": ""})
            return
        if event.type == "thinking.delta":
            if self._thinking_index is not None:
                thinking_step = self._steps[self._thinking_index]
                raw_text = thinking_step.get("text")
                previous = raw_text if isinstance(raw_text, str) else ""
                if len(previous) < MAX_THINKING_SEGMENT_CHARS:
                    appended = previous + str(event.content or "")[: MAX_THINKING_SEGMENT_CHARS - len(previous)]
                    thinking_step["text"] = appended
                    if len(appended) >= MAX_THINKING_SEGMENT_CHARS:
                        thinking_step["text_truncated"] = True
                else:
                    thinking_step["text_truncated"] = True
                visibility = event.thinking_visibility
                if visibility is not None and "visibility" not in thinking_step:
                    thinking_step["visibility"] = visibility
            return
        if event.type in {"thinking.completed", "answer.delta"}:
            if event.type == "thinking.completed":
                self._thinking_index = None
            return
        if event.type == "tool.started":
            if len(self._steps) >= MAX_PROCESS_STEPS or event.tool_call_id is None:
                return
            step: dict[str, object] = {
                "kind": "tool",
                "tool_call_id": event.tool_call_id,
                "tool_name": event.tool_name,
                "arguments": _bounded_arguments(event.arguments),
            }
            self._steps.append(step)
            self._tools_by_call_id[event.tool_call_id] = step
            return
        if event.type in {"tool.completed", "tool.failed"} and event.tool_call_id is not None:
            existing = self._tools_by_call_id.get(event.tool_call_id)
            if existing is None:
                return
            existing["status"] = "failed" if event.type == "tool.failed" else "completed"
            existing["error_code"] = event.error_code
            existing["duration_ms"] = event.duration_ms
            projection = event.result_projection
            if isinstance(projection, Mapping):
                result = projection.get("result")
                if isinstance(result, Mapping):
                    existing["total_items"] = result.get("total_items")
                    existing["item_kind"] = result.get("item_kind")
                    existing["limitations"] = result.get("limitations")
                    for key in ("hit_items", "total_hits", "retrieved_count"):
                        if key in result and result.get(key) is not None:
                            existing[key] = result.get(key)
                    cumulative = result.get("cumulative_search_hit_messages")
                    if isinstance(cumulative, int) and not isinstance(cumulative, bool):
                        self._search_hit_messages = cumulative
            summary = event.result_summary
            if isinstance(summary, Mapping) and "status" in summary:
                existing["result_status"] = summary.get("status")
            return
        if event.type == "retrieval.completed" and event.tool_call_id is not None:
            existing = self._tools_by_call_id.get(event.tool_call_id)
            if existing is not None:
                existing["retrieval"] = dict(event.result_summary) if event.result_summary else {}
            return
        if event.type == "usage.updated" and event.usage:
            self._usage = dict(event.usage)
            return
        if event.type in {"query.completed", "query.failed", "query.aborted"}:
            self._status = (
                "completed" if event.type == "query.completed" else "aborted" if event.type == "query.aborted" else "failed"
            )
            if event.type != "query.completed":
                self._error = {
                    "code": event.error_code,
                    "message": event.error_message,
                }
            return

    def to_projection(self) -> dict[str, object]:
        projection: dict[str, object] = {
            "schema_version": 1,
            "steps": self._steps,
            "usage": self._usage,
            "error": self._error,
            "status": self._status,
        }
        if self._search_hit_messages is not None:
            projection["search_hit_messages"] = self._search_hit_messages
        return projection


def _bounded_arguments(arguments: Mapping[str, object] | None) -> object:
    if arguments is None:
        return None
    bounded: dict[str, object] = {}
    for key, value in arguments.items():
        if isinstance(value, str) and len(value) > MAX_TOOL_ARGUMENT_JSON_CHARS:
            bounded[str(key)] = value[: MAX_TOOL_ARGUMENT_JSON_CHARS - 1] + "…"
        else:
            bounded[str(key)] = value
    return bounded
