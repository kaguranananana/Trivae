from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from agents import RunHooks
from agents.exceptions import ModelBehaviorError

from trivae.query.evidence import ToolResultRecord
from trivae.query.runtime.contracts import (
    RuntimeContext,
    RuntimeErrorInfo,
    RuntimeEvent,
    RuntimeResult,
    RuntimeToolCall,
)
from trivae.query.runtime.provider_models import (
    _provider_response_observation,
)
from trivae.query.runtime.runtime_projection import (
    _MODEL_ACTION_ITEM_TYPES,
    _item_type,
    _project_model_item,
    _project_model_output,
    _project_usage_mapping,
    _public_value,
)
from trivae.query.runtime.tool_execution import minimum_budget_stop_tokens
from trivae.retrieval.discussion import discussion_keywords


def _supplemental_keywords(question: str, output: tuple[dict[str, object], ...]) -> dict[str, tuple[str, ...]]:
    searches = []
    covered: dict[str, set[str]] = {}
    for item in output:
        name, call_id = item.get("name"), item.get("call_id")
        if name not in ("lexical_search", "hybrid_search", "search_messages") or not isinstance(call_id, str):
            continue
        args = item.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                continue
        if not isinstance(args, dict):
            continue
        keyword = args.get("keyword")
        if keyword is None and name == "hybrid_search":
            keyword = args.get("query")
        if not isinstance(keyword, str) or not keyword.strip():
            continue
        if not args.get("discussion", name in ("lexical_search", "hybrid_search")):
            continue
        options = {k: v for k, v in args.items() if k != "keyword"}
        scope = json.dumps([name, options], sort_keys=True)
        covered.setdefault(scope, set()).add(keyword.strip().casefold())
        compact = args.get("context_before") is None and args.get("context_after") is None
        searches.append((call_id, scope, keyword, compact))
    plan = {}
    for call_id, scope, keyword, compact in searches:
        candidates = discussion_keywords(question, keyword, allow_split=compact)
        extra = tuple(word for word in candidates if word.casefold() not in covered[scope])
        covered[scope].update(word.casefold() for word in extra)
        plan[call_id] = extra
    return plan


