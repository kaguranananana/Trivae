from __future__ import annotations

import asyncio
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agents.model_settings import ModelSettings as SDKModelSettings
from agents.models.chatcmpl_converter import Converter
from agents.models.openai_chatcompletions import OpenAIChatCompletionsModel
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call

from tests.test_ingestion import make_message, write_export
from trivae.bootstrap.application import create_application
from trivae.capabilities import CapabilityRegistry, ExecutionScope
from trivae.capabilities.contracts import ToolEnvelope
from trivae.config.limits import DEFAULT_LEXICAL_RESULT_LIMIT
from trivae.config.settings import (
    DEFAULT_DEEPSEEK_BASE_URL,
    ModelSettings,
    SettingsError,
    load_settings,
)
from trivae.interfaces.tui.models import TuiProjectionEngine
from trivae.query.contracts import QueryRequest
from trivae.query.runtime.contracts import AgentRunRequest, AgentRuntimeContractError, RuntimeEvent
from trivae.query.runtime.openai_adapter import (
    _PROVIDER_RESPONSE_OBSERVER,
    OpenAIAgentsRuntimeAdapter,
    _ObservedChatCompletionsModel,
    _OpenCodeGoChatCompletionsModel,
    _provider_response_shape,
    _RuntimeHooks,
)
from trivae.query.runtime.provider_models import (
    _ObservedProviderStream,
    _response_needs_json_repair,
)
from trivae.query.streaming import QueryStreamEvent


class _RecordingSearchTool:
    """仅用于验证 SDK 工具把 typed input 和 trusted scope 原样交给 registry。"""

    name = "search_messages"

    def __init__(self) -> None:
        self.requests: list[tuple[object, ExecutionScope]] = []

    def invoke(self, request: object, scope: ExecutionScope) -> ToolEnvelope:
        self.requests.append((request, scope))
        return ToolEnvelope("ok", None, {"truncated": False}, None)


async def _collect_runtime_events(
    runtime: OpenAIAgentsRuntimeAdapter,
    request: AgentRunRequest,
) -> list[RuntimeEvent]:
    """完整消费 Runtime stream，确保 hook 事件已经进入可断言的顺序。"""

    return [event async for event in runtime.stream(request)]


class SettingsTests(unittest.TestCase):
    """配置读取必须有默认值、明确校验和 secret-safe 投影。"""

    def test_new_provider_variables_take_priority_over_legacy_deepseek_values(self) -> None:
        settings = load_settings(
            {
                "TRIVAE_MODEL_PROVIDER": "deepseek",
                "TRIVAE_MODEL_API_KEY": "new-fake-key",
                "TRIVAE_MODEL_BASE_URL": "https://new.example.test/v1",
                "TRIVAE_MODEL_NAME": "new-model",
                "DEEPSEEK_API_KEY": "legacy-fake-key",
                "DEEPSEEK_BASE_URL": "https://legacy.example.test/v1",
            }
        )

        self.assertEqual(settings.api_key, "new-fake-key")
        self.assertEqual(settings.base_url, "https://new.example.test/v1")

    def test_empty_new_variables_do_not_fallback_to_legacy_values(self) -> None:
        base = {
            "TRIVAE_MODEL_PROVIDER": "deepseek",
            "TRIVAE_MODEL_NAME": "deepseek-flash",
            "DEEPSEEK_API_KEY": "legacy-fake-key",
            "DEEPSEEK_BASE_URL": "https://api.deepseek.com",
        }
        for name in ("TRIVAE_MODEL_API_KEY", "TRIVAE_MODEL_BASE_URL"):
            with self.subTest(name=name):
                with self.assertRaises(SettingsError):
                    load_settings({**base, name: ""})

    def test_load_settings_defaults_and_redacts_key(self) -> None:
        settings = load_settings(
            {
                "DEEPSEEK_API_KEY": "test-secret-value",
                "TRIVAE_MODEL_NAME": "deepseek-chat-test",
            }
        )

        self.assertEqual(settings.base_url, DEFAULT_DEEPSEEK_BASE_URL)
        self.assertEqual(settings.provider, "deepseek")
        self.assertEqual(settings.max_turns, 8)
        self.assertEqual(settings.max_output_tokens, 16384)
        self.assertEqual(settings.completion_max_tokens, 2048)
        self.assertNotIn("test-secret-value", repr(settings))
        self.assertNotIn("test-secret-value", str(settings.to_safe_dict()))
        self.assertTrue(settings.to_safe_dict()["api_key_configured"])

    def test_load_settings_rejects_missing_required_values_and_provider(self) -> None:
        invalid_envs = (
            {"TRIVAE_MODEL_NAME": "deepseek-chat-test"},
            {
                "TRIVAE_MODEL_PROVIDER": "opencode-go",
                "DEEPSEEK_API_KEY": "legacy-fake-key",
                "DEEPSEEK_BASE_URL": "https://api.deepseek.com",
                "TRIVAE_MODEL_NAME": "deepseek-v4-flash",
            },
            {
                "TRIVAE_MODEL_PROVIDER": "opencode-go",
                "TRIVAE_MODEL_BASE_URL": "https://opencode.ai/zen/go/v1",
                "TRIVAE_MODEL_NAME": "deepseek-v4-flash",
            },
            {
                "TRIVAE_MODEL_PROVIDER": "opencode-go",
                "TRIVAE_MODEL_API_KEY": "fake-opencode-go-key",
                "TRIVAE_MODEL_NAME": "deepseek-v4-flash",
            },
            {
                "TRIVAE_MODEL_PROVIDER": "deepseek",
                "TRIVAE_MODEL_API_KEY": "fake-deepseek-key",
                "TRIVAE_MODEL_NAME": "deepseek-flash",
            },
            {
                "TRIVAE_MODEL_PROVIDER": "opencode-go",
                "TRIVAE_MODEL_API_KEY": "fake-opencode-go-key",
                "TRIVAE_MODEL_BASE_URL": "https://opencode.ai/zen/go/v1",
            },
            {
                "TRIVAE_MODEL_API_KEY": "fake-key",
                "TRIVAE_MODEL_BASE_URL": "https://example.test/v1",
                "TRIVAE_MODEL_NAME": "model",
                "TRIVAE_MODEL_PROVIDER": "other",
            },
        )
        for env in invalid_envs:
            with self.subTest(env=env), self.assertRaises(SettingsError):
                load_settings(env)

    def test_load_settings_rejects_invalid_provider_budgets(self) -> None:
        base = {
            "DEEPSEEK_API_KEY": "secret",
            "TRIVAE_MODEL_NAME": "model",
        }
        for name in ("TRIVAE_MAX_OUTPUT_TOKENS", "TRIVAE_COMPLETION_MAX_TOKENS"):
            with self.subTest(name=name):
                values = {**base, name: "0"}
                with self.assertRaises(SettingsError):
                    load_settings(values)


