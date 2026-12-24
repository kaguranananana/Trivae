"""OpenAI Agents SDK 的 OpenAI-compatible Chat Completions 流式运行时适配器。"""

from __future__ import annotations

import asyncio
import inspect
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from contextvars import Token
from typing import Any, Literal, cast

from agents import Agent, MaxTurnsExceeded, RunConfig, Runner, set_tracing_disabled
from agents.model_settings import ModelSettings as SDKModelSettings
from agents.run_config import CallModelData, ModelInputData
from agents.tool import tool_namespace
from openai import AsyncOpenAI
from openai.types.shared import Reasoning

from trivae.capabilities.registry import CapabilityRegistry
from trivae.config.limits import (
    DEFAULT_COMPLETION_MAX_TOKENS,
    DEFAULT_MAX_OUTPUT_TOKENS,
    DEFAULT_MAX_TOOL_ROUNDS,
    DEFAULT_MAX_TURNS,
)
from trivae.config.model_capabilities import ReasoningEffort, resolve_context_window
from trivae.config.settings import ModelSettings, load_settings
from trivae.query.calibration import (
    CalibrationAborted,
    extract_provider_error_details,
    recover_empty_final_output,
)
from trivae.query.completion import CompletionProviderError, CompletionResult, abort_is_set
from trivae.query.evidence import (
    ToolResultProjectionError,
    ToolResultRecord,
)
from trivae.query.runtime.budget import (
    ToolResultBudgetConfig,
    ToolResultBudgetError,
    ToolResultBudgetExhausted,
)
from trivae.query.runtime.chatgpt_responses import (
    ChatGPTAuth,
    ChatGPTResponsesModel,
)
from trivae.query.runtime.contracts import (
    AgentRunRequest,
    AgentRuntime,
    RuntimeContext,
    RuntimeErrorInfo,
    RuntimeEvent,
    RuntimeResult,
    RuntimeToolCall,
)
from trivae.query.runtime.memory_tool import SearchMemorySDKToolAdapter
from trivae.query.runtime.openai_tools import (
    ExecuteSQLSDKToolAdapter,
    FindMembersSDKToolAdapter,
    GetMessageContextSDKToolAdapter,
    GetRecentMessagesSDKToolAdapter,
    GetSchemaSDKToolAdapter,
    HybridSearchSDKToolAdapter,
    LexicalSearchSDKToolAdapter,
    SearchMessagesSDKToolAdapter,
    SemanticSearchSDKToolAdapter,
    protect_tool_result_budget,
    reserve_budget_stop_results,
)
from trivae.query.runtime.prompt import build_runtime_dynamic_instructions, build_system_prompt
from trivae.query.runtime.provider_models import (
    _PROVIDER_RESPONSE_OBSERVER,
    _ObservedChatCompletionsModel,
    _provider_response_shape,
    complete_chat_text,
    complete_responses_text,
)
from trivae.query.runtime.runtime_hooks import (
    RuntimeEventType,
    _PendingEvent,
    _RunState,
    _RuntimeHooks,
)
from trivae.query.runtime.runtime_projection import (
    _project_usage_mapping,
)
from trivae.query.runtime.usage import aggregate_usage
from trivae.query.runtime.web_tools import web_tool_specs