RuntimeEventType = Literal[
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


@dataclass
class _PendingEvent:
    type: RuntimeEventType
    text: str | None = None
    tool_call: RuntimeToolCall | None = None
    tool_name: str | None = None
    tool_call_id: str | None = None
    tool_result: ToolResultRecord | None = None
    tool_round: int | None = None
    usage: dict[str, int | float] | None = None
    budget_kind: Literal["tool_rounds", "tool_result_tokens"] | None = None
    model_visible_context: tuple[dict[str, object], ...] | None = None
    observable_output: tuple[dict[str, object], ...] | None = None
    provider_observation: Mapping[str, object] | None = None


@dataclass
class _RunState:
    provider: str
    model: str
    run_id: str = field(default_factory=lambda: f"run-{uuid.uuid4().hex}")
    pending: list[_PendingEvent] = field(default_factory=list)
    sequence: int = 0
    turn: int = 0
    expected_tool_results: int = 0
    completed_tool_results: int = 0
    tool_rounds: int = 0
    response_usage: list[dict[str, int | float] | None] = field(default_factory=list)
    finalizing: bool = False
    aborted: bool = False
    settled: bool = False
    thinking_active: bool = False
    provider_transport_observations: list[dict[str, object]] = field(default_factory=list)

    def make_event(
        self,
        event_type: RuntimeEventType,
        *,
        text: str | None = None,
        thinking_visibility: Literal["public_summary", "provider_reasoning"] = "public_summary",
        tool_call: RuntimeToolCall | None = None,
        tool_name: str | None = None,
        tool_call_id: str | None = None,
        tool_result: ToolResultRecord | None = None,
        result: RuntimeResult | None = None,
        tool_round: int | None = None,
        usage: dict[str, int | float] | None = None,
        model_visible_context: tuple[dict[str, object], ...] | None = None,
        observable_output: tuple[dict[str, object], ...] | None = None,
        provider_observation: Mapping[str, object] | None = None,
        budget_kind: Literal["tool_rounds", "tool_result_tokens"] | None = None,
    ) -> RuntimeEvent:
        if (
            provider_observation is None
            and self.provider_transport_observations
            and event_type in {"failed", "aborted", "completed"}
        ):
            provider_observation = {"transport_attempts": [dict(item) for item in self.provider_transport_observations]}
            self.provider_transport_observations.clear()
        self.sequence += 1
        return RuntimeEvent(
            type=event_type, provider=self.provider, model=self.model, sequence=self.sequence,
            text=text, thinking_visibility=thinking_visibility, tool_call=tool_call, tool_name=tool_name,
            tool_call_id=tool_call_id, tool_result=tool_result, result=result, tool_round=tool_round,
            usage=usage, run_id=self.run_id, model_visible_context=model_visible_context,
            observable_output=observable_output, provider_observation=provider_observation, budget_kind=budget_kind,
        )

    def flush_pending(self, *, skip_aborted_terminal: bool = False) -> list[RuntimeEvent]:
        pending, self.pending = self.pending, []
        events: list[RuntimeEvent] = []
        for item in pending:
            if skip_aborted_terminal and self.aborted and item.type in {"finalizing", "turn_completed"}:
                continue
            if self.thinking_active and item.type != "usage_update":
                events.append(self.make_event("thinking_completed"))
                self.thinking_active = False
            events.append(self.make_event(
                item.type, text=item.text, tool_call=item.tool_call, tool_name=item.tool_name,
                tool_call_id=item.tool_call_id, tool_result=item.tool_result, tool_round=item.tool_round,
                usage=item.usage, budget_kind=item.budget_kind, model_visible_context=item.model_visible_context,
                observable_output=item.observable_output, provider_observation=item.provider_observation,
            ))
        return events

    def terminal_result(
        self,
        context: RuntimeContext | None,
        *,
        code: str,
        message: str,
        termination: Literal["failed", "max_turns_exceeded", "aborted"] = "failed",
        category: str | None = None,
        diagnostic_type: str | None = None,
        exception_type: str | None = None,
        usage: dict[str, int | float] | None = None,
    ) -> RuntimeResult:
        if termination != "aborted":
            self.settled = True
        return RuntimeResult(
            final_answer=None, provider=self.provider, model=self.model, termination=termination,
            tool_calls=tuple(context.tool_calls) if context is not None else (),
            error=RuntimeErrorInfo(
                code=code, message=message, category=category,
                diagnostic_type=diagnostic_type, exception_type=exception_type,
            ),
            usage=usage, tool_rounds=self.tool_rounds,
            run_id=self.run_id if termination == "aborted" else (context.run_id if context is not None else None),
            tool_results=tuple(context.tool_results) if context is not None else (),
        )

    def aborted_result(self, context: RuntimeContext | None) -> RuntimeResult:
        return self.terminal_result(
            context, code="RUN_ABORTED", message="agent run was cancelled",
            termination="aborted", category="cancellation", diagnostic_type="abort_event",
        )


def extract_stream_delta(event: Any) -> tuple[Literal["thinking_summary", "reasoning_text", "content"], str] | None:
    data = getattr(event, "data", None)
    delta_map: dict[str, Literal["thinking_summary", "reasoning_text", "content"]] = {
        "response.output_text.delta": "content",
        "response.reasoning_summary_text.delta": "thinking_summary",
        "response.reasoning_text.delta": "reasoning_text",
    }
    delta_type = delta_map.get(getattr(data, "type", ""))
    delta = getattr(data, "delta", None)
    return (delta_type, delta) if delta_type is not None and isinstance(delta, str) and delta else None


def is_thinking_done(event: Any) -> bool:
    return getattr(getattr(event, "data", None), "type", None) == "response.reasoning_summary_text.done"


class _RuntimeHooks(RunHooks[RuntimeContext]):
    def __init__(self, state: _RunState, max_tool_rounds: int) -> None:
        super().__init__()
        self._state = state
        self._max_tool_rounds = max_tool_rounds

    async def on_llm_start(
        self,
        context: Any,
        agent: Any,
        system_prompt: str | None,
        input_items: list[Any],
    ) -> None:
        self._state.turn += 1
        self._state.response_usage.append(None)
        self._state.expected_tool_results = 0
        self._state.completed_tool_results = 0
        runtime_context = getattr(context, "context", None)
        if isinstance(runtime_context, RuntimeContext):
            runtime_context.current_tool_round = self._state.tool_rounds + 1
            runtime_context.current_tool_call_id = None
        if self._state.finalizing:
            self._disable_tools(agent)
        self._state.pending.append(
            _PendingEvent(
                "turn_started",
                tool_round=self._state.tool_rounds + 1,
                model_visible_context=self._project_model_visible_context(system_prompt, input_items),
            )
        )

    @staticmethod
    def _project_model_visible_context(
        system_prompt: str | None,
        input_items: list[Any],
    ) -> tuple[dict[str, object], ...] | None:
        projected: list[dict[str, object]] = []
        if isinstance(system_prompt, str) and system_prompt:
            projected.append({"role": "system", "content": system_prompt})
        for item in input_items:
            item_projection = _project_model_item(item)
            if item_projection is not None:
                projected.append(item_projection)
        return tuple(projected) if projected else None

    async def on_llm_end(self, context: Any, agent: Any, response: Any) -> None:
        output = getattr(response, "output", ())
        usage = self._project_model_usage(response)
        self._state.response_usage[-1] = usage
        function_call_count = sum(1 for item in output if _item_type(item) in _MODEL_ACTION_ITEM_TYPES)
        observable_output = _project_model_output(output)
        provider_observation = _provider_response_observation(response)
        if self._state.provider_transport_observations:
            provider_observation["transport_attempts"] = [
                dict(item) for item in self._state.provider_transport_observations
            ]
            self._state.provider_transport_observations.clear()
        if observable_output is not None or provider_observation is not None:
            self._state.pending.append(
                _PendingEvent(
                    "model_output",
                    tool_round=self._state.tool_rounds + 1,
                    observable_output=observable_output,
                    provider_observation=provider_observation,
                )
            )
        if usage is not None:
            self._state.pending.append(_PendingEvent("usage_update", usage=usage))
        if self._state.finalizing and function_call_count > 0:
            raise ModelBehaviorError("tool calls are forbidden during finalizing")
        runtime_context = getattr(context, "context", None)
        if isinstance(runtime_context, RuntimeContext):
            calls = [
                (str(_public_value(item, "name")), str(_public_value(item, "call_id")))
                for item in output if _item_type(item) == "function_call"
            ]
            runtime_context.supplemental_keywords = _supplemental_keywords(runtime_context.question, observable_output or ())
            self._reserve_budget_stop_results(runtime_context, calls)
        self._state.expected_tool_results = function_call_count
        if function_call_count == 0:
            self._state.pending.append(
                _PendingEvent("turn_completed", tool_round=self._state.tool_rounds)
            )

    @staticmethod
    def _project_model_usage(response: Any) -> dict[str, int | float] | None:
        usage = getattr(response, "usage", None)
        projected = _project_usage_mapping(usage)
        return projected or None

    async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
        runtime_context = getattr(context, "context", None)
        if not isinstance(runtime_context, RuntimeContext):
            raise RuntimeError("SDK tool start did not contain Trivae RuntimeContext")
        if self._state.finalizing:
            raise ModelBehaviorError("tool calls are forbidden during finalizing")
        tool_name = getattr(context, "tool_name", None) or getattr(tool, "name", None)
        provider_tool_call_id = getattr(context, "tool_call_id", None)
        if not isinstance(tool_name, str) or not tool_name:
            raise RuntimeError("SDK tool start did not provide a stable tool name")
        if not isinstance(provider_tool_call_id, str) or not provider_tool_call_id:
            provider_tool_call_id = None
        tool_call_id = runtime_context.allocate_tool_call_id(provider_tool_call_id)
        self._state.pending.append(
            _PendingEvent(
                "tool_started",
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                tool_round=self._state.tool_rounds + 1,
            )
        )

    async def on_tool_end(self, context: Any, agent: Any, tool: Any, result: object) -> None:
        runtime_context = getattr(context, "context", None)
        if not isinstance(runtime_context, RuntimeContext):
            raise RuntimeError("SDK tool context did not contain Trivae RuntimeContext")
        tool_name = getattr(context, "tool_name", None) or getattr(tool, "name", None)
        provider_tool_call_id = getattr(context, "tool_call_id", None)
        if not isinstance(tool_name, str) or not tool_name:
            raise RuntimeError("SDK tool end did not provide a stable tool name")
        if not isinstance(provider_tool_call_id, str) or not provider_tool_call_id:
            provider_tool_call_id = None
        tool_call_id = runtime_context.resolve_tool_call_id(provider_tool_call_id)

        tool_call = self._find_tool_call(runtime_context.tool_calls, tool_call_id, tool_name)
        if tool_call is None:
            raise RuntimeError("SDK tool completed without a Trivae tool call record")
        tool_result = self._find_tool_result(runtime_context.tool_results, tool_call_id, tool_name)
        if tool_result is None:
            raise RuntimeError("SDK tool completed without a Trivae tool result record")

        self._state.completed_tool_results += 1
        first_result_in_turn = self._state.completed_tool_results == 1
        if first_result_in_turn:
            self._state.tool_rounds += 1
            runtime_context.tool_rounds = self._state.tool_rounds
        self._state.pending.append(
            _PendingEvent(
                "tool_completed",
                tool_call=tool_call,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                tool_result=tool_result,
                tool_round=self._state.tool_rounds,
            )
        )

        if (
            first_result_in_turn
            and self._state.tool_rounds >= self._max_tool_rounds
            and not self._state.finalizing
            and not self._state.aborted
        ):
            self._state.finalizing = True
            self._disable_tools(agent)

        if self._state.completed_tool_results >= self._state.expected_tool_results:
            remaining = runtime_context.tool_result_budget_policy.remaining_run_tool_evidence_budget
            next_minimum = max(
                (minimum_budget_stop_tokens(runtime_context, name, f"{tool_call_id}/next")
                 for name in runtime_context.available_capabilities), default=0,
            )
            if runtime_context.tool_result_budget_exhausted or (
                remaining is not None and remaining < max(6 * next_minimum, 1_200)
            ):
                runtime_context.tool_result_budget_exhausted = True
                self._state.finalizing = True
                self._disable_tools(agent)
            if self._state.finalizing:
                self._state.pending.append(
                    _PendingEvent(
                        "finalizing", tool_round=self._state.tool_rounds,
                        budget_kind="tool_result_tokens" if runtime_context.tool_result_budget_exhausted else "tool_rounds",
                    )
                )
            self._state.pending.append(
                _PendingEvent("turn_completed", tool_round=self._state.tool_rounds)
            )

    def _disable_tools(self, agent: Any) -> None:
        if self._state.provider == "chatgpt-plan":
            agent.tools.clear()

    @staticmethod
    def _find_tool_call(
        calls: list[RuntimeToolCall],
        tool_call_id: str | None,
        tool_name: str,
    ) -> RuntimeToolCall | None:
        for call in reversed(calls):
            if call.name == tool_name and (tool_call_id is None or call.tool_call_id == tool_call_id):
                return call
        return None

    @staticmethod
    def _find_tool_result(
        records: list[ToolResultRecord],
        tool_call_id: str | None,
        tool_name: str,
    ) -> ToolResultRecord | None:
        for record in reversed(records):
            if record.tool_name == tool_name and (tool_call_id is None or record.tool_call_id == tool_call_id):
                return record
        return None

    @staticmethod
    def _reserve_budget_stop_results(
        runtime_context: RuntimeContext,
        calls: list[tuple[str, str]],
    ) -> None:
        import trivae.query.runtime.openai_adapter as adapter_mod

        adapter_mod.reserve_budget_stop_results(runtime_context, calls)
