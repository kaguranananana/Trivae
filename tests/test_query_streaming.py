from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from trivae.bootstrap.application import create_application
from trivae.capabilities import ExecutionScope
from trivae.observability.collector import TraceCollector
from trivae.observability.contracts import FailureInfo, NormalizedQueryEvent, TracePhase, TraceStage
from trivae.query.contracts import QueryRequest
from trivae.query.runtime.contracts import RuntimeEvent, RuntimeResult
from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter
from trivae.query.streaming import (
    QueryStreamAdapter,
    QueryStreamEvent,
)


class _StreamingAnswerRuntime:
    """输出真实 RuntimeEvent 顺序，验证 Application 不逐 token 提交 Conversation。"""

    _artifact = "### 第一节\n\n第一段\n\n### 第二节\n\n第二段"

    async def stream(self, request):
        """把原生 Markdown 回答切成多个 provider delta，并只返回一个 terminal result。"""

        yield RuntimeEvent("run_started", "test", "stream-model", 1, run_id="stream-run")
        yield RuntimeEvent("turn_started", "test", "stream-model", 2, run_id="stream-run")
        yield RuntimeEvent("thinking_delta", "test", "stream-model", 3, text="检索证据", run_id="stream-run")
        yield RuntimeEvent("thinking_completed", "test", "stream-model", 4, run_id="stream-run")
        for sequence, chunk in enumerate(
            (self._artifact[:8], self._artifact[8:16], self._artifact[16:]),
            start=5,
        ):
            yield RuntimeEvent(
                "content_delta",
                "test",
                "stream-model",
                sequence,
                text=chunk,
                run_id="stream-run",
            )
        result = RuntimeResult(
            final_answer=self._artifact,
            provider="test",
            model="stream-model",
            termination="completed",
            tool_calls=(),
            run_id="stream-run",
        )
        yield RuntimeEvent("completed", "test", "stream-model", 8, result=result, run_id="stream-run")

    async def run(self, request):
        """非 streaming caller 仍可按同一 Runtime contract 完整消费 terminal。"""

        terminal = None
        async for event in self.stream(request):
            if event.result is not None:
                terminal = event.result
        if terminal is None:
            raise RuntimeError("test runtime ended without terminal result")
        return terminal


class _LongRunOnlyRuntime:
    """不产生 delta 的 runtime，用于验证 normal Trace 截断不污染 authoritative live answer。"""

    answer = "长答案" * 240

    async def run(self, request):
        """返回 Finalizer 可接受的 plain text，正文长度显著超过 normal capture 上限。"""

        return RuntimeResult(
            final_answer=self.answer,
            provider="test",
            model="run-only-model",
            termination="completed",
            tool_calls=(),
            run_id="long-run",
        )


class _SafeFailedRuntime:
    """返回 Runtime-owned 安全错误文案，验证 terminal live event 不丢失信息。"""

    async def run(self, request):
        """错误正文已经过 Runtime adapter 边界归一化，不包含 provider exception body。"""

        from trivae.query.runtime.contracts import RuntimeErrorInfo

        return RuntimeResult(
            final_answer=None,
            provider="test",
            model="failed-model",
            termination="failed",
            tool_calls=(),
            error=RuntimeErrorInfo(
                code="SAFE_RUNTIME_FAILURE",
                message="agent runtime execution failed",
            ),
            run_id="failed-run",
        )


class _BrokenTraceStore:
    """只模拟持久化失败，证明 live observer 不依赖 SQLite polling。"""

    def create_trace(self, trace_id, request_id, profile, started_at):
        raise OSError("create unavailable")

    def append_event(self, event):
        raise OSError("append unavailable")

    def mark_terminal(self, trace_id, terminal_outcome, terminal_at):
        raise OSError("terminal unavailable")

    def read_trace(self, trace_id):
        raise OSError("read unavailable")


def _normalized_event(
    sequence: int,
    operation: str,
    *,
    stage: TraceStage,
    phase: TracePhase,
    payload: dict[str, object],
    operation_id: str | None = None,
    parent_operation_id: str | None = None,
    failure: FailureInfo | None = None,
) -> NormalizedQueryEvent:
    """构造固定 normalized fact，测试 Query adapter 不依赖 Store replay。"""

    return NormalizedQueryEvent(
        schema_version=1,
        event_id=f"event-{sequence}",
        trace_id="trace-stream",
        request_id="request-stream",
        sequence=sequence,
        occurred_at="2026-08-23T00:00:00.000+00:00",
        observed_at="2026-08-23T00:00:00.000+00:00",
        stage=stage,
        operation=operation,
        phase=phase,
        operation_id=operation_id or operation,
        parent_operation_id=parent_operation_id,
        outcome="error" if failure is not None else "ok",
        duration_ms=12.5,
        payload=payload,
        failure=failure,
    )


