from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from agents import ModelResponse, Usage
from agents.models.interface import Model
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call

from trivae.bootstrap.application import create_application
from trivae.capabilities import CapabilityRegistry, ExecutionScope
from trivae.capabilities.contracts import CapabilityMetadata, ToolEnvelope
from trivae.config.settings import load_settings
from trivae.query.completion import CompletionObservation, CompletionResult
from trivae.query.contracts import QueryRequest
from trivae.query.orchestrator import QueryOrchestrator
from trivae.query.planner import SoftPlanner, render_plan_guidance
from trivae.query.router import RuleRouter
from trivae.query.runtime.contracts import AgentRunRequest, RuntimeResult
from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter


class _RecordingSearchTool:
    """测试真实 SDK tool adapter 会收到同一个 trusted scope。"""

    name = "search_messages"

    def __init__(self) -> None:
        self.requests: list[tuple[object, ExecutionScope]] = []

    def invoke(self, request: object, scope: ExecutionScope) -> ToolEnvelope:
        self.requests.append((request, scope))
        return ToolEnvelope("ok", None, {"truncated": False}, None)


class _RecordingRuntime:
    """不依赖 provider 的 Orchestrator spy，返回稳定 RuntimeResult。"""

    def __init__(self) -> None:
        self.requests: list[AgentRunRequest] = []

    async def run(self, request: AgentRunRequest) -> RuntimeResult:
        self.requests.append(request)
        return RuntimeResult(
            final_answer="recorded",
            provider="test",
            model="test-model",
            termination="completed",
            tool_calls=(),
        )


class RouterTests(unittest.TestCase):
    """Router 只判断 planning value，不把单个业务词当成 route。"""

    def _context(self, query: str) -> Any:
        from trivae.query.contracts import QueryContext

        return QueryContext(query, "zh-CN", (), {}, ("search_messages",))

    def test_obvious_standard_and_single_keyword_regression(self) -> None:
        router = RuleRouter()
        decision = asyncio.run(router.route(self._context("分析谁发言最多")))
        self.assertEqual(decision.route, "standard_execution")
        self.assertEqual(decision.source, "rule")

    def test_obvious_planned_uses_multiple_structural_signals(self) -> None:
        router = RuleRouter()
        decision = asyncio.run(
            router.route(self._context("找出故障的完整证据链，并比较前后观点变化"))
        )
        self.assertEqual(decision.route, "planned_execution")
        self.assertGreater(decision.confidence, 0.8)

    def test_ambiguous_query_uses_injected_llm_json(self) -> None:
        calls: list[str] = []

        def completion(prompt: str) -> str:
            calls.append(prompt)
            return '{"route":"planned_execution","confidence":0.81,"reason":"dependent investigation"}'

        decision = asyncio.run(RuleRouter(completion).route(self._context("请总结 alpha 的讨论")))
        self.assertEqual(decision.route, "planned_execution")
        self.assertEqual(decision.source, "llm")
        self.assertFalse(decision.degraded)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("scope", calls[0].lower())

    def test_invalid_llm_output_keeps_rule_and_marks_degraded(self) -> None:
        decision = asyncio.run(RuleRouter(lambda _: "not json").route(self._context("请总结 alpha 的讨论")))
        self.assertEqual(decision.route, "standard_execution")
        self.assertTrue(decision.degraded)
        self.assertEqual(decision.degradation_code, "ROUTER_COMPLETION_INVALID")

    def test_llm_unknown_route_and_exception_are_not_query_failures(self) -> None:
        unknown = asyncio.run(
            RuleRouter(lambda _: '{"route":"other","confidence":0.9,"reason":"bad"}').route(
                self._context("请总结 alpha 的讨论")
            )
        )
        self.assertTrue(unknown.degraded)

        def raise_error(_: str) -> str:
            raise RuntimeError("provider body contains secret")

        failed = asyncio.run(RuleRouter(raise_error).route(self._context("请总结 alpha 的讨论")))
        self.assertEqual(failed.route, "standard_execution")
        self.assertEqual(failed.degradation_code, "ROUTER_COMPLETION_PROVIDER_ERROR")


class PlannerTests(unittest.TestCase):
    """Planner 输出只是一份 bounded soft guidance。"""

    def _context(self) -> Any:
        from trivae.query.contracts import QueryContext

        return QueryContext("investigate", "zh-CN", (), {}, ("search_messages",))

    def test_valid_plan_filters_unknown_tools_dedupes_and_bounds_size(self) -> None:
        payload = {
            "version": 1,
            "title": "Investigate",
            "intent": "evidence",
            "steps": [
                {
                    "goal": f"goal-{index}",
                    "suggested_tools": ["search_messages", "unknown", "search_messages"],
                    "evidence_needed": ["message evidence", "message evidence"],
                }
                for index in range(8)
            ],
            "success_criteria": [f"criterion-{index}" for index in range(8)],
        }
        planner = SoftPlanner(lambda _: json.dumps(payload))
        result = asyncio.run(planner.plan(self._context()))
        self.assertIsNotNone(result.plan)
        assert result.plan is not None
        self.assertEqual(len(result.plan.steps), 5)
        self.assertEqual(len(result.plan.success_criteria), 5)
        self.assertEqual(result.plan.steps[0].suggested_tools, ("search_messages",))
        self.assertEqual(result.plan.steps[0].evidence_needed, ("message evidence",))
        guidance = render_plan_guidance(result.plan)
        self.assertIn("soft plan guidance", guidance.lower())
        self.assertNotIn("execute(...)" , guidance)

    def test_prompt_receives_registered_purpose_and_planning_constraints(self) -> None:
        """锁定 Planner 能力 allowlist 过滤与 Registry purpose 逐字透传。"""

        metadata = (
            CapabilityMetadata("lexical_search", "Canonical exact-word purpose", True, ("keyword",)),
            CapabilityMetadata("semantic_search", "Canonical conceptual purpose", True, ("query",)),
            CapabilityMetadata("get_message_context", "Canonical context purpose", True, ("message_id",)),
            CapabilityMetadata("get_recent_messages", "Canonical temporal purpose", True, ("time_range",)),
            CapabilityMetadata("find_members", "Canonical identity purpose", True, ("query",)),
            CapabilityMetadata("get_schema", "Canonical schema purpose", True, ()),
            CapabilityMetadata("execute_sql", "Canonical SQL purpose", True, ("sql",)),
        )
        captured: list[str] = []

        def completion(prompt: str) -> str:
            captured.append(prompt)
            return json.dumps({
                "version": 1,
                "title": "Probe",
                "intent": "evidence",
                "steps": [{
                    "goal": "Trace the relevant discussion",
                    "suggested_tools": ["lexical_search", "unknown_tool"],
                    "evidence_needed": ["direct and follow-up messages"],
                }],
                "success_criteria": ["Bounded conclusion"],
            })

        from trivae.query.contracts import QueryContext

        context = QueryContext("named entity feedback", "zh-CN", (), {}, ("lexical_search",))
        planner = SoftPlanner(completion, capability_metadata=metadata)
        result = asyncio.run(planner.plan(context))
        prompt = captured[0]
        self.assertIn("Canonical exact-word purpose", prompt)
        self.assertNotIn("Canonical conceptual purpose", prompt)
        self.assertEqual(result.plan.steps[0].suggested_tools, ("lexical_search",))

        full_context = QueryContext("investigate", "zh-CN", (), {}, tuple(item.name for item in metadata))
        asyncio.run(planner.plan(full_context))
        full_prompt = captured[1]
        summaries = json.loads(full_prompt.split("capability summaries: ", 1)[1].split("\nlocale:", 1)[0])
        for item, source in zip(summaries, metadata, strict=True):
            self.assertEqual(item["purpose"], source.description)
            self.assertNotIn(item["purpose"], item["planning_guidance"])

    def test_malformed_and_structurally_invalid_plan_fail_explicitly(self) -> None:
        malformed = asyncio.run(SoftPlanner(lambda _: "{bad").plan(self._context()))
        self.assertIsNone(malformed.plan)
        self.assertEqual(malformed.failure.code, "invalid_output")
        self.assertEqual(malformed.failure.detail_code, "json_decode_error")
        self.assertEqual(malformed.failure.parse_stage, "json_decode")

        invalid = asyncio.run(
            SoftPlanner(lambda _: '{"version":1,"title":"x","intent":"evidence","steps":[],"success_criteria":[]}').plan(
                self._context()
            )
        )
        self.assertIsNone(invalid.plan)
        self.assertEqual(invalid.failure.code, "invalid_output")
        self.assertEqual(invalid.failure.detail_code, "empty_steps")
        self.assertEqual(invalid.failure.parse_stage, "steps_validation")

    def test_plan_contract_failures_are_classified_by_field(self) -> None:
        cases = (
            (
                "invalid_intent",
                '{"version":1,"title":"x","intent":"other","steps":[{"goal":"g"}],"success_criteria":["c"]}',
                "intent_validation",
            ),
            (
                "missing_steps",
                '{"version":1,"title":"x","intent":"evidence","success_criteria":["c"]}',
                "steps_validation",
            ),
            (
                "invalid_steps",
                '{"version":1,"title":"x","intent":"evidence","steps":null,"success_criteria":["c"]}',
                "steps_validation",
            ),
            (
                "empty_success_criteria",
                '{"version":1,"title":"x","intent":"evidence","steps":[{"goal":"g"}],"success_criteria":[]}',
                "success_criteria_validation",
            ),
        )
        for detail_code, raw, parse_stage in cases:
            with self.subTest(detail_code=detail_code):
                result = asyncio.run(SoftPlanner(lambda _: raw).plan(self._context()))
                self.assertIsNone(result.plan)
                self.assertEqual(result.failure.code, "invalid_output")
                self.assertEqual(result.failure.detail_code, detail_code)
                self.assertEqual(result.failure.parse_stage, parse_stage)

    def test_empty_provider_content_is_not_reported_as_json_decode_error(self) -> None:
        observation = CompletionObservation(
            provider="deepseek",
            model="deepseek-v4-flash",
            request={"max_tokens": 2048, "json_mode": True},
            finish_reason="stop",
            response_content=None,
        )
        result = asyncio.run(
            SoftPlanner(lambda _: CompletionResult(None, observation)).plan(self._context())
        )
        self.assertIsNone(result.plan)
        self.assertEqual(result.failure.code, "generation_error")
        self.assertEqual(result.failure.detail_code, "empty_response")
        self.assertEqual(result.failure.parse_stage, "provider_response")
        self.assertEqual(result.observation.provider, "deepseek")

    def test_provider_length_is_classified_before_json_parsing(self) -> None:
        observation = CompletionObservation(
            provider="deepseek",
            model="deepseek-v4-flash",
            request={"max_tokens": 2048, "json_mode": True},
            finish_reason="length",
            usage={"output_tokens": 2048},
            response_content='{"version":1',
        )
        result = asyncio.run(
            SoftPlanner(lambda _: CompletionResult('{"version":1', observation)).plan(self._context())
        )
        self.assertIsNone(result.plan)
        self.assertEqual(result.failure.code, "invalid_output")
        self.assertEqual(result.failure.detail_code, "provider_length")
        self.assertEqual(result.failure.parse_stage, "provider_response")
        self.assertEqual(result.observation.finish_reason, "length")

    def test_provider_timeout_keeps_request_projection_and_timeout_stage(self) -> None:
        async def slow_completion(_: str) -> str:
            await asyncio.sleep(0.05)
            return "{}"

        planner = SoftPlanner(
            slow_completion,
            completion_timeout_seconds=0.001,
            completion_request={
                "provider": "deepseek",
                "model": "deepseek-v4-flash",
                "max_tokens": 2048,
                "json_mode": True,
            },
        )
        result = asyncio.run(planner.plan(self._context()))
        self.assertIsNone(result.plan)
        self.assertEqual(result.failure.code, "timeout")
        self.assertEqual(result.failure.detail_code, "completion_timeout")
        self.assertEqual(result.failure.parse_stage, "provider_request")
        self.assertEqual(result.observation.request["max_tokens"], 2048)


