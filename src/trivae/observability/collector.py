from __future__ import annotations

import logging
import re
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any

from trivae.observability.contracts import (
    FailureInfo,
    NormalizedQueryEvent,
    TraceContractError,
    TraceOutcome,
    TracePhase,
    TraceProfile,
    TraceStage,
    TraceStore,
)
from trivae.observability.runtime_adapter import TraceableAgentRuntime

_SECRET_FRAGMENTS = (
    "api_key", "access_token", "client_secret", "authorization", "bearer",
    "password", "private_key", "deepseek_api", "openai_api", "dotenv_secret",
)
_FORBIDDEN_CONTEXT_KEYS = frozenset({"chain_of_thought", "cot", "hidden_reasoning", "reasoning_content"})


class TraceCaptureError(ValueError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class CapturePolicy:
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
    collector: TraceCollector
    operation_id: str
    parent_operation_id: str | None = None

    def child(self, operation_id: str) -> TraceOperationContext:
        return TraceOperationContext(self.collector, operation_id, self.operation_id)

    def emit(self, **kwargs: Any) -> NormalizedQueryEvent | None:
        kwargs.setdefault("operation_id", self.operation_id)
        kwargs.setdefault("parent_operation_id", self.parent_operation_id)
        return self.collector.emit(**kwargs)


__all__ = ["CapturePolicy", "TraceCollector", "TraceOperationContext", "TraceableAgentRuntime"]