class ProviderDeltaNormalizationTests(unittest.TestCase):
    """SDK public reasoning/content delta 在 Runtime adapter 边界完成归一化。"""

    def _event(self, event_type: str, delta: object = None) -> object:
        return SimpleNamespace(data=SimpleNamespace(type=event_type, delta=delta))

    def test_reasoning_and_answer_delta_use_provider_neutral_kinds(self) -> None:
        summary = OpenAIAgentsRuntimeAdapter._stream_delta(
            self._event("response.reasoning_summary_text.delta", "分析问题")
        )
        reasoning = OpenAIAgentsRuntimeAdapter._stream_delta(self._event("response.reasoning_text.delta", "继续分析"))
        answer = OpenAIAgentsRuntimeAdapter._stream_delta(
            self._event("response.output_text.delta", '{"content_blocks"')
        )

        # 2026-08-27 Web UI reasoning visibility contract：provider/SDK 实际下发的
        # reasoning text 属于合法可获得内容，按 provider_reasoning 透传（不再丢弃）。
        self.assertEqual(summary, ("thinking_summary", "分析问题"))
        self.assertEqual(reasoning, ("reasoning_text", "继续分析"))
        self.assertEqual(answer, ("content", '{"content_blocks"'))
        self.assertIsNone(OpenAIAgentsRuntimeAdapter._stream_delta(self._event("response.created")))
        self.assertIsNone(
            OpenAIAgentsRuntimeAdapter._stream_delta(self._event("response.reasoning_summary_text.delta", ""))
        )
        self.assertTrue(
            OpenAIAgentsRuntimeAdapter._is_thinking_done(self._event("response.reasoning_summary_text.done"))
        )


class MarkdownAnswerStreamingTests(unittest.TestCase):
    """原生 Markdown 流式透传：跨任意分片保留内容、修剪首尾空白，且含花括号/引号不崩溃。"""

    def _stream(self, raw: str, *, chunk_width: int = 7, provisional: bool = False) -> str:
        events: list[QueryStreamEvent] = []
        adapter = QueryStreamAdapter(events.append, provisional_answer_streaming=provisional)
        adapter.handle_runtime_event(RuntimeEvent("turn_started", "test", "model", 1))
        seq = 2
        for offset in range(0, len(raw), chunk_width):
            adapter.handle_runtime_event(
                RuntimeEvent("content_delta", "test", "model", seq, text=raw[offset : offset + chunk_width])
            )
            seq += 1
        adapter.handle_runtime_event(RuntimeEvent("turn_completed", "test", "model", seq))
        return "".join(ev.content or "" for ev in events if ev.type == "answer.delta")

    def test_markdown_with_quotes_braces_and_unicode_streams_verbatim(self) -> None:
        raw = '  ### 主题\n\n群友说"可以直接用 {"kind": "relative"}" 🚀\n\n- 要点 [m1-1]  \n'
        expected = raw.strip()
        for width in (1, 3, 7, len(raw)):
            for provisional in (False, True):
                self.assertEqual(
                    self._stream(raw, chunk_width=width, provisional=provisional),
                    expected,
                    msg=f"width={width} provisional={provisional}",
                )

    def test_unclosed_braces_never_fail_streaming(self) -> None:
        # 复现云端 trace-6d25 故障触发条件：未闭合大括号文本绝不会在流式阶段抛出异常杀死主链路。
        raw = '{"claims":[{"text":"未闭合{"nested":[1,2'
        self.assertEqual(self._stream(raw, chunk_width=5, provisional=True), raw)


