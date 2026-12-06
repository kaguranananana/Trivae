"""Trivae-owned Trace 契约与只读投影。

本模块只保存普通 Python 值，不依赖 OpenAI Agents SDK，也不拥有 SQLite 连接。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Mapping, Protocol, TypeGuard


class TraceContractError(ValueError):
    """Trace 公开契约不合法。"""


TraceProfile = Literal["normal", "debug"]
TraceStage = Literal[
    "context", "query", "router", "planner", "runtime", "model",
    "tool", "retrieval", "evidence", "citation", "answer", "conversation", "trace",
]
TracePhase = Literal["started", "completed", "failed", "degraded", "skipped", "aborted", "observed"]
TraceOutcome = Literal["ok", "partial", "error", "aborted"]

_TRACE_STAGES = frozenset({
    "context", "query", "router", "planner", "runtime", "model",
    "tool", "retrieval", "evidence", "citation", "answer", "conversation", "trace",
})
_TRACE_PHASES = frozenset({"started", "completed", "failed", "degraded", "skipped", "aborted", "observed"})
_TRACE_OUTCOMES = frozenset({"ok", "partial", "error", "aborted"})


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise TraceContractError(message)


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_text(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TraceContractError(f"{field_name} must be a non-empty string")
    return value.strip()


@dataclass(frozen=True)
class FailureInfo:
    """一次失败的根因归属、观察层和处理方式。"""

    error_code: str
    origin_stage: TraceStage
    observed_stage: TraceStage
    category: str
    handling: str
    cause_event_id: str | None = None
    cause_operation_id: str | None = None
    retry_count: int | None = None
    diagnostic_reference: str | None = None

    def __post_init__(self) -> None:
        for name in ("error_code", "category", "handling"):
            object.__setattr__(self, name, _require_text(getattr(self, name), name))
        _require(self.origin_stage in _TRACE_STAGES and self.observed_stage in _TRACE_STAGES, "FailureInfo stage is not supported")
        if self.retry_count is not None:
            _require(_is_int(self.retry_count), "retry_count must be an integer when provided")
            _require(self.retry_count >= 0, "retry_count must not be negative")
        for name in ("cause_event_id", "cause_operation_id", "diagnostic_reference"):
            if (val := getattr(self, name)) is not None:
                object.__setattr__(self, name, _require_text(val, name))

    def to_dict(self) -> dict[str, object]:
        return {
            "error_code": self.error_code,
            "origin_stage": self.origin_stage,
            "observed_stage": self.observed_stage,
            "category": self.category,
            "handling": self.handling,
            "cause_event_id": self.cause_event_id,
            "cause_operation_id": self.cause_operation_id,
            "retry_count": self.retry_count,
            "diagnostic_reference": self.diagnostic_reference,
        }


@dataclass(frozen=True)
class NormalizedQueryEvent:
    """单条 append-only Trivae Trace 事实。"""

    schema_version: int
    event_id: str
    trace_id: str
    request_id: str
    sequence: int
    occurred_at: str
    observed_at: str
    stage: TraceStage
    operation: str
    phase: TracePhase
    operation_id: str
    parent_operation_id: str | None = None
    outcome: TraceOutcome | None = None
    duration_ms: float | None = None
    payload: Mapping[str, object] = field(default_factory=dict)
    limitations: tuple[str, ...] = ()
    failure: FailureInfo | None = None

    def __post_init__(self) -> None:
        for name in ("schema_version", "sequence"):
            val = getattr(self, name)
            _require(_is_int(val), f"{name} must be an integer")
            _require(val > 0, f"{name} must be positive")
        for name in ("event_id", "trace_id", "request_id", "occurred_at", "observed_at", "operation", "operation_id"):
            object.__setattr__(self, name, _require_text(getattr(self, name), name))
        if self.parent_operation_id is not None:
            object.__setattr__(self, "parent_operation_id", _require_text(self.parent_operation_id, "parent_operation_id"))
        _require(self.stage in _TRACE_STAGES, f"stage is not supported: {self.stage!r}")
        _require(self.phase in _TRACE_PHASES, f"phase is not supported: {self.phase!r}")
        _require(self.outcome is None or self.outcome in _TRACE_OUTCOMES, f"outcome is not supported: {self.outcome!r}")
        _require(isinstance(self.payload, Mapping), "payload must be a mapping")
        _require(isinstance(self.limitations, tuple), "limitations must be a tuple")
        _require(all(isinstance(v, str) and bool(v.strip()) for v in self.limitations), "limitations must contain non-empty strings")
        if self.duration_ms is not None:
            _require(not isinstance(self.duration_ms, bool) and isinstance(self.duration_ms, (int, float)), "duration_ms must be numeric when provided")
            _require(self.duration_ms >= 0, "duration_ms must not be negative")

    def to_row(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "trace_id": self.trace_id,
            "request_id": self.request_id,
            "sequence": self.sequence,
            "occurred_at": self.occurred_at,
            "observed_at": self.observed_at,
            "stage": self.stage,
            "operation": self.operation,
            "phase": self.phase,
            "operation_id": self.operation_id,
            "parent_operation_id": self.parent_operation_id,
            "outcome": self.outcome,
            "duration_ms": self.duration_ms,
            "payload": dict(self.payload),
            "limitations": list(self.limitations),
            "failure": None if self.failure is None else self.failure.to_dict(),
        }


@dataclass(frozen=True)
class StoredTrace:
    """Trace Store 读取出的 metadata 与 canonical ordered events。"""

    trace_id: str
    request_id: str
    profile: TraceProfile
    started_at: str
    terminal_at: str | None
    terminal_outcome: str | None
    events: tuple[NormalizedQueryEvent, ...]


@dataclass(frozen=True)
class TraceTimelineItem:
    """面向诊断 UI/CLI 的轻量时间线行。"""

    sequence: int
    stage: TraceStage
    operation: str
    phase: TracePhase
    operation_id: str
    parent_operation_id: str | None
    outcome: TraceOutcome | None
    duration_ms: float | None
    limitations: tuple[str, ...]
    payload: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class TraceFailure:
    """带事件位置的失败归因记录。"""

    sequence: int
    event_id: str
    operation: str
    failure: FailureInfo


@dataclass(frozen=True)
class TraceMetrics:
    """只表达执行事实，不表达回答质量。"""

    total_duration_ms: float | None
    stage_durations_ms: Mapping[str, float]
    providers: tuple[str, ...]
    models: tuple[str, ...]
    usage: Mapping[str, int | float]
    tool_count: int
    retrieval_count: int
    tool_result_estimated_tokens: int | Literal["unavailable"] = "unavailable"
    tool_result_projection_truncated_count: int = 0
    tool_result_projection_omitted_context_messages: int = 0
    tool_result_projection_omitted_hit_messages: int = 0
    tool_result_projection_projected_messages: int = 0
    tool_result_projection_omitted_messages: int = 0


@dataclass(frozen=True)
class TraceProjection:
    """由 canonical events 确定性派生的可回放 Trace。"""

    trace_id: str
    request_id: str
    profile: TraceProfile
    started_at: str
    terminal_at: str | None
    terminal_status: str
    completeness: Literal["complete", "incomplete", "collector_degraded"]
    timeline: tuple[TraceTimelineItem, ...]
    failures: tuple[TraceFailure, ...]
    metrics: TraceMetrics


@dataclass(frozen=True)
class ImportErrorDiagnostic:
    """现有 import_errors 表的一条稳定读取投影。"""

    error_id: int
    error_code: str
    error_message: str
    record_index: int | None
    raw_locator: str | None


@dataclass(frozen=True)
class ImportBatchDiagnostic:
    """现有 import_batches 表与其 errors 的聚合投影。"""

    batch_id: str
    source_file: str
    source_id: str | None
    session_id: str | None
    started_at: str
    finished_at: str | None
    received_count: int
    inserted_count: int
    duplicate_count: int
    conflict_count: int
    error_count: int
    status: str
    error_message: str | None
    errors: tuple[ImportErrorDiagnostic, ...]


@dataclass(frozen=True)
class ImportDiagnosticsProjection:
    """Application facade 返回的 Import diagnostics read model。"""

    source_file: str | None
    batch_id: str | None
    batches: tuple[ImportBatchDiagnostic, ...]


class TraceStore(Protocol):
    """Collector 依赖的最小 Store 端口。"""

    def create_trace(self, trace_id: str, request_id: str, profile: TraceProfile, started_at: str) -> None: ...
    def append_event(self, event: NormalizedQueryEvent) -> None: ...
    def mark_terminal(self, trace_id: str, terminal_outcome: str, terminal_at: str) -> None: ...
    def read_trace(self, trace_id: str) -> StoredTrace: ...