class RuntimeAdapterTests(unittest.TestCase):
    """用 SDK ScriptedModel 验证真实 tool pipeline 和 max_turns 边界。"""

    def setUp(self) -> None:
        self.registry = CapabilityRegistry()
        self.tool = _RecordingSearchTool()
        self.registry.register(self.tool)
        self.scope = ExecutionScope(allowed_session_ids=("qq:100",), max_results=5)

    def test_runtime_request_rejects_invalid_scope_and_capability_container(self) -> None:
        with self.assertRaises(AgentRuntimeContractError):
            AgentRunRequest("query", None, ("search_messages",))
        with self.assertRaises(AgentRuntimeContractError):
            AgentRunRequest("query", self.scope, None)

    def test_deepseek_flash_uses_verified_context_reasoning_and_standard_json_tools(self) -> None:
        """官方 DeepSeek identity 使用 registry 能力，不继承 OpenCode Go 兼容层。"""

        settings = load_settings(
            {
                "TRIVAE_MODEL_PROVIDER": "deepseek",
                "TRIVAE_MODEL_API_KEY": "fake-deepseek-key",
                "TRIVAE_MODEL_BASE_URL": "https://api.deepseek.com",
                "TRIVAE_MODEL_NAME": "deepseek-flash",
            }
        )
        runtime = OpenAIAgentsRuntimeAdapter(self.registry, settings=settings, max_turns=3)
        request = AgentRunRequest("Find evidence", self.scope)
        agent = runtime._build_agent(request, runtime._build_context(request), object())

        self.assertIsInstance(runtime._model, OpenAIChatCompletionsModel)
        self.assertIsInstance(runtime._model, _ObservedChatCompletionsModel)
        assert runtime._provider_client is not None
        self.assertEqual(str(runtime._provider_client.base_url).rstrip("/"), settings.base_url)
        self.assertNotIn("x-opencode-session", runtime._provider_client.default_headers)
        self.assertEqual(runtime.max_turns, 3)
        self.assertEqual(runtime._tool_result_budget_config.context_window_tokens, 1_000_000)
        self.assertEqual(runtime._tool_result_budget_config.context_window_source, "verified_model_registry")
        self.assertIsNotNone(agent.model_settings.reasoning)
        self.assertEqual(agent.model_settings.reasoning.effort, "low")
        self.assertEqual(agent.model_settings.extra_args, {"response_format": {"type": "json_object"}})
        self.assertEqual(agent.model_settings.max_tokens, 16384)
        asyncio.run(runtime.aclose())

    def test_opencode_go_agent_does_not_combine_tools_with_json_mode(self) -> None:
        """OpenCode Go 的已验证兼容边界只在 Runtime adapter 内处理。"""

        settings = load_settings(
            {
                "TRIVAE_MODEL_PROVIDER": "opencode-go",
                "TRIVAE_MODEL_API_KEY": "fake-opencode-go-key",
                "TRIVAE_MODEL_BASE_URL": "https://opencode.ai/zen/go/v1",
                "TRIVAE_MODEL_NAME": "deepseek-v4-flash",
            }
        )
        runtime = OpenAIAgentsRuntimeAdapter(
            self.registry,
            settings=settings,
        )
        request = AgentRunRequest("Find evidence", self.scope)
        context = runtime._build_context(request)
        agent = runtime._build_agent(request, context, object())

        self.assertIsInstance(runtime._model, _OpenCodeGoChatCompletionsModel)
        assert runtime._provider_client is not None
        self.assertEqual(str(runtime._provider_client.base_url).rstrip("/"), settings.base_url)
        self.assertEqual(runtime._provider_client.default_headers["x-opencode-session"], "trivae-runtime")
        self.assertEqual(runtime._provider_client.default_headers["User-Agent"], "trivae/0.1.0")
        self.assertIsNotNone(agent.model_settings.reasoning)
        self.assertEqual(agent.model_settings.reasoning.effort, "low")
        self.assertEqual(
            agent.model_settings.extra_args,
            {"response_format": {"type": "json_object"}},
        )
        _, adjusted_kwargs = _OpenCodeGoChatCompletionsModel._adjust_model_call(
            (),
            {"model_settings": agent.model_settings, "tools": agent.tools},
        )
        adjusted_settings = adjusted_kwargs["model_settings"]
        self.assertEqual(adjusted_settings.extra_args, {})
        _, no_tool_kwargs = _OpenCodeGoChatCompletionsModel._adjust_model_call(
            (),
            {"model_settings": agent.model_settings, "tools": []},
        )
        self.assertEqual(
            no_tool_kwargs["model_settings"].extra_args,
            {"response_format": {"type": "json_object"}},
        )
        self.assertEqual(agent.model_settings.max_tokens, 16384)
        asyncio.run(runtime.aclose())

    def test_opencode_go_finalization_repair_only_targets_non_json_tool_turn(self) -> None:
        """验证 Provider 修复只处理已观测的非 JSON 最终文本，不改变正常工具结果。"""

        invalid_response = SimpleNamespace(
            output=[
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "说明文字\\n```json\\n{}\\n```"}],
                }
            ]
        )
        valid_response = SimpleNamespace(
            output=[
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": '{"content_blocks": []}'}],
                }
            ]
        )
        tool_response = SimpleNamespace(
            output=[{"type": "function_call", "name": "lexical_search", "arguments": "{}"}]
        )

        self.assertTrue(_response_needs_json_repair(invalid_response, [object()]))
        self.assertFalse(_response_needs_json_repair(valid_response, [object()]))
        self.assertFalse(_response_needs_json_repair(tool_response, [object()]))
        self.assertFalse(_response_needs_json_repair(invalid_response, []))

    def test_opencode_go_stream_repair_replays_only_without_tools(self) -> None:
        """验证 stream repair 丢弃不合约文本，并只把无工具 JSON 回合交给 Runner。"""

        invalid = SimpleNamespace(
            type="response.completed",
            response=SimpleNamespace(
                output=[
                    {
                        "type": "message",
                        "role": "assistant",
                        "content":[{"type": "output_text", "text": "prose"}],
                    }
                ]
            ),
        )
        valid = SimpleNamespace(
            type="response.completed",
            response=SimpleNamespace(
                output=[
                    {
                        "type": "message",
                        "role": "assistant",
                        "content":[{"type": "output_text", "text": '{"content_blocks": []}'}],
                    }
                ]
            ),
        )
        calls: list[tuple[list[object], dict[str, object]]] = []

        async def fake_stream(self, *args, **kwargs):
            tools = kwargs.get("tools")
            if tools is None and len(args) > 3:
                tools = args[3]
            model_settings = kwargs.get("model_settings") or args[2]
            calls.append(([] if tools is None else list(tools), dict(model_settings.extra_args or {})))
            yield invalid if len(calls) == 1 else valid

        model = object.__new__(_OpenCodeGoChatCompletionsModel)
        settings = SDKModelSettings(extra_args={"response_format": {"type": "json_object"}})
        with patch.object(OpenAIChatCompletionsModel, "stream_response", fake_stream):
            events = asyncio.run(
                self._collect_model_stream(
                    model,
                    settings,
                )
            )

        self.assertEqual(
            calls,
            [(["tool"], {}), ([], {"response_format": {"type": "json_object"}})],
        )
        self.assertEqual(events, [valid])

    @staticmethod
    async def _collect_model_stream(model, settings):
        """消费测试模型的公开 stream event。"""

        return [
            event
            async for event in model.stream_response(
                "system",
                [],
                settings,
                ["tool"],
                None,
                [],
                None,
            )
        ]

    def test_provider_completion_observation_projects_finish_usage_and_empty_content(self) -> None:
        """验证 Planner 所需的 finish_reason、usage 和空 content 都来自公开 response 字段。"""

        class RecordingCompletions:
            def __init__(self, content: str | None) -> None:
                self.content = content

            async def create(self, **kwargs: object) -> object:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            finish_reason="length",
                            message=SimpleNamespace(content=self.content),
                        )
                    ],
                    usage=SimpleNamespace(
                        prompt_tokens=11,
                        completion_tokens=2048,
                        total_tokens=2059,
                        completion_tokens_details=SimpleNamespace(reasoning_tokens=2048),
                    ),
                )

        runtime = OpenAIAgentsRuntimeAdapter(self.registry, model=ScriptedModel([]))
        runtime._provider_client = SimpleNamespace(
            chat=SimpleNamespace(completions=RecordingCompletions(None))
        )

        result = asyncio.run(runtime.complete_text_with_observation("return a JSON object"))

        self.assertIsNone(result.content)
        assert result.observation is not None
        self.assertEqual(result.observation.finish_reason, "length")
        self.assertEqual(result.observation.usage["output_tokens"], 2048)
        self.assertEqual(result.observation.usage["reasoning_tokens"], 2048)
        self.assertNotIn("cached_input_tokens", result.observation.usage)
        self.assertEqual(result.observation.request["max_tokens"], 2048)
        self.assertTrue(result.observation.request["json_mode"])
        self.assertNotIn("api_key", result.observation.request)

    def test_provider_completion_uses_verified_deepseek_reasoning_effort(self) -> None:
        """Router/Planner 纯 completion 也必须带官方 DeepSeek 的显式 low 档位。"""

        class RecordingCompletions:
            def __init__(self) -> None:
                self.kwargs: dict[str, object] | None = None

            async def create(self, **kwargs: object) -> object:
                self.kwargs = kwargs
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok":true}'))]
                )

        completions = RecordingCompletions()
        settings = ModelSettings(
            api_key="fixture-key",
            base_url="https://api.deepseek.com",
            provider="deepseek",
            model_name="deepseek-flash",
            max_turns=1,
        )
        runtime = OpenAIAgentsRuntimeAdapter(
            self.registry,
            model=ScriptedModel([]),
            settings=settings,
        )
        runtime._provider_client = SimpleNamespace(chat=SimpleNamespace(completions=completions))

        self.assertEqual(asyncio.run(runtime.complete_text("return a JSON object")), '{"ok":true}')
        assert completions.kwargs is not None
        self.assertEqual(completions.kwargs["response_format"], {"type": "json_object"})
        self.assertEqual(completions.kwargs["max_tokens"], 2048)
        self.assertEqual(completions.kwargs["reasoning_effort"], "low")
        self.assertEqual(runtime.completion_request_projection()["reasoning_effort"], "low")
        # Planner 专属请求只改变已实验验证的思考档位，Router 的低档位仍保持。
        planner_result = asyncio.run(runtime.complete_planner_text_with_observation("return a JSON object"))
        self.assertEqual(completions.kwargs["reasoning_effort"], "none")
        self.assertEqual(planner_result.observation.request["reasoning_effort"], "none")
        self.assertEqual(runtime.planner_completion_request_projection()["reasoning_effort"], "none")
        self.assertEqual(runtime.completion_request_projection()["reasoning_effort"], "low")

    def test_deepseek_tool_turn_replays_reasoning_content_for_next_request(self) -> None:
        """锁定 Agents SDK 的 DeepSeek reasoning_content 回放，防止多轮工具请求 400。"""

        messages = Converter.items_to_messages(
            [
                {"role": "user", "content": "find evidence"},
                {
                    "type": "reasoning",
                    "id": "rs_1",
                    "summary": [{"type": "summary_text", "text": "Need a tool."}],
                    "encrypted_content": None,
                    "status": "completed",
                },
                {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "search_messages",
                    "arguments": "{}",
                },
                {"type": "function_call_output", "call_id": "call_1", "output": "evidence"},
            ],
            model="deepseek-flash",
            base_url="https://api.deepseek.com",
        )

        self.assertEqual(messages[1]["role"], "assistant")
        self.assertEqual(messages[1]["reasoning_content"], "Need a tool.")
        self.assertEqual(messages[2]["role"], "tool")

    def test_provider_usage_projects_cached_input_tokens_only_when_present(self) -> None:
        response = SimpleNamespace(
            usage=SimpleNamespace(
                prompt_tokens=100,
                completion_tokens=12,
                total_tokens=112,
                prompt_tokens_details=SimpleNamespace(cached_tokens=40),
            )
        )

        projected = _RuntimeHooks._project_model_usage(response)

        self.assertEqual(
            projected,
            {
                "input_tokens": 100,
                "output_tokens": 12,
                "total_tokens": 112,
                "cached_input_tokens": 40,
            },
        )

    def test_provider_response_shape_keeps_empty_text_and_output_kinds(self) -> None:
        """Trace 应能区分空 assistant、reasoning、tool 和 metadata-only output。"""

        shape = _provider_response_shape(
            SimpleNamespace(
                output=[
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {"type": "output_text", "text": ""},
                            {"type": "output_text", "text": "具体答案"},
                        ],
                    },
                    {"type": "reasoning", "summary": []},
                    {"type": "function_call", "name": "search_messages"},
                    {"type": "provider_metadata"},
                ]
            )
        )

        self.assertEqual(shape["output_item_types"], ["message", "reasoning", "function_call", "provider_metadata"])
        self.assertEqual(shape["assistant_message_count"], 1)
        self.assertEqual(shape["assistant_content_part_count"], 2)
        self.assertEqual(shape["assistant_empty_text_parts"], 1)
        self.assertEqual(shape["assistant_nonempty_text_parts"], 1)
        self.assertEqual(shape["assistant_text_chars"], 4)
        self.assertEqual(shape["reasoning_item_count"], 1)
        self.assertEqual(shape["tool_call_count"], 1)
        self.assertEqual(shape["metadata_only_item_count"], 1)

    def test_provider_stream_observation_keeps_finish_status_and_request_id(self) -> None:
        """原始 stream 的 finish/status/request id 应进入 bounded provider observation。"""

        class FakeStream:
            response = SimpleNamespace(status_code=200, headers={"x-request-id": "req-provider"})

            def __init__(self) -> None:
                self.chunks = [
                    SimpleNamespace(
                        id="chat-response",
                        choices=[SimpleNamespace(finish_reason=None)],
                        usage=None,
                    ),
                    SimpleNamespace(
                        id="chat-response",
                        choices=[SimpleNamespace(finish_reason="length")],
                        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=20, total_tokens=30),
                    ),
                ]

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self.chunks:
                    raise StopAsyncIteration
                return self.chunks.pop(0)

            async def aclose(self):
                return None

        observations: list[dict[str, object]] = []
        token = _PROVIDER_RESPONSE_OBSERVER.set(observations.append)
        try:
            async def consume() -> None:
                stream = _ObservedProviderStream(FakeStream())
                async for _ in stream:
                    pass

            asyncio.run(consume())
        finally:
            _PROVIDER_RESPONSE_OBSERVER.reset(token)

        self.assertEqual(observations, [
            {
                "transport": "chat_completions_stream",
                "status_code": 200,
                "request_id": "req-provider",
                "response_id": "chat-response",
                "finish_reason": "length",
                "chunk_count": 2,
                "stream_completed": True,
                "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
            }
        ])

    def test_provider_stream_failure_observation_is_emitted_on_failed_terminal(self) -> None:
        """provider 在 model callback 前断流时，失败 RuntimeEvent 仍保留 transport facts。"""

        class FailingProviderStream:
            response = SimpleNamespace(status_code=502, headers={"x-request-id": "req-failed"})

            def __init__(self) -> None:
                self.chunks = [SimpleNamespace(id="failed-response", choices=[], usage=None)]

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self.chunks:
                    return self.chunks.pop(0)
                raise OSError("provider stream disconnected")

            async def aclose(self):
                return None

        class FailingStreamedRun:
            async def stream_events(self):
                stream = _ObservedProviderStream(FailingProviderStream())
                async for chunk in stream:
                    # 让 fake SDK stream 保持 async iterator 形态，并在下一次读取时暴露断流。
                    yield chunk

        runtime = OpenAIAgentsRuntimeAdapter(self.registry, model=ScriptedModel([]), max_turns=2)
        with patch(
            "trivae.query.runtime.openai_adapter.Runner.run_streamed",
            return_value=FailingStreamedRun(),
        ):
            events = asyncio.run(
                _collect_runtime_events(runtime, AgentRunRequest("query", self.scope))
            )

        failed = next(event for event in events if event.type == "failed")
        self.assertEqual(failed.result.termination, "failed")
        self.assertEqual(
            failed.provider_observation["transport_attempts"][0]["status_code"],
            502,
        )
        self.assertEqual(
            failed.provider_observation["transport_attempts"][0]["exception_type"],
            "OSError",
        )

    def test_search_tool_schema_exposes_trusted_result_bound(self) -> None:
        """验证 provider schema 暴露本次 trusted result bound 与默认 lexical budget。"""

        runtime = OpenAIAgentsRuntimeAdapter(self.registry, model=ScriptedModel([]))
        request = AgentRunRequest("find alpha", self.scope)
        agent = runtime._build_agent(request, runtime._build_context(request), object())

        tool = agent.tools[0]
        limit_schema = tool.params_json_schema["properties"]["limit"]
        self.assertFalse(tool.strict_json_schema)
        self.assertEqual(limit_schema["minimum"], 1)
        self.assertEqual(limit_schema["maximum"], 5)
        self.assertEqual(limit_schema["default"], 5)

        default_request = AgentRunRequest("find all matching messages", ExecutionScope())
        default_agent = runtime._build_agent(default_request, runtime._build_context(default_request), object())
        default_limit = default_agent.tools[0].params_json_schema["properties"]["limit"]
        self.assertEqual(default_limit["maximum"], 5000)
        self.assertEqual(default_limit["default"], DEFAULT_LEXICAL_RESULT_LIMIT)

    def test_empty_sdk_final_output_is_an_explicit_runtime_failure(self) -> None:
        """Provider 空正文不能以 completed 结果进入 Finalizer。"""

        # 用真实 SDK ScriptedModel 模拟兼容修复后没有可见正文的 terminal response。
        model = ScriptedModel([ModelStep(output=[assistant_message("")])])
        runtime = OpenAIAgentsRuntimeAdapter(self.registry, model=model, max_turns=2)

        result = asyncio.run(
            runtime.run(
                AgentRunRequest(
                    query="What supports alpha?",
                    scope=self.scope,
                    available_capabilities=("search_messages",),
                )
            )
        )

        self.assertEqual(result.termination, "failed")
        self.assertIsNone(result.final_answer)
        self.assertIsNotNone(result.error)
        assert result.error is not None
        self.assertEqual(result.error.code, "INVALID_FINAL_OUTPUT")
        self.assertEqual(result.error.message, "SDK final output was empty")
        self.assertEqual(result.error.diagnostic_type, "empty_final_output")

    def test_model_visible_projector_keeps_tool_items_and_omits_reasoning(self) -> None:
        """模型输入投影保留真实 tool item，但不复制 hidden reasoning/SDK 字段。"""

        class TypedToolResult:
            """模拟 SDK typed input item；adapter 只读取公开 model_dump。"""

            type = "function_call_output"

            def model_dump(self, **_: object) -> dict[str, object]:
                return {
                    "type": "function_call_output",
                    "call_id": "call-typed",
                    "output": "typed result",
                    "internal_sdk_field": "must not be copied",
                }

        projected = _RuntimeHooks._project_model_visible_context(
            "system prompt",
            [
                {"role": "user", "content": "question"},
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "previous answer"}],
                    "id": "sdk-message-id",
                },
                {
                    "type": "function_call",
                    "name": "search_messages",
                    "arguments": '{"keyword":"alpha"}',
                    "call_id": "call-1",
                    "id": "sdk-call-id",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-1",
                    "output": "actual tool result",
                },
                {"type": "reasoning", "summary": [{"text": "hidden reasoning"}]},
                TypedToolResult(),
            ],
        )

        assert projected is not None
        self.assertEqual(projected[0], {"role": "system", "content": "system prompt"})
        self.assertEqual(projected[1], {"role": "user", "content": "question"})
        self.assertEqual(projected[2], {"role": "assistant", "content": [{"type": "output_text", "text": "previous answer"}]})
        self.assertEqual(projected[3]["type"], "function_call")
        self.assertEqual(projected[4]["output"], "actual tool result")
        self.assertEqual(projected[5]["output"], "typed result")
        serialized = str(projected)
        self.assertNotIn("hidden reasoning", serialized)
        self.assertNotIn("sdk-message-id", serialized)
        self.assertNotIn("internal_sdk_field", serialized)

    def test_runtime_trace_captures_next_turn_model_input_exact_tool_result(self) -> None:
        """下一轮 input 的 function_call_output 必须和 SDK model call 收到的内容一致。"""

        model = ScriptedModel(
            [
                ModelStep(
                    output=[
                        function_call(
                            "search_messages",
                            {"keyword": "alpha", "limit": 5},
                            call_id="call-visible",
                        )
                    ]
                ),
                ModelStep(output=[assistant_message("answer")]),
            ]
        )
        runtime = OpenAIAgentsRuntimeAdapter(self.registry, model=model, max_turns=4)
        events = asyncio.run(
            _collect_runtime_events(
                runtime,
                AgentRunRequest("question", self.scope),
            )
        )

        turn_started = [event for event in events if event.type == "turn_started"]
        self.assertEqual(len(turn_started), 2)
        first_context = turn_started[0].model_visible_context
        second_context = turn_started[1].model_visible_context
        assert first_context is not None
        assert second_context is not None
        self.assertEqual(first_context[0]["role"], "system")
        self.assertEqual(first_context[1], {"role": "user", "content": "question"})

        second_result = next(
            item for item in second_context if item.get("type") == "function_call_output"
        )
        actual_model_input_result = next(
            item for item in model.calls[1].input if item.get("type") == "function_call_output"
        )
        self.assertEqual(second_result["output"], actual_model_input_result["output"])
        self.assertIsInstance(second_result["output_projection"], dict)
        self.assertEqual(
            next(item for item in second_context if item.get("type") == "function_call")["arguments"],
            '{"keyword":"alpha","limit":5}',
        )

        model_outputs = [event for event in events if event.type == "model_output"]
        self.assertEqual(model_outputs[0].observable_output[0]["type"], "function_call")
        self.assertEqual(model_outputs[-1].observable_output[0]["content"], [{"type": "output_text", "text": "answer"}])
        self.assertNotIn("reasoning", str(second_context).lower())


