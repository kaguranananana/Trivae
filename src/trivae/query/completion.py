from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

QUOTA_TERMINAL_ERROR_CODES = frozenset({
    "quota_exceeded",
    "insufficient_quota",
    "usage_limit_reached",
    "insufficient_balance_error",
    "billing_not_active",
})


def abort_is_set(abort_event: object | None) -> bool:
    if abort_event is None:
        return False
    is_set = getattr(abort_event, "is_set", None)
    if not callable(is_set):
        raise TypeError("abort_event must provide is_set() and wait()")
    return bool(is_set())


@dataclass(frozen=True)
class CompletionObservation:
    provider: str | None = None
    model: str | None = None
    request: dict[str, object] = field(default_factory=dict)
    latency_ms: float | None = None
    finish_reason: str | None = None
    usage: dict[str, int | float] | None = None
    response_content: str | None = None
    transport: dict[str, object] | None = None


class CompletionProviderError(RuntimeError):
    def __init__(
        self,
        message: str,
        observation: CompletionObservation | None = None,
        *,
        stops_inference: bool = False,
    ) -> None:
        super().__init__(message)
        self.completion_observation = observation
        self.stops_inference = stops_inference
        self.origin_stage: Literal["router", "planner", "answer"] | None = None


@dataclass(frozen=True)
class CompletionResult:
    content: str | None
    observation: CompletionObservation | None = None


CompletionCallbackResult = str | CompletionResult
CompletionCallback = Callable[[str], CompletionCallbackResult | Awaitable[CompletionCallbackResult]]


async def invoke_completion(callback: CompletionCallback, prompt: str) -> CompletionResult:
    value: Any = callback(prompt)
    if inspect.isawaitable(value):
        value = await value
    if isinstance(value, CompletionResult):
        return value
    if isinstance(value, str):
        return CompletionResult(value)
    raise ValueError("completion callback must return text or CompletionResult")


async def complete_text(callback: CompletionCallback, prompt: str) -> str:
    result = await invoke_completion(callback, prompt)
    if not isinstance(result.content, str) or not result.content.strip():
        raise ValueError("completion callback must return non-empty text")
    return result.content.strip()
