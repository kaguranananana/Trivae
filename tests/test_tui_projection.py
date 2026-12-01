"""TuiProjectionEngine 的确定性事件投影测试。"""

from __future__ import annotations

import unittest
from typing import cast

from trivae.interfaces.tui.models import TuiProjectionEngine
from trivae.interfaces.tui.widgets import ProcessRow
from trivae.query.streaming import QueryStreamEvent


def _event(event_type: str, **kwargs: object) -> QueryStreamEvent:
    """构造最小合法 QueryStreamEvent；sequence 由调用方给定。"""

    return QueryStreamEvent(type=cast(object, event_type), sequence=next(_COUNTER), **kwargs)  # type: ignore[arg-type]


from itertools import count  # noqa: E402

_COUNTER = count(start=1)


class ProjectionThinkingTests(unittest.TestCase):
    """thinking 正文仅在有 public_summary 标记时进入 UI state。"""

    def test_public_summary_deltas_accumulate_and_complete_collapses(self) -> None:
        engine = TuiProjectionEngine(clock=lambda: 0.0)
        engine.begin_round("问题")
        changes = []
        changes.extend(engine.apply(_event("thinking.delta", content="alpha", thinking_visibility="public_summary")))
        changes.extend(engine.apply(_event("thinking.delta", content="beta", thinking_visibility="public_summary")))

        created = [change for change in changes if change.action == "block_created"]
        self.assertEqual(len(created), 1)
        assert created[0].block is not None
        self.assertIsNone(created[0].block.streaming_text)
        for change in changes[1:]:
            self.assertEqual(change.action, "block_updated")

        blocks = {block.block_id: block for block in engine.blocks_for_debug(1)}
        self.assertEqual(blocks["thinking:1"].streaming_text, "alphabeta")

        clock = {"now": 1.5}
        completed_engine = TuiProjectionEngine(clock=lambda: clock["now"])
        completed_engine.begin_round("问题")
        completed_engine.apply(_event("thinking.delta", content="x", thinking_visibility="public_summary"))
        clock["now"] = 2.8
        end_changes = completed_engine.apply(_event("thinking.completed"))
        self.assertEqual(end_changes[0].action, "block_updated")
        assert end_changes[0].block is not None
        self.assertEqual(end_changes[0].block.status, "completed")
        self.assertAlmostEqual(end_changes[0].block.duration_ms or 0.0, 1300.0)
        # 完成后默认折叠；正文保留在 block 内可展开查看。
        self.assertFalse(end_changes[0].block.expanded)
        self.assertIn("x", end_changes[0].block.streaming_text or "")

    def test_unmarked_reasoning_never_enters_ui_state(self) -> None:
        """无 public_summary 标记的私密 reasoning 不产生任何 UI。"""

        engine = TuiProjectionEngine(clock=lambda: 0.0)
        engine.begin_round("问题")
        changes = engine.apply(_event("thinking.delta", content="secret internal scratchpad"))
        self.assertEqual(changes, ())
        blocks = engine.blocks_for_debug(1)
        self.assertEqual(blocks, ())
        # 无 delta 时 completed 不凭空造行。
        self.assertEqual(engine.apply(_event("thinking.completed")), ())


class ProjectionToolIdentityTests(unittest.TestCase):
    """同 tool 多次调用的 identity 关联与乱序完成。"""

    def test_same_tool_name_two_calls_update_their_own_blocks(self) -> None:
        engine = TuiProjectionEngine(clock=lambda: 0.0)
        engine.begin_round("问题")
        engine.apply(_event("tool.started", tool_name="search_messages", tool_call_id="call-A"))
        engine.apply(_event("tool.started", tool_name="search_messages", tool_call_id="call-B"))

        engine.apply(
            _event(
                "tool.completed",
                tool_name="search_messages",
                tool_call_id="call-B",
                duration_ms=1700,
            )
        )
        updated_a = engine.apply(
            _event(
                "tool.completed",
                tool_name="search_messages",
                tool_call_id="call-A",
                duration_ms=900,
            )
        )

        round_blocks = engine.blocks_for_debug(1)
        by_id = {block.block_id: block for block in round_blocks}
        self.assertEqual(by_id["tool:call-B"].status, "completed")
        self.assertEqual(by_id["tool:call-B"].duration_ms, 1700)
        self.assertEqual(by_id["tool:call-A"].status, "completed")
        self.assertEqual(by_id["tool:call-A"].duration_ms, 900)
        self.assertEqual(updated_a[-1].block.block_id, "tool:call-A")

    def test_terminal_detail_before_start_merges_without_reopening_or_duplication(self) -> None:
        engine = TuiProjectionEngine(clock=lambda: 0.0)
        engine.begin_round("问题")
        engine.apply(
            _event(
                "tool.completed",
                tool_name="search_messages",
                tool_call_id="late-start",
                result_detail="content: 已有结果",
            )
        )
        engine.apply(
            _event(
                "tool.started",
                tool_name="search_messages",
                tool_call_id="late-start",
                arguments={"keyword": "补到参数"},
            )
        )

        tools = [block for block in engine.blocks_for_debug(1) if block.kind == "tool"]
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0].status, "completed")
        self.assertEqual(tools[0].arguments, {"keyword": "补到参数"})
        self.assertIn("已有结果", tools[0].result_detail or "")


