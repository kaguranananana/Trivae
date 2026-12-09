"""Trace capture boundary、RuntimeEvent mapper 与 Tool operation context。"""

from __future__ import annotations

import logging
import re
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Literal, cast

from trivae.observability.contracts import (
    FailureInfo,
    NormalizedQueryEvent,
    TraceContractError,
    TraceOutcome,
    TracePhase,
    TraceProfile,
    TraceStage,
    TraceStore,
    _is_int,
)
from trivae.query.evidence import ToolResultRecord
from trivae.query.runtime.contracts import (
    AgentRunRequest,
    AgentRuntime,
    ModelBehaviorError,
    RuntimeErrorInfo,
    RuntimeEvent,
    RuntimeResult,
    RuntimeToolCall,
)
from trivae.query.runtime.usage import aggregate_usage

_SECRET_FRAGMENTS = (
    "api_key", "access_token", "client_secret", "authorization", "bearer",
    "password", "private_key", "deepseek_api", "openai_api", "dotenv_secret",
)
_FORBIDDEN_CONTEXT_KEYS = frozenset({"chain_of_thought", "cot", "hidden_reasoning", "reasoning_content"})
_TOOL_CALL_PROJECTION_FIELDS = (
    ("model_result_projected_messages", "projected_messages"),
    ("model_result_omitted_messages", "omitted_messages"),
    ("model_result_omitted_context_messages", "omitted_context_messages"),
    ("model_result_omitted_hit_messages", "omitted_hit_messages"),
)
_TERMINAL_BUDGET_FIELDS = (
    "budget_mode", "context_window_tokens", "context_window_source",
    "per_call_tool_result_percent", "per_call_tool_result_cap", "per_call_tool_result_ceiling",
    "run_tool_evidence_percent", "run_tool_evidence_cap", "run_tool_evidence_budget",
)


