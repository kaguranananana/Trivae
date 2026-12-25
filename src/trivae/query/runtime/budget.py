from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from trivae.config.limits import (
    DEFAULT_PER_CALL_TOOL_RESULT_CAP,
    DEFAULT_PER_CALL_TOOL_RESULT_PERCENT,
    DEFAULT_RUN_TOOL_EVIDENCE_CAP,
    DEFAULT_RUN_TOOL_EVIDENCE_PERCENT,
    DEFAULT_TOOL_RESULT_TOKEN_BUDGET,
    ToolResultBudgetMode,
)
from trivae.config.model_capabilities import ContextWindowSource

BudgetResolution = Literal["fixed_compatibility", "dynamic_configured", "dynamic_fallback"]


class ToolResultBudgetError(ValueError):
    pass


class ToolResultBudgetExhausted(ToolResultBudgetError):
    pass


@dataclass(frozen=True)
class ToolResultBudgetConfig:
    mode: ToolResultBudgetMode = "dynamic"
    context_window_tokens: int | None = None
    context_window_source: ContextWindowSource | None = None
    per_call_tool_result_percent: int = DEFAULT_PER_CALL_TOOL_RESULT_PERCENT
    per_call_tool_result_cap: int = DEFAULT_PER_CALL_TOOL_RESULT_CAP
    run_tool_evidence_percent: int = DEFAULT_RUN_TOOL_EVIDENCE_PERCENT
    run_tool_evidence_cap: int = DEFAULT_RUN_TOOL_EVIDENCE_CAP
    run_tool_evidence_budget_override: int | None = None
    fallback_per_call_budget: int = DEFAULT_TOOL_RESULT_TOKEN_BUDGET
    fallback_run_tool_evidence_budget: int = DEFAULT_TOOL_RESULT_TOKEN_BUDGET

    def __post_init__(self) -> None:
        if self.mode not in {"fixed", "dynamic"}:
            raise ToolResultBudgetError(f"unsupported tool result budget mode: {self.mode!r}")
        if self.context_window_tokens is not None:
            _require_positive_integer(self.context_window_tokens, "context_window_tokens")
        _require_percentage(self.per_call_tool_result_percent, "per_call_tool_result_percent")
        _require_positive_integer(self.per_call_tool_result_cap, "per_call_tool_result_cap")
        _require_percentage(self.run_tool_evidence_percent, "run_tool_evidence_percent")
        _require_positive_integer(self.run_tool_evidence_cap, "run_tool_evidence_cap")
        if self.run_tool_evidence_budget_override is not None:
            _require_positive_integer(
                self.run_tool_evidence_budget_override,
                "run_tool_evidence_budget_override",
            )
        _require_positive_integer(self.fallback_per_call_budget, "fallback_per_call_budget")
        _require_positive_integer(
            self.fallback_run_tool_evidence_budget,
            "fallback_run_tool_evidence_budget",
        )

        source = self.context_window_source
        if source is None:
            source = (
                "not_used"
                if self.mode == "fixed"
                else "explicit_config"
                if self.context_window_tokens is not None
                else "fallback"
            )
            object.__setattr__(self, "context_window_source", source)
        if source not in {"explicit_config", "verified_model_registry", "fallback", "not_used"}:
            raise ToolResultBudgetError(f"unsupported context window source: {source!r}")
        if self.mode == "fixed":
            if source != "not_used" or self.context_window_tokens is not None:
                raise ToolResultBudgetError("fixed budget must not consume a context window")
            if self.run_tool_evidence_budget_override is not None:
                raise ToolResultBudgetError("fixed budget must not configure a run evidence pool")
        else:
            if source in {"explicit_config", "verified_model_registry"} and self.context_window_tokens is None:
                raise ToolResultBudgetError(f"{source} requires context_window_tokens")
            if source in {"fallback", "not_used"} and self.context_window_tokens is not None:
                raise ToolResultBudgetError(f"{source} cannot carry context_window_tokens")
            if self.context_window_tokens is None and self.run_tool_evidence_budget_override is not None:
                raise ToolResultBudgetError(
                    "run_tool_evidence_budget requires a resolved context window"
                )
            resolved_run_budget = self.run_tool_evidence_budget
            if resolved_run_budget is None or resolved_run_budget <= 0:
                raise ToolResultBudgetError("dynamic context window produces no positive run evidence budget")
            if self.per_call_ceiling <= 0:
                raise ToolResultBudgetError("dynamic context window produces no positive per-call budget")

    @property
    def budget_resolution(self) -> BudgetResolution:
        if self.mode == "fixed":
            return "fixed_compatibility"
        return "dynamic_configured" if self.context_window_tokens is not None else "dynamic_fallback"

    @property
    def run_tool_evidence_budget(self) -> int | None:
        if self.mode == "fixed":
            return None
        if self.context_window_tokens is None:
            return self.fallback_run_tool_evidence_budget
        if self.run_tool_evidence_budget_override is not None:
            return self.run_tool_evidence_budget_override
        calculated = (self.context_window_tokens * self.run_tool_evidence_percent) // 100
        return min(calculated, self.run_tool_evidence_cap)

    @property
    def per_call_ceiling(self) -> int:
        if self.mode == "fixed" or self.context_window_tokens is None:
            return self.fallback_per_call_budget
        calculated = (self.context_window_tokens * self.per_call_tool_result_percent) // 100
        return min(calculated, self.per_call_tool_result_cap)

    def new_policy(self) -> ToolResultBudgetPolicy:
        return ToolResultBudgetPolicy(self)