class ProjectionAggregationTests(unittest.TestCase):
    """retrieval 聚合、route/plan 行为与 usage 合并。"""

    def test_orphan_retrieval_row_remains_interactive(self) -> None:
        """无法关联宿主的 retrieval 行必须保持可展开，不允许不可交互的死行。"""

        engine = TuiProjectionEngine(clock=lambda: 0.0)
        engine.begin_round("问题")
        engine.apply(
            _event(
                "retrieval.completed",
                result_summary={"candidate_count": 40, "returned_messages": 12},
                duration_ms=900,
            )
        )
        block = next(block for block in engine.blocks_for_debug(1) if block.kind == "retrieval")
        self.assertEqual(block.status, "completed")

        row = ProcessRow(block)
        self.assertTrue(row.expandable)
        self.assertIsNotNone(row.render().plain)

    def test_retrieval_parent_identity_never_merges_into_another_running_tool(self) -> None:
        """并行/乱序检索只按 parent operation 合并，且保留 truncated 等标志。"""

        engine = TuiProjectionEngine(clock=lambda: 0.0)
        engine.begin_round("问题")
        engine.apply(_event("tool.started", tool_name="search_messages", tool_call_id="call-A"))
        engine.apply(_event("tool.started", tool_name="semantic_search", tool_call_id="call-B"))
        engine.apply(
            _event(
                "retrieval.completed",
                tool_call_id="call-A",
                result_summary={"candidate_count": 7, "truncated": True},
            )
        )

        blocks = {block.block_id: block for block in engine.blocks_for_debug(1)}
        self.assertEqual(blocks["tool:call-A"].metrics.get("candidate_count"), 7)
        self.assertTrue(bool(blocks["tool:call-A"].metrics.get("truncated")))
        self.assertNotIn("candidate_count", blocks["tool:call-B"].metrics)

    def test_route_plan_and_usage_are_recorded_from_real_events_only(self) -> None:
        engine = TuiProjectionEngine(clock=lambda: 0.0)
        engine.begin_round("问题")
        engine.apply(_event("route.completed", route="planned_execution"))
        engine.apply(
            _event(
                "plan.completed",
                plan={
                    "steps": [
                        {"goal": "确定时间范围"},
                        {"goal": "搜索相关消息"},
                    ],
                    "success_criteria": "找到具体资源",
                },
            )
        )
        engine.apply(_event("usage.updated", usage={"input_tokens": 10}))
        engine.apply(_event("usage.updated", usage={"output_tokens": 20}))

        blocks = engine.blocks_for_debug(1)
        plan = next(block for block in blocks if block.kind == "plan")
        assert plan.result_summary is not None
        self.assertEqual(plan.title, "分析计划 · 2 步")
        self.assertFalse(plan.expanded)
        self.assertEqual(plan.result_summary["success_criteria"], "找到具体资源")

    def test_plan_failed_creates_auto_expanded_error_row(self) -> None:
        engine = TuiProjectionEngine(clock=lambda: 0.0)
        engine.begin_round("问题")
        changes = engine.apply(
            _event("plan.failed", error_code="PLANNER_PARSE_FAILED", error_message="bad json")
        )
        created = next(change for change in changes if change.block is not None and change.block.kind == "error")
        assert created.block is not None
        self.assertEqual(created.block.kind, "error")
        self.assertTrue(created.block.expanded)