class ApplicationRuntimeIntegrationTests(unittest.TestCase):
    """验证 Application 惰性 composition 与 SQLite → capability → SDK 全链路。"""

    def test_sqlite_retrieval_reaches_sdk_tool_and_final_answer(self) -> None:
        with self._temporary_application() as application:
            self.assertIsNotNone(application.capability_registry)
            model = ScriptedModel(
                [
                    ModelStep(
                        output=[
                            function_call(
                                "search_messages",
                                {"keyword": "alpha", "limit": 5},
                                call_id="call-1",
                            )
                        ]
                    ),
                    ModelStep(output=[assistant_message("Alpha was found in the messages.")]),
                ]
            )
            runtime = OpenAIAgentsRuntimeAdapter(
                application.capability_registry,
                model=model,
                max_turns=4,
            )
            application._agent_runtime = runtime
            result = asyncio.run(
                application.run_agent(
                    AgentRunRequest(
                        "Where is alpha?",
                        ExecutionScope(allowed_session_ids=("qq:100",), max_results=5),
                    )
                )
            )

            self.assertEqual(result.final_answer, "Alpha was found in the messages.")
            self.assertEqual(result.tool_calls[0].status, "ok")
            self.assertEqual(result.tool_calls[0].name, "search_messages")
            self.assertNotIn("qq:100", str(model.calls[0].input))

    def _temporary_application(self) -> object:
        """构造已导入且已建 lexical index 的小型 SQLite application。"""

        import tempfile

        directory = Path(tempfile.mkdtemp())
        raw = directory / "raw"
        raw.mkdir()
        write_export(
            raw,
            "runtime(100).json",
            [make_message("m1", 1, 1_768_435_200_000, "alpha message")],
            chat_name="Runtime",
            peer_uid=None,
            version="5.5.64",
        )
        application = create_application(directory / "runtime.sqlite3")
        application.import_directory(raw)
        application.rebuild_lexical_index()
        return _ApplicationContext(application, directory)