@dataclass(frozen=True)
class ToolResultBudgetCall:
    reservation_id: int
    remaining_run_tool_evidence_budget_before: int | None
    effective_per_call_budget: int


@dataclass(frozen=True)
class ToolResultBudgetSnapshot:
    budget_mode: ToolResultBudgetMode
    context_window_tokens: int | None
    context_window_source: ContextWindowSource
    per_call_tool_result_percent: int
    per_call_tool_result_cap: int
    run_tool_evidence_percent: int
    run_tool_evidence_cap: int
    run_tool_evidence_budget: int | None
    per_call_tool_result_ceiling: int
    remaining_run_tool_evidence_budget_before_call: int | None
    effective_per_call_tool_result_budget: int
    projected_tool_result_tokens: int
    remaining_run_tool_evidence_budget_after_call: int | None
    truncated: bool
    omitted_context_messages: int
    omitted_hit_messages: int
    budget_resolution: BudgetResolution

    def to_dict(self) -> dict[str, object]:
        return {
            "budget_mode": self.budget_mode,
            "context_window_tokens": self.context_window_tokens,
            "context_window_source": self.context_window_source,
            "per_call_tool_result_percent": self.per_call_tool_result_percent,
            "per_call_tool_result_cap": self.per_call_tool_result_cap,
            "run_tool_evidence_percent": self.run_tool_evidence_percent,
            "run_tool_evidence_cap": self.run_tool_evidence_cap,
            "run_tool_evidence_budget": self.run_tool_evidence_budget,
            "per_call_tool_result_ceiling": self.per_call_tool_result_ceiling,
            "remaining_run_tool_evidence_budget_before_call": self.remaining_run_tool_evidence_budget_before_call,
            "effective_per_call_tool_result_budget": self.effective_per_call_tool_result_budget,
            "projected_tool_result_tokens": self.projected_tool_result_tokens,
            "remaining_run_tool_evidence_budget_after_call": self.remaining_run_tool_evidence_budget_after_call,
            "truncated": self.truncated,
            "omitted_context_messages": self.omitted_context_messages,
            "omitted_hit_messages": self.omitted_hit_messages,
            "budget_resolution": self.budget_resolution,
        }