class OrchestratorTests(unittest.TestCase):
    """两路 route 只改变 soft guidance，runtime 和 capability boundary 不变。"""

    def test_answer_candidate_observation_keeps_only_shape_metrics(self) -> None:
        """答案深度诊断只记录 claim 数和正文长度，不泄露模型正文。"""

        output = json.dumps(
            {
                "claims": [
                    {"text": "主题一的完整说明"},
                    {"text": "主题二的完整说明与链接"},
                ]
            },
            ensure_ascii=False,
        )

        # 通过长度而不是正文内容观测 candidate，避免 Trace 复制聊天或模型原文。
        self.assertEqual(
            QueryOrchestrator._answer_candidate_observation(output),
            {
                "candidate_claim_count": 2,
                "candidate_claim_text_lengths": (8, 11),
            },
        )
        self.assertEqual(QueryOrchestrator._answer_candidate_observation("not-json"), {})

    def test_standard_and_planned_use_same_runtime_and_preserve_scope(self) -> None:
        runtime = _RecordingRuntime()
        scope = ExecutionScope(allowed_session_ids=("qq:100",))
        planner_payload = json.dumps(
            {
                "version": 1,
                "title": "Evidence",
                "intent": "evidence",
                "steps": [{"goal": "find evidence", "suggested_tools": ["search_messages"]}],
                "success_criteria": ["answer with evidence"],
            }
        )
        orchestrator = QueryOrchestrator(
            runtime,
            RuleRouter(),
            SoftPlanner(lambda _: planner_payload),
            capability_names=("search_messages",),
        )

        standard = asyncio.run(
            orchestrator.run(
                QueryRequest("分析谁发言最多", scope, available_capabilities=("search_messages",))
            )
        )
        planned = asyncio.run(
            orchestrator.run(
                QueryRequest(
                    "找出完整证据链，并比较前后观点变化",
                    scope,
                    available_capabilities=("search_messages",),
                )
            )
        )

        self.assertIsNone(standard.plan)
        self.assertIsNotNone(planned.plan)
        self.assertEqual(len(runtime.requests), 2)
        self.assertIs(runtime.requests[0].scope, scope)
        self.assertIs(runtime.requests[1].scope, scope)
        self.assertIsNotNone(runtime.requests[1].plan_guidance)
        self.assertNotIn("qq:100", runtime.requests[1].plan_guidance or "")

    def test_planner_degradation_still_executes_same_runtime(self) -> None:
        runtime = _RecordingRuntime()
        orchestrator = QueryOrchestrator(
            runtime,
            RuleRouter(),
            SoftPlanner(),
            capability_names=("search_messages",),
        )
        result = asyncio.run(
            orchestrator.run(
                QueryRequest(
                    "找出完整证据链，并比较前后观点变化",
                    ExecutionScope(),
                    available_capabilities=("search_messages",),
                )
            )
        )
        self.assertEqual(result.runtime_result.final_answer, "recorded")
        self.assertEqual(result.diagnostics[0].code, "PLANNER_UNAVAILABLE")
        self.assertEqual(len(runtime.requests), 1)

    def test_planner_failure_trace_keeps_debug_provider_and_parse_facts(self) -> None:
        from trivae.observability.collector import TraceCollector
        from trivae.observability.sqlite import SQLiteTraceStore

        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteTraceStore(Path(directory) / "trace.sqlite3")
            trace = TraceCollector(
                store,
                trace_id="trace-planner-debug",
                request_id="request-planner-debug",
                profile="debug",
            )
            observation = CompletionObservation(
                provider="deepseek",
                model="deepseek-v4-flash",
                request={"max_tokens": 2048, "json_mode": True},
                finish_reason="stop",
                usage={"output_tokens": 12},
                response_content='{"version":1,"title":"x","intent":"bad"}',
            )
            runtime = _RecordingRuntime()
            orchestrator = QueryOrchestrator(
                runtime,
                RuleRouter(),
                SoftPlanner(lambda _: CompletionResult(observation.response_content, observation)),
                capability_names=("search_messages",),
            )
            result = asyncio.run(
                orchestrator.run(
                    QueryRequest(
                        "找出完整证据链，并比较前后观点变化",
                        ExecutionScope(),
                        trace_profile="debug",
                        available_capabilities=("search_messages",),
                    ),
                    trace=trace,
                )
            )
            self.assertEqual(result.diagnostics[0].code, "PLANNER_INVALID_OUTPUT")
            events = store.read_trace("trace-planner-debug").events
            failure_event = next(event for event in events if event.operation == "planner.failed")
            self.assertEqual(failure_event.payload["parse_stage"], "intent_validation")
            self.assertEqual(failure_event.payload["failure_detail_code"], "invalid_intent")
            self.assertEqual(failure_event.payload["finish_reason"], "stop")
            self.assertIn("response_content", failure_event.payload)
            self.assertEqual(len(runtime.requests), 1)
            store.close()