class _ApplicationContext:
    """测试专用 context manager，确保临时目录和 Application lifecycle 都释放。"""

    def __init__(self, application: object, directory: Path) -> None:
        self.application = application
        self.directory = directory

    def __enter__(self) -> object:
        return self.application

    def __exit__(self, *_: object) -> None:
        self.application.close()
        import shutil

        shutil.rmtree(self.directory)


class CrossSourceToolProjectionTests(unittest.TestCase):
    """RuntimeEvent 与 normalized 双源同时到达时，一次真实 tool call 只能收敛为一个完整 block。

    背景（handoff A2）：TUI 的 tool 行由两条流合并——runtime `tool_completed`
    携带 result_detail，normalized `tool.call.started/completed` 携带 arguments 与
    summary。若两条流给出不同的 identity 字符串，reducer 会拆成两个 block：
    用户看到重复行，且每行各缺一半事实，展开后即"无内容"。
    本测试端到端走真实 OpenAI adapter + registry tool + TraceCollector 双源，
    不对 ID 字符串形状做任何假设。
    """

    def test_two_tool_calls_collapse_into_single_blocks_with_full_triad(self) -> None:
        directory = Path(tempfile.mkdtemp())
        raw = directory / "raw"
        raw.mkdir()
        write_export(
            raw,
            "runtime(100).json",
            [make_message("m1", 1, 1_768_435_200_000, "alpha message"), make_message("m2", 2, 1_768_435_260_000, "beta message")],
            chat_name="Runtime",
            peer_uid=None,
            version="5.5.64",
        )
        application = create_application(directory / "cross-source.sqlite3")
        application.import_directory(raw)
        application.rebuild_lexical_index()
        try:
            model = ScriptedModel(
                [
                    ModelStep(
                        output=[
                            function_call("lexical_search", {"keyword": "alpha", "limit": 5}, call_id="call-1")
                        ]
                    ),
                    ModelStep(
                        output=[
                            function_call("lexical_search", {"keyword": "beta", "limit": 5}, call_id="call-2")
                        ]
                    ),
                    ModelStep(output=[assistant_message("Alpha 与 beta 的检索结果已汇总。")]),
                ]
            )
            runtime = OpenAIAgentsRuntimeAdapter(application.capability_registry, model=model, max_turns=6)
            application._agent_runtime = runtime

            events: list[QueryStreamEvent] = []
            asyncio.run(
                application.query(
                    QueryRequest(
                        "两次检索 alpha 和 beta",
                        ExecutionScope(allowed_session_ids=("qq:100",)),
                    ),
                    on_event=events.append,
                )
            )
        finally:
            application.close()
            shutil.rmtree(directory)

        started_ids = {event.tool_call_id for event in events if event.type == "tool.started"}
        terminal_ids = {event.tool_call_id for event in events if event.type == "tool.completed"}
        retrieval_ids = {event.tool_call_id for event in events if event.type == "retrieval.completed"}
        # runtime detail 终态与 normalized summary 终态必须指向同一 identity 集合，
        # 且 retrieval 的宿主 identity 不能超出真实 tool 调用集合。
        self.assertEqual(len(started_ids), 2)
        self.assertEqual(terminal_ids, started_ids)
        self.assertTrue(retrieval_ids.issubset(started_ids))
        self.assertNotIn(None, started_ids | terminal_ids)

        engine = TuiProjectionEngine()
        round_id, _ = engine.begin_round("两次检索 alpha 和 beta")
        for event in events:
            engine.apply(event)

        blocks = engine.blocks_for_debug(round_id)
        tools = [block for block in blocks if block.kind == "tool"]
        self.assertEqual(len(tools), 2)
        for block in tools:
            self.assertNotEqual(block.block_id, "tool:None")
            self.assertIsNotNone(block.arguments)
            assert block.arguments is not None
            self.assertIn("keyword", block.arguments)
            self.assertIsNotNone(block.result_summary)
            self.assertIn("message", block.result_detail or "")
        # 有宿主 tool 行时不得出现孤儿 kind="retrieval" 行。
        orphan_retrievals = [block for block in blocks if block.kind == "retrieval"]
        self.assertEqual(orphan_retrievals, [])
        # 关键词参数必须归属各自的调用：一个含 alpha、一个含 beta。
        keyword_values = sorted(
            str(block.arguments.get("keyword", "")) for block in tools  # type: ignore[union-attr]
        )
        self.assertEqual(keyword_values, ["alpha", "beta"])


