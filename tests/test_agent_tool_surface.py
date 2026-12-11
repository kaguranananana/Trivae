from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call

from trivae.bootstrap.application import create_application
from trivae.capabilities import CapabilityRegistry, ExecutionScope
from trivae.capabilities.contracts import ToolEnvelope
from trivae.observability.collector import TraceCollector
from trivae.observability.projection import project_trace
from trivae.query.contracts import QueryRequest
from trivae.query.runtime.contracts import AgentRunRequest
from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter


class _RecordingTool:
    """测试两个独立 retrieval Tool 是否共享同一个 Runtime 调用链。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[tuple[object, ExecutionScope]] = []

    def invoke(self, request: object, scope: ExecutionScope) -> ToolEnvelope:
        # Tool 只返回最小 envelope；测试重点是名称、顺序、scope 和 Tool Result identity。
        self.calls.append((request, scope))
        return ToolEnvelope(status="ok", data=None, meta={"truncated": False}, error=None)


class AgentToolSurfaceTests(unittest.TestCase):
    """验证 Stage A 的默认 surface、selection guidance 和同一 Runtime 的多 Tool 行为。"""

    def test_query_default_exposes_dual_retrieval_and_legacy_is_explicit(self) -> None:
        scope = ExecutionScope(max_results=5)
        request = QueryRequest("谁提到过 sqlite-vec？", scope)
        self.assertEqual(
            request.available_capabilities,
            (
                "lexical_search",
                "hybrid_search",
                "get_recent_messages",
                "get_message_context",
                "find_members",
                "get_schema",
                "execute_sql",
            ),
        )
        # semantic_search 仍可通过显式请求开启（供评测消融或 CLI 使用），只是默认不与 hybrid_search 重叠暴露。
        explicit_semantic = QueryRequest(
            "explicit semantic caller",
            scope,
            available_capabilities=("semantic_search", "get_message_context"),
        )
        self.assertEqual(explicit_semantic.available_capabilities, ("semantic_search", "get_message_context"))

        legacy = QueryRequest(
            "legacy caller",
            scope,
            available_capabilities=("search_messages",),
        )
        self.assertEqual(legacy.available_capabilities, ("search_messages",))

    def test_recent_time_range_schema_exposes_relative_contract(self) -> None:
        """真实空日调用曾误传absolute对象；SDK必须公开Capability已有的相对时间结构。"""

        registry = CapabilityRegistry()
        recent = _RecordingTool("get_recent_messages")
        registry.register(recent)
        relative = {"kind": "relative", "amount": 2, "unit": "day", "anchor": "archive_latest"}
        model = ScriptedModel([
            ModelStep(output=[function_call("get_recent_messages", {
                "time_range": {"kind": "absolute", "start": "2025-08-23", "end": "2025-08-24"},
            }, call_id="invalid")]),
            ModelStep(output=[function_call("get_recent_messages", {"time_range": relative, "limit": 20},
                                           call_id="recent")]),
            ModelStep(output=[assistant_message("已读取时间窗。")]),
        ])
        runtime = OpenAIAgentsRuntimeAdapter(registry, model=model)
        request = AgentRunRequest("最近两天聊了什么", ExecutionScope(),
                                  available_capabilities=("get_recent_messages",))
        agent = runtime._build_agent(request, runtime._build_context(request), object())
        schema = agent.tools[0].params_json_schema
        # 引用业务已有的数据类型，避免工具说明只写relative、JSON结构却允许任意kind。
        time_schema = next(part for part in schema["properties"]["time_range"]["anyOf"]
                           if part.get("type") == "object")
        self.assertEqual(time_schema["properties"]["kind"]["const"], "relative")
        self.assertEqual(time_schema["properties"]["anchor"]["const"], "archive_latest")
        self.assertEqual(set(time_schema["required"]), {"kind", "amount", "unit", "anchor"})
        # 实际SDK转换后仍复用原Capability输入，不新增absolute对象兼容解析。
        result = asyncio.run(runtime.run(request))
        self.assertEqual(result.termination, "completed")
        # 非法对象仍显式记录INVALID_ARGUMENT，Schema修复不能偷偷兼容或清除错误历史。
        self.assertEqual(result.tool_calls[0].error_code, "INVALID_ARGUMENT")
        self.assertIsNone(result.tool_calls[1].error_code)
        self.assertEqual(len(recent.calls), 1)
        self.assertEqual(recent.calls[0][0].time_range.to_dict(), relative)

    def test_trace_keeps_selected_tools_and_explicit_semantic_failure(self) -> None:
        """真实 Capability registry 的 Trace 能区分两次选择和 semantic unavailable。"""

        with tempfile.TemporaryDirectory() as directory:
            application = create_application(Path(directory) / "trace.sqlite3")
            try:
                # 测试只关注 semantic unavailable；lexical 的 derived index 前置条件显式建立。
                application.rebuild_lexical_index()
                collector = TraceCollector(
                    application._trace_store,
                    trace_id="trace-stage-a",
                    request_id="request-stage-a",
                )
                model = ScriptedModel(
                    [
                        ModelStep(
                            output=[
                                function_call(
                                    "lexical_search",
                                    {"keyword": "sqlite-vec", "limit": 2},
                                    call_id="lexical-call",
                                )
                            ]
                        ),
                        ModelStep(
                            output=[
                                function_call(
                                    "semantic_search",
                                    {"query": "讨论 Agent 框架过重", "limit": 2},
                                    call_id="semantic-call",
                                )
                            ]
                        ),
                        ModelStep(output=[assistant_message("没有可用的语义索引证据")]),
                    ]
                )
                runtime = OpenAIAgentsRuntimeAdapter(
                    application.capability_registry,
                    model=model,
                    max_turns=4,
                )
                result = asyncio.run(
                    runtime.run(
                        AgentRunRequest(
                            "先查术语，再调查语义讨论",
                            ExecutionScope(max_results=2),
                            available_capabilities=("lexical_search", "semantic_search"),
                            trace_context=collector.operation_context("query"),
                        )
                    )
                )
                projection = project_trace(application._trace_store.read_trace("trace-stage-a"))
            finally:
                application.close()

        tool_events = [item for item in projection.timeline if item.stage == "tool"]
        started = [item for item in tool_events if item.operation == "tool.call.started"]
        completed = [item for item in tool_events if item.operation == "tool.call.completed"]
        failed = [item for item in tool_events if item.operation == "tool.call.failed"]
        self.assertEqual(result.termination, "completed")
        self.assertEqual([item.payload["tool_name"] for item in started], ["lexical_search", "semantic_search"])
        self.assertEqual([item.payload["tool_name"] for item in completed], ["lexical_search"])
        self.assertEqual([item.payload["tool_name"] for item in failed], ["semantic_search"])
        self.assertEqual(failed[0].payload["error_code"], "SEMANTIC_INDEX_NOT_READY")


if __name__ == "__main__":
    unittest.main()