class ProjectionFoldingTests(unittest.TestCase):
    """两阶段聚合与手动展开持久化。"""

    def _run_started_with_tools(self, engine: TuiProjectionEngine) -> None:
        engine.apply(_event("thinking.delta", content="a", thinking_visibility="public_summary"))
        engine.apply(_event("thinking.completed"))
        engine.apply(_event("tool.started", tool_name="search_messages", tool_call_id="t1"))
        engine.apply(_event("tool.completed", tool_name="search_messages", tool_call_id="t1", duration_ms=800))
        engine.apply(_event("answer.delta", content="回答"))

    def test_completed_round_collapses_process_blocks_but_keeps_answer_outside(self) -> None:
        engine = TuiProjectionEngine(clock=lambda: 0.0)
        engine.begin_round("问题")
        self._run_started_with_tools(engine)
        engine.apply(_event("query.completed"))
        change = engine.drain_pending_collapse()
        assert change is not None and change.group is not None

        self.assertEqual(change.group.step_count, 2)
        self.assertFalse(change.group.default_expanded)
        kinds = {block.kind for block in change.group.blocks}
        self.assertEqual(kinds, {"thinking", "tool"})
        remaining = [block for block in engine.blocks_for_debug(1)]
        self.assertEqual([block.kind for block in remaining], ["answer"])

    def test_thinking_manual_collapsed_and_expanded_values_both_survive_completion(self) -> None:
        engine = TuiProjectionEngine(clock=lambda: 0.0)
        engine.begin_round("问题")
        engine.apply(_event("thinking.started"))
        engine.apply(_event("thinking.delta", content="摘要", thinking_visibility="public_summary"))
        engine.set_manual_expanded(1, "thinking:1", False)
        engine.apply(_event("thinking.completed"))
        first = engine.blocks_for_debug(1)[0]
        self.assertFalse(first.expanded)

        engine.apply(_event("thinking.started"))
        engine.apply(_event("thinking.delta", content="第二段", thinking_visibility="public_summary"))
        engine.set_manual_expanded(1, "thinking:2", True)
        engine.apply(_event("thinking.completed"))
        second = engine.blocks_for_debug(1)[1]
        self.assertTrue(second.expanded)

        engine.apply(_event("tool.started", tool_name="semantic_search", tool_call_id="t2"))
        self.assertIsNotNone(engine.set_manual_expanded(1, "tool:t2", True))
        engine.apply(_event("tool.completed", tool_name="semantic_search", tool_call_id="t2", duration_ms=200))
        tool = next(block for block in engine.blocks_for_debug(1) if block.block_id == "tool:t2")
        self.assertTrue(tool.manually_expanded)
        self.assertTrue(tool.expanded)

    def test_failed_terminal_round_defaults_group_to_expanded(self) -> None:
        engine = TuiProjectionEngine(clock=lambda: 0.0)
        engine.begin_round("问题")
        self._run_started_with_tools(engine)
        engine.apply(
            _event("query.failed", error_code="PROVIDER.STREAM_FAILED", error_message="stream stopped")
        )
        change = engine.drain_pending_collapse()
        assert change is not None and change.group is not None
        self.assertTrue(change.group.default_expanded)


class ProjectionTerminalTests(unittest.TestCase):
    """controller 级失败/中断收尾与轮外事件忽略。"""

    def test_finalize_interrupted_adds_error_row_and_ignores_late_events(self) -> None:
        engine = TuiProjectionEngine(clock=lambda: 0.0)
        engine.begin_round("问题")
        engine.apply(_event("tool.started", tool_name="find_members", tool_call_id="t9"))
        changes = engine.finalize_interrupted(1)
        created = next(change for change in changes if change.block is not None and change.block.kind == "error")
        assert created.block is not None
        self.assertEqual(created.block.kind, "error")
        self.assertTrue(created.block.expanded)

        late = engine.apply(_event("answer.delta", content="too late"))
        self.assertEqual(late, ())
        # 中断轮同样会折叠，但默认展开便于用户检查中断现场。
        collapse = engine.drain_pending_collapse()
        assert collapse is not None and collapse.group is not None
        self.assertTrue(collapse.group.default_expanded)
        self.assertFalse(any(block.status == "running" for block in collapse.group.blocks))

    def test_finalize_failed_outside_active_round_is_ignored(self) -> None:
        engine = TuiProjectionEngine(clock=lambda: 0.0)
        self.assertEqual(
            engine.finalize_failed(99, error_code="X", message="boom"),
            (),
        )


class ExportTranscriptTests(unittest.TestCase):
    """/export 的纯文本投影。"""

    def test_transcript_contains_round_query_blocks_and_answer(self) -> None:
        engine = TuiProjectionEngine(clock=lambda: 0.0)
        self.assertFalse(engine.export_transcript().strip())
        engine.begin_round("找 GitHub 推荐")
        engine.apply(_event("thinking.delta", content="需要确定时间范围", thinking_visibility="public_summary"))
        engine.apply(_event("thinking.completed"))
        engine.apply(
            _event(
                "tool.started",
                tool_name="search_messages",
                tool_call_id="c1",
                arguments={"keywords": ["github"], "limit": 100},
            )
        )
        engine.apply(_event("retrieval.completed", result_summary={"candidate_count": 128}))
        engine.apply(_event("tool.completed", tool_name="search_messages", tool_call_id="c1", duration_ms=1700))
        finalized = engine.apply(_event("answer.completed", content="答案正文第一行\n第二行"))
        assert finalized[0].block is not None
        self.assertEqual(finalized[0].action, "answer_finalized")
        self.assertTrue(finalized[0].block.expanded)
        engine.apply(_event("query.completed"))
        engine.drain_pending_collapse()

        payload = engine.export_transcript()
        self.assertIn("You > 找 GitHub 推荐", payload)
        self.assertIn("✓ 已思考", payload)
        self.assertIn("需要确定时间范围", payload)
        self.assertIn("✓ 1. 搜索消息 · 1.7s", payload)
        self.assertIn("keywords: ['github']", payload)
        self.assertIn("答案正文第一行", payload)
        self.assertIn("第二行", payload)