def test_http_rejection_before_stream_keeps_router_and_runtime_transport(tmp_path) -> None:
    """流建立前的 HTTP 错误也必须保留在正式 Trace。"""
    from unittest.mock import AsyncMock, patch

    import httpx
    from openai import APIStatusError

    settings = load_settings(
        {
            "TRIVAE_MODEL_PROVIDER": "deepseek",
            "TRIVAE_MODEL_API_KEY": "test-provider-key",
            "TRIVAE_MODEL_BASE_URL": "https://api.deepseek.com",
            "TRIVAE_MODEL_NAME": "deepseek-flash",
        }
    )
    application = create_application(tmp_path / "failure.sqlite3", agent_settings=settings)
    runtime = application._get_agent_runtime()
    response = httpx.Response(
        503,
        headers={"x-request-id": "req-rejected"},
        request=httpx.Request("POST", "https://api.deepseek.com/chat/completions"),
    )
    errors = [
        APIStatusError(
            "upstream unavailable",
            response=response,
            body={"code": "server_unavailable", "type": "server_error", "message": "private response body"},
        )
        for _ in range(2)
    ]
    create = AsyncMock(side_effect=errors)
    try:
        with patch.object(runtime._provider_client.chat.completions, "create", create):
            result = asyncio.run(
                application.query(
                    QueryRequest("AI Agent 项目面试一般会问什么？有什么准备建议？", ExecutionScope())
                )
            )
        assert not result.is_successful
        assert result.runtime_result.error.exception_type == "APIStatusError"
        assert create.await_count == 2
        assert create.call_args.kwargs["response_format"] == {"type": "json_object"}
        assert create.call_args.kwargs["stream"] is True
        trace = application.read_trace(result.trace_id)
        assert trace.profile == "normal"
        assert trace.terminal_status == "failed"
        router = next(event for event in trace.timeline if event.operation == "router.decision")
        failed = next(event for event in trace.timeline if event.operation == "runtime.run" and event.phase == "failed")
        for transport in (
            router.payload["provider_observation"],
            failed.payload["provider_observation"]["transport_attempts"][0],
        ):
            assert transport["status_code"] == 503
            assert transport["request_id"] == "req-rejected"
            assert transport["exception_type"] == "APIStatusError"
            assert transport["error_code"] == "server_unavailable"
            assert transport["error_type"] == "server_error"
            assert transport["chunk_count"] == 0
            assert transport["stream_completed"] is False
        assert "private response body" not in str(trace.timeline)
        assert len(application.read_conversation(result.conversation_id).messages) == 0
    finally:
        application.close()
