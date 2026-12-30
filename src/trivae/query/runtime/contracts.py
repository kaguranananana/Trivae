from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, Mapping, Protocol

from trivae.capabilities.contracts import (
    BEIJING_TIMEZONE,
    CapabilityContractError,
    CapabilityScopeError,
    ExecutionScope,
)
from trivae.capabilities.registry import CapabilityRegistry
from trivae.config.limits import DEFAULT_MAX_TOOL_ROUNDS
from trivae.query.evidence import ToolResultRecord
from trivae.query.evidence.transcript import SeenMessages
from trivae.query.runtime.budget import (
    ToolResultBudgetCall,
    ToolResultBudgetConfig,
    ToolResultBudgetPolicy,
    ToolResultBudgetSnapshot,
    compute_round_search_budget,
)
from trivae.retrieval.discussion import DiscussionSearch
from trivae.sandbox.session import RunSandboxSession
from trivae.sandbox.slice_cache import SandboxSliceCache

SEARCH_TOOL_NAMES = frozenset({"search_messages", "lexical_search", "semantic_search", "hybrid_search"})
CalendarPeriod = Literal["today", "yesterday", "this_week", "last_week"]


class AgentRuntimeContractError(ValueError):
    pass


class ModelBehaviorError(ValueError):
    pass


@dataclass(frozen=True)
class ModelContextMessage:
    role: Literal["user", "assistant"]
    content: str

    def __post_init__(self) -> None:
        if self.role not in ("user", "assistant"):
            raise AgentRuntimeContractError("model context role must be user or assistant")
        if not isinstance(self.content, str) or not self.content.strip():
            raise AgentRuntimeContractError("model context content must be a non-empty string")
        object.__setattr__(self, "content", self.content.strip())


@dataclass(frozen=True)
class AgentRunRequest:
    query: str
    scope: ExecutionScope
    available_capabilities: tuple[str, ...] = ("search_messages",)
    model_context: tuple[ModelContextMessage, ...] = ()
    request_id: str | None = None
    trace_context: object | None = None
    context_window_limit: int | None = None
    evaluation_time: datetime | None = None
    message_locators: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.query, str) or not self.query.strip():
            raise AgentRuntimeContractError("query must be a non-empty string")
        object.__setattr__(self, "query", self.query.strip())
        if self.evaluation_time is not None and (
            not isinstance(self.evaluation_time, datetime) or self.evaluation_time.utcoffset() is None
        ):
            raise AgentRuntimeContractError("evaluation_time must include a timezone")
        if not isinstance(self.scope, ExecutionScope):
            raise AgentRuntimeContractError("scope must be an ExecutionScope")
        if self.context_window_limit is not None and (
            isinstance(self.context_window_limit, bool)
            or not isinstance(self.context_window_limit, int)
            or self.context_window_limit < 0
        ):
            raise AgentRuntimeContractError(
                "context_window_limit must be a non-negative integer or null"
            )
        if not isinstance(self.available_capabilities, tuple):
            raise AgentRuntimeContractError("available_capabilities must be a tuple")
        if any(not isinstance(name, str) or not name for name in self.available_capabilities):
            raise AgentRuntimeContractError("available_capabilities must contain non-empty names")
        if len(set(self.available_capabilities)) != len(self.available_capabilities):
            raise AgentRuntimeContractError("available_capabilities must not contain duplicates")
        if not isinstance(self.model_context, tuple):
            raise AgentRuntimeContractError("model_context must be a tuple")
        if any(not isinstance(message, ModelContextMessage) for message in self.model_context):
            raise AgentRuntimeContractError("model_context must contain ModelContextMessage values")
        if self.request_id is not None:
            if not isinstance(self.request_id, str) or not self.request_id.strip():
                raise AgentRuntimeContractError("request_id must be a non-empty string when provided")
            object.__setattr__(self, "request_id", self.request_id.strip())


@dataclass(frozen=True)
class RuntimeToolCall:
    name: str
    status: Literal["ok", "partial", "error", "failed"]
    error_code: str | None = None
    tool_call_id: str | None = None
    round: int | None = None
    tool_result_id: str | None = None
    model_result_estimated_tokens: int | None = None
    model_result_truncated: bool | None = None
    model_result_omitted_hit_messages: int | None = None
    model_result_omitted_context_messages: int | None = None
    tool_result_budget: ToolResultBudgetSnapshot | None = None
    model_result_projected_messages: int | None = None
    model_result_omitted_messages: int | None = None

    @property
    def tool_round(self) -> int | None:
        return self.round