class OpenAIAgentsRuntimeAdapter(AgentRuntime):
    """把 Trivae Runtime contract 接到 SDK 的唯一 streamed Agent loop。"""

    def __init__(
        self,
        capability_registry: CapabilityRegistry | None = None,
        *,
        model: Any | None = None,
        settings: ModelSettings | None = None,
        provider_name: str | None = None,
        model_name: str | None = None,
        max_turns: int | None = None,
        max_tool_rounds: int | None = None,
        chatgpt_auth: ChatGPTAuth | None = None,
    ) -> None:
        """真实 provider 延迟到 runtime 构造时创建；注入模型不需要密钥。"""

        self.capability_registry = capability_registry
        self._provider_client: AsyncOpenAI | None = None
        self._closed = False
        self._chatgpt_auth = chatgpt_auth
        if model is None:
            settings = settings or load_settings()
            self._model, self._provider_client = self._build_openai_compatible_model(settings)
            self._provider_name = settings.provider
            self._model_name = settings.model_name
        else:
            self._model = model
            self._provider_name = provider_name or (settings.provider if settings else "injected")
            self._model_name = model_name or (settings.model_name if settings else "injected-model")

        self._runtime_settings = settings
        configured_turns = settings.max_turns if settings else DEFAULT_MAX_TURNS
        configured_rounds = settings.max_tool_rounds if settings else DEFAULT_MAX_TOOL_ROUNDS
        self.max_turns = configured_turns if max_turns is None else max_turns
        self.max_tool_rounds = configured_rounds if max_tool_rounds is None else max_tool_rounds
        self.max_output_tokens = settings.max_output_tokens if settings else DEFAULT_MAX_OUTPUT_TOKENS
        self.completion_max_tokens = settings.completion_max_tokens if settings else DEFAULT_COMPLETION_MAX_TOKENS
        for name, value in (
            ("max_turns", self.max_turns),
            ("max_tool_rounds", self.max_tool_rounds),
            ("max_output_tokens", self.max_output_tokens),
            ("completion_max_tokens", self.completion_max_tokens),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")

        budget = settings or ToolResultBudgetConfig()
        mode = settings.tool_result_budget_mode if settings else "dynamic"
        context = None
        if mode == "dynamic":
            context = resolve_context_window(
                explicit_context_window_tokens=settings.model_context_window_tokens if settings else None,
                provider=self._provider_name, model_name=self._model_name,
                discovered_context_window_tokens=settings.discovered_context_window_tokens if settings else None,
            )
        self._tool_result_budget_config = ToolResultBudgetConfig(
            mode=mode,
            context_window_tokens=context.context_window_tokens if context else None,
            context_window_source=context.source if context else "not_used",
            per_call_tool_result_percent=budget.per_call_tool_result_percent,
            per_call_tool_result_cap=budget.per_call_tool_result_cap,
            run_tool_evidence_percent=budget.run_tool_evidence_percent,
            run_tool_evidence_cap=budget.run_tool_evidence_cap,
            run_tool_evidence_budget_override=settings.run_tool_evidence_budget if settings else None,
        )

    def _build_openai_compatible_model(self, settings: ModelSettings) -> tuple[Any, AsyncOpenAI | None]:
        """构造并保留兼容 Chat Completions 的 client，供 runtime 和 aclose 共用。"""

        # M4 没有 Trivae Trace backend；显式关闭 hosted tracing，避免产生额外外部依赖。
        set_tracing_disabled(True)
        if settings.provider == "chatgpt-plan":
            # OAuth 只存在独立认证管理器或回环桥接，不放进 Settings、Agent 或 hosted tracing。
            bridge_url: str | None = None
            if self._chatgpt_auth is None:
                from trivae.auth import resolve_chatgpt_runtime_auth
                self._chatgpt_auth, bridge_url = resolve_chatgpt_runtime_auth()
            def observe(observation: Mapping[str, object]) -> None:
                # 每次读取当前任务的 ContextVar，避免复用 Runtime 时串联 Query。
                observer = _PROVIDER_RESPONSE_OBSERVER.get()
                if observer is not None:
                    observer(observation)

            chatgpt_model = ChatGPTResponsesModel(
                model=settings.model_name, auth=self._chatgpt_auth, observer=observe,
                reasoning_effort=settings.chatgpt_reasoning_effort,
                supported_reasoning_efforts=settings.supported_reasoning_efforts or None,
                bridge_url=bridge_url,
            )
            return chatgpt_model, None
        client = AsyncOpenAI(
            api_key=settings.api_key,
            base_url=settings.base_url,
            max_retries=0,
        )
        model = _ObservedChatCompletionsModel(
            model=settings.model_name,
            openai_client=client,
        )
        return model, client

    def safe_configuration(self) -> dict[str, object]:
        """返回实际 Runtime 配置的安全快照，供 Trace/Evaluation 同源记录。"""

        settings = self._runtime_settings
        configuration: dict[str, object] = {
            "identity": {"provider": self._provider_name, "model_name": self._model_name,
                         "base_url": settings.base_url if settings is not None else None},
            "local_budgets": {"max_turns": self.max_turns, "max_tool_rounds": self.max_tool_rounds,
                              "max_output_tokens": self.max_output_tokens,
                              "completion_max_tokens": self.completion_max_tokens},
        }
        if settings is not None:
            # 将原配置分组，避免 normal Trace 的集合边界截掉协议身份或预算事实。
            safe = settings.to_safe_dict()
            configuration["tool_result_budget"] = {
                name: value for name, value in safe.items()
                if name.startswith(("tool_result_", "model_context_", "per_call_", "run_tool_"))
            }
        if self._provider_name == "chatgpt-plan":
            configuration["protocol"] = {
                "auth_mode": "chatgpt_oauth", "name": "responses", "store": False, "stream": True,
                "server_max_tokens_allowed": False,
                "reasoning_effort": settings.chatgpt_reasoning_effort if settings is not None else None,
            }
        else:
            configuration["protocol"] = {"name": "chat_completions"}

        return configuration

    async def run(self, request: AgentRunRequest) -> RuntimeResult:
        """完整消费 stream，并返回其中最后一个 terminal result。"""

        terminal: RuntimeResult | None = None
        async for event in self.stream(request):
            if event.result is not None and event.type in {"completed", "failed", "aborted"}:
                terminal = event.result
        if terminal is None:
            raise RuntimeError("runtime stream ended without a terminal result")
        return terminal

    def stream(
        self,
        request: AgentRunRequest,
        abort_event: object | None = None,
    ) -> AsyncIterator[RuntimeEvent]:
        """启动一次 streamed run；只有完整消费 SDK stream 后才产生 completed。"""

        return self._stream(request, abort_event)

    async def _stream(
        self,
        request: AgentRunRequest,
        abort_event: object | None,
    ) -> AsyncIterator[RuntimeEvent]:
        """流式主链路：SDK loop、hook queue、取消和 terminal projection。"""

        if self._closed:
            raise RuntimeError("runtime is closed; create a new runtime before running")
        state = _RunState(self._provider_name, self._model_name)
        context: RuntimeContext | None = None
        streamed_result: Any | None = None
        abort_task: asyncio.Task[None] | None = None
        provider_observer_token: Token[Callable[[Mapping[str, object]], None] | None] | None = None

        yield self._event(state, "run_started")
        if abort_is_set(abort_event):
            state.aborted = True
            result = self._aborted_result(context, state)
            yield self._event(state, "aborted", result=result)
            return

        try:
            context = self._build_context(request, abort_event, state.run_id)
            agent = self._build_agent(request, context, state)
            # RunConfig 与全局 tracing 设置同时显式关闭，保证本地运行不依赖 tracing key。
            set_tracing_disabled(True)

            def observe_provider_response(observation: Mapping[str, object]) -> None:
                """保存当前 provider attempt 的 bounded transport facts，不保存响应正文。"""

                state.provider_transport_observations.append(dict(observation))

            # ContextVar 避免 Application 复用同一个 Runtime 时，不同 Query 之间串联 observer。
            provider_observer_token = _PROVIDER_RESPONSE_OBSERVER.set(observe_provider_response)
            def filter_model_input(call_data: CallModelData[RuntimeContext]) -> ModelInputData:
                """将每轮动态预算与终态资格附在末尾，避免破坏前置系统提示和历史工具前缀缓存。"""

                note = self._build_dynamic_instructions(context, state)
                return ModelInputData(
                    instructions=call_data.model_data.instructions,
                    input=[*call_data.model_data.input, {
                        "role": "developer" if self._provider_name == "chatgpt-plan" else "system",
                        "content": note,
                    }],
                )

            run_config = RunConfig(tracing_disabled=True, call_model_input_filter=filter_model_input)
            streamed_result = Runner.run_streamed(
                agent,
                cast(Any, self._build_input(request)),
                context=context,
                max_turns=self.max_turns,
                hooks=_RuntimeHooks(state, self.max_tool_rounds),
                run_config=run_config,
            )
            abort_task = self._start_abort_watcher(abort_event, streamed_result, state)

            async for sdk_event in streamed_result.stream_events():
                # hook 事件先进入稳定队列，按 SDK 观察到的顺序投影出去。
                for event in self._flush_pending_events(state):
                    yield event
                if state.aborted:
                    continue
                stream_delta = self._stream_delta(sdk_event)
                if stream_delta is not None:
                    delta_type, delta = stream_delta
                    if delta_type == "thinking_summary":
                        # 只有 provider 明确给出的 summary 才开启公开 Process 段。
                        state.thinking_active = True
                        yield self._event(
                            state,
                            "thinking_delta",
                            text=delta,
                            thinking_visibility="public_summary",
                        )
                    elif delta_type == "reasoning_text":
                        # provider 实际下发的 raw reasoning text 按 provider_reasoning 可见性透传；
                        # adapter 不解释内容，下游按各自的 visibility policy 决定展示。
                        state.thinking_active = True
                        yield self._event(
                            state,
                            "thinking_delta",
                            text=delta,
                            thinking_visibility="provider_reasoning",
                        )
                    else:
                        # SDK 没有显式 reasoning done 时，正文首 token 仍是可靠的段落边界。
                        if state.thinking_active:
                            yield self._event(state, "thinking_completed")
                            state.thinking_active = False
                        yield self._event(state, "content_delta", text=delta)
                elif self._is_thinking_done(sdk_event) and state.thinking_active:
                    yield self._event(state, "thinking_completed")
                    state.thinking_active = False

            # SDK stream iterator 完整结束后，再清空最后一批 hook 事件。
            for event in self._flush_pending_events(state, skip_aborted_terminal=True):
                yield event

            # reasoning 后若没有正文或 hook 事件，SDK stream 结束本身就是最后的真实边界。
            if state.thinking_active:
                yield self._event(state, "thinking_completed")
                state.thinking_active = False

            if state.aborted:
                result = self._aborted_result(context, state)
                yield self._event(state, "aborted", result=result)
                return

            final_output = getattr(streamed_result, "final_output", None)
            usage = self._project_usage(streamed_result, observed=state.response_usage)
            if (
                isinstance(final_output, str)
                and not final_output.strip()
                and context.tool_results
                and (self._supports_provider_completion or self.supports_answer_calibration)
                and not abort_is_set(abort_event)
            ):
                try:
                    recovered_text, usage = await recover_empty_final_output(
                        query=request.query,
                        prior_context=request.model_context,
                        tool_results=tuple(context.tool_results),
                        complete_fn=self.complete_recovery_text_with_observation,
                        usage=usage,
                        abort_event=abort_event,
                        transport_observer=observe_provider_response,
                    )
                    if recovered_text is not None:
                        final_output = recovered_text
                except CalibrationAborted:
                    state.aborted = True
            if state.aborted or abort_is_set(abort_event):
                state.aborted = True
                result = self._aborted_result(context, state)
                yield self._event(state, "aborted", result=result)
                return
            if not isinstance(final_output, str) or not final_output.strip():
                # Provider/compatibility repair 返回空正文时，必须在 Runtime 层标成失败；
                # 不能把“completed + 空字符串”交给 Finalizer 再伪装成正常完成。
                empty_output = isinstance(final_output, str)
                result = self._failed_result(
                    context,
                    state,
                    "INVALID_FINAL_OUTPUT",
                    "SDK final output was empty" if empty_output else "SDK final output was not text",
                    diagnostic_type="empty_final_output" if empty_output else "invalid_final_output",
                    usage=usage,
                )
                yield self._event(state, "failed", result=result)
                return

            result = RuntimeResult(
                final_answer=final_output,
                provider=self._provider_name,
                model=self._model_name,
                termination="completed",
                tool_calls=tuple(context.tool_calls),
                usage=usage,
                tool_rounds=state.tool_rounds,
                run_id=context.run_id,
                tool_results=tuple(context.tool_results),
            )
            state.settled = True
            yield self._event(state, "completed", result=result)
        except MaxTurnsExceeded as exc:
            if state.aborted:
                result = self._aborted_result(context, state)
                yield self._event(state, "aborted", result=result)
                return
            # SDK absolute backstop 是显式失败，不与产品 tool budget finalization 混淆。
            result = self._failed_result(
                context,
                state,
                "MAX_TURNS_EXCEEDED",
                "agent absolute turn limit reached",
                termination="max_turns_exceeded",
                category="absolute_backstop",
                diagnostic_type=type(exc).__name__,
                exception_type=type(exc).__name__,
                usage=self._project_usage(streamed_result, observed=state.response_usage),
            )
            yield self._event(state, "failed", result=result)
        except Exception as exc:
            if state.aborted and not isinstance(exc, ToolResultBudgetError):
                result = self._aborted_result(context, state)
                yield self._event(state, "aborted", result=result)
                return
            for event in self._flush_pending_events(state, skip_aborted_terminal=True):
                yield event
            # ChatGPT 与 CompletionProviderError 已在 HTTP 边界脱敏，保留 Provider 的真实错误代码和原因。
            safe_provider_error = exc if isinstance(exc, CompletionProviderError) else None
            provider_error_code = (
                extract_provider_error_details(safe_provider_error)[0]
                if safe_provider_error is not None
                else None
            )
            # SDK UserError 使用异常链包装 Function Tool 错误；沿链保留最早预算归因。
            budget_cause: BaseException | None = exc
            while budget_cause is not None and not isinstance(
                budget_cause, (ToolResultBudgetError, ToolResultProjectionError),
            ):
                budget_cause = budget_cause.__cause__ or budget_cause.__context__
            budget_code = (
                "TOOL_RESULT_BUDGET_EXHAUSTED" if isinstance(budget_cause, ToolResultBudgetExhausted)
                else "TOOL_RESULT_PROJECTION_ERROR" if isinstance(budget_cause, ToolResultProjectionError)
                else "TOOL_RESULT_BUDGET_ERROR" if budget_cause is not None else None
            )
            if isinstance(exc, ToolResultBudgetExhausted):
                message = "dynamic Tool Result run budget exhausted"
            elif isinstance(exc, ToolResultBudgetError):
                message = "Tool Result budget contract failed"
            else:
                message = str(exc) if safe_provider_error is not None else "agent runtime execution failed"
            result = self._failed_result(
                context,
                state,
                budget_code or provider_error_code or "RUNTIME_ERROR",
                message,
                category="budget" if budget_cause is not None else "terminal",
                diagnostic_type=type(budget_cause).__name__ if budget_cause is not None else type(exc).__name__,
                exception_type=type(exc).__name__,
                usage=self._project_usage(streamed_result, observed=state.response_usage),
            )
            yield self._event(state, "failed", result=result)
        finally:
            if provider_observer_token is not None:
                _PROVIDER_RESPONSE_OBSERVER.reset(provider_observer_token)
            if abort_task is not None:
                abort_task.cancel()
                await asyncio.gather(abort_task, return_exceptions=True)

    def _build_context(
        self,
        request: AgentRunRequest,
        abort_event: object | None = None,
        run_id: str | None = None,
    ) -> RuntimeContext:
        """把 trusted registry/scope 放入 SDK local context，而不是 prompt/tool 参数。"""

        if self.capability_registry is None:
            raise RuntimeError("capability_registry is required to run the Trivae agent")
        registered = set(self.capability_registry.names())
        unknown = set(request.available_capabilities) - registered
        if unknown:
            raise ValueError(f"requested capability is not registered: {sorted(unknown)!r}")
        context = RuntimeContext(
            run_id=run_id or f"run-{uuid.uuid4().hex}",
            tool_identity_prefix=request.request_id,
            question=request.query,
            scope=request.scope,
            capability_registry=self.capability_registry,
            available_capabilities=request.available_capabilities,
            abort_event=abort_event,
            trace_context=request.trace_context,
            tool_result_budget_policy=self._tool_result_budget_config.new_policy(),
            max_tool_rounds=self.max_tool_rounds,
            context_window_limit=request.context_window_limit,
        )
        if request.evaluation_time is not None:
            context.query_time = request.evaluation_time
        return context

    def _build_agent(self, request: AgentRunRequest, context: RuntimeContext, state: _RunState) -> Any:
        """按 request 白名单注册工具，并动态追加 soft plan/final synthesis instructions。"""

        tool_specs: tuple[tuple[str, type[Any], bool], ...] = (
            ("search_messages", SearchMessagesSDKToolAdapter, True),
            ("lexical_search", LexicalSearchSDKToolAdapter, True),
            ("semantic_search", SemanticSearchSDKToolAdapter, True),
            ("hybrid_search", HybridSearchSDKToolAdapter, True),
            ("get_recent_messages", GetRecentMessagesSDKToolAdapter, True),
            ("get_message_context", GetMessageContextSDKToolAdapter, False),
            ("find_members", FindMembersSDKToolAdapter, True),
            ("search_memory", SearchMemorySDKToolAdapter, True),
            ("get_schema", GetSchemaSDKToolAdapter, False),
            ("execute_sql", ExecuteSQLSDKToolAdapter, True),
            *web_tool_specs(),
        )
        tools: list[Any] = [
            adapter_cls(context.capability_registry).as_sdk_tool(
                **({"trusted_max_results": context.scope.max_results} if bounded else {})
            )
            for name, adapter_cls, bounded in tool_specs
            if name in context.available_capabilities
        ]

        # 仅透传显式配置的档位，并用 model_construct 保留服务商动态档位（如 max/ultra/persistent）。
        effort = self._resolved_reasoning_effort()
        reasoning = None if effort is None else Reasoning.model_construct(effort=cast(Any, effort))

        for tool in tools:
            # 所有工具共用同一预算协议边界，Capability 本身无需了解 SDK 或控制结果。
            protect_tool_result_budget(tool)
        if self._provider_name == "chatgpt-plan":
            # SDK 的公开 namespace API 同时约束 payload 与 Runner dispatch，不拼接函数名。
            tools = tool_namespace(name="trivae", description="Trivae local evidence tools", tools=tools)
        sdk_settings = (
            SDKModelSettings(store=False, reasoning={"summary": "auto"})
            if self._provider_name == "chatgpt-plan"
            else SDKModelSettings(
                max_tokens=self.max_output_tokens,
                reasoning=reasoning,
            )
        )
        return Agent(
            name="Trivae Agent",
            instructions=build_system_prompt(context.available_capabilities),
            model=self._model,
            model_settings=sdk_settings,
            tools=tools,
        )

    def _build_dynamic_instructions(
        self,
        context: RuntimeContext,
        state: _RunState,
    ) -> str:
        """统一生成当前轮次的动态预算与终态资格提示。"""

        return build_runtime_dynamic_instructions(
            consumed_tool_rounds=state.tool_rounds,
            max_tool_rounds=self.max_tool_rounds,
            tool_results=tuple(context.tool_results),
            finalizing=state.finalizing,
            tool_result_budget_exhausted=context.tool_result_budget_exhausted,
        )

    @staticmethod
    def _build_input(request: AgentRunRequest) -> list[dict[str, str]]:
        """把有限历史和 query 编译成普通消息；scope 永远不在该列表中。"""

        items = [{"role": message.role, "content": message.content} for message in request.model_context]
        items.append({"role": "user", "content": request.query})
        return items

    @staticmethod
    def _stream_delta(event: Any) -> tuple[Literal["thinking_summary", "reasoning_text", "content"], str] | None:
        """只把 provider 实际下发的 reasoning 与 answer text 归一化，不做业务猜测。

        - ``response.output_text.delta``：最终 answer 正文。
        - ``response.reasoning_summary_text.delta``：provider 公开 reasoning summary。
        - ``response.reasoning_text.delta``：兼容 provider 实际下发的 raw reasoning text；
          该事件由 SDK 公开 stream 传递，属于应用层合法可获得的内容，按
          ``provider_reasoning`` 可见性透传。provider 没有给出时不存在该事件，
          Runtime 不反推、不模拟 hidden CoT。
        """

        data = getattr(event, "data", None)
        event_type = getattr(data, "type", None)
        if event_type == "response.output_text.delta":
            delta_type: Literal["thinking_summary", "reasoning_text", "content"] = "content"
        elif event_type == "response.reasoning_summary_text.delta":
            delta_type = "thinking_summary"
        elif event_type == "response.reasoning_text.delta":
            delta_type = "reasoning_text"
        else:
            return None
        delta = getattr(data, "delta", None)
        if not isinstance(delta, str) or not delta:
            return None
        return delta_type, delta

    @staticmethod
    def _is_thinking_done(event: Any) -> bool:
        """识别 SDK public reasoning done，不依赖 provider-specific response 字段。"""

        data = getattr(event, "data", None)
        return getattr(data, "type", None) == "response.reasoning_summary_text.done"

    @staticmethod
    def _drain_pending(state: _RunState) -> list[_PendingEvent]:
        """原子取出 hook 队列，避免同一事件重复投影。"""

        pending = state.pending
        state.pending = []
        return pending

    def _flush_pending_events(
        self,
        state: _RunState,
        *,
        skip_aborted_terminal: bool = False,
    ) -> list[RuntimeEvent]:
        """将队列中的 hook 事件统一投影为 RuntimeEvent，避免正常路径与异常路径重复。"""

        events: list[RuntimeEvent] = []
        for pending in self._drain_pending(state):
            if skip_aborted_terminal and state.aborted and pending.type in {"finalizing", "turn_completed"}:
                continue
            if state.thinking_active and pending.type != "usage_update":
                events.append(self._event(state, "thinking_completed"))
                state.thinking_active = False
            events.append(
                self._event(
                    state,
                    pending.type,
                    text=pending.text,
                    tool_call=pending.tool_call,
                    tool_name=pending.tool_name,
                    tool_call_id=pending.tool_call_id,
                    tool_result=pending.tool_result,
                    tool_round=pending.tool_round,
                    usage=pending.usage,
                    budget_kind=pending.budget_kind,
                    model_visible_context=pending.model_visible_context,
                    observable_output=pending.observable_output,
                    provider_observation=pending.provider_observation,
                )
            )
        return events

    def _event(
        self,
        state: _RunState,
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
        """为每个事件分配进程内 sequence，不暴露 provider 原始 sequence。"""

        if (provider_observation is None and state.provider_transport_observations
                and event_type in {"failed", "aborted", "completed"}):
            # provider 在 on_llm_end 之前断流时没有 model_output 事件；失败终态仍必须带上
            # 已经观察到的 status/chunk/finish facts，避免把 provider failure 变成不可诊断黑洞。
            provider_observation = {
                "transport_attempts": [
                    dict(item) for item in state.provider_transport_observations
                ]
            }
            state.provider_transport_observations.clear()
        state.sequence += 1
        return RuntimeEvent(
            type=event_type,
            provider=state.provider,
            model=state.model,
            sequence=state.sequence,
            text=text,
            thinking_visibility=thinking_visibility,
            tool_call=tool_call,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            tool_result=tool_result,
            result=result,
            tool_round=tool_round,
            usage=usage,
            run_id=state.run_id,
            model_visible_context=model_visible_context,
            observable_output=observable_output,
            provider_observation=provider_observation,
            budget_kind=budget_kind,
        )

    def _failed_result(
        self,
        context: RuntimeContext | None,
        state: _RunState,
        code: str,
        message: str,
        *,
        termination: Literal["failed", "max_turns_exceeded"] = "failed",
        category: str | None = None,
        diagnostic_type: str | None = None,
        exception_type: str | None = None,
        usage: dict[str, int | float] | None = None,
    ) -> RuntimeResult:
        """构造不含原始异常正文的 terminal result。"""

        state.settled = True
        return RuntimeResult(
            final_answer=None,
            provider=self._provider_name,
            model=self._model_name,
            termination=termination,
            tool_calls=tuple(context.tool_calls) if context is not None else (),
            error=RuntimeErrorInfo(
                code=code,
                message=message,
                category=category,
                diagnostic_type=diagnostic_type,
                exception_type=exception_type,
            ),
            usage=usage,
            tool_rounds=state.tool_rounds,
            run_id=context.run_id if context is not None else None,
            tool_results=tuple(context.tool_results) if context is not None else (),
        )

    def _aborted_result(self, context: RuntimeContext | None, state: _RunState) -> RuntimeResult:
        return RuntimeResult(
            final_answer=None,
            provider=self._provider_name,
            model=self._model_name,
            termination="aborted",
            tool_calls=tuple(context.tool_calls) if context else (),
            error=RuntimeErrorInfo(
                code="RUN_ABORTED",
                message="agent run was cancelled",
                category="cancellation",
                diagnostic_type="abort_event",
            ),
            tool_rounds=state.tool_rounds,
            run_id=state.run_id,
            tool_results=tuple(context.tool_results) if context else (),
        )

    @staticmethod
    def _start_abort_watcher(
        abort_event: object | None,
        streamed_result: Any,
        state: _RunState,
    ) -> asyncio.Task[None] | None:
        """监听 cancellation event，并使用 SDK immediate cancel 结束当前 stream。"""

        if abort_event is None:
            return None
        wait = getattr(abort_event, "wait", None)
        if not callable(wait):
            raise TypeError("abort_event must provide is_set() and wait()")

        async def watch() -> None:
            await wait()
            if not state.settled:
                state.aborted = True
                streamed_result.cancel("immediate")

        return asyncio.create_task(watch())

    async def complete_text(self, prompt: str) -> str:
        """为 Router/Planner 提供同一 provider client 的纯文本 completion。"""

        # 兼容 Router 等只需要文本的调用者，同时让 Planner 使用下方 metadata-aware 方法。
        result = await self.complete_text_with_observation(prompt)
        # Provider 空 content 继续显式失败，避免把空字符串交给 JSON parser 猜测。
        if not isinstance(result.content, str) or not result.content.strip():
            raise RuntimeError("provider completion returned no text")
        return result.content.strip()

    def completion_request_projection(
        self,
        *,
        reasoning_effort_override: ReasoningEffort | Literal["none"] | None = None,
        max_tokens_override: int | Literal["omit"] | None = None,
        json_mode: bool = True,
    ) -> dict[str, object]:
        """返回 Router/Planner/Calibration completion 的 provider-facing 安全请求投影。"""

        if isinstance(self._model, ChatGPTResponsesModel):
            return self._model.request_projection(json_mode=json_mode)
        # 这些字段是实际发送给 Chat Completions 的非敏感参数，不包含 API key/header。
        # override 只用于已验证的 Planner treatment；默认 Router 仍使用模型 registry 档位。
        effort = self._resolved_reasoning_effort() if reasoning_effort_override is None else reasoning_effort_override
        projection: dict[str, object] = {
            "provider": self._provider_name, "model": self._model_name,
            "temperature": 0, "json_mode": json_mode, "stream": True,
        }
        if max_tokens_override != "omit":
            projection["max_tokens"] = self.completion_max_tokens if max_tokens_override is None else max_tokens_override
        if effort is not None:
            projection["reasoning_effort"] = effort
        if json_mode:
            projection["response_format"] = {"type": "json_object"}
        return projection

    def fast_completion_reasoning_effort(self) -> ReasoningEffort | Literal["none"] | None:
        """轻量结构化提取/核验阶段对 DeepSeek Flash 关闭长链思考，其余模型保持自身配置。"""
        if self._provider_name == "deepseek" and self._model_name == "deepseek-flash":
            return "none"
        return self._resolved_reasoning_effort()
    _calibration_reasoning_effort = fast_completion_reasoning_effort

    def _resolved_reasoning_effort(self) -> ReasoningEffort | None:
        """仅返回显式配置的 reasoning 档位；未配置时不注入人为默认强度。"""
        return None if self._runtime_settings is None else self._runtime_settings.reasoning_effort

    @property
    def _supports_provider_completion(self) -> bool:
        """真实 Provider Runtime 未关闭时支持无工具确定性补全（如空白终态恢复）。"""

        return not self._closed and (
            isinstance(self._model, ChatGPTResponsesModel) or self._provider_client is not None
        )

    @property
    def supports_answer_calibration(self) -> bool:
        """真实 Provider Runtime 且显式开启校准开关时支持二次答案核验校准。"""

        if not self._supports_provider_completion:
            return False
        return False if self._runtime_settings is None else self._runtime_settings.answer_calibration_enabled

    async def complete_calibration_text_with_observation(self, prompt: str) -> CompletionResult:
        """使用与最终答案一致的输出预算执行无工具证据核验校准（JSON patch）。"""

        return await self.complete_text_with_observation(
            prompt,
            reasoning_effort_override=self._calibration_reasoning_effort(),
            max_tokens_override=self.max_output_tokens,
            json_mode=True,
        )

    async def complete_recovery_text_with_observation(self, prompt: str) -> CompletionResult:
        """无工具纯空白终态恢复：输出原生 Markdown，不开启 JSON mode。"""

        return await self.complete_text_with_observation(
            prompt,
            reasoning_effort_override=self._calibration_reasoning_effort(),
            max_tokens_override=self.max_output_tokens,
            json_mode=False,
        )

    async def complete_text_with_observation(
        self,
        prompt: str,
        *,
        reasoning_effort_override: ReasoningEffort | Literal["none"] | None = None,
        max_tokens_override: int | Literal["omit"] | None = None,
        json_mode: bool = True,
    ) -> CompletionResult:
        """执行一次无工具 completion，并返回安全的 request/response/usage/finish 投影。"""

        if self._closed:
            raise RuntimeError("runtime is closed")
        if isinstance(self._model, ChatGPTResponsesModel):
            return await complete_responses_text(self._model, prompt, self._provider_name, json_mode=json_mode)
        if self._provider_client is None:
            raise RuntimeError("injected runtime model has no provider completion client")
        request_projection = self.completion_request_projection(
            reasoning_effort_override=reasoning_effort_override,
            max_tokens_override=max_tokens_override,
            json_mode=json_mode,
        )
        return await complete_chat_text(self._provider_client, prompt, request_projection)

    async def aclose(self) -> None:
        """幂等关闭 model 和 provider client，确保连接不会跨越 Application。"""

        if self._closed:
            return
        self._closed = True
        model_close = getattr(self._model, "close", None)
        if callable(model_close):
            value = model_close()
            if inspect.isawaitable(value):
                await value
        if self._provider_client is not None:
            await self._provider_client.close()
            self._provider_client = None

    @staticmethod
    def _project_usage(
        result: Any, *, observed: list[dict[str, int | float] | None] | None = None,
    ) -> dict[str, int | float] | None:
        """将 SDK usage 聚合为普通数字；SDK usage 类型不越过 runtime boundary。"""

        if observed:
            # hooks 包含当前在途响应；SDK raw_responses 仅包含已接收终态的响应。
            return aggregate_usage(observed)
        if result is None or not getattr(result, "raw_responses", None):
            return None
        return aggregate_usage(
            _project_usage_mapping(getattr(response, "usage", None)) or None
            for response in result.raw_responses
        )

__all__ = [
    "OpenAIAgentsRuntimeAdapter",
    "RuntimeEventType",
    "_ObservedChatCompletionsModel",
    "_PROVIDER_RESPONSE_OBSERVER",
    "_RunState",
    "_RuntimeHooks",
    "_project_usage_mapping",
    "_provider_response_shape",
    "reserve_budget_stop_results",
]
