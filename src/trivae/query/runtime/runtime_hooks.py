"""OpenAI Agents SDK 运行时状态与生命周期事件钩子。"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from agents import RunHooks

from trivae.query.evidence import ToolResultRecord
from trivae.query.runtime.chatgpt_responses import json_mode_input
from trivae.query.runtime.contracts import RuntimeContext, RuntimeToolCall
from trivae.query.runtime.openai_tools import minimum_budget_stop_tokens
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
    """SDK hook 不能直接 yield，因此先在本地队列保存安全事件。"""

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
    """一次执行的可变状态；不与下一次 run 共享。"""

    provider: str
    model: str
    # run_id 是每次 Runtime execution 新建的本地 identity，与 request_id 明确分离。
    run_id: str = field(default_factory=lambda: f"run-{uuid.uuid4().hex}")
    pending: list[_PendingEvent] = field(default_factory=list)
    sequence: int = 0
    turn: int = 0
    expected_tool_results: int = 0
    completed_tool_results: int = 0
    tool_rounds: int = 0
    # started 但未完成的响应显式记为未知；预算准入失败也不能漏掉刚完成模型响应的用量。
    response_usage: list[dict[str, int | float] | None] = field(default_factory=list)
    finalizing: bool = False
    aborted: bool = False
    settled: bool = False
    # reasoning 只在当前 SDK stream 中短暂存在；该标记仅用于产生一次 completed 边界。
    thinking_active: bool = False
    # 每次 provider attempt 都只保存 shape/status/id 等 bounded facts，等 on_llm_end 统一归档。
    provider_transport_observations: list[dict[str, object]] = field(default_factory=list)
    # JSON compatibility repair 前的公开 output shape，和最终 response shape 配成一组对照。
    json_repair_before_shape: dict[str, object] | None = None


class _RuntimeHooks(RunHooks[RuntimeContext]):
    """把 SDK lifecycle hook 转成不含 SDK payload 的内部事件。"""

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
        """在 Provider 调用前捕获 SDK 已过滤的真实 model-visible input。"""

        self._state.turn += 1
        self._state.response_usage.append(None)
        self._state.expected_tool_results = 0
        self._state.completed_tool_results = 0
        runtime_context = getattr(context, "context", None)
        if isinstance(runtime_context, RuntimeContext):
            # 先固定本 turn 的编号，避免并发/顺序执行的多个 tool call 被误计成不同 round。
            runtime_context.current_tool_round = self._state.tool_rounds + 1
            # 新模型轮次开始时清掉缺少 provider call ID 的旧 local mapping。
            runtime_context.current_tool_call_id = None
        # 达到产品预算后，下一次模型调用必须保持无工具状态。
        if self._state.finalizing:
            agent.tools.clear()
        # ChatGPT HTTP 边界会加入 JSON 协议前缀，Trace 必须投影同一实际 model-visible input。
        visible_input_items = json_mode_input(input_items) if self._state.provider == "chatgpt-plan" else input_items
        self._state.pending.append(
            _PendingEvent(
                "turn_started",
                tool_round=self._state.tool_rounds + 1,
                model_visible_context=self._project_model_visible_context(system_prompt, visible_input_items),
            )
        )

    @staticmethod
    def _project_model_visible_context(
        system_prompt: str | None,
        input_items: list[Any],
    ) -> tuple[dict[str, object], ...] | None:
        """将 SDK input item 转成 Trivae-owned plain facts，不保存 SDK raw object。"""

        projected: list[dict[str, object]] = []
        if isinstance(system_prompt, str) and system_prompt:
            projected.append({"role": "system", "content": system_prompt})
        for item in input_items:
            item_projection = _project_model_item(item)
            if item_projection is not None:
                projected.append(item_projection)
        return tuple(projected) if projected else None

    async def on_llm_end(self, context: Any, agent: Any, response: Any) -> None:
        """捕获可观察模型输出，并根据 function call 数量推进回合状态。"""

        output = getattr(response, "output", ())
        # 先记录模型完成事实，再做工具准入；准入失败不能抹掉本次已消耗的 Token。
        self._state.response_usage[-1] = self._project_model_usage(response)
        runtime_context = getattr(context, "context", None)
        if isinstance(runtime_context, RuntimeContext):
            # 模型已声明本轮全部调用，在任何 Capability 执行前完成整轮控制结果准入。
            calls = [
                (str(_public_value(item, "name")), str(_public_value(item, "call_id")))
                for item in output if _item_type(item) == "function_call"
            ]
            self._reserve_budget_stop_results(runtime_context, calls)
        function_call_count = sum(1 for item in output if _item_type(item) in _MODEL_ACTION_ITEM_TYPES)
        self._state.expected_tool_results = function_call_count
        observable_output = _project_model_output(output)
        provider_observation = _provider_response_observation(response)
        if self._state.provider_transport_observations:
            # 一次 model turn 可能先经历兼容性检测再进行无工具修复，保留每个 attempt 的顺序。
            provider_observation["transport_attempts"] = [
                dict(item) for item in self._state.provider_transport_observations
            ]
            self._state.provider_transport_observations.clear()
        repair_before_shape = self._state.json_repair_before_shape
        if repair_before_shape is not None:
            # before/after 只保存形状和数量，明确区分 provider 首次输出与修复后输出。
            provider_observation["compatibility_repair"] = {
                "action": "json_finalization_repaired",
                "reason": "non_json_final_output_after_tool_turn",
                "tools_removed_for_finalization": True,
                "before": repair_before_shape,
                "after": provider_observation["output_shape"],
            }
            self._state.json_repair_before_shape = None
        if observable_output is not None or provider_observation is not None:
            self._state.pending.append(
                _PendingEvent(
                    "model_output",
                    tool_round=self._state.tool_rounds + 1,
                    observable_output=observable_output,
                    provider_observation=provider_observation,
                )
            )
        usage = self._project_model_usage(response)
        if usage is not None:
            self._state.pending.append(_PendingEvent("usage_update", usage=usage))
        if function_call_count == 0:
            self._state.pending.append(
                _PendingEvent("turn_completed", tool_round=self._state.tool_rounds)
            )

    @staticmethod
    def _project_model_usage(response: Any) -> dict[str, int | float] | None:
        """将 hook 中可得的 usage 变成普通数字，不传播 SDK Usage 对象。"""

        usage = getattr(response, "usage", None)
        projected = _project_usage_mapping(usage)
        return projected or None

    async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
        """tool 开始事件只保留名称和 SDK 提供的 call id。"""

        runtime_context = getattr(context, "context", None)
        if not isinstance(runtime_context, RuntimeContext):
            raise RuntimeError("SDK tool start did not contain Trivae RuntimeContext")
        tool_name = getattr(context, "tool_name", None) or getattr(tool, "name", None)
        provider_tool_call_id = getattr(context, "tool_call_id", None)
        if not isinstance(tool_name, str) or not tool_name:
            raise RuntimeError("SDK tool start did not provide a stable tool name")
        if not isinstance(provider_tool_call_id, str) or not provider_tool_call_id:
            provider_tool_call_id = None
        # hook 只在 local context 建立 provider→Trivae ID 映射，不把 provider ID 向上暴露。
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
        """tool 返回后只计一次 round，并在预算到达时切换 finalization。"""

        runtime_context = getattr(context, "context", None)
        if not isinstance(runtime_context, RuntimeContext):
            raise RuntimeError("SDK tool context did not contain Trivae RuntimeContext")
        tool_name = getattr(context, "tool_name", None) or getattr(tool, "name", None)
        provider_tool_call_id = getattr(context, "tool_call_id", None)
        if not isinstance(tool_name, str) or not tool_name:
            raise RuntimeError("SDK tool end did not provide a stable tool name")
        if not isinstance(provider_tool_call_id, str) or not provider_tool_call_id:
            provider_tool_call_id = None
        # 工具 adapter 已经记录 Trivae-owned call；这里用同一映射找到它。
        tool_call_id = runtime_context.resolve_tool_call_id(provider_tool_call_id)

        tool_call = self._find_tool_call(runtime_context.tool_calls, tool_call_id, tool_name)
        if tool_call is None:
            # adapter contract 应该已经记录调用；缺失时显式失败而不是伪造成功状态。
            raise RuntimeError("SDK tool completed without a Trivae tool call record")
        tool_result = self._find_tool_result(runtime_context.tool_results, tool_call_id, tool_name)
        if tool_result is None:
            # Tool adapter 必须先落 canonical result；缺失时不能发出没有明细来源的成功事件。
            raise RuntimeError("SDK tool completed without a Trivae tool result record")

        self._state.completed_tool_results += 1
        first_result_in_turn = self._state.completed_tool_results == 1
        if first_result_in_turn:
            # 同一模型响应中的多个 tool call 只消耗一个产品 tool round。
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
            # 当前 response 中已经产生的 calls 会完成；后续模型回合不再暴露工具。
            agent.tools.clear()

        if self._state.completed_tool_results >= self._state.expected_tool_results:
            # 所有已声明的 Tool Call 都有响应后才切换综合，保持 SDK 协议完整。
            remaining = runtime_context.tool_result_budget_policy.remaining_run_tool_evidence_budget
            next_minimum = max(
                (minimum_budget_stop_tokens(runtime_context, name, f"{tool_call_id}/next")
                 for name in runtime_context.available_capabilities), default=0,
            )
            if runtime_context.tool_result_budget_exhausted or (
                remaining is not None and remaining < 2 * next_minimum
            ):
                runtime_context.tool_result_budget_exhausted = True
                self._state.finalizing = True
                agent.tools.clear()
            if self._state.finalizing:
                # 等同一模型回合的所有 tool calls 都完成后再广播 finalizing，事件顺序更准确。
                self._state.pending.append(
                    _PendingEvent(
                        "finalizing", tool_round=self._state.tool_rounds,
                        budget_kind="tool_result_tokens" if runtime_context.tool_result_budget_exhausted else "tool_rounds",
                    )
                )
            self._state.pending.append(
                _PendingEvent("turn_completed", tool_round=self._state.tool_rounds)
            )

    @staticmethod
    def _find_tool_call(
        calls: list[RuntimeToolCall],
        tool_call_id: str | None,
        tool_name: str,
    ) -> RuntimeToolCall | None:
        """按 call id 找到 adapter 已记录的安全投影。"""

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
        """按同一 Trivae call identity 取得 canonical bounded Tool Result。"""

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