@dataclass
class RuntimeContext:
    scope: ExecutionScope
    capability_registry: CapabilityRegistry
    available_capabilities: tuple[str, ...]
    tool_calls: list[RuntimeToolCall] = field(default_factory=list)
    tool_rounds: int = 0
    max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS
    aborted: bool = False
    abort_event: object | None = None
    current_tool_round: int = 1
    run_id: str = "run-unknown"
    tool_identity_prefix: str | None = None
    tool_results: list[ToolResultRecord] = field(default_factory=list)
    current_tool_call_id: str | None = None
    trace_context: object | None = None
    context_window_limit: int | None = None
    tool_result_budget_policy: ToolResultBudgetPolicy = field(
        default_factory=lambda: ToolResultBudgetConfig().new_policy()
    )
    _provider_tool_call_ids: dict[str, str] = field(default_factory=dict, repr=False)
    _next_tool_call_number: int = field(default=0, repr=False)
    budget_stop_reservations: dict[str, ToolResultBudgetCall] = field(default_factory=dict, repr=False)
    pending_search_calls: set[str] = field(default_factory=set, repr=False)
    round_search_budget_remaining: int | None = field(default=None, repr=False)
    tool_result_budget_exhausted: bool = False
    seen_projected_messages: SeenMessages = field(default_factory=dict, repr=False)
    tool_execution_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    sandbox_slice_cache: SandboxSliceCache = field(default_factory=SandboxSliceCache, repr=False)
    sandbox_session: RunSandboxSession = field(default_factory=RunSandboxSession, repr=False)

    message_locators: dict[str, str] = field(default_factory=dict, repr=False)
    question: str = ""
    query_time: datetime = field(default_factory=lambda: datetime.now(BEIJING_TIMEZONE))
    supplemental_keywords: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def cleanup(self) -> None:
        self.sandbox_slice_cache.close()

    async def acleanup(self) -> None:
        try:
            await self.sandbox_session.aclose()
        finally:
            self.sandbox_slice_cache.close()

    def configure_round_search_budget(
        self, search_calls: list[tuple[str, int]], *, all_search_calls: bool,
    ) -> None:
        self.pending_search_calls.clear()
        self.round_search_budget_remaining = None
        remaining = self.tool_result_budget_policy.remaining_run_tool_evidence_budget
        if not search_calls or remaining is None:
            return
        if self.tool_rounds + 1 >= self.max_tool_rounds:
            if len(search_calls) > 1 and all_search_calls:
                self.pending_search_calls.update(call_id for call_id, _ in search_calls)
            return
        self.pending_search_calls.update(call_id for call_id, _ in search_calls)
        self.round_search_budget_remaining = compute_round_search_budget(
            remaining=remaining,
            minimum_total=sum(minimum for _, minimum in search_calls),
            tool_rounds=self.tool_rounds,
            max_tool_rounds=self.max_tool_rounds,
        )

    def search_call_budget_limit(self, tool_call_id: str, minimum: int) -> int | None:
        remaining = self.tool_result_budget_policy.remaining_run_tool_evidence_budget
        if tool_call_id not in self.pending_search_calls or remaining is None:
            return None
        if self.round_search_budget_remaining is None:
            return max(1, remaining // len(self.pending_search_calls))
        pool = min(remaining, self.round_search_budget_remaining)
        return max(1, min(remaining, max(minimum, pool // len(self.pending_search_calls))))

    def consume_search_call_budget(self, tool_call_id: str, estimated_tokens: int) -> None:
        if tool_call_id not in self.pending_search_calls:
            return
        self.pending_search_calls.discard(tool_call_id)
        if self.round_search_budget_remaining is not None:
            self.round_search_budget_remaining = max(0, self.round_search_budget_remaining - estimated_tokens)

    def discussion_options(
        self, call_id: str | None, before: int | None, after: int | None,
    ) -> DiscussionSearch:
        extras = self.supplemental_keywords.get(call_id, ()) if call_id else ()
        return DiscussionSearch(extras, compact_neighbors=before is None and after is None)

    def time_bounds(
        self, calendar: CalendarPeriod | None, start: int | None, end: int | None,
    ) -> tuple[int | None, int | None]:
        if calendar is None:
            return start, end
        if start is not None or end is not None:
            raise CapabilityContractError("calendar cannot be combined with timestamps")
        now = self.query_time.astimezone(BEIJING_TIMEZONE)
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        monday = today - timedelta(days=today.weekday())
        if calendar == "yesterday":
            begin, stop = today - timedelta(days=1), today
        elif calendar == "last_week":
            begin, stop = monday - timedelta(weeks=1), monday
        elif calendar in ("today", "this_week"):
            begin = today if calendar == "today" else monday
            stop = now + timedelta(milliseconds=1)
        else:
            raise CapabilityContractError("unknown calendar period")
        lower, upper = int(begin.timestamp() * 1000), int(stop.timestamp() * 1000)
        if self.scope.start_timestamp is not None:
            lower = max(lower, self.scope.start_timestamp)
        if self.scope.end_timestamp is not None:
            upper = min(upper, self.scope.end_timestamp)
        if lower >= upper:
            raise CapabilityScopeError("calendar period is outside trusted scope")
        return lower, upper

    def resolve_tool_call_id(self, provider_tool_call_id: str | None) -> str:
        if provider_tool_call_id is None and self.current_tool_call_id is not None:
            return self.current_tool_call_id
        if provider_tool_call_id is not None:
            existing = self._provider_tool_call_ids.get(provider_tool_call_id)
            if existing is not None:
                self.current_tool_call_id = existing
                return existing
        self._next_tool_call_number += 1
        identity_prefix = self.tool_identity_prefix or self.run_id
        local_id = f"{identity_prefix}/tool-call/{self._next_tool_call_number}"
        if provider_tool_call_id is not None:
            self._provider_tool_call_ids[provider_tool_call_id] = local_id
        self.current_tool_call_id = local_id
        return local_id

    def allocate_tool_call_id(self, provider_tool_call_id: str | None) -> str:
        if provider_tool_call_id is not None:
            return self.resolve_tool_call_id(provider_tool_call_id)
        self._next_tool_call_number += 1
        identity_prefix = self.tool_identity_prefix or self.run_id
        local_id = f"{identity_prefix}/tool-call/{self._next_tool_call_number}"
        self.current_tool_call_id = local_id
        return local_id

    def resolve_context_message_id(self, *, source_id: str | None, message_id: str | None) -> str:
        if (source_id is None) == (message_id is None):
            raise CapabilityContractError("provide exactly one of source_id or message_id")
        if message_id is None:
            assert source_id is not None
            return self.resolve_message_source_handle(source_id)
        locator = message_id.strip()
        if re.fullmatch(r"[ms][0-9]+-[0-9]+", locator):
            return self.resolve_message_source_handle(locator)
        if re.fullmatch(r"previous-[0-9]+", locator):
            if locator not in self.message_locators:
                raise CapabilityContractError("previous message is unavailable for this turn")
            return self.message_locators[locator]
        return locator

    def resolve_message_source_handle(self, source_id: str) -> str:
        matches: list[str] = []
        for record in self.tool_results:
            resolved = record.resolve_source_handle(source_id)
            if resolved is None:
                continue
            if resolved[0] != "message":
                raise CapabilityContractError("source handle does not identify a message")
            message = getattr(resolved[1], "message", None)
            internal_message_id = getattr(message, "internal_message_id", None)
            if not isinstance(internal_message_id, str) or not internal_message_id:
                raise AgentRuntimeContractError("source handle resolved to an invalid message projection")
            matches.append(internal_message_id)
        if not matches:
            raise CapabilityContractError("source handle does not identify a current message")
        if len(matches) > 1:
            raise AgentRuntimeContractError("source handle identifies multiple current messages")
        return matches[0]


@dataclass(frozen=True)
class RuntimeErrorInfo:
    code: str
    message: str
    stage: str = "runtime"
    category: str | None = None
    diagnostic_type: str | None = None
    exception_type: str | None = None


@dataclass(frozen=True)
class RuntimeResult:
    final_answer: str | None
    provider: str
    model: str
    termination: Literal["completed", "max_turns_exceeded", "failed", "aborted"]
    tool_calls: tuple[RuntimeToolCall, ...]
    error: RuntimeErrorInfo | None = None
    usage: Mapping[str, int | float] | None = None
    tool_rounds: int = 0
    run_id: str | None = None
    tool_results: tuple[ToolResultRecord, ...] = ()

    @property
    def answer(self) -> str | None:
        return self.final_answer

    @property
    def tool_count(self) -> int:
        return len(self.tool_calls)


@dataclass(frozen=True)
class RuntimeEvent:
    type: Literal[
        "run_started",
        "turn_started",
        "thinking_delta",
        "thinking_completed",
        "content_delta",
        "tool_started",
        "tool_completed",
        "model_output",
        "turn_completed",
        "usage_update",
        "finalizing",
        "completed",
        "failed",
        "aborted",
    ]
    provider: str
    model: str
    sequence: int
    text: str | None = None
    thinking_visibility: Literal["public_summary", "provider_reasoning"] = "public_summary"
    tool_call: RuntimeToolCall | None = None
    tool_name: str | None = None
    tool_call_id: str | None = None
    tool_result: ToolResultRecord | None = None
    result: RuntimeResult | None = None
    tool_round: int | None = None
    usage: Mapping[str, int | float] | None = None
    run_id: str | None = None
    model_visible_context: tuple[Mapping[str, object], ...] | None = None
    observable_output: tuple[Mapping[str, object], ...] | None = None
    provider_observation: Mapping[str, object] | None = None
    budget_kind: Literal["tool_rounds", "tool_result_tokens"] | None = None


class AgentRuntime(Protocol):
    async def run(self, request: AgentRunRequest) -> RuntimeResult:
        ...