class RuntimeExecutionTests(unittest.TestCase):
    """验证真实 SDK streamed loop 的事件、预算、backstop、取消和错误投影。"""

    def setUp(self) -> None:
        self.registry = CapabilityRegistry()
        self.tool = _RecordingSearchTool()
        self.registry.register(self.tool)
        self.scope = ExecutionScope(allowed_session_ids=("qq:100",), max_results=5)

    def test_stream_emits_content_tool_usage_and_completed_last(self) -> None:
        model = ScriptedModel(
            [
                ModelStep(output=[function_call("search_messages", {"keyword": "alpha"}, call_id="c1")]),
                ModelStep(output=[assistant_message("answer")]),
            ]
        )
        runtime = OpenAIAgentsRuntimeAdapter(self.registry, model=model, max_turns=4)
        events = asyncio.run(self._collect(runtime.stream(AgentRunRequest("q", self.scope))))
        kinds = [event.type for event in events]
        self.assertIn("content_delta", kinds)
        self.assertIn("tool_started", kinds)
        self.assertIn("tool_completed", kinds)
        self.assertIn("usage_update", kinds)
        self.assertEqual(kinds[-1], "completed")
        self.assertEqual(events[-1].result.termination, "completed")

    def test_tool_budget_counts_multiple_calls_as_one_round_and_finalizes(self) -> None:
        model = ScriptedModel(
            [
                ModelStep(
                    output=[
                        function_call("search_messages", {"keyword": "a"}, call_id="c1"),
                        function_call("search_messages", {"keyword": "b"}, call_id="c2"),
                    ]
                ),
                ModelStep(output=[assistant_message("budgeted final")]),
            ]
        )
        runtime = OpenAIAgentsRuntimeAdapter(
            self.registry,
            model=model,
            max_turns=4,
            max_tool_rounds=1,
        )
        events = asyncio.run(
            self._collect(
                runtime.stream(
                    AgentRunRequest(
                        "q",
                        self.scope,
                        plan_guidance="Soft plan guidance only; inspect the named resource.",
                    )
                )
            )
        )
        result = events[-1].result
        self.assertEqual(result.termination, "completed")
        self.assertEqual(result.tool_rounds, 1)
        self.assertEqual(result.tool_count, 2)
        self.assertEqual({call.tool_round for call in result.tool_calls}, {1})
        self.assertEqual([len(call.tools) for call in model.calls], [1, 1])
        self.assertIsNone(model.calls[0].model_settings.tool_choice)
        self.assertIsNone(model.calls[-1].model_settings.tool_choice)
        self.assertLess(
            [event.type for event in events].index("tool_completed"),
            [event.type for event in events].index("finalizing"),
        )
        turn_started = [event for event in events if event.type == "turn_started"]
        assert turn_started[0].model_visible_context is not None
        assert turn_started[1].model_visible_context is not None
        self.assertEqual(turn_started[0].model_visible_context[0]["content"], turn_started[1].model_visible_context[0]["content"])
        first_tail = turn_started[0].model_visible_context[-1]["content"]
        finalizing_tail = turn_started[1].model_visible_context[-1]["content"]
        self.assertTrue(any(item.get("content") == "Soft plan guidance only; inspect the named resource." for item in turn_started[0].model_visible_context))
        self.assertIn("0 consumed, 1 remaining", first_tail)
        self.assertIn("1 consumed, 0 remaining", finalizing_tail)
        self.assertIn("finalizing synthesis turn uses no tools and consumes no additional round", finalizing_tail)

    def test_default_six_tool_rounds_leave_a_final_synthesis_turn(self) -> None:
        """真实SDK循环必须允许六轮工具，再在默认八回合内完成无工具综合。"""
        configured = load_settings({
            "DEEPSEEK_API_KEY": "test-key",
            "TRIVAE_MODEL_NAME": "deepseek-chat-test",
        })
        for settings in (None, configured):
            with self.subTest(settings_provided=settings is not None):
                # 两条入口分别覆盖无配置的注入模型，以及环境加载得到的真实默认配置。
                steps = [ModelStep(output=[function_call(
                    "search_messages", {"keyword": f"topic-{number}"}, call_id=f"c{number}",
                )]) for number in range(1, 7)]
                # 第七个模型回合只生成答案，不能因轮次耗尽而丢失最终综合。
                steps.append(ModelStep(output=[assistant_message("six-round final")]))
                model = ScriptedModel(steps)
                runtime = OpenAIAgentsRuntimeAdapter(self.registry, model=model, settings=settings)
                events = asyncio.run(self._collect(runtime.stream(AgentRunRequest("q", self.scope))))
                result = events[-1].result
                self.assertEqual(result.termination, "completed")
                self.assertEqual(result.tool_rounds, 6)
                self.assertEqual(result.tool_count, 6)
                self.assertEqual(result.final_answer, "six-round final")
                # 所有轮次保持 identical tools 与 tool_choice，避免服务端编码器剥离工具定义破坏前缀缓存。
                self.assertEqual([len(call.tools) for call in model.calls], [1] * 7)
                self.assertTrue(all(call.model_settings.tool_choice is None for call in model.calls))
                turns = [event for event in events if event.type == "turn_started"]
                self.assertIn("0 consumed, 6 remaining", turns[0].model_visible_context[-1]["content"])
                self.assertIn("6 consumed, 0 remaining", turns[-1].model_visible_context[-1]["content"])
                self.assertEqual([event.type for event in events].count("finalizing"), 1)

    def test_sdk_absolute_backstop_is_not_normal_budget_completion(self) -> None:
        model = ScriptedModel(
            [
                ModelStep(output=[function_call("search_messages", {"keyword": "a"}, call_id="c1")]),
                ModelStep(output=[function_call("search_messages", {"keyword": "a"}, call_id="c2")]),
            ]
        )
        runtime = OpenAIAgentsRuntimeAdapter(
            self.registry,
            model=model,
            max_turns=2,
            max_tool_rounds=5,
        )
        result = asyncio.run(runtime.run(AgentRunRequest("q", self.scope)))
        self.assertEqual(result.termination, "max_turns_exceeded")
        self.assertEqual(result.error.code, "MAX_TURNS_EXCEEDED")
        self.assertEqual(result.error.category, "absolute_backstop")
        self.assertEqual(result.tool_count, 2)

    def test_cancellation_before_run_skips_model_and_final_synthesis(self) -> None:
        model = ScriptedModel([ModelStep(output=[assistant_message("must not run")])])
        runtime = OpenAIAgentsRuntimeAdapter(self.registry, model=model)
        abort_event = asyncio.Event()
        abort_event.set()
        events = asyncio.run(
            self._collect(runtime.stream(AgentRunRequest("q", self.scope), abort_event))
        )
        self.assertEqual([event.type for event in events], ["run_started", "aborted"])
        self.assertEqual(events[-1].result.termination, "aborted")
        self.assertEqual(len(model.calls), 0)

    def test_provider_and_unknown_tool_errors_are_secret_safe_terminal_failures(self) -> None:
        secret = "provider-secret"

        class ExplodingTool:
            name = "search_messages"

            def invoke(self, request: object, scope: ExecutionScope) -> ToolEnvelope:
                raise RuntimeError(f"{secret} raw request body")

        registry = CapabilityRegistry()
        registry.register(ExplodingTool())
        model = ScriptedModel(
            [ModelStep(output=[function_call("search_messages", {"keyword": "a"}, call_id="c1")])]
        )
        runtime = OpenAIAgentsRuntimeAdapter(registry, model=model)
        result = asyncio.run(runtime.run(AgentRunRequest("q", self.scope)))
        self.assertEqual(result.termination, "failed")
        self.assertEqual(result.error.code, "RUNTIME_ERROR")
        self.assertEqual(result.tool_calls[0].status, "failed")
        self.assertNotIn(secret, result.error.message)
        self.assertIsNotNone(result.error.diagnostic_type)

    def test_injected_model_and_provider_client_are_closed_idempotently(self) -> None:
        class ClosableScriptedModel(ScriptedModel):
            def __init__(self) -> None:
                super().__init__()
                self.closed = 0

            async def close(self) -> None:
                self.closed += 1

        model = ClosableScriptedModel()
        runtime = OpenAIAgentsRuntimeAdapter(self.registry, model=model)
        asyncio.run(runtime.aclose())
        asyncio.run(runtime.aclose())
        self.assertEqual(model.closed, 1)

        settings = load_settings(
            {
                "DEEPSEEK_API_KEY": "test-secret",
                "TRIVAE_MODEL_NAME": "deepseek-chat-test",
            }
        )
        real_runtime = OpenAIAgentsRuntimeAdapter(self.registry, settings=settings)
        self.assertIsNotNone(real_runtime._provider_client)
        asyncio.run(real_runtime.aclose())
        self.assertIsNone(real_runtime._provider_client)

    async def _collect(self, stream: Any) -> list[Any]:
        return [event async for event in stream]


class _BlockingModel(Model):
    """用于验证运行中的 abort 会停止等待中的 model stream。"""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def get_response(self, *args: Any, **kwargs: Any) -> ModelResponse:
        await self.release.wait()
        return ModelResponse(output=[], usage=Usage(requests=1), response_id=None)

    async def stream_response(self, *args: Any, **kwargs: Any) -> Any:
        self.started.set()
        await self.release.wait()
        if False:
            yield None


