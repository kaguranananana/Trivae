"""Trace 与 Import diagnostics 的确定性只读投影。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Mapping

from trivae.observability.contracts import (
    StoredTrace,
    TraceFailure,
    TraceMetrics,
    TraceProjection,
    TraceTimelineItem,
    _is_int,
)

_TERMINAL_OPERATIONS = {"query.completed": "completed", "query.failed": "failed", "query.aborted": "aborted"}
_PROJECTION_INT_FIELDS = (
    "tool_result_projection_truncated_count",
    "tool_result_projection_omitted_context_messages",
    "tool_result_projection_omitted_hit_messages",
    "tool_result_projection_projected_messages",
    "tool_result_projection_omitted_messages",
)


def project_trace(stored: StoredTrace) -> TraceProjection:
    """从 ordered event history 派生 summary，绝不依赖 terminal summary columns。"""

    timeline = tuple(
        TraceTimelineItem(
            e.sequence, e.stage, e.operation, e.phase, e.operation_id,
            e.parent_operation_id, e.outcome, e.duration_ms, e.limitations, dict(e.payload),
        )
        for e in stored.events
    )
    failures = tuple(TraceFailure(e.sequence, e.event_id, e.operation, e.failure) for e in stored.events if e.failure is not None)
    terminal_status = "incomplete"
    for e in stored.events:
        if e.stage == "query" and (status := _TERMINAL_OPERATIONS.get(e.operation)) is not None:
            terminal_status = status
    collector_degraded = any(lim == "trace_collector_degraded" for e in stored.events for lim in e.limitations)
    completeness: Literal["complete", "incomplete", "collector_degraded"] = (
        "collector_degraded" if collector_degraded else "incomplete" if terminal_status == "incomplete" else "complete"
    )
    return TraceProjection(
        stored.trace_id, stored.request_id, stored.profile, stored.started_at, stored.terminal_at,
        terminal_status, completeness, timeline, failures, _build_metrics(stored),
    )


def _build_metrics(stored: StoredTrace) -> TraceMetrics:
    """从 event payload 聚合 latency/provider/usage 等 operational facts。"""

    stage_durations: dict[str, float] = {}
    providers: set[str] = set()
    models: set[str] = set()
    usage: dict[str, int | float] = {}
    tool_count = retrieval_count = 0
    estimated_tokens: int | Literal["unavailable"] = "unavailable"
    proj_counts = {k: 0 for k in _PROJECTION_INT_FIELDS}
    has_terminal_usage = any(
        e.operation == "runtime.run" and e.phase in {"completed", "failed", "aborted"} and "usage" in e.payload
        for e in stored.events
    )

    for e in stored.events:
        if e.duration_ms is not None:
            stage_durations[e.stage] = stage_durations.get(e.stage, 0.0) + e.duration_ms
        if isinstance(p := e.payload.get("provider"), str) and p:
            providers.add(p)
        if isinstance(m := e.payload.get("model"), str) and m:
            models.add(m)
        raw_usage = None if (has_terminal_usage and e.operation == "model.usage") else e.payload.get("usage")
        if isinstance(raw_usage, Mapping):
            for k, v in raw_usage.items():
                if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool):
                    usage[k] = usage.get(k, 0) + v
        if e.operation in {"tool.call.completed", "tool.call.failed"}:
            tool_count += 1
        if e.stage == "retrieval" and e.phase in {"completed", "failed"}:
            retrieval_count += 1
        if e.operation == "runtime.run" and e.phase in {"completed", "failed", "aborted"}:
            raw_est = e.payload.get("tool_result_estimated_tokens")
            if _is_int(raw_est):
                estimated_tokens = raw_est
            elif raw_est == "unavailable":
                estimated_tokens = "unavailable"
            for field_name in _PROJECTION_INT_FIELDS:
                if _is_int(val := e.payload.get(field_name)):
                    proj_counts[field_name] = val

    for key in tuple(usage):
        if key.startswith("known_") and (complete_key := key.removeprefix("known_")) in usage:
            usage[key] += usage.pop(complete_key)
    return TraceMetrics(
        total_duration_ms=_duration_between(stored.started_at, stored.terminal_at),
        stage_durations_ms=dict(sorted(stage_durations.items())),
        providers=tuple(sorted(providers)),
        models=tuple(sorted(models)),
        usage=dict(sorted(usage.items())),
        tool_count=tool_count,
        retrieval_count=retrieval_count,
        tool_result_estimated_tokens=estimated_tokens,
        **proj_counts,
    )


def _duration_between(started_at: str, terminal_at: str | None) -> float | None:
    if terminal_at is None:
        return None
    try:
        duration = (datetime.fromisoformat(terminal_at) - datetime.fromisoformat(started_at)).total_seconds() * 1000
    except ValueError:
        return None
    return duration if duration >= 0 else None