class QueryStreamProjectionTests(unittest.TestCase):
    """Runtime 与 normalized 两个真实来源共享一个 live sequence。"""

    def test_multi_tool_projection_preserves_source_order_and_real_stats(self) -> None:
        events: list[QueryStreamEvent] = []
        adapter = QueryStreamAdapter(events.append, trace_id="trace-stream")
        facts = (
            _normalized_event(
                1,
                "query.received",
                stage="query",
                phase="started",
                payload={"query": "investigate"},
            ),
            _normalized_event(
                2,
                "tool.call.started",
                stage="tool",
                phase="started",
                operation_id="tool:a",
                payload={"tool_name": "tool_a", "request": {"keyword": "alpha"}},
            ),
            _normalized_event(
                3,
                "retrieval.search.completed",
                stage="retrieval",
                phase="completed",
                parent_operation_id="tool:a",
                payload={
                    "candidate_count": 2,
                    "total_hits": 3,
                    "returned_messages": 5,
                    "context_expansion": {"expanded_count": 5},
                    "partial": False,
                    "truncated": False,
                },
            ),
            _normalized_event(
                4,
                "tool.call.completed",
                stage="tool",
                phase="completed",
                operation_id="tool:a",
                payload={"tool_name": "tool_a", "status": "ok"},
            ),
            _normalized_event(
                5,
                "tool.call.started",
                stage="tool",
                phase="started",
                operation_id="tool:b",
                payload={"tool_name": "tool_b", "request": {"keyword": "beta"}},
            ),
            _normalized_event(
                6,
                "tool.call.failed",
                stage="tool",
                phase="failed",
                operation_id="tool:b",
                payload={"tool_name": "tool_b", "error_code": "TOOL_FAILED"},
                failure=FailureInfo(
                    error_code="TOOL_FAILED",
                    origin_stage="tool",
                    observed_stage="tool",
                    category="tool",
                    handling="returned_to_agent",
                ),
            ),
        )
        for fact in facts:
            adapter.handle_normalized_event(fact)
        adapter.handle_runtime_event(RuntimeEvent("thinking_delta", "test", "model", 7, text="综合证据"))

        self.assertEqual(
            [event.type for event in events],
            [
                "query.started",
                "tool.started",
                "retrieval.completed",
                "tool.completed",
                "tool.started",
                "tool.failed",
                "thinking.started",
                "thinking.delta",
            ],
        )
        self.assertEqual([event.sequence for event in events], list(range(1, 9)))
        self.assertEqual(events[2].result_summary["expanded_count"], 5)
        self.assertEqual(events[5].error_code, "TOOL_FAILED")
        self.assertEqual(events[7].thinking_visibility, "public_summary")

    def test_turn_tool_boundaries_form_distinct_thinking_segments(self) -> None:
        """多 Tool 回合必须保留三个独立 Thinking 生命周期，不能回写第一段。"""

        events: list[QueryStreamEvent] = []
        adapter = QueryStreamAdapter(events.append)
        for turn, tool_id in ((1, "tool:a"), (2, "tool:b")):
            adapter.handle_runtime_event(RuntimeEvent("turn_started", "test", "model", turn * 10))
            adapter.handle_runtime_event(
                RuntimeEvent("thinking_delta", "test", "model", turn * 10 + 1, text=f"分析{turn}")
            )
            adapter.handle_normalized_event(
                _normalized_event(
                    turn * 10 + 2,
                    "tool.call.started",
                    stage="tool",
                    phase="started",
                    operation_id=tool_id,
                    payload={"tool_name": f"tool_{turn}"},
                )
            )
            adapter.handle_normalized_event(
                _normalized_event(
                    turn * 10 + 3,
                    "tool.call.completed",
                    stage="tool",
                    phase="completed",
                    operation_id=tool_id,
                    payload={"tool_name": f"tool_{turn}", "status": "ok"},
                )
            )
        adapter.handle_runtime_event(RuntimeEvent("turn_started", "test", "model", 30))
        adapter.handle_runtime_event(RuntimeEvent("thinking_delta", "test", "model", 31, text="综合"))
        adapter.handle_runtime_event(RuntimeEvent("content_delta", "test", "model", 32, text="最终答案"))
        adapter.handle_runtime_event(RuntimeEvent("turn_completed", "test", "model", 33))

        lifecycle = [event.type for event in events]
        self.assertEqual(lifecycle.count("thinking.started"), 3)
        self.assertEqual(lifecycle.count("thinking.completed"), 3)
        engine_order = [event.type for event in events if event.type in {"thinking.started", "tool.started", "answer.delta"}]
        self.assertEqual(
            engine_order,
            ["thinking.started", "tool.started", "thinking.started", "tool.started", "thinking.started", "answer.delta"],
        )

    def test_trace_store_failure_still_notifies_same_normalized_event(self) -> None:
        observed: list[NormalizedQueryEvent] = []
        with self.assertLogs("trivae.observability.collector", level="ERROR"):
            collector = TraceCollector(
                _BrokenTraceStore(),
                trace_id="trace-broken",
                request_id="request-broken",
                event_observer=observed.append,
            )
            emitted = collector.emit(
                stage="query",
                operation="query.received",
                phase="started",
                operation_id="query",
                payload={"query": "visible live"},
            )

        self.assertIsNotNone(emitted)
        self.assertEqual(observed, [emitted])
        self.assertTrue(collector.is_degraded)

    def test_application_streaming_keeps_one_complete_conversation_and_ephemeral_deltas(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(
                Path(directory) / "streaming.sqlite3",
                agent_runtime=_StreamingAnswerRuntime(),
            )
            events: list[QueryStreamEvent] = []
            result = asyncio.run(
                application.query(
                    QueryRequest("stream this", ExecutionScope()),
                    on_event=events.append,
                )
            )

            self.assertTrue(result.is_successful)
            answer_deltas = "".join(event.content or "" for event in events if event.type == "answer.delta")
            self.assertEqual(answer_deltas, "### 第一节\n\n第一段\n\n### 第二节\n\n第二段")
            completed = [event for event in events if event.type == "answer.completed"]
            self.assertEqual(len(completed), 1)
            self.assertEqual(completed[0].content, result.final_answer)

            conversation = application.read_conversation(result.conversation_id)
            assistant_messages = [message for message in conversation.messages if message.role == "assistant"]
            self.assertEqual(len(assistant_messages), 1)
            self.assertEqual(assistant_messages[0].content, result.final_answer)

            trace = application.read_trace(result.trace_id)
            operations = [event.operation for event in trace.timeline]
            self.assertNotIn("runtime.content_delta", operations)
            self.assertNotIn("runtime.thinking_delta", operations)
            self.assertIn("answer.finalization.completed", operations)
            self.assertIn("answer.commit.completed", operations)
            application.close()

    def test_tool_turn_provisional_text_is_not_projected_as_answer(self) -> None:
        """Tool 前的模型说明不冒充答案，只有无 Tool 的最终 turn 才进入 live answer。"""

        events: list[QueryStreamEvent] = []
        adapter = QueryStreamAdapter(events.append)
        adapter.handle_runtime_event(RuntimeEvent("turn_started", "test", "model", 1))
        adapter.handle_runtime_event(
            RuntimeEvent(
                "content_delta",
                "test",
                "model",
                2,
                text="先查一下",
            )
        )
        adapter.handle_runtime_event(RuntimeEvent("tool_started", "test", "model", 3))
        adapter.handle_runtime_event(RuntimeEvent("turn_completed", "test", "model", 4))

        adapter.handle_runtime_event(RuntimeEvent("turn_started", "test", "model", 5))
        adapter.handle_runtime_event(
            RuntimeEvent(
                "content_delta",
                "test",
                "model",
                6,
                text="正式答案",
            )
        )
        self.assertEqual([event.type for event in events if event.type == "answer.delta"], [])
        adapter.handle_runtime_event(RuntimeEvent("turn_completed", "test", "model", 7))

        deltas = [event for event in events if event.type == "answer.delta"]
        self.assertEqual([event.content for event in deltas], ["正式答案"])
        self.assertFalse(deltas[0].provisional)

    def test_run_only_authoritative_answer_is_not_truncated_by_normal_trace_capture(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(
                Path(directory) / "long-answer.sqlite3",
                agent_runtime=_LongRunOnlyRuntime(),
            )
            events: list[QueryStreamEvent] = []
            result = asyncio.run(
                application.query(
                    QueryRequest("long answer", ExecutionScope(), trace_profile="normal"),
                    on_event=events.append,
                )
            )

            answer_completed = next(event for event in events if event.type == "answer.completed")
            self.assertEqual(answer_completed.content, _LongRunOnlyRuntime.answer)
            persisted_answer = next(
                event
                for event in application.read_trace(result.trace_id).timeline
                if event.operation == "answer.finalization.completed"
            )
            self.assertLess(len(persisted_answer.payload["answer_text"]), len(_LongRunOnlyRuntime.answer))
            application.close()

    def test_query_failure_event_keeps_runtime_safe_message(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(
                Path(directory) / "failed-answer.sqlite3",
                agent_runtime=_SafeFailedRuntime(),
            )
            events: list[QueryStreamEvent] = []
            result = asyncio.run(
                application.query(
                    QueryRequest("fail safely", ExecutionScope()),
                    on_event=events.append,
                )
            )

            self.assertFalse(result.is_successful)
            failed = next(event for event in events if event.type == "query.failed")
            self.assertEqual(failed.error_code, "SAFE_RUNTIME_FAILURE")
            self.assertEqual(failed.error_message, "agent runtime execution failed")
            projection = application.read_trace(result.trace_id)
            self.assertEqual(projection.terminal_status, "failed")
            self.assertTrue(any(item.failure.error_code == "SAFE_RUNTIME_FAILURE" for item in projection.failures))
            self.assertEqual(len(application.read_conversation(result.conversation_id).messages), 0)
            application.close()


if __name__ == "__main__":
    unittest.main()