class CancellationDuringModelTests(unittest.TestCase):
    """abort 是 terminal intent，不能转成 final synthesis。"""

    def test_cancellation_during_model_becomes_aborted(self) -> None:
        async def scenario() -> list[Any]:
            registry = CapabilityRegistry()
            registry.register(_RecordingSearchTool())
            model = _BlockingModel()
            runtime = OpenAIAgentsRuntimeAdapter(registry, model=model, max_turns=4)
            abort_event = asyncio.Event()
            task = asyncio.create_task(
                self._collect(runtime.stream(AgentRunRequest("q", ExecutionScope()), abort_event))
            )
            await model.started.wait()
            abort_event.set()
            return await task

        events = asyncio.run(scenario())
        self.assertEqual(events[-1].type, "aborted")
        self.assertNotIn("completed", [event.type for event in events])
        self.assertNotIn("finalizing", [event.type for event in events])

    async def _collect(self, stream: Any) -> list[Any]:
        return [event async for event in stream]


class ApplicationLifecycleTests(unittest.TestCase):
    """Application query entry和 runtime close 由 composition root 管理。"""

    def test_query_entrypoint_and_async_close(self) -> None:
        class ClosableRuntime(_RecordingRuntime):
            def __init__(self) -> None:
                super().__init__()
                self.closed = 0

            async def aclose(self) -> None:
                self.closed += 1

        with tempfile.TemporaryDirectory() as directory:
            runtime = ClosableRuntime()
            application = create_application(Path(directory) / "app.sqlite3", agent_runtime=runtime)
            result = asyncio.run(
                application.query(QueryRequest("分析谁发言最多", ExecutionScope()))
            )
            self.assertEqual(result.final_answer, "recorded")
            self.assertEqual(len(runtime.requests), 1)
            asyncio.run(application.aclose())
            asyncio.run(application.aclose())
            self.assertEqual(runtime.closed, 1)


class CompletionTransportTests(unittest.TestCase):
    """Provider 终态观测贯穿 Router/Planner；不将传输失败当作成功。"""

    def _context(self):
        from trivae.query.contracts import QueryContext

        return QueryContext("查找架构讨论", "zh-CN", (), {}, ("lexical_search",))

    def test_invalid_router_text_keeps_actual_usage_and_completed_transport(self) -> None:
        from trivae.query.completion import CompletionObservation, CompletionResult

        observation = CompletionObservation(
            provider="chatgpt-plan",
            model="account-model",
            usage={"input_tokens": 10, "output_tokens": 2},
            transport={"stream_completed": True, "request_id": "request-test"},
        )
        decision = asyncio.run(
            RuleRouter(completion=lambda _: CompletionResult("{invalid", observation)).route(self._context())
        )
        self.assertTrue(decision.degraded)
        self.assertEqual(decision.degradation_code, "ROUTER_COMPLETION_INVALID")
        self.assertEqual(decision.usage, observation.usage)
        self.assertEqual(decision.provider_transport, observation.transport)

    def test_classified_provider_failure_keeps_safe_diagnostics_in_both_stages(self) -> None:
        from trivae.query.completion import CompletionObservation, CompletionProviderError

        observation = CompletionObservation(
            provider="chatgpt-plan",
            model="account-model",
            transport={
                "status_code": 429,
                "request_id": "quota-request",
                "error_code": "subscription_sharing_usage_limit_exceeded",
                "stream_completed": False,
            },
        )

        def fail(_prompt: str) -> CompletionResult:
            raise CompletionProviderError("subscription_sharing_usage_limit_exceeded", observation)

        decision = asyncio.run(RuleRouter(completion=fail).route(self._context()))
        result = asyncio.run(SoftPlanner(fail).plan(self._context()))
        self.assertTrue(decision.degraded)
        self.assertEqual(decision.provider, "chatgpt-plan")
        self.assertEqual(decision.provider_transport, observation.transport)
        self.assertIsNone(result.plan)
        self.assertIsNotNone(result.failure)
        assert result.failure is not None
        self.assertIn("subscription_sharing_usage_limit_exceeded", result.failure.message)
        payload = QueryOrchestrator._planner_observation_payload(result, None)
        self.assertEqual(payload["provider_observation"], observation.transport)

    def test_unknown_callback_error_does_not_copy_secret_text(self) -> None:

        def fail(_prompt: str) -> CompletionResult:
            raise RuntimeError("untrusted-secret-value")

        decision = asyncio.run(RuleRouter(completion=fail).route(self._context()))
        result = asyncio.run(SoftPlanner(fail).plan(self._context()))
        self.assertNotIn("untrusted-secret-value", repr(decision))
        self.assertNotIn("untrusted-secret-value", repr(result))

    def test_successful_planner_keeps_completed_response_transport(self) -> None:
        from trivae.query.completion import CompletionObservation, CompletionResult

        raw = json.dumps(
            {
                "version": 1,
                "title": "查找来源",
                "intent": "evidence",
                "steps": [{"goal": "取回消息", "suggested_tools": ["lexical_search"], "evidence_needed": ["原始消息"]}],
                "success_criteria": ["结论有来源"],
            }
        )
        observation = CompletionObservation(
            provider="chatgpt-plan",
            model="account-model",
            usage={"input_tokens": 20, "output_tokens": 8},
            transport={"stream_completed": True, "response_id": "response-test"},
        )
        result = asyncio.run(SoftPlanner(lambda _: CompletionResult(raw, observation)).plan(self._context()))
        self.assertIsNotNone(result.plan)
        self.assertIsNone(result.failure)
        payload = QueryOrchestrator._planner_observation_payload(result, None)
        self.assertEqual(payload["usage"], observation.usage)
        self.assertEqual(payload["provider_observation"], observation.transport)


