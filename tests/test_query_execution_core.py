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
from trivae.capabilities.contracts import ToolEnvelope
from trivae.config.settings import load_settings
from trivae.query.completion import CompletionResult
from trivae.query.contracts import QueryRequest
from trivae.query.orchestrator import QueryOrchestrator
from trivae.query.runtime.contracts import AgentRunRequest, RuntimeResult
from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter


class _RecordingSearchTool:
    name = "search_messages"

    def __init__(self) -> None:
        self.requests: list[tuple[object, ExecutionScope]] = []

    def invoke(self, request: object, scope: ExecutionScope) -> ToolEnvelope:
        self.requests.append((request, scope))
        return ToolEnvelope("ok", None, {"truncated": False}, None)


class _RecordingRuntime:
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


class OrchestratorTests(unittest.TestCase):
    def test_answer_candidate_observation_keeps_only_shape_metrics(self) -> None:
        output = json.dumps(
            {
                "claims": [
                    {"text": "主题一的完整说明"},
                    {"text": "主题二的完整说明与链接"},
                ]
            },
            ensure_ascii=False,
        )

        self.assertEqual(
            QueryOrchestrator._answer_candidate_observation(output),
            {
                "candidate_claim_count": 2,
                "candidate_claim_text_lengths": (8, 11),
            },
        )
        self.assertEqual(QueryOrchestrator._answer_candidate_observation("not-json"), {})

    def test_orchestrator_runs_runtime_and_preserves_scope(self) -> None:
        runtime = _RecordingRuntime()
        scope = ExecutionScope(allowed_session_ids=("qq:100",))
        orchestrator = QueryOrchestrator(
            runtime,
            capability_names=("search_messages",),
        )

        result = asyncio.run(
            orchestrator.run(
                QueryRequest("分析谁发言最多", scope, available_capabilities=("search_messages",))
            )
        )

        self.assertEqual(result.runtime_result.final_answer, "recorded")
        self.assertEqual(len(runtime.requests), 1)
        self.assertIs(runtime.requests[0].scope, scope)


class RuntimeExecutionTests(unittest.TestCase):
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
                runtime.stream(AgentRunRequest("q", self.scope))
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
        self.assertIn("0 consumed, 1 remaining", first_tail)
        self.assertIn("1 consumed, 0 remaining", finalizing_tail)
        self.assertIn("finalizing synthesis turn uses no tools and consumes no additional round", finalizing_tail)

    def test_default_six_tool_rounds_leave_a_final_synthesis_turn(self) -> None:
        configured = load_settings({
            "DEEPSEEK_API_KEY": "test-key",
            "TRIVAE_MODEL_NAME": "deepseek-chat-test",
        })
        for settings in (None, configured):
            with self.subTest(settings_provided=settings is not None):
                steps = [ModelStep(output=[function_call(
                    "search_messages", {"keyword": f"topic-{number}"}, call_id=f"c{number}",
                )]) for number in range(1, 7)]
                steps.append(ModelStep(output=[assistant_message("six-round final")]))
                model = ScriptedModel(steps)
                runtime = OpenAIAgentsRuntimeAdapter(self.registry, model=model, settings=settings)
                events = asyncio.run(self._collect(runtime.stream(AgentRunRequest("q", self.scope))))
                result = events[-1].result
                self.assertEqual(result.termination, "completed")
                self.assertEqual(result.tool_rounds, 6)
                self.assertEqual(result.tool_count, 6)
                self.assertEqual(result.final_answer, "six-round final")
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