class TraceCaptureError(ValueError):
    """payload 无法在 bounded/redacted capture boundary 中安全投影。"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class CapturePolicy:
    """normal/debug 两档 bounded capture policy，不扩展 Data Access Scope。"""

    profile: TraceProfile
    max_string_length: int
    max_items: int
    max_depth: int = 6
    secret_values: tuple[str, ...] = ()

    @classmethod
    def for_profile(cls, profile: TraceProfile, *, secret_values: tuple[str, ...] = ()) -> CapturePolicy:
        if profile == "normal":
            return cls(profile, max_string_length=512, max_items=16, secret_values=secret_values)
        if profile == "debug":
            return cls(profile, max_string_length=20_000, max_items=128, max_depth=10, secret_values=secret_values)
        raise TraceCaptureError(f"unsupported trace profile: {profile!r}")

    def capture(self, payload: Mapping[str, object]) -> tuple[dict[str, object], tuple[str, ...]]:
        if not isinstance(payload, Mapping):
            raise TraceCaptureError("trace payload must be a mapping")
        limitations: list[str] = []
        projected = self._project(payload, "payload", 0, limitations)
        if not isinstance(projected, dict):
            raise TraceCaptureError("trace payload projection must be a mapping")
        return projected, tuple(dict.fromkeys(limitations))

    def _project(self, value: object, path: str, depth: int, limitations: list[str]) -> object:
        if depth > self.max_depth:
            limitations.append(f"{path}.depth_limited")
            return "[DEPTH_LIMITED]"
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, str):
            redacted = self._redact_string(value)
            if len(redacted) > self.max_string_length:
                limitations.append(f"{path}.truncated")
                return redacted[: self.max_string_length]
            return redacted
        if isinstance(value, Mapping):
            projected_mapping: dict[str, object] = {}
            for index, (key, item) in enumerate(value.items()):
                if index >= self.max_items:
                    limitations.append(f"{path}.items_truncated")
                    break
                if not isinstance(key, str) or not key:
                    raise TraceCaptureError(f"{path} contains a non-string mapping key")
                child_path = f"{path}.{key}"
                if self._is_forbidden_context_key(key):
                    projected_mapping[key] = "[REDACTED]"
                    limitations.append(f"{child_path}.hidden_reasoning_redacted")
                elif self._is_secret_key(key):
                    projected_mapping[key] = "[REDACTED]"
                else:
                    projected_mapping[key] = self._project(item, child_path, depth + 1, limitations)
            return projected_mapping
        if isinstance(value, (list, tuple)):
            projected_items: list[object] = []
            for index, item in enumerate(value):
                if index >= self.max_items:
                    limitations.append(f"{path}.items_truncated")
                    break
                projected_items.append(self._project(item, f"{path}[{index}]", depth + 1, limitations))
            return projected_items
        raise TraceCaptureError(f"{path} contains unsupported value type: {type(value).__name__}")

    def _redact_string(self, value: str) -> str:
        redacted = value
        for secret in sorted((s for s in self.secret_values if s), key=len, reverse=True):
            redacted = redacted.replace(secret, "[REDACTED]")
        return re.sub(r"(?i)\bbearer\s+[^\s,;]+", "Bearer [REDACTED]", redacted)

    @staticmethod
    def _is_secret_key(key: str) -> bool:
        normalized = key.lower().replace("-", "_")
        return any(fragment in normalized for fragment in _SECRET_FRAGMENTS)

    @staticmethod
    def _is_forbidden_context_key(key: str) -> bool:
        return key.lower().replace("-", "_") in _FORBIDDEN_CONTEXT_KEYS


class TraceCollector:
    """为单次 Query 分配 event identity/sequence，并持久化安全 payload。"""

    schema_version = 1

    def __init__(
        self,
        store: TraceStore,
        *,
        trace_id: str,
        request_id: str,
        profile: TraceProfile = "normal",
        started_at: str | None = None,
        secret_values: tuple[str, ...] = (),
        logger: logging.Logger | None = None,
        event_observer: Callable[[NormalizedQueryEvent], None] | None = None,
    ) -> None:
        self.store = store
        self.trace_id = self._identity(trace_id, "trace_id")
        self.request_id = self._identity(request_id, "request_id")
        self.profile = profile
        self.started_at = started_at or utc_now()
        self.policy = CapturePolicy.for_profile(profile, secret_values=secret_values)
        self.logger = logger or logging.getLogger(__name__)
        self._event_observer = event_observer
        self._lock = threading.RLock()
        self._sequence = 0
        self._terminated = False
        self._degraded = False
        self._warnings: list[str] = []
        try:
            self.store.create_trace(self.trace_id, self.request_id, self.profile, self.started_at)
        except Exception as exc:
            self._record_diagnostic_failure("CREATE_FAILED", exc)

    @property
    def is_degraded(self) -> bool:
        return self._degraded

    @property
    def warnings(self) -> tuple[str, ...]:
        return tuple(self._warnings)

    def operation_context(self, operation_id: str, *, parent_operation_id: str | None = None) -> TraceOperationContext:
        return TraceOperationContext(self, operation_id, parent_operation_id)

    def emit(
        self,
        *,
        stage: TraceStage,
        operation: str,
        phase: TracePhase,
        operation_id: str,
        payload: Mapping[str, object] | None = None,
        parent_operation_id: str | None = None,
        outcome: TraceOutcome | None = None,
        duration_ms: float | None = None,
        limitations: tuple[str, ...] = (),
        failure: FailureInfo | None = None,
        occurred_at: str | None = None,
    ) -> NormalizedQueryEvent | None:
        with self._lock:
            # 终态事件（completed/failed/aborted）一旦落盘，忽略已取消后台工作线程滞后补写的残余事件。
            if self._terminated:
                return None
            self._sequence += 1
            raw_payload: Mapping[str, object] = {} if payload is None else payload
            try:
                captured_payload, capture_limitations = self.policy.capture(raw_payload)
                live_limitations = [*limitations, *(["trace_collector_degraded"] if self._degraded else [])]
                event = NormalizedQueryEvent(
                    schema_version=self.schema_version,
                    event_id=f"event-{uuid.uuid4().hex}",
                    trace_id=self.trace_id,
                    request_id=self.request_id,
                    sequence=self._sequence,
                    occurred_at=occurred_at or utc_now(),
                    observed_at=utc_now(),
                    stage=stage,
                    operation=operation,
                    phase=phase,
                    operation_id=operation_id,
                    parent_operation_id=parent_operation_id,
                    outcome=outcome,
                    duration_ms=duration_ms,
                    payload=captured_payload,
                    limitations=tuple(dict.fromkeys((*live_limitations, *capture_limitations))),
                    failure=failure,
                )
                live_event = replace(event, payload=raw_payload, limitations=tuple(dict.fromkeys(live_limitations)))
            except (TraceCaptureError, TraceContractError) as exc:
                self._record_diagnostic_failure("PAYLOAD_INVALID", exc)
                return None

            try:
                self.store.append_event(event)
            except Exception as exc:
                self._record_diagnostic_failure("APPEND_FAILED", exc)

            if stage == "query" and operation in {"query.completed", "query.failed", "query.aborted"}:
                self._terminated = True
                try:
                    self.store.mark_terminal(self.trace_id, operation.removeprefix("query."), event.observed_at)
                except Exception as exc:
                    self._record_diagnostic_failure("TERMINAL_UPDATE_FAILED", exc)
            if self._event_observer is not None:
                self._event_observer(live_event)
            return event

    def _record_diagnostic_failure(self, code: str, exc: Exception) -> None:
        self._degraded = True
        self._warnings.append(f"TRACE.{code}")
        self.logger.error("TRACE.%s trace_id=%s request_id=%s exception_type=%s", code, self.trace_id, self.request_id, type(exc).__name__)

    @staticmethod
    def _identity(value: str, field_name: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field_name} must be a non-empty string")
        return value.strip()


@dataclass(frozen=True)
class TraceOperationContext:
    """RuntimeContext/Tool 之间传递的本地 operation parent。"""

    collector: TraceCollector
    operation_id: str
    parent_operation_id: str | None = None

    def child(self, operation_id: str) -> TraceOperationContext:
        return TraceOperationContext(self.collector, operation_id, self.operation_id)

    def emit(self, **kwargs: Any) -> NormalizedQueryEvent | None:
        kwargs.setdefault("operation_id", self.operation_id)
        kwargs.setdefault("parent_operation_id", self.parent_operation_id)
        return self.collector.emit(**kwargs)


class TraceableAgentRuntime(AgentRuntime):
    """把 RuntimeEvent 或 run-only runtime 投影进当前 Trace，不改变 Runtime 结果。"""

    def __init__(
        self,
        runtime: AgentRuntime,
        collector: TraceCollector,
        *,
        runtime_event_observer: Callable[[RuntimeEvent], None] | None = None,
        abort_event: object | None = None,
    ) -> None:
        self.runtime = runtime
        self.collector = collector
        self._runtime_event_observer = runtime_event_observer
        self._abort_event = abort_event
        self._run_operation_id = "runtime.run"
        self._last_turn_operation_id: str | None = None

    async def run(self, request: AgentRunRequest) -> RuntimeResult:
        self._last_turn_operation_id = None
        trace_context = request.trace_context if isinstance(request.trace_context, TraceOperationContext) else self.collector.operation_context(self._run_operation_id)
        runtime_request = replace(request, trace_context=trace_context)
        if callable(stream := getattr(self.runtime, "stream", None)):
            return await self._run_stream(stream, runtime_request, abort_event=self._abort_event)
        if self._abort_event is not None:
            raise ValueError("graceful abort requires a streaming runtime")

        self.collector.emit(
            stage="runtime", operation="runtime.run", phase="started",
            operation_id=self._run_operation_id, payload={"runtime_mode": "run_only"},
        )
        try:
            result = await self.runtime.run(runtime_request)
        except Exception as exc:
            self._emit_runtime_exception(exc)
            raise
        if result.run_id is None and not result.tool_results:
            result = replace(result, run_id=f"run-{uuid.uuid4().hex}")
        self._map_terminal_result(result)
        return result

    async def _run_stream(
        self, stream: Any, request: AgentRunRequest, *, abort_event: object | None = None
    ) -> RuntimeResult:
        terminal: RuntimeResult | None = None
        observed_tool_calls: list[RuntimeToolCall] = []
        observed_tool_results: list[ToolResultRecord] = []
        response_usage: dict[int, Mapping[str, int | float] | None] = {}
        response_number = last_tool_round = 0
        terminal_usage: Mapping[str, int | float] | None = None
        last_event: RuntimeEvent | None = None
        last_provider_observation: Mapping[str, object] | None = None
        stream_iterator = stream(request) if abort_event is None else stream(request, abort_event)
        try:
            async for event in stream_iterator:
                if not isinstance(event, RuntimeEvent):
                    raise TypeError("runtime stream must yield RuntimeEvent values")
                last_event = event
                if event.type == "turn_started":
                    response_number += 1
                    response_usage[response_number] = None
                if event.provider_observation is not None:
                    last_provider_observation = event.provider_observation
                if event.tool_call is not None and event.tool_call not in observed_tool_calls:
                    observed_tool_calls.append(event.tool_call)
                if event.tool_result is not None and event.tool_result not in observed_tool_results:
                    observed_tool_results.append(event.tool_result)
                if event.result is not None:
                    for tc in event.result.tool_calls:
                        if tc not in observed_tool_calls:
                            observed_tool_calls.append(tc)
                    for tr in event.result.tool_results:
                        if tr not in observed_tool_results:
                            observed_tool_results.append(tr)
                    if event.result.usage is not None:
                        terminal_usage = event.result.usage
                    last_tool_round = max(last_tool_round, event.result.tool_rounds)
                if event.usage is not None and event.type == "usage_update":
                    response_usage[response_number] = event.usage
                if event.type == "tool_completed":
                    completed_round = event.tool_call.round if event.tool_call is not None else event.tool_round
                    if completed_round is not None:
                        last_tool_round = max(last_tool_round, completed_round)
                if self._runtime_event_observer is not None:
                    self._runtime_event_observer(event)
                self._map_runtime_event(event)
                if event.type in {"completed", "failed", "aborted"}:
                    terminal = event.result
            if terminal is None:
                raise RuntimeError("runtime stream ended without a terminal result")
            return terminal
        except ModelBehaviorError as exc:
            if last_event is None:
                raise
            from trivae.query.streaming import AnswerDeltaParseError

            if isinstance(exc, AnswerDeltaParseError):
                self.collector.emit(
                    stage="runtime", operation="answer.parse.failed", phase="failed", outcome="error",
                    operation_id=f"{self._run_operation_id}:answer-parse", parent_operation_id=self._run_operation_id,
                    payload={
                        "provider": last_event.provider, "model": last_event.model,
                        "run_id": last_event.run_id, "runtime_event_sequence": last_event.sequence,
                        "diagnostics": exc.diagnostics,
                    },
                    failure=FailureInfo("ANSWER_DELTA_PARSE_ERROR", "runtime", "runtime", "model_behavior", "terminal"),
                )
            result = RuntimeResult(
                final_answer=None,
                provider=last_event.provider,
                model=last_event.model,
                termination="failed",
                tool_calls=tuple(observed_tool_calls),
                error=RuntimeErrorInfo("RUNTIME_ERROR", "agent runtime execution failed", category="model_behavior", diagnostic_type=type(exc).__name__, exception_type=type(exc).__name__),
                usage=terminal_usage if terminal_usage is not None else aggregate_usage(response_usage.values()),
                tool_rounds=last_tool_round,
                run_id=last_event.run_id or (last_event.result.run_id if last_event.result else None),
                tool_results=tuple(observed_tool_results),
            )
            failed_event = RuntimeEvent(
                type="failed", provider=result.provider, model=result.model, sequence=last_event.sequence + 1,
                result=result, run_id=result.run_id, usage=result.usage, provider_observation=last_provider_observation,
            )
            if self._runtime_event_observer is not None:
                self._runtime_event_observer(failed_event)
            self._map_runtime_event(failed_event)
            return result
        except Exception as exc:
            self._emit_runtime_exception(exc)
            raise
        finally:
            if callable(close := getattr(stream_iterator, "aclose", None)):
                await close()

    def _map_runtime_event(self, event: RuntimeEvent) -> None:
        run_operation = f"runtime:{event.run_id or self._run_operation_id}"
        turn_operation = self._turn_operation_id(run_operation, event)
        payload: dict[str, object] = {"runtime_event_type": event.type, "provider": event.provider, "model": event.model}
        for attr in ("run_id", "tool_round", "tool_name", "tool_call_id"):
            if (val := getattr(event, attr)) is not None:
                payload[attr] = val
        if (tc := event.tool_call) is not None:
            payload["tool_status"] = tc.status
            if tc.error_code is not None:
                payload["tool_error_code"] = tc.error_code
            if tc.tool_result_budget is not None:
                payload["tool_result_budget"] = tc.tool_result_budget.to_dict()
            for field_name, payload_name in _TOOL_CALL_PROJECTION_FIELDS:
                if _is_int(val := getattr(tc, field_name)):
                    payload[payload_name] = val
            if tc.model_result_truncated is not None:
                payload["projection_truncated"] = tc.model_result_truncated
        if event.usage is not None:
            payload["usage"] = dict(event.usage)
        if event.model_visible_context is not None:
            payload["model_visible_context"] = [dict(i) for i in event.model_visible_context]
        if event.observable_output is not None:
            payload["observable_output"] = [dict(i) for i in event.observable_output]
        if event.provider_observation is not None:
            payload["provider_observation"] = dict(event.provider_observation)

        tool_op = f"{run_operation}:runtime-tool:{event.tool_call_id or event.sequence}"
        simple_events: dict[str, tuple[TraceStage, str, TracePhase, str, str | None, TraceOutcome | None]] = {
            "run_started": ("runtime", "runtime.run", "started", run_operation, None, None),
            "turn_started": ("model", "model.turn", "started", turn_operation, run_operation, None),
            "model_output": ("model", "model.output", "completed", turn_operation, run_operation, "ok"),
            "usage_update": ("model", "model.usage", "observed", turn_operation, run_operation, None),
            "tool_started": ("runtime", "runtime.tool.started", "started", tool_op, run_operation, None),
            "turn_completed": ("model", "model.turn", "completed", turn_operation, run_operation, "ok"),
        }
        if (mapped := simple_events.get(event.type)) is not None:
            stage, operation, phase, operation_id, parent_operation_id, outcome = mapped
            self.collector.emit(
                stage=stage, operation=operation, phase=phase, operation_id=operation_id,
                parent_operation_id=parent_operation_id, outcome=outcome, payload=payload,
            )
            return
        if event.type == "tool_completed":
            status = event.tool_call.status if event.tool_call is not None else "ok"
            is_error = status in {"error", "failed"}
            failure = (
                FailureInfo(
                    error_code=(event.tool_call.error_code if event.tool_call is not None else None) or "TOOL_EXECUTION_FAILED",
                    origin_stage="tool", observed_stage="runtime", category="tool",
                    handling="returned_to_agent" if status == "error" else "terminal",
                    cause_operation_id=tool_op,
                )
                if is_error else None
            )
            self.collector.emit(
                stage="runtime", operation="runtime.tool.completed",
                phase="failed" if is_error else "completed",
                operation_id=tool_op, parent_operation_id=run_operation,
                outcome="error" if is_error else "ok", payload=payload,
                limitations=event.tool_result.limitations if event.tool_result is not None else (),
                failure=failure,
            )
        elif event.type == "finalizing":
            payload["budget_kind"] = event.budget_kind or "tool_rounds"
            self.collector.emit(
                stage="runtime", operation="runtime.finalizing", phase="started",
                operation_id=f"{run_operation}:finalizing", parent_operation_id=run_operation, payload=payload,
                limitations=("tool_result_budget_exhausted" if event.budget_kind == "tool_result_tokens" else "tool_budget_exhausted",),
            )
        elif event.type in {"completed", "failed", "aborted"}:
            self._map_terminal_event(event, run_operation, payload)

    def _turn_operation_id(self, run_operation: str, event: RuntimeEvent) -> str:
        if event.type == "turn_started" or self._last_turn_operation_id is None:
            round_number = event.tool_round if event.tool_round and event.tool_round > 0 else event.sequence
            self._last_turn_operation_id = f"{run_operation}:turn:{round_number}"
        return self._last_turn_operation_id

    def _map_terminal_event(self, event: RuntimeEvent, run_operation: str, payload: dict[str, object]) -> None:
        if (result := event.result) is None:
            raise RuntimeError("terminal RuntimeEvent is missing RuntimeResult")
        payload.update({
            "termination": result.termination,
            "tool_count": len(result.tool_calls),
            "tool_rounds": result.tool_rounds,
            "usage": None if result.usage is None else dict(result.usage),
        })
        estimates = [c.model_result_estimated_tokens for c in result.tool_calls if c.model_result_estimated_tokens is not None]
        payload["tool_result_estimated_tokens"] = (
            0 if not result.tool_calls else sum(estimates) if len(estimates) == len(result.tool_calls) else "unavailable"
        )
        payload["tool_result_projection_truncated_count"] = sum(1 for c in result.tool_calls if c.model_result_truncated is True)
        for attr in ("omitted_hit_messages", "omitted_context_messages", "projected_messages", "omitted_messages"):
            payload[f"tool_result_projection_{attr}"] = sum(getattr(c, f"model_result_{attr}") or 0 for c in result.tool_calls)
        if budgets := [c.tool_result_budget for c in result.tool_calls if c.tool_result_budget is not None]:
            for field_name in _TERMINAL_BUDGET_FIELDS:
                payload[field_name] = getattr(budgets[0], field_name)
            payload["remaining_run_tool_evidence_budget"] = budgets[-1].remaining_run_tool_evidence_budget_after_call
            payload["tool_result_budget_call_count"] = len(budgets)
        if result.final_answer is not None:
            payload["final_answer"] = result.final_answer
        if result.error is not None:
            payload.update({
                "error_code": result.error.code, "error_category": result.error.category,
                "diagnostic_type": result.error.diagnostic_type, "exception_type": result.error.exception_type,
            })

        if event.type == "completed":
            phase: TracePhase = "completed"
            outcome: TraceOutcome = "ok"
            limitations: tuple[str, ...] = ()
            failure: FailureInfo | None = None
        elif event.type == "aborted" or result.termination == "aborted":
            phase, outcome, limitations = "aborted", "aborted", ()
            failure = FailureInfo(
                result.error.code if result.error is not None else "RUN_ABORTED",
                "runtime", "runtime", "cancellation", "aborted", cause_operation_id=run_operation,
            )
        else:
            is_budget = result.termination == "max_turns_exceeded"
            phase, outcome = "failed", "error"
            limitations = ("budget_exhausted",) if is_budget else ()
            failure = FailureInfo(
                "BUDGET_MAX_TURNS" if is_budget else (result.error.code if result.error else "RUNTIME_ERROR"),
                "runtime", "runtime",
                "budget" if is_budget else (result.error.category or "terminal" if result.error else "terminal"),
                "terminal", cause_operation_id=run_operation,
            )
        self.collector.emit(
            stage="runtime", operation="runtime.run", phase=phase,
            operation_id=run_operation, outcome=outcome, payload=payload,
            limitations=limitations, failure=failure,
        )

    def _map_terminal_result(self, result: RuntimeResult) -> None:
        event_type = {"completed": "completed", "aborted": "aborted", "failed": "failed", "max_turns_exceeded": "failed"}[result.termination]
        event = RuntimeEvent(
            type=cast(Literal["completed", "failed", "aborted"], event_type),
            provider=result.provider, model=result.model, sequence=0, result=result, run_id=result.run_id, usage=result.usage,
        )
        self._map_terminal_event(event, self._run_operation_id, {"runtime_mode": "run_only", "provider": result.provider, "model": result.model})

    def _emit_runtime_exception(self, exc: Exception) -> None:
        self.collector.emit(
            stage="runtime", operation="runtime.run", phase="failed",
            operation_id=self._run_operation_id, outcome="error",
            payload={"exception_type": type(exc).__name__},
            failure=FailureInfo(
                "RUNTIME_EXCEPTION", "runtime", "runtime", "exception", "propagated",
                cause_operation_id=self._run_operation_id, diagnostic_reference=type(exc).__name__,
            ),
        )

    async def complete_text(self, prompt: str) -> str:
        completion = getattr(self.runtime, "complete_text", None)
        if not callable(completion):
            raise RuntimeError("wrapped runtime does not provide complete_text")
        return await completion(prompt)

    async def aclose(self) -> None:
        if callable(close := getattr(self.runtime, "aclose", None)):
            result = close()
            if hasattr(result, "__await__"):
                await result