@dataclass
class ToolResultBudgetPolicy:
    config: ToolResultBudgetConfig
    _remaining: int | None = field(init=False)
    _next_reservation_id: int = field(default=0, init=False)
    _reservations: dict[int, ToolResultBudgetCall] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        self._remaining = self.config.run_tool_evidence_budget

    @property
    def remaining_run_tool_evidence_budget(self) -> int | None:
        return self._remaining

    def begin_call(
        self, *, minimum_budget: int = 1, maximum_budget: int | None = None,
    ) -> ToolResultBudgetCall:
        _require_positive_integer(minimum_budget, "minimum_budget")
        ceiling = self.config.per_call_ceiling
        if maximum_budget is not None:
            _require_positive_integer(maximum_budget, "maximum_budget")
            ceiling = min(ceiling, maximum_budget)
        available = ceiling if self._remaining is None else min(ceiling, self._remaining)
        if available < minimum_budget:
            raise ToolResultBudgetExhausted(
                f"Tool Result requires at least {minimum_budget} tokens; available {available}"
            )
        self._next_reservation_id += 1
        reservation_id = self._next_reservation_id
        remaining_before = self._remaining
        if self._remaining is None:
            effective_budget = ceiling
        else:
            if self._remaining <= 0:
                raise ToolResultBudgetExhausted(
                    "dynamic Tool Result run evidence budget is exhausted before the next tool call"
                )
            effective_budget = min(ceiling, self._remaining)
            self._remaining -= effective_budget
        reservation = ToolResultBudgetCall(
            reservation_id=reservation_id,
            remaining_run_tool_evidence_budget_before=remaining_before,
            effective_per_call_budget=effective_budget,
        )
        self._reservations[reservation_id] = reservation
        return reservation

    def cancel_call(self, reservation: ToolResultBudgetCall) -> None:
        if self._reservations.get(reservation.reservation_id) != reservation:
            raise ToolResultBudgetError("Tool Result budget reservation is unknown or already completed")
        self._reservations.pop(reservation.reservation_id)
        if self._remaining is not None:
            self._remaining += reservation.effective_per_call_budget

    def complete_call(
        self,
        reservation: ToolResultBudgetCall,
        *,
        projected_tool_result_tokens: int,
        truncated: bool,
        omitted_context_messages: int,
        omitted_hit_messages: int,
    ) -> ToolResultBudgetSnapshot:
        stored = self._reservations.get(reservation.reservation_id)
        if stored != reservation:
            raise ToolResultBudgetError("Tool Result budget reservation is unknown or already completed")
        _require_non_negative_integer(projected_tool_result_tokens, "projected_tool_result_tokens")
        _require_non_negative_integer(omitted_context_messages, "omitted_context_messages")
        _require_non_negative_integer(omitted_hit_messages, "omitted_hit_messages")
        if not isinstance(truncated, bool):
            raise ToolResultBudgetError("truncated must be a boolean")
        if projected_tool_result_tokens > reservation.effective_per_call_budget:
            raise ToolResultBudgetError("projected Tool Result exceeds its effective per-call budget")

        self._reservations.pop(reservation.reservation_id)
        remaining_after = self._remaining
        if self._remaining is not None:
            self._remaining += reservation.effective_per_call_budget - projected_tool_result_tokens
            remaining_after = self._remaining
        return ToolResultBudgetSnapshot(
            budget_mode=self.config.mode,
            context_window_tokens=self.config.context_window_tokens,
            context_window_source=self.config.context_window_source or "fallback",
            per_call_tool_result_percent=self.config.per_call_tool_result_percent,
            per_call_tool_result_cap=self.config.per_call_tool_result_cap,
            run_tool_evidence_percent=self.config.run_tool_evidence_percent,
            run_tool_evidence_cap=self.config.run_tool_evidence_cap,
            run_tool_evidence_budget=self.config.run_tool_evidence_budget,
            per_call_tool_result_ceiling=self.config.per_call_ceiling,
            remaining_run_tool_evidence_budget_before_call=(
                reservation.remaining_run_tool_evidence_budget_before
            ),
            effective_per_call_tool_result_budget=reservation.effective_per_call_budget,
            projected_tool_result_tokens=projected_tool_result_tokens,
            remaining_run_tool_evidence_budget_after_call=remaining_after,
            truncated=truncated,
            omitted_context_messages=omitted_context_messages,
            omitted_hit_messages=omitted_hit_messages,
            budget_resolution=self.config.budget_resolution,
        )


def compute_round_search_budget(
    *,
    remaining: int,
    minimum_total: int,
    tool_rounds: int,
    max_tool_rounds: int,
) -> int:
    if tool_rounds + 1 >= max_tool_rounds:
        return remaining
    return min(remaining, max(minimum_total, (remaining * 60) // 100))


def _require_percentage(value: object, field_name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100:
        raise ToolResultBudgetError(f"{field_name} must be an integer from 1 to 100")


def _require_positive_integer(value: object, field_name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ToolResultBudgetError(f"{field_name} must be a positive integer")


def _require_non_negative_integer(value: object, field_name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ToolResultBudgetError(f"{field_name} must be a non-negative integer")