class AnswerCalibrationTests(unittest.TestCase):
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

    def test_empty_output_recovery_prompt_renders_beijing_time_and_bounds(self) -> None:
        from trivae.capabilities.contracts import ToolEnvelope
        from trivae.query.contracts import ModelContextMessage
        from trivae.query.evidence import build_tool_result_record
        from trivae.query.runtime.empty_recovery import build_empty_output_recovery_prompt
        from trivae.retrieval.structured import (
            Coverage,
            RecentMessagesQuery,
            RetrievalMetadata,
            StructuredMessageResult,
        )

        record, scope = self._tool_result_with_reply_and_neighbor()
        prior = (ModelContextMessage("user", "本次查询的参考时间为 2026-10-28T12:00:00+08:00。请以此解释问题中的相对时间。"),)
        recovery = build_empty_output_recovery_prompt("ChatGPT 重连怎么办", prior, (record,))
        self.assertIn("+08:00", recovery)
        self.assertNotIn("(UTC ", recovery)
        self.assertIn("[m1-2]", recovery)

        empty_start = 1_796_918_400_000
        empty_end = 1_796_922_000_000
        empty_recent = StructuredMessageResult(
            query=RecentMessagesQuery(
                session_ids=("qq:100",),
                start_timestamp=empty_start,
                end_timestamp=empty_end,
                limit=20,
            ),
            strategy="recent",
            messages=(),
            total_hits=0,
            returned_count=0,
            coverage=Coverage("complete", "canonical_store"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(
                filters={"session_ids": ["qq:100"]},
                ordering="timestamp DESC",
                latency_ms=1.0,
                details={
                    "resolved_time_range": {
                        "kind": "absolute",
                        "anchor": "request",
                        "resolved_start_timestamp": empty_start,
                        "resolved_end_timestamp": empty_end,
                        "resolved_start_utc": "2026-12-10T16:00:00.000Z",
                        "resolved_end_utc": "2026-12-10T17:00:00.000Z",
                        "resolved_interval_utc": "[2026-12-10T16:00:00.000Z, 2026-12-10T17:00:00.000Z)",
                    }
                },
            ),
        )
        empty_record = build_tool_result_record(
            run_id="run-empty-bj",
            tool_call_id="run-empty-bj/tool-call/1",
            tool_result_id="run-empty-bj/tool-call/1/result",
            tool_name="get_recent_messages",
            envelope=ToolEnvelope("ok", empty_recent, {}, None),
            scope=scope,
        )
        zero_recovery = build_empty_output_recovery_prompt("11日凌晨零点到一点有人发言吗？", (), (empty_record,))
        self.assertIn("2026-12-11 00:00:00.000", zero_recovery)
        self.assertIn("(北京时间)", zero_recovery)
        self.assertNotIn("resolved_interval_utc", zero_recovery)
        self.assertNotIn("only cite a UTC time range", zero_recovery)

        null_range_recent = StructuredMessageResult(
            query=RecentMessagesQuery(
                session_ids=("qq:100",),
                start_timestamp=empty_start,
                end_timestamp=empty_end,
                limit=20,
            ),
            strategy="recent",
            messages=(),
            total_hits=0,
            returned_count=0,
            coverage=Coverage("complete", "canonical_store"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(
                filters={"session_ids": ["qq:100"]},
                ordering="timestamp DESC",
                latency_ms=1.0,
                details={"resolved_time_range": None},
            ),
        )
        null_range_record = build_tool_result_record(
            run_id="run-empty-null-rtr",
            tool_call_id="run-empty-null-rtr/tool-call/1",
            tool_result_id="run-empty-null-rtr/tool-call/1/result",
            tool_name="get_recent_messages",
            envelope=ToolEnvelope("ok", null_range_recent, {}, None),
            scope=scope,
        )
        null_range_recovery = build_empty_output_recovery_prompt("11日凌晨零点到一点有人发言吗？", (), (null_range_record,))
        self.assertIn("2026-12-11 00:00:00.000", null_range_recovery)
        self.assertIn("2026-12-11 01:00:00.000", null_range_recovery)

    def test_abort_cancels_empty_output_recovery(self) -> None:
        from trivae.query.completion import CompletionResult
        from trivae.query.runtime.empty_recovery import CompletionAborted, recover_empty_final_output

        record, _scope = self._tool_result_with_reply_and_neighbor()

        async def run_abort_check() -> None:
            rec_started = asyncio.Event()
            abort_rec = asyncio.Event()

            async def blocking_rec(_prompt: str) -> CompletionResult:
                rec_started.set()
                await asyncio.sleep(10)
                return CompletionResult("ok", None)

            rec_task = asyncio.create_task(
                recover_empty_final_output(
                    query="test", prior_context=(), tool_results=(record,),
                    complete_fn=blocking_rec, usage=None, abort_event=abort_rec,
                )
            )
            await rec_started.wait()
            abort_rec.set()
            with self.assertRaises(CompletionAborted):
                await rec_task

        asyncio.run(run_abort_check())

    def test_empty_output_recovery_prompt_supports_zero_result_and_insufficient_evidence(self) -> None:
        from trivae.capabilities.contracts import ExecutionScope, ToolEnvelope
        from trivae.query.evidence import build_tool_result_record
        from trivae.query.runtime.empty_recovery import build_empty_output_recovery_prompt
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
        self.assertIn("Host-verified no_result eligibility: allowed", zero_prompt)
        self.assertIn("Markdown", zero_prompt)
        self.assertNotIn('"kind":"no_result"', zero_prompt)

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
        self.assertIn("Host-verified insufficient_evidence eligibility: allowed", inc_prompt)
        self.assertIn("Markdown", inc_prompt)
        self.assertNotIn('"kind":"insufficient_evidence"', inc_prompt)

    def test_round2_hardening_cancel_filtered_zero_and_provider_error_codes(self) -> None:
        from trivae.capabilities.contracts import ToolEnvelope
        from trivae.query.completion import CompletionObservation, CompletionProviderError
        from trivae.query.evidence import build_tool_result_record
        from trivae.query.runtime.empty_recovery import (
            await_with_abort_and_timeout,
            build_empty_output_recovery_prompt,
            recover_empty_final_output,
        )
        from trivae.retrieval.structured import Coverage, LexicalQuery, RetrievalMetadata, RetrievalResult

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

        record, scope = self._tool_result_with_reply_and_neighbor()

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

        observed_transports: list[dict[str, object]] = []
        with self.assertRaises(CompletionProviderError):
            asyncio.run(
                recover_empty_final_output(
                    query="测试", prior_context=(), tool_results=(record,),
                    complete_fn=fail_401, usage=None, abort_event=None,
                    transport_observer=lambda t: observed_transports.append(dict(t)),
                )
            )
        self.assertEqual(observed_transports, [{"status_code": 401, "error_code": "invalid_api_key"}])

    def test_round3_runtime_recovery_http_error_oversized_sql_and_zero_result_prompt(self) -> None:
        from trivae.capabilities.contracts import ToolEnvelope
        from trivae.query.completion import CompletionObservation, CompletionProviderError
        from trivae.query.evidence import build_tool_result_record
        from trivae.query.runtime.empty_recovery import build_empty_output_recovery_prompt
        from trivae.retrieval.sql import SQLQuery, SQLQueryResult
        from trivae.retrieval.structured import (
            Coverage,
            RecentMessagesQuery,
            RetrievalMetadata,
            StructuredMessageResult,
        )

        scope = ExecutionScope(allowed_session_ids=("chat-r3",))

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
            def _supports_provider_completion(self) -> bool:
                return True

            async def complete_recovery_text_with_observation(self, _prompt: str) -> CompletionResult:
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

        from trivae.config.settings import ModelSettings

        provider_settings = ModelSettings(
            api_key="sk-test",
            base_url="https://api.deepseek.com",
            provider="deepseek",
            model_name="deepseek-flash",
            max_turns=4,
        )
        provider_runtime = OpenAIAgentsRuntimeAdapter(registry, settings=provider_settings)
        self.assertTrue(provider_runtime._supports_provider_completion)
        asyncio.run(provider_runtime.aclose())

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
        rec_big_prompt = build_empty_output_recovery_prompt("查超长行", (), (r_big_sql,))
        self.assertNotIn("甲" * 1000, rec_big_prompt)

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
