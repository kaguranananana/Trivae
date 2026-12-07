"""OpenAI Agents SDK 的 OpenAI-compatible Chat Completions 流式运行时适配器。"""

from __future__ import annotations

import asyncio
import inspect
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from contextvars import Token
from time import perf_counter
from typing import Any, Literal, cast

from agents import Agent, MaxTurnsExceeded, RunConfig, Runner, set_tracing_disabled
from agents.model_settings import ModelSettings as SDKModelSettings
from agents.tool import tool_namespace
from openai import APIStatusError, AsyncOpenAI

from trivae.capabilities.registry import CapabilityRegistry
from trivae.config.limits import DEFAULT_MAX_TOOL_ROUNDS
from trivae.config.model_capabilities import ReasoningEffort, resolve_context_window, resolve_reasoning_effort
from trivae.config.settings import ModelSettings, load_settings
from trivae.query.calibration import (
    CalibrationAborted,
    extract_provider_error_details,
    recover_empty_final_output,
)
from trivae.query.completion import CompletionObservation, CompletionProviderError, CompletionResult
from trivae.query.evidence import (
    ToolResultProjectionError,
    ToolResultRecord,
    has_incomplete_empty_result_evidence,
    has_verified_zero_result_evidence,
)
from trivae.query.runtime.budget import (
    ToolResultBudgetConfig,
    ToolResultBudgetError,
    ToolResultBudgetExhausted,
)
from trivae.query.runtime.chatgpt_responses import (
    ChatGPTAuth,
    ChatGPTResponsesError,
    ChatGPTResponsesModel,
    project_response_usage,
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
from trivae.query.runtime.openai_tools import (
    ExecuteSQLSDKToolAdapter,
    FindMembersSDKToolAdapter,
    GetMessageContextSDKToolAdapter,
    GetRecentMessagesSDKToolAdapter,
    GetSchemaSDKToolAdapter,
    LexicalSearchSDKToolAdapter,
    SearchMessagesSDKToolAdapter,
    SemanticSearchSDKToolAdapter,
    protect_tool_result_budget,
    reserve_budget_stop_results,
)
from trivae.query.runtime.prompt import SYSTEM_PROMPT
from trivae.query.runtime.provider_models import (
    _DEFAULT_COMPLETION_MAX_TOKENS,
    _DEFAULT_MAX_OUTPUT_TOKENS,
    _FINAL_SYNTHESIS_RESPONSE_FORMAT,
    _PROVIDER_RESPONSE_OBSERVER,
    _ObservedChatCompletionsModel,
    _provider_http_error_observation,
    _provider_response_shape,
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
        runtime_settings = settings
        if model is None:
            # 只有显式创建真实 runtime 时才读取密钥并创建外部 client。
            resolved_settings = settings or load_settings()
            runtime_settings = resolved_settings
            self._model, self._provider_client = self._build_openai_compatible_model(resolved_settings)
            self._provider_name = resolved_settings.provider
            self._model_name = resolved_settings.model_name
            configured_max_turns = resolved_settings.max_turns
            configured_max_tool_rounds = resolved_settings.max_tool_rounds
            configured_max_output_tokens = resolved_settings.max_output_tokens
            configured_completion_max_tokens = resolved_settings.completion_max_tokens
        else:
            # ScriptedModel 等测试模型通过注入进入，不需要 provider key 或网络。
            self._model = model
            self._provider_name = provider_name or (settings.provider if settings is not None else "injected")
            self._model_name = model_name or (settings.model_name if settings is not None else "injected-model")
            configured_max_turns = settings.max_turns if settings is not None else 8
            # 注入模型与真实Provider共用轮次默认值，避免测试或其他入口仍停留在旧的三轮。
            configured_max_tool_rounds = settings.max_tool_rounds if settings is not None else DEFAULT_MAX_TOOL_ROUNDS
            configured_max_output_tokens = (
                settings.max_output_tokens if settings is not None else _DEFAULT_MAX_OUTPUT_TOKENS
            )
            configured_completion_max_tokens = (
                settings.completion_max_tokens
                if settings is not None
                else _DEFAULT_COMPLETION_MAX_TOKENS
            )

        # 统一在 adapter 这一处解析 context，避免 Runtime 各处按 model name 写特判。
        configured_mode = (
            runtime_settings.tool_result_budget_mode if runtime_settings is not None else "dynamic"
        )
        if configured_mode == "fixed":
            # fixed 是显式回归基线，不消费 context，也不把 registry 能力伪装进 Trace。
            context_resolution = None
        else:
            context_resolution = resolve_context_window(
                explicit_context_window_tokens=(
                    runtime_settings.model_context_window_tokens if runtime_settings is not None else None
                ),
                provider=self._provider_name,
                model_name=self._model_name,
            )
        self._tool_result_budget_config = ToolResultBudgetConfig(
            mode=configured_mode,
            context_window_tokens=(
                None if context_resolution is None else context_resolution.context_window_tokens
            ),
            context_window_source=(
                "not_used" if context_resolution is None else context_resolution.source
            ),
            per_call_tool_result_percent=(
                runtime_settings.per_call_tool_result_percent
                if runtime_settings is not None
                else ToolResultBudgetConfig().per_call_tool_result_percent
            ),
            per_call_tool_result_cap=(
                runtime_settings.per_call_tool_result_cap
                if runtime_settings is not None
                else ToolResultBudgetConfig().per_call_tool_result_cap
            ),
            run_tool_evidence_percent=(
                runtime_settings.run_tool_evidence_percent
                if runtime_settings is not None
                else ToolResultBudgetConfig().run_tool_evidence_percent
            ),
            run_tool_evidence_cap=(
                runtime_settings.run_tool_evidence_cap
                if runtime_settings is not None
                else ToolResultBudgetConfig().run_tool_evidence_cap
            ),
            run_tool_evidence_budget_override=(
                runtime_settings.run_tool_evidence_budget if runtime_settings is not None else None
            ),
        )

        self._runtime_settings = runtime_settings
        self.max_turns = configured_max_turns if max_turns is None else max_turns
        self.max_tool_rounds = (
            configured_max_tool_rounds if max_tool_rounds is None else max_tool_rounds
        )
        self.max_output_tokens = configured_max_output_tokens
        self.completion_max_tokens = configured_completion_max_tokens
        if isinstance(self.max_turns, bool) or not isinstance(self.max_turns, int) or self.max_turns <= 0:
            raise ValueError("max_turns must be a positive integer")
        if (
            isinstance(self.max_tool_rounds, bool)
            or not isinstance(self.max_tool_rounds, int)
            or self.max_tool_rounds <= 0
        ):
            raise ValueError("max_tool_rounds must be a positive integer")
        if (
            isinstance(self.max_output_tokens, bool)
            or not isinstance(self.max_output_tokens, int)
            or self.max_output_tokens <= 0
        ):
            raise ValueError("max_output_tokens must be a positive integer")
        if (
            isinstance(self.completion_max_tokens, bool)
            or not isinstance(self.completion_max_tokens, int)
            or self.completion_max_tokens <= 0
        ):
            raise ValueError("completion_max_tokens must be a positive integer")

    def _build_openai_compatible_model(self, settings: ModelSettings) -> tuple[Any, AsyncOpenAI | None]:
        """构造并保留兼容 Chat Completions 的 client，供 runtime 和 aclose 共用。"""

        # M4 没有 Trivae Trace backend；显式关闭 hosted tracing，避免产生额外外部依赖。
        set_tracing_disabled(True)
        if settings.provider == "chatgpt-plan":
            # OAuth 只存在独立认证管理器，不放进 Settings、Agent 或 hosted tracing。
            if self._chatgpt_auth is None:
                from trivae.auth import ChatGPTAuthManager
                self._chatgpt_auth = ChatGPTAuthManager()
            def observe(observation: Mapping[str, object]) -> None:
                # 每次读取当前任务的 ContextVar，避免复用 Runtime 时串联 Query。
                observer = _PROVIDER_RESPONSE_OBSERVER.get()
                if observer is not None:
                    observer(observation)

            chatgpt_model = ChatGPTResponsesModel(
                model=settings.model_name, auth=self._chatgpt_auth, observer=observe,
                reasoning_effort=settings.chatgpt_reasoning_effort,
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
        if self._abort_is_set(abort_event):
            state.aborted = True
            result = self._aborted_result((), 0, state.run_id, ())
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
            streamed_result = Runner.run_streamed(
                agent,
                cast(Any, self._build_input(request)),
                context=context,
                max_turns=self.max_turns,
                hooks=_RuntimeHooks(state, self.max_tool_rounds),
                run_config=RunConfig(tracing_disabled=True),
            )
            abort_task = self._start_abort_watcher(abort_event, streamed_result, state)

            async for sdk_event in streamed_result.stream_events():
                # hook 事件先进入稳定队列，按 SDK 观察到的顺序投影出去。
                for pending in self._drain_pending(state):
                    # Tool/model lifecycle 到达时，先关闭仍开放的 reasoning 段，避免跨阶段粘连。
                    if state.thinking_active and pending.type != "usage_update":
                        yield self._event(state, "thinking_completed")
                        state.thinking_active = False
                    yield self._event(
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
            for pending in self._drain_pending(state):
                if state.aborted and pending.type in {"finalizing", "turn_completed"}:
                    continue
                if state.thinking_active and pending.type != "usage_update":
                    yield self._event(state, "thinking_completed")
                    state.thinking_active = False
                yield self._event(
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

            # reasoning 后若没有正文或 hook 事件，SDK stream 结束本身就是最后的真实边界。
            if state.thinking_active:
                yield self._event(state, "thinking_completed")
                state.thinking_active = False

            if state.aborted:
                result = self._aborted_result(
                    tuple(context.tool_calls) if context is not None else (),
                    state.tool_rounds,
                    context.run_id if context is not None else None,
                    tuple(context.tool_results) if context is not None else (),
                )
                yield self._event(state, "aborted", result=result)
                return

            final_output = getattr(streamed_result, "final_output", None)
            usage = self._project_usage(streamed_result, observed=state.response_usage)
            if (
                isinstance(final_output, str)
                and not final_output.strip()
                and context is not None
                and context.tool_results
                and self.supports_answer_calibration
                and not state.aborted
                and not self._abort_is_set(abort_event)
            ):
                try:
                    recovered_text, usage = await recover_empty_final_output(
                        query=request.query,
                        prior_context=request.model_context,
                        tool_results=tuple(context.tool_results),
                        complete_fn=self.complete_calibration_text_with_observation,
                        usage=usage,
                        abort_event=abort_event,
                        transport_observer=observe_provider_response,
                    )
                    if recovered_text is not None:
                        final_output = recovered_text
                except CalibrationAborted:
                    state.aborted = True
            if state.aborted or self._abort_is_set(abort_event):
                state.aborted = True
                result = self._aborted_result(
                    tuple(context.tool_calls) if context is not None else (),
                    state.tool_rounds,
                    context.run_id if context is not None else None,
                    tuple(context.tool_results) if context is not None else (),
                )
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
                tool_calls=tuple(context.tool_calls) if context is not None else (),
                usage=usage,
                tool_rounds=state.tool_rounds,
                run_id=context.run_id if context is not None else None,
                tool_results=tuple(context.tool_results) if context is not None else (),
            )
            state.settled = True
            yield self._event(state, "completed", result=result)
        except MaxTurnsExceeded as exc:
            if state.aborted:
                result = self._aborted_result(
                    tuple(context.tool_calls) if context is not None else (),
                    state.tool_rounds,
                    context.run_id if context is not None else None,
                    tuple(context.tool_results) if context is not None else (),
                )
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
        except ToolResultBudgetExhausted as exc:
            # dynamic pool 耗尽是预算契约错误，使用稳定 code 暴露根因，不把异常正文送给 provider。
            result = self._failed_result(
                context,
                state,
                "TOOL_RESULT_BUDGET_EXHAUSTED",
                "dynamic Tool Result run budget exhausted",
                category="budget",
                diagnostic_type=type(exc).__name__,
                exception_type=type(exc).__name__,
                usage=self._project_usage(streamed_result, observed=state.response_usage),
            )
            yield self._event(state, "failed", result=result)
        except ToolResultBudgetError as exc:
            # 配置/结算契约错误必须与普通 provider runtime failure 区分，便于 Trace 定位。
            result = self._failed_result(
                context,
                state,
                "TOOL_RESULT_BUDGET_ERROR",
                "Tool Result budget contract failed",
                category="budget",
                diagnostic_type=type(exc).__name__,
                exception_type=type(exc).__name__,
                usage=self._project_usage(streamed_result, observed=state.response_usage),
            )
            yield self._event(state, "failed", result=result)
        except Exception as exc:
            if state.aborted:
                result = self._aborted_result(
                    tuple(context.tool_calls) if context is not None else (),
                    state.tool_rounds,
                    context.run_id if context is not None else None,
                    tuple(context.tool_results) if context is not None else (),
                )
                yield self._event(state, "aborted", result=result)
                return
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
            # 对外只保留稳定 code/type；原始异常正文可能含 key、请求体或 provider 敏感内容。
            result = self._failed_result(
                context,
                state,
                budget_code or provider_error_code or "RUNTIME_ERROR",
                str(exc) if safe_provider_error is not None else "agent runtime execution failed",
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
        return RuntimeContext(
            run_id=run_id or f"run-{uuid.uuid4().hex}",
            tool_identity_prefix=request.request_id,
            scope=request.scope,
            capability_registry=self.capability_registry,
            available_capabilities=request.available_capabilities,
            abort_event=abort_event,
            trace_context=request.trace_context,
            tool_result_budget_policy=self._tool_result_budget_config.new_policy(),
            context_window_limit=request.context_window_limit,
        )

    def _build_agent(self, request: AgentRunRequest, context: RuntimeContext, state: _RunState) -> Any:
        """按 request 白名单注册工具，并动态追加 soft plan/final synthesis instructions。"""

        tool_specs: tuple[tuple[str, type[Any], bool], ...] = (
            ("search_messages", SearchMessagesSDKToolAdapter, True),
            ("lexical_search", LexicalSearchSDKToolAdapter, True),
            ("semantic_search", SemanticSearchSDKToolAdapter, True),
            ("get_recent_messages", GetRecentMessagesSDKToolAdapter, True),
            ("get_message_context", GetMessageContextSDKToolAdapter, False),
            ("find_members", FindMembersSDKToolAdapter, True),
            ("get_schema", GetSchemaSDKToolAdapter, False),
            ("execute_sql", ExecuteSQLSDKToolAdapter, True),
        )
        tools: list[Any] = [
            adapter_cls(context.capability_registry).as_sdk_tool(
                **({"trusted_max_results": context.scope.max_results} if bounded else {})
            )
            for name, adapter_cls, bounded in tool_specs
            if name in context.available_capabilities
        ]

        def instructions(_wrapper: Any, _agent: Any) -> str:
            # 计划只作为模型提示；预算事实直接读取当前 run state，避免模型误判并行调用的消耗。
            parts = [SYSTEM_PROMPT]
            # 当前 state 只在真实 Tool Result 完成后递增，因此多个并行调用仍只记一轮。
            consumed_tool_rounds = state.tool_rounds
            # finalizing 不再开放工具，剩余轮数应明确显示为零而不是产生额外调用暗示。
            remaining_tool_rounds = max(0, self.max_tool_rounds - consumed_tool_rounds)
            # 将本轮预算事实附加到每次动态 instructions，确保下一轮读取最新 state。
            parts.append(
                "\nTool-round budget: "
                f"{consumed_tool_rounds} consumed, {remaining_tool_rounds} remaining, "
                f"of {self.max_tool_rounds} total. Multiple tool calls from one model turn "
                "consume one round. The finalizing synthesis turn uses no tools and consumes "
                "no additional round."
            )
            if context.tool_results:
                # 复用Finalizer的同一判定，避免让模型自行猜测统计行是否允许no_result。
                zero_allowed = has_verified_zero_result_evidence(tuple(context.tool_results))
                # 每次工具返回后重新计算，随后新增的事实或失败都可能改变格式资格。
                eligibility = "allowed" if zero_allowed else "unavailable"
                # 只传递资格事实；最终输出仍必须通过原Finalizer，不替模型改写或兜底。
                parts.append(f"\nHost-verified no_result eligibility: {eligibility}. ")
                if has_incomplete_empty_result_evidence(tuple(context.tool_results)):
                    # 明确提供正式出口；不要求模型为检索观察编造消息来源。
                    parts.append("Host-verified insufficient_evidence eligibility: allowed. "
                                 "Use kind=insufficient_evidence to report no matches in the recoverable material "
                                 "and explain incomplete coverage; do not claim the full scope is empty. ")
                elif not zero_allowed:
                    # 有可引用事实时采用正常claims；缺少证据时保持不确定，不能声称完整为空。
                    parts.append("Do not return kind=no_result for the current tool history. "
                                 "Use normal claims with returned source handles for available facts; "
                                 "state evidence limitations without inventing facts.")
            if request.plan_guidance:
                parts.append("\n" + request.plan_guidance)
            if state.finalizing:
                # 动态预算提示区分 Token 与轮次；SYSTEM_PROMPT 主体和检索策略保持原样。
                exhausted_budget = "Tool Result token budget" if context.tool_result_budget_exhausted else "Tool budget"
                parts.append(
                    f"\n{exhausted_budget} is exhausted. Do not call any tool. Synthesize the final answer "
                    "from the evidence already returned, state limitations plainly, and start your JSON "
                    "response immediately with `{`."
                )
            return "".join(parts)

        # 从精确 provider/model registry 读取已验证请求档位；未知组合不猜测 reasoning。
        reasoning_effort = self._resolved_reasoning_effort()
        reasoning = None if reasoning_effort is None else {"effort": reasoning_effort}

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
                max_tokens=self.max_output_tokens, reasoning=reasoning,
                extra_args={"response_format": _FINAL_SYNTHESIS_RESPONSE_FORMAT},
            )
        )
        return Agent(
            name="Trivae Agent",
            instructions=instructions,
            model=self._model,
            # 让兼容 Provider 透传已验证的 JSON mode；最终文本仍由 M5 finalizer 解析和验证。
            model_settings=sdk_settings,
            tools=tools,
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
                and (self._provider_name != "chatgpt-plan" or event_type in {"failed", "aborted", "completed"})):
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

    def _aborted_result(
        self,
        tool_calls: tuple[RuntimeToolCall, ...],
        tool_rounds: int,
        run_id: str | None,
        tool_results: tuple[Any, ...],
    ) -> RuntimeResult:
        """构造 cancellation terminal result；取消不伪装成完成。"""

        return RuntimeResult(
            final_answer=None,
            provider=self._provider_name,
            model=self._model_name,
            termination="aborted",
            tool_calls=tool_calls,
            error=RuntimeErrorInfo(
                code="RUN_ABORTED",
                message="agent run was cancelled",
                category="cancellation",
                diagnostic_type="abort_event",
            ),
            tool_rounds=tool_rounds,
            run_id=run_id,
            tool_results=tool_results,
        )

    @staticmethod
    def _abort_is_set(abort_event: object | None) -> bool:
        """读取 asyncio.Event 风格信号；未提供信号时不引入隐式取消源。"""

        if abort_event is None:
            return False
        is_set = getattr(abort_event, "is_set", None)
        if not callable(is_set):
            raise TypeError("abort_event must provide is_set() and wait()")
        return bool(is_set())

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
        max_tokens_override: int | None = None,
    ) -> dict[str, object]:
        """返回 Router/Planner/Calibration completion 的 provider-facing 安全请求投影。"""

        if isinstance(self._model, ChatGPTResponsesModel):
            return self._model.request_projection()
        # 这些字段是实际发送给 Chat Completions 的非敏感参数，不包含 API key/header。
        # override 只用于已验证的 Planner treatment；默认 Router 仍使用模型 registry 档位。
        effort = self._resolved_reasoning_effort() if reasoning_effort_override is None else reasoning_effort_override
        max_tokens = self.completion_max_tokens if max_tokens_override is None else max_tokens_override
        return {
            "provider": self._provider_name,
            "model": self._model_name,
            "temperature": 0,
            "max_tokens": max_tokens,
            "json_mode": True,
            "response_format": dict(_FINAL_SYNTHESIS_RESPONSE_FORMAT),
            "reasoning_effort": effort,
        }

    def planner_completion_request_projection(self) -> dict[str, object]:
        """投影 Planner 专属完成请求，保证 Trace 与实际请求一致。"""

        return self.completion_request_projection(reasoning_effort_override=self._planner_reasoning_effort())

    def _planner_reasoning_effort(self) -> ReasoningEffort | Literal["none"] | None:
        """仅对已实测的官方 DeepSeek Flash 关闭 Planner thinking。"""

        # 当前 Planner-only 实验只验证了这一精确身份；其它 Provider 保留原有档位。
        if self._provider_name == "deepseek" and self._model_name == "deepseek-flash":
            return "none"
        return self._resolved_reasoning_effort()

    def _resolved_reasoning_effort(self) -> ReasoningEffort | None:
        """复用同一精确能力 registry，保证 Agent、Planner 和 Router 请求一致。"""

        return resolve_reasoning_effort(
            provider=self._provider_name,
            model_name=self._model_name,
        )

    async def complete_planner_text_with_observation(self, prompt: str) -> CompletionResult:
        """用与投影一致的 Planner treatment 进行一次 JSON completion。"""

        return await self.complete_text_with_observation(
            prompt,
            reasoning_effort_override=self._planner_reasoning_effort(),
        )

    @property
    def supports_answer_calibration(self) -> bool:
        """真实 Provider Runtime 且未显式关闭校准开关时支持答案核验校准。"""

        if self._closed:
            return False
        enabled = True if self._runtime_settings is None else self._runtime_settings.answer_calibration_enabled
        return enabled and (isinstance(self._model, ChatGPTResponsesModel) or self._provider_client is not None)

    async def complete_calibration_text_with_observation(self, prompt: str) -> CompletionResult:
        """使用与最终答案一致的输出预算执行无工具证据核验校准。"""

        return await self.complete_text_with_observation(
            prompt,
            max_tokens_override=self.max_output_tokens,
        )

    async def complete_text_with_observation(
        self,
        prompt: str,
        *,
        reasoning_effort_override: ReasoningEffort | Literal["none"] | None = None,
        max_tokens_override: int | None = None,
    ) -> CompletionResult:
        """执行一次 JSON completion，并返回安全的 request/response/usage/finish 投影。"""

        if self._closed:
            raise RuntimeError("runtime is closed")
        if isinstance(self._model, ChatGPTResponsesModel):
            return await self._complete_chatgpt_text(prompt)
        if self._provider_client is None:
            raise RuntimeError("injected runtime model has no provider completion client")
        request_projection = self.completion_request_projection(
            reasoning_effort_override=reasoning_effort_override,
            max_tokens_override=max_tokens_override,
        )
        max_tokens = self.completion_max_tokens if max_tokens_override is None else max_tokens_override
        started = perf_counter()
        try:
            response = await self._provider_client.chat.completions.create(
                model=self._model_name,
                messages=[
                    {"role": "system", "content": "Return only the requested JSON or concise text."},
                    {"role": "user", "content": prompt},
                ],
                temperature=0,
                # Router/Planner 都要求 JSON；显式 JSON mode 让 provider 不依赖裸 prompt 约束。
                response_format=cast(Any, _FINAL_SYNTHESIS_RESPONSE_FORMAT),
                max_tokens=max_tokens,
                reasoning_effort=cast(ReasoningEffort | Literal["none"] | None, request_projection["reasoning_effort"]),
            )
        except APIStatusError as exc:
            # Router/Planner 已有 provider-neutral 失败观测通路；保留 HTTP 事实而不是只剩类型名。
            raise CompletionProviderError(
                f"provider completion failed (HTTP {exc.status_code})",
                CompletionObservation(
                    provider=self._provider_name,
                    model=self._model_name,
                    request=request_projection,
                    latency_ms=(perf_counter() - started) * 1000,
                    transport=_provider_http_error_observation(exc, stream=False),
                ),
            ) from exc
        # 只读取公开 choices/message 字段；不保存 SDK response 或 raw repr。
        choices = getattr(response, "choices", None)
        choice = choices[0] if isinstance(choices, (list, tuple)) and choices else None
        message = None if choice is None else getattr(choice, "message", None)
        content = None if message is None else getattr(message, "content", None)
        # finish_reason 是判断 Provider length 截断的关键事实，缺失时保持 None。
        finish_reason = None if choice is None else getattr(choice, "finish_reason", None)
        if not isinstance(finish_reason, str):
            finish_reason = None
        # usage 只投影常见的数字字段，不跨 boundary 传递 SDK Usage 对象。
        usage = self._project_completion_usage(response)
        observation = CompletionObservation(
            provider=self._provider_name,
            model=self._model_name,
            request=request_projection,
            latency_ms=(perf_counter() - started) * 1000,
            finish_reason=finish_reason,
            usage=usage,
            response_content=content if isinstance(content, str) else None,
        )
        # content 非字符串时返回 None，让 SoftPlanner 将其归为 provider response 阶段失败。
        return CompletionResult(content if isinstance(content, str) else None, observation)

    async def _complete_chatgpt_text(self, prompt: str) -> CompletionResult:
        """Router/Planner 收集同一 Responses 流；JSON 和终态校验不绕过 Provider。"""

        model = cast(ChatGPTResponsesModel, self._model)
        started = perf_counter()
        projection = model.request_projection()
        payload = model._payload(
            "Return only the requested JSON.", [{"role": "user", "content": prompt}],
            SDKModelSettings(), [], None, [],
        )
        try:
            response, transport = await model.collect_response(payload)
        except ChatGPTResponsesError as exc:
            # 错误观测使用同一安全元数据，供 Router/Planner 的原 failure contract 归因。
            exc.completion_observation = CompletionObservation(
                provider=self._provider_name, model=self._model_name, request=projection,
                latency_ms=(perf_counter() - started) * 1000, transport=exc.safe_observation,
            )
            raise
        content = response.output_text
        return CompletionResult(content, CompletionObservation(
            provider=self._provider_name, model=response.model, request=projection,
            latency_ms=(perf_counter() - started) * 1000, finish_reason="stop",
            usage=project_response_usage(response), response_content=content, transport=transport,
        ))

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

    @staticmethod
    def _project_completion_usage(response: Any) -> dict[str, int | float] | None:
        """把 Chat Completion usage 转成普通数字，保留 output token 诊断。"""

        usage = getattr(response, "usage", None)
        projected = _project_usage_mapping(usage)
        return projected or None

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