class AnswerCalibrationTests(unittest.TestCase):
    """验证证据核验校准器的证据包组装、采纳、防退化回退与设置开关。"""

    def _tool_result_with_reply_and_neighbor(self) -> tuple[object, object]:
        from trivae.capabilities.contracts import ExecutionScope, ToolEnvelope
        from trivae.query.evidence import build_tool_result_record
        from trivae.retrieval.structured import (
            Coverage,
            LexicalQuery,
            MessageHit,
            MessageProjection,
            RetrievalMetadata,
            RetrievalResult,
        )

        parent = MessageProjection(
            internal_message_id="qq:100:parent",
            source_message_id="parent",
            session_id="qq:100",
            session_display="开发群",
            sender_user_id="user:1",
            sender_name="Alice",
            sender_platform_id="p1",
            sender_uin="1001",
            timestamp=1_760_000_000_000,
            seq=1,
            message_type="text",
            normalized_content="git bash 总断连接怎么办",
            reply_to_source_message_id=None,
            recalled=False,
            system=False,
        )
        reply = MessageProjection(
            internal_message_id="qq:100:reply",
            source_message_id="reply",
            session_id="qq:100",
            session_display="开发群",
            sender_user_id="user:2",
            sender_name="Bob",
            sender_platform_id="p2",
            sender_uin="1002",
            timestamp=1_760_000_010_000,
            seq=2,
            message_type="text",
            normalized_content="你要开 tun",
            reply_to_source_message_id="parent",
            recalled=False,
            system=False,
        )
        direct_hit = MessageProjection(
            internal_message_id="qq:100:hit",
            source_message_id="hit",
            session_id="qq:100",
            session_display="开发群",
            sender_user_id="user:3",
            sender_name="Carol",
            sender_platform_id="p3",
            sender_uin="1003",
            timestamp=1_760_000_020_000,
            seq=3,
            message_type="text",
            normalized_content="ChatGPT 重连我开 TUN 模式后就稳定了",
            reply_to_source_message_id=None,
            recalled=False,
            system=False,
        )
        adjacent = MessageProjection(
            internal_message_id="qq:100:adj",
            source_message_id="adj",
            session_id="qq:100",
            session_display="开发群",
            sender_user_id="user:4",
            sender_name="Dave",
            sender_platform_id="p4",
            sender_uin="1004",
            timestamp=1_760_000_025_000,
            seq=4,
            message_type="text",
            normalized_content="我也是开 TUN 解决的",
            reply_to_source_message_id=None,
            recalled=False,
            system=False,
        )
        data = RetrievalResult(
            query=LexicalQuery(keyword="tun", limit=10, context_before=2, context_after=2),
            filters={},
            strategy="lexical",
            hits=(MessageHit(reply, ("tun",), 1.0, "test"), MessageHit(direct_hit, ("tun",), 0.9, "test")),
            expanded_messages=(parent, adjacent),
            total_hits=2,
            returned_messages=4,
            coverage=Coverage("complete", "canonical_plus_lexical_index"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(filters={}, ordering="test", latency_ms=0.0),
        )
        scope = ExecutionScope(allowed_session_ids=("qq:100",))
        record = build_tool_result_record(
            run_id="run-cal",
            tool_call_id="run-cal/tool-call/1",
            tool_result_id="run-cal/tool-call/1/result",
            tool_name="lexical_search",
            envelope=ToolEnvelope("ok", data, {}, None),
            scope=scope,
        )
        return record, scope

    def test_calibration_applies_verified_revision_and_merges_usage(self) -> None:
        from trivae.query.calibration import EvidenceAnswerCalibrator, build_calibration_evidence_pack
        from trivae.query.completion import CompletionObservation, CompletionResult
        from trivae.query.contracts import ExecutionOverride, QueryRequest
        from trivae.query.evidence import finalize_answer_gracefully
        from trivae.query.planner import SoftPlanner
        from trivae.query.router import RuleRouter
        from trivae.query.runtime.contracts import RuntimeResult

        record, scope = self._tool_result_with_reply_and_neighbor()
        draft_json = json.dumps(
            {
                "claims": [
                    {
                        "text": "群里一致认为开 TUN 能解决重连，Bob 和 Carol 都推荐。",
                        "finding": "TUN 可解决重连",
                        "criterion": "群友反馈",
                        "sufficiency": "sufficient",
                        "sources": ["m1-1", "m1-2"],
                        "limitations": [],
                    }
                ],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        revised_json = json.dumps(
            {
                "claims": [
                    {
                        "text": "Carol 和 Dave 反馈开启 TUN 后 ChatGPT 重连趋于稳定（属于两位群友个人反馈）。",
                        "finding": "两位群友反馈 TUN 有效",
                        "criterion": "直接讨论反馈",
                        "sufficiency": "partial",
                        "sources": ["m1-2", "m1-4"],
                        "limitations": ["仅两位群友个人反馈"],
                    }
                ],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        # 先直接验证证据包同时解析了上游回复目标（m1-3 Alice）与紧邻上下文（m1-4 Dave）。
        draft_fin = finalize_answer_gracefully(draft_json, run_id="run-cal", tool_results=(record,), scope=scope)
        pack, _, msg_count, _, cited_complete = build_calibration_evidence_pack(draft_fin.artifact, (record,))
        self.assertEqual(msg_count, 4)
        self.assertTrue(cited_complete)
        self.assertIn("reply_to=m1-3 (Alice:", pack)
        self.assertIn("我也是开 TUN 解决的", pack)

        captured_prompts: list[str] = []

        async def fake_cal_completion(prompt: str) -> CompletionResult:
            captured_prompts.append(prompt)
            return CompletionResult(
                revised_json,
                CompletionObservation(
                    provider="deepseek",
                    model="deepseek-flash",
                    request={},
                    latency_ms=12.0,
                    finish_reason="stop",
                    usage={"input_tokens": 200, "output_tokens": 50, "total_tokens": 250},
                    response_content=revised_json,
                ),
            )

        class StaticRuntime:
            async def run(self, _request):
                return RuntimeResult(
                    final_answer=draft_json,
                    provider="deepseek",
                    model="deepseek-flash",
                    termination="completed",
                    tool_calls=(),
                    usage={"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100},
                    tool_rounds=1,
                    run_id="run-cal",
                    tool_results=(record,),
                )

        orchestrator = QueryOrchestrator(
            StaticRuntime(),
            RuleRouter(),
            SoftPlanner(),
            calibrator=EvidenceAnswerCalibrator(completion=fake_cal_completion),
        )
        result = asyncio.run(
            orchestrator.run(
                QueryRequest(
                    "ChatGPT 老重连怎么解决？",
                    scope,
                    execution_override=ExecutionOverride(forced_route="standard_execution"),
                )
            )
        )
        self.assertTrue(result.is_successful)
        self.assertEqual(len(captured_prompts), 1)
        self.assertIn("Carol 和 Dave 反馈开启 TUN", result.answer_artifact.answer_text)
        self.assertEqual(result.runtime_result.usage["total_tokens"], 1350)
        cited_ids = {
            src.reference.internal_message_id
            for item in result.answer_artifact.evidence_items
            for src in item.sources
        }
        self.assertEqual(cited_ids, {"qq:100:hit", "qq:100:adj"})

    def test_calibration_retains_valid_draft_when_revision_fabricates_handle_or_times_out(self) -> None:
        from trivae.query.calibration import EvidenceAnswerCalibrator
        from trivae.query.completion import CompletionObservation, CompletionResult
        from trivae.query.contracts import QueryRequest
        from trivae.query.evidence import finalize_answer_gracefully

        record, scope = self._tool_result_with_reply_and_neighbor()
        draft_json = json.dumps(
            {
                "claims": [
                    {
                        "text": "Carol 反馈开 TUN 稳定了。",
                        "finding": "TUN 反馈",
                        "criterion": "直接消息",
                        "sufficiency": "sufficient",
                        "sources": ["m1-2"],
                        "limitations": [],
                    }
                ],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        draft_fin = finalize_answer_gracefully(draft_json, run_id="run-cal", tool_results=(record,), scope=scope)
        request = QueryRequest("ChatGPT 重连怎么办", scope)

        bad_revision = json.dumps(
            {
                "claims": [
                    {
                        "text": "伪造句柄测试。",
                        "finding": "伪造",
                        "criterion": "测试",
                        "sufficiency": "sufficient",
                        "sources": ["m99-99"],
                        "limitations": [],
                    }
                ],
                "limitations": [],
            }
        )

        async def bad_handle_completion(_prompt: str) -> CompletionResult:
            return CompletionResult(
                bad_revision,
                CompletionObservation(provider="test", model="test", request={}, latency_ms=1.0, finish_reason="stop"),
            )

        outcome = asyncio.run(
            EvidenceAnswerCalibrator(completion=bad_handle_completion).calibrate(
                request=request,
                draft_finalization=draft_fin,
                run_id="run-cal",
                tool_results=(record,),
            )
        )
        self.assertEqual(outcome.status, "retained_draft")
        self.assertEqual(outcome.finalization.artifact.answer_text, draft_fin.artifact.answer_text)

        async def slow_completion(_prompt: str) -> CompletionResult:
            await asyncio.sleep(0.2)
            return CompletionResult(bad_revision, None)

        timeout_outcome = asyncio.run(
            EvidenceAnswerCalibrator(completion=slow_completion, timeout_seconds=0.01).calibrate(
                request=request,
                draft_finalization=draft_fin,
                run_id="run-cal",
                tool_results=(record,),
            )
        )
        self.assertEqual(timeout_outcome.status, "failed")
        self.assertEqual(timeout_outcome.reason, "calibration_timeout")
        self.assertEqual(timeout_outcome.finalization.artifact.answer_text, draft_fin.artifact.answer_text)

    def test_calibration_setting_flag_parsing(self) -> None:
        from trivae.config.settings import SettingsError, load_settings

        base_env = {
            "TRIVAE_MODEL_PROVIDER": "deepseek",
            "TRIVAE_MODEL_NAME": "deepseek-flash",
            "TRIVAE_MODEL_API_KEY": "sk-test",
            "TRIVAE_MODEL_BASE_URL": "https://api.deepseek.com",
        }
        self.assertTrue(load_settings(base_env).answer_calibration_enabled)
        self.assertFalse(load_settings({**base_env, "TRIVAE_ANSWER_CALIBRATION_ENABLED": "false"}).answer_calibration_enabled)
        with self.assertRaises(SettingsError):
            load_settings({**base_env, "TRIVAE_ANSWER_CALIBRATION_ENABLED": "maybe"})

    def test_calibration_evidence_pack_renders_reference_local_date_and_recovery_prompt(self) -> None:
        from trivae.query.calibration import (
            build_calibration_evidence_pack,
            build_empty_output_recovery_prompt,
        )
        from trivae.query.contracts import ModelContextMessage
        from trivae.query.evidence import finalize_answer_gracefully

        record, scope = self._tool_result_with_reply_and_neighbor()
        draft_json = json.dumps(
            {
                "claims": [
                    {
                        "text": "Carol 反馈开 TUN 稳定了。",
                        "finding": "TUN 反馈",
                        "criterion": "直接消息",
                        "sufficiency": "sufficient",
                        "sources": ["m1-2"],
                        "limitations": [],
                    }
                ],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        draft_fin = finalize_answer_gracefully(draft_json, run_id="run-cal", tool_results=(record,), scope=scope)
        prior = (ModelContextMessage("user", "本次查询的参考时间为 2026-10-28T12:00:00+08:00。请以此解释问题中的相对时间。"),)
        pack, _, _, _, _ = build_calibration_evidence_pack(draft_fin.artifact, (record,), prior_context=prior)
        self.assertIn("+08:00 (UTC ", pack)
        recovery = build_empty_output_recovery_prompt("ChatGPT 重连怎么办", prior, (record,))
        self.assertIn("+08:00 (UTC ", recovery)
        self.assertIn("[m1-2]", recovery)

    def test_calibration_preserves_paginated_tail_slice_handle_and_content(self) -> None:
        """长消息先后读过长首段和短尾页时，校准必须保留草稿引用的尾页句柄与尾页正文，绝不改绑到首段。"""
        from dataclasses import replace

        from trivae.capabilities.contracts import ExecutionScope, ToolEnvelope
        from trivae.query.calibration import build_calibration_evidence_pack
        from trivae.query.evidence import build_tool_result_record, finalize_answer_gracefully
        from trivae.retrieval.context import MessageContextResult
        from trivae.retrieval.structured import Coverage, MessageProjection, RetrievalMetadata

        scope = ExecutionScope(allowed_session_ids=("qq:100",))
        base = MessageProjection(
            internal_message_id="qq:100:long1",
            source_message_id="long1",
            session_id="qq:100",
            session_display="开发群",
            sender_user_id="user:1",
            sender_name="Alice",
            sender_platform_id="p1",
            sender_uin="1001",
            timestamp=1_760_000_000_000,
            seq=1,
            message_type="text",
            normalized_content="无关前缀" * 200,
            reply_to_source_message_id=None,
            recalled=False,
            system=False,
        )
        page1 = MessageContextResult(
            strategy="context",
            message_id="qq:100:long1",
            session_id="qq:100",
            messages=(base,),
            requested_before=0,
            requested_after=0,
            coverage=Coverage("complete", "canonical_store"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(
                filters={},
                ordering="test",
                latency_ms=0.0,
                details={"content_page": {"message_id": "qq:100:long1", "offset": 0, "end": 800, "total_chars": 860, "next_offset": 800}},
            ),
        )
        tail = replace(base, normalized_content="唯一核心结论：必须启用 TUN 模式并切换节点。")
        page2 = MessageContextResult(
            strategy="context",
            message_id="qq:100:long1",
            session_id="qq:100",
            messages=(tail,),
            requested_before=0,
            requested_after=0,
            coverage=Coverage("complete", "canonical_store"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(
                filters={},
                ordering="test",
                latency_ms=0.0,
                details={"content_page": {"message_id": "qq:100:long1", "offset": 800, "end": 860, "total_chars": 860, "next_offset": None}},
            ),
        )
        r1 = build_tool_result_record(
            run_id="run-page", tool_call_id="run-page/tool-call/1", tool_result_id="run-page/tool-call/1/result",
            tool_name="get_message_context", envelope=ToolEnvelope("ok", page1, {}, None), scope=scope,
        )
        r2 = build_tool_result_record(
            run_id="run-page", tool_call_id="run-page/tool-call/2", tool_result_id="run-page/tool-call/2/result",
            tool_name="get_message_context", envelope=ToolEnvelope("ok", page2, {}, None), scope=scope,
        )
        draft_json = json.dumps(
            {
                "claims": [{
                    "text": "Alice 在尾页给出结论：启用 TUN 模式。",
                    "finding": "尾页结论",
                    "criterion": "尾页原文",
                    "sufficiency": "sufficient",
                    "sources": ["m2-1"],
                    "limitations": [],
                }],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        draft_fin = finalize_answer_gracefully(draft_json, run_id="run-page", tool_results=(r1, r2), scope=scope)
        pack, draft_payload, _, _, cited_complete = build_calibration_evidence_pack(draft_fin.artifact, (r1, r2))
        self.assertTrue(cited_complete)
        self.assertEqual(draft_payload["claims"][0]["sources"], ["m2-1"])
        self.assertIn("[m2-1]", pack)
        self.assertIn("PAGE_OFFSET=800", pack)
        self.assertIn("唯一核心结论：必须启用 TUN 模式", pack)

    def test_calibration_quota_error_retains_valid_draft_and_abort_cancels_calibration_and_recovery(self) -> None:
        """429 stops_inference 错误不丢弃已验证初版；abort_event 能立即中止阻塞中的校准与空白恢复。"""
        from trivae.query.calibration import (
            CalibrationAborted,
            EvidenceAnswerCalibrator,
            recover_empty_final_output,
        )
        from trivae.query.completion import CompletionObservation, CompletionProviderError, CompletionResult
        from trivae.query.contracts import ExecutionOverride, QueryRequest
        from trivae.query.evidence import finalize_answer_gracefully
        from trivae.query.planner import SoftPlanner
        from trivae.query.router import RuleRouter
        from trivae.query.runtime.contracts import RuntimeResult

        record, scope = self._tool_result_with_reply_and_neighbor()
        draft_json = json.dumps(
            {
                "claims": [{
                    "text": "Carol 反馈开 TUN 稳定了。",
                    "finding": "TUN 反馈",
                    "criterion": "直接消息",
                    "sufficiency": "sufficient",
                    "sources": ["m1-2"],
                    "limitations": [],
                }],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        draft_fin = finalize_answer_gracefully(draft_json, run_id="run-cal", tool_results=(record,), scope=scope)
        request = QueryRequest("ChatGPT 重连怎么办", scope, execution_override=ExecutionOverride(forced_route="standard_execution"))

        async def quota_fail(_prompt: str) -> CompletionResult:
            raise CompletionProviderError(
                "HTTP 429 quota_exceeded",
                CompletionObservation(provider="chatgpt-plan", model="gpt-6.2-sol", request={}, latency_ms=5.0),
                stops_inference=True,
            )

        quota_outcome = asyncio.run(
            EvidenceAnswerCalibrator(completion=quota_fail).calibrate(
                request=request, draft_finalization=draft_fin, run_id="run-cal", tool_results=(record,),
            )
        )
        self.assertEqual(quota_outcome.status, "failed")
        self.assertTrue(quota_outcome.stops_inference)
        self.assertEqual(quota_outcome.finalization.artifact.answer_text, draft_fin.artifact.answer_text)

        async def run_abort_checks() -> None:
            cal_started = asyncio.Event()
            abort_cal = asyncio.Event()

            async def blocking_cal(_prompt: str) -> CompletionResult:
                cal_started.set()
                await asyncio.sleep(10)
                return CompletionResult(draft_json, None)

            class StaticRuntime:
                async def stream(self, _request, _abort=None):
                    from trivae.query.runtime.contracts import RuntimeEvent

                    res = RuntimeResult(draft_json, "deepseek", "deepseek-flash", "completed", (), run_id="run-cal", tool_results=(record,))
                    yield RuntimeEvent("completed", "deepseek", "deepseek-flash", 1, result=res, run_id="run-cal")

            orchestrator = QueryOrchestrator(
                StaticRuntime(), RuleRouter(), SoftPlanner(),
                calibrator=EvidenceAnswerCalibrator(completion=blocking_cal),
            )
            task = asyncio.create_task(orchestrator.run(request, abort_event=abort_cal))
            await cal_started.wait()
            abort_cal.set()
            aborted_result = await task
            self.assertEqual(aborted_result.termination, "aborted")
            self.assertIsNone(aborted_result.answer_artifact)

            rec_started = asyncio.Event()
            abort_rec = asyncio.Event()

            async def blocking_rec(_prompt: str) -> CompletionResult:
                rec_started.set()
                await asyncio.sleep(10)
                return CompletionResult(draft_json, None)

            rec_task = asyncio.create_task(
                recover_empty_final_output(
                    query="test", prior_context=(), tool_results=(record,),
                    complete_fn=blocking_rec, usage=None, abort_event=abort_rec,
                )
            )
            await rec_started.wait()
            abort_rec.set()
            with self.assertRaises(CalibrationAborted):
                await rec_task

        asyncio.run(run_abort_checks())

    def test_empty_output_recovery_prompt_supports_zero_result_and_insufficient_evidence(self) -> None:
        """空检索场景下，空白恢复提示必须沿用主合成的 no_result 与 insufficient_evidence 合法出口。"""
        from trivae.capabilities.contracts import ExecutionScope, ToolEnvelope
        from trivae.query.calibration import build_empty_output_recovery_prompt
        from trivae.query.evidence import build_tool_result_record
        from trivae.retrieval.structured import (
            Coverage,
            RecentMessagesQuery,
            RetrievalMetadata,
            StructuredMessageResult,
        )

        scope = ExecutionScope(allowed_session_ids=("qq:100",))
        empty_complete = StructuredMessageResult(
            query=RecentMessagesQuery(limit=20, session_ids=("qq:100",)),
            strategy="structured",
            messages=(),
            total_hits=0,
            returned_count=0,
            coverage=Coverage("complete", "canonical_store"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(
                filters={},
                ordering="test",
                latency_ms=0.0,
                details={
                    "resolved_time_range": {
                        "kind": "relative",
                        "resolved_start_timestamp": 1_000,
                        "resolved_end_timestamp": 2_000,
                        "resolved_start_utc": "1970-01-01T00:00:01.000Z",
                        "resolved_end_utc": "1970-01-01T00:00:02.000Z",
                        "resolved_interval_utc": "[1970-01-01T00:00:01.000Z, 1970-01-01T00:00:02.000Z)",
                    }
                },
            ),
        )
        zero_rec = build_tool_result_record(
            run_id="run-zero", tool_call_id="run-zero/tool-call/1", tool_result_id="run-zero/tool-call/1/result",
            tool_name="get_recent_messages", envelope=ToolEnvelope("ok", empty_complete, {}, None), scope=scope,
        )
        zero_prompt = build_empty_output_recovery_prompt("今天有人说话吗", (), (zero_rec,))
        self.assertIn('"kind":"no_result"', zero_prompt)
        self.assertIn("Host-verified no_result eligibility: allowed", zero_prompt)

        empty_incomplete = StructuredMessageResult(
            query=RecentMessagesQuery(limit=20, session_ids=("qq:100",)),
            strategy="structured",
            messages=(),
            total_hits=0,
            returned_count=0,
            coverage=Coverage("partial", "canonical_store", known_gaps=("unexpanded_forward_content",)),
            partial=True,
            truncated=False,
            metadata=RetrievalMetadata(filters={}, ordering="test", latency_ms=0.0),
        )
        inc_rec = build_tool_result_record(
            run_id="run-inc", tool_call_id="run-inc/tool-call/1", tool_result_id="run-inc/tool-call/1/result",
            tool_name="get_recent_messages", envelope=ToolEnvelope("partial", empty_incomplete, {}, None), scope=scope,
        )
        inc_prompt = build_empty_output_recovery_prompt("转发里提到了吗", (), (inc_rec,))
        self.assertIn('"kind":"insufficient_evidence"', inc_prompt)
        self.assertIn("Host-verified insufficient_evidence eligibility: allowed", inc_prompt)

    def test_round2_hardening_cancel_long_cited_filtered_zero_and_provider_error_codes(self) -> None:
        """覆盖外层 task.cancel 取消 Provider 任务、长引用完整保留与混合 SQL 保底、关键词零命中提示、HTTP 401 根因保留。"""
        from dataclasses import replace

        from trivae.capabilities.contracts import ToolEnvelope
        from trivae.query.calibration import (
            EvidenceAnswerCalibrator,
            await_with_abort_and_timeout,
            build_calibration_evidence_pack,
            build_empty_output_recovery_prompt,
            recover_empty_final_output,
        )
        from trivae.query.completion import CompletionObservation, CompletionProviderError
        from trivae.query.contracts import QueryRequest
        from trivae.query.evidence import build_tool_result_record, finalize_answer_gracefully
        from trivae.retrieval.context import MessageContextResult
        from trivae.retrieval.sql import SQLQuery, SQLQueryResult
        from trivae.retrieval.structured import Coverage, LexicalQuery, RetrievalMetadata, RetrievalResult

        # 1. 模拟 Web 断连：先 abort_event.set() 再 task.cancel()，必须取消并回收 Provider 协程。
        async def check_outer_cancel() -> None:
            started = asyncio.Event()
            stopped = asyncio.Event()
            abort = asyncio.Event()

            async def slow_provider() -> str:
                started.set()
                try:
                    await asyncio.sleep(10)
                    return "late"
                finally:
                    stopped.set()

            outer = asyncio.create_task(await_with_abort_and_timeout(slow_provider(), timeout=10.0, abort_event=abort))
            await started.wait()
            abort.set()
            outer.cancel()
            with self.assertRaises((asyncio.CancelledError, Exception)):
                await outer
            self.assertTrue(stopped.is_set())

        asyncio.run(check_outer_cancel())

        # 2. 已引用的超 900 字长消息分页必须完整保留（不被截断），混合结果下已引用 SQL 行优先于普通消息保留。
        record, scope = self._tool_result_with_reply_and_neighbor()
        long_text = ("前文铺垫" * 350) + "【末尾关键证据9876】"
        long_hit = replace(
            record.message_items[1].message,
            internal_message_id="qq:100:long2000",
            normalized_content=long_text,
        )
        long_ctx = MessageContextResult(
            strategy="context",
            message_id="qq:100:long2000",
            session_id="qq:100",
            messages=(long_hit,),
            requested_before=0,
            requested_after=0,
            coverage=Coverage("complete", "canonical_store"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(
                filters={},
                ordering="test",
                latency_ms=0.0,
                details={
                    "content_page": {
                        "message_id": "qq:100:long2000",
                        "offset": 0,
                        "end": len(long_text),
                        "total_chars": len(long_text),
                        "next_offset": None,
                    }
                },
            ),
        )
        r_long = build_tool_result_record(
            run_id="run-mix", tool_call_id="run-mix/tool-call/1", tool_result_id="run-mix/tool-call/1/result",
            tool_name="get_message_context", envelope=ToolEnvelope("ok", long_ctx, {}, None), scope=scope,
        )
        sql_res = SQLQueryResult(
            query=SQLQuery(sql="SELECT COUNT(*) AS cnt FROM messages", max_rows=100),
            strategy="sql",
            columns=("cnt",),
            rows=({"cnt": 42},),
            returned_rows=1,
            coverage=Coverage("complete", "canonical_store"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(filters={}, ordering="test", latency_ms=1.0),
        )
        r_sql = build_tool_result_record(
            run_id="run-mix", tool_call_id="run-mix/tool-call/2", tool_result_id="run-mix/tool-call/2/result",
            tool_name="execute_sql", envelope=ToolEnvelope("ok", sql_res, {}, None), scope=scope,
        )
        mix_draft = json.dumps(
            {
                "claims": [
                    {
                        "text": "末尾关键证据和 SQL 计数 42。",
                        "finding": "长消息与计数",
                        "criterion": "原文与 SQL",
                        "sufficiency": "sufficient",
                        "sources": ["m1-1", "s2-1"],
                        "limitations": [],
                    }
                ],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        mix_fin = finalize_answer_gracefully(mix_draft, run_id="run-mix", tool_results=(r_long, r_sql), scope=scope)
        pack, _, _, struct_cnt, cited_complete = build_calibration_evidence_pack(mix_fin.artifact, (r_long, r_sql))
        self.assertTrue(cited_complete)
        self.assertIn("【末尾关键证据9876】", pack)
        self.assertEqual(struct_cnt, 1)
        self.assertIn("[s2-1]", pack)

        # 3. 带关键词过滤的 lexical_search 零命中恢复提示不得宣称整个时间窗无消息。
        lex_empty = RetrievalResult(
            query=LexicalQuery(keyword="不存在的词", limit=10, context_before=0, context_after=0),
            filters={"keyword": "不存在的词"},
            strategy="lexical",
            hits=(),
            expanded_messages=(),
            total_hits=0,
            returned_messages=0,
            coverage=Coverage("complete", "canonical_plus_lexical_index"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(filters={"keyword": "不存在的词"}, ordering="test", latency_ms=0.0),
        )
        r_lex_empty = build_tool_result_record(
            run_id="run-lex0", tool_call_id="run-lex0/tool-call/1", tool_result_id="run-lex0/tool-call/1/result",
            tool_name="lexical_search", envelope=ToolEnvelope("ok", lex_empty, {}, None), scope=scope,
        )
        lex_prompt = build_empty_output_recovery_prompt("有人提过不存在的词吗", (), (r_lex_empty,))
        self.assertIn("do NOT claim the entire time window had no messages", lex_prompt)

        # 4. 校准遇 HTTP 401 保留初版并准确记录 AUTH/401 错误码与传输观测；空白恢复遇 HTTP 401 不吞错且上报传输观测。
        auth_err = CompletionProviderError(
            "provider completion failed (HTTP 401)",
            CompletionObservation(
                provider="deepseek",
                model="deepseek-flash",
                request={},
                latency_ms=3.0,
                transport={"status_code": 401, "error_code": "invalid_api_key"},
            ),
            stops_inference=True,
        )

        async def fail_401(_prompt: str) -> CompletionResult:
            raise auth_err

        cal_outcome = asyncio.run(
            EvidenceAnswerCalibrator(completion=fail_401).calibrate(
                request=QueryRequest("测试", scope), draft_finalization=mix_fin, run_id="run-mix", tool_results=(r_long, r_sql),
            )
        )
        self.assertEqual(cal_outcome.status, "failed")
        self.assertEqual(cal_outcome.provider_error_code, "INVALID_API_KEY")
        self.assertEqual(cal_outcome.provider_transport, {"status_code": 401, "error_code": "invalid_api_key"})

        observed_transports: list[dict[str, object]] = []
        with self.assertRaises(CompletionProviderError):
            asyncio.run(
                recover_empty_final_output(
                    query="测试", prior_context=(), tool_results=(r_long,),
                    complete_fn=fail_401, usage=None, abort_event=None,
                    transport_observer=lambda t: observed_transports.append(dict(t)),
                )
            )
        self.assertEqual(observed_transports, [{"status_code": 401, "error_code": "invalid_api_key"}])

    def test_round3_runtime_recovery_http_error_oversized_sql_and_zero_result_prompt(self) -> None:
        from trivae.capabilities.contracts import ToolEnvelope
        from trivae.query.calibration import (
            build_calibration_evidence_pack,
            build_empty_output_recovery_prompt,
        )
        from trivae.query.completion import CompletionProviderError
        from trivae.query.evidence import build_tool_result_record, finalize_answer_gracefully
        from trivae.retrieval.sql import SQLQuery, SQLQueryResult
        from trivae.retrieval.structured import (
            Coverage,
            RecentMessagesQuery,
            RetrievalMetadata,
            StructuredMessageResult,
        )

        scope = ExecutionScope(allowed_session_ids=("chat-r3",))

        # 1. Runtime 空白恢复遇 HTTP 401 时，终态 error.code 必须保留脱敏 Provider 错误码，不能归并为 RUNTIME_ERROR。
        registry = CapabilityRegistry()
        registry.register(_RecordingSearchTool())
        model = ScriptedModel(
            [
                ModelStep(output=[function_call("search_messages", {"keyword": "alpha"}, call_id="c1")]),
                ModelStep(output=[assistant_message("   \n\t  ")]),
            ]
        )

        class _RecoveryAuthFailRuntime(OpenAIAgentsRuntimeAdapter):
            @property
            def supports_answer_calibration(self) -> bool:
                return True

            async def complete_calibration_text_with_observation(self, _prompt: str) -> CompletionResult:
                raise CompletionProviderError(
                    "provider completion failed (HTTP 401)",
                    CompletionObservation(
                        provider="deepseek",
                        model="deepseek-flash",
                        request={},
                        latency_ms=2.0,
                        transport={"status_code": 401, "error_code": "invalid_api_key"},
                    ),
                    stops_inference=True,
                )

        runtime = _RecoveryAuthFailRuntime(registry, model=model, max_turns=4)

        async def _collect_events() -> list[Any]:
            return [ev async for ev in runtime.stream(AgentRunRequest("查 alpha", scope))]

        events = asyncio.run(_collect_events())
        failed_event = events[-1]
        self.assertEqual(failed_event.type, "failed")
        rt_result = failed_event.result
        assert rt_result is not None and rt_result.error is not None
        self.assertEqual(rt_result.termination, "failed")
        self.assertEqual(rt_result.error.code, "INVALID_API_KEY")
        self.assertEqual(rt_result.error.message, "provider completion failed (HTTP 401)")
        assert failed_event.provider_observation is not None
        attempts = failed_event.provider_observation.get("transport_attempts")
        assert isinstance(attempts, list) and attempts
        self.assertEqual(attempts[-1].get("error_code"), "invalid_api_key")

        # 2. 单条超过 28KB 的 SQL 结构化行不得借首条豁免突破预算：校准标 cited_complete=False，空白恢复亦不放行超限行。
        big_sql = SQLQueryResult(
            query=SQLQuery(sql="SELECT a, b, c FROM messages LIMIT 1", max_rows=10),
            strategy="sql",
            columns=("a", "b", "c"),
            rows=({"a": "甲" * 3_500, "b": "乙" * 3_500, "c": "丙" * 3_500},),
            returned_rows=1,
            coverage=Coverage("complete", "canonical_store"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(filters={}, ordering="test", latency_ms=1.0),
        )
        r_big_sql = build_tool_result_record(
            run_id="run-bigsql",
            tool_call_id="run-bigsql/tool-call/1",
            tool_result_id="run-bigsql/tool-call/1/result",
            tool_name="execute_sql",
            envelope=ToolEnvelope("ok", big_sql, {}, None),
            scope=scope,
        )
        big_draft = json.dumps(
            {
                "claims": [
                    {
                        "text": "该条超长 SQL 结果已返回。",
                        "finding": "超长行",
                        "criterion": "SQL",
                        "sufficiency": "sufficient",
                        "sources": ["s1-1"],
                        "limitations": [],
                    }
                ],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        big_fin = finalize_answer_gracefully(big_draft, run_id="run-bigsql", tool_results=(r_big_sql,), scope=scope)
        big_pack, _, _, big_struct_cnt, big_cited_complete = build_calibration_evidence_pack(
            big_fin.artifact, (r_big_sql,)
        )
        self.assertFalse(big_cited_complete)
        self.assertEqual(big_struct_cnt, 0)
        self.assertLessEqual(len(big_pack.encode("utf-8")), 28_000)

        rec_big_prompt = build_empty_output_recovery_prompt("查超长行", (), (r_big_sql,))
        self.assertNotIn("甲" * 1000, rec_big_prompt)

        # 3. 空归档相对时间查询 & 无过滤空时间窗 + 辅助 COUNT(*)=0 恢复提示均不捏造 UTC 区间或过滤词。
        empty_recent = StructuredMessageResult(
            query=RecentMessagesQuery(limit=20, session_ids=("chat-r3",)),
            strategy="structured",
            messages=(),
            total_hits=0,
            returned_count=0,
            coverage=Coverage("complete", "canonical_store"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(filters={"relative_time": "last_7_days"}, ordering="chronological", latency_ms=0.0),
        )
        r_empty_recent = build_tool_result_record(
            run_id="run-empty-arch",
            tool_call_id="run-empty-arch/tool-call/1",
            tool_result_id="run-empty-arch/tool-call/1/result",
            tool_name="get_recent_messages",
            envelope=ToolEnvelope("ok", empty_recent, {}, None),
            scope=scope,
        )
        empty_arch_prompt = build_empty_output_recovery_prompt("最近一周聊了啥", (), (r_empty_recent,))
        self.assertIn("never invent timestamps", empty_arch_prompt)
        self.assertNotIn("including the exact UTC effective range", empty_arch_prompt)

        r_bounded_recent = build_tool_result_record(
            run_id="run-empty-arch",
            tool_call_id="run-empty-arch/tool-call/1b",
            tool_result_id="run-empty-arch/tool-call/1b/result",
            tool_name="get_recent_messages",
            envelope=ToolEnvelope(
                "ok",
                StructuredMessageResult(
                    query=RecentMessagesQuery(
                        limit=20,
                        session_ids=("chat-r3",),
                        start_timestamp=1_700_000_000,
                        end_timestamp=1_700_086_400,
                    ),
                    strategy="structured",
                    messages=(),
                    total_hits=0,
                    returned_count=0,
                    coverage=Coverage("complete", "canonical_store"),
                    partial=False,
                    truncated=False,
                    metadata=RetrievalMetadata(
                        filters={},
                        ordering="chronological",
                        latency_ms=0.0,
                        details={
                            "resolved_time_range": {
                                "kind": "absolute",
                                "resolved_start_timestamp": 1_700_000_000,
                                "resolved_end_timestamp": 1_700_086_400,
                            }
                        },
                    ),
                ),
                {},
                None,
            ),
            scope=scope,
        )
        zero_sql = SQLQueryResult(
            query=SQLQuery(sql="SELECT COUNT(*) AS cnt FROM messages", max_rows=10),
            strategy="sql",
            columns=("cnt",),
            rows=({"cnt": 0},),
            returned_rows=1,
            coverage=Coverage("complete", "canonical_store"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(filters={}, ordering="test", latency_ms=0.0),
        )
        r_zero_sql = build_tool_result_record(
            run_id="run-empty-arch",
            tool_call_id="run-empty-arch/tool-call/2",
            tool_result_id="run-empty-arch/tool-call/2/result",
            tool_name="execute_sql",
            envelope=ToolEnvelope("ok", zero_sql, {}, None),
            scope=scope,
        )
        combo_prompt = build_empty_output_recovery_prompt("最近一周聊了啥", (), (r_bounded_recent, r_zero_sql))
        self.assertIn("do NOT invent non-existent keywords or filters", combo_prompt)


if __name__ == "__main__":
    unittest.main()
