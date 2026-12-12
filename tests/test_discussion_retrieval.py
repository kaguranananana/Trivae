"""通过真实 SDK 参数、临时 FTS 库与投影检查讨论上下文。"""

import asyncio
import json
from datetime import datetime
from unittest.mock import patch

import pytest
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext

from tests.test_forward_retrieval import make_forward_message
from tests.test_ingestion import make_message, write_export
from tests.test_tool_result_budget import _dynamic_settings
from trivae.bootstrap.application import create_application
from trivae.capabilities.contracts import BEIJING_TIMEZONE, ExecutionScope
from trivae.query.evidence.recovery import finalize_answer_gracefully
from trivae.query.runtime.contracts import AgentRunRequest, RuntimeContext
from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter
from trivae.query.runtime.openai_tools import (
    GetRecentMessagesSDKToolAdapter,
    HybridSearchSDKToolAdapter,
    LexicalSearchSDKToolAdapter,
)
from trivae.query.streaming import project_tool_result_structure
from trivae.retrieval.semantic.contracts import SemanticIndexUnavailable

MIDNIGHT = 1_797_004_800_000
NOW = datetime(2026, 12, 12, 16, 7, tzinfo=BEIJING_TIMEZONE)
ADAPTERS = {
    "lexical_search": LexicalSearchSDKToolAdapter,
    "hybrid_search": HybridSearchSDKToolAdapter,
    "get_recent_messages": GetRecentMessagesSDKToolAdapter,
}


@pytest.fixture
def indexed_chat(tmp_path):
    app = create_application(tmp_path / "discussion.sqlite3")

    def build(items, *, other=()):
        raw = tmp_path / "raw"
        raw.mkdir()
        write_export(raw, "test(100).json", items, chat_name="demo", peer_uid=None, version="5.5.64")
        if other:
            write_export(raw, "test(200).json", other, chat_name="other", peer_uid=None, version="5.5.64")
        app.import_directory(raw)
        app.rebuild_lexical_index()
        return app.capability_registry

    try:
        yield build
    finally:
        app.close()


@pytest.fixture
def discussion(indexed_chat):
    items = [make_message("old", 0, MIDNIGHT - 1, "Alpha 旧消息")]
    items.extend(make_message(f"hit-{i}", i, MIDNIGHT + i * 1000, "Alpha", sender_uid=f"u{i}") for i in range(1, 30))
    items.extend(
        [
            make_message("anchor", 30, MIDNIGHT + 30000, "Alpha 说话还是不够自然"),
            make_message("interrupt", 31, MIDNIGHT + 31000, "别人的插话", sender_uid="other"),
            make_message("qualifier", 32, MIDNIGHT + 34000, "但比之前好多了"),
            make_message("reply", 33, MIDNIGHT + 35000, "回复另一件事", reply_to="interrupt"),
            make_message("late", 34, MIDNIGHT + 180000, "过了很久"),
            make_message("future", 35, int(NOW.timestamp() * 1000) + 1, "Alpha 未来消息"),
        ]
    )
    return indexed_chat(items, other=[make_message("other", 1, MIDNIGHT + 33000, "另一群")])


def invoke(registry, name, args, *, scope=None, context_window_limit=None):
    ctx = RuntimeContext(
        scope=scope or ExecutionScope(),
        capability_registry=registry,
        available_capabilities=(name,),
        context_window_limit=context_window_limit,
        run_id="test",
        query_time=NOW,
    )
    ctx.allocate_tool_call_id("search")
    tool = ADAPTERS[name](registry).as_sdk_tool(trusted_max_results=ctx.scope.max_results)
    wrapper = ToolContext(context=ctx, tool_name=name, tool_call_id="search", tool_arguments=json.dumps(args))
    return asyncio.run(tool.on_invoke_tool(wrapper, wrapper.tool_arguments)), ctx


@pytest.mark.parametrize("name", ["lexical_search", "hybrid_search"])
def test_calendar_discussion_preserves_late_hit_and_qualifier(discussion, name):
    args = {"keyword": "Alpha", "calendar": "today", "limit": 30, "discussion": True, "context_after": 2}
    if name == "hybrid_search":
        args["query"] = "Alpha 的体验如何"
    with patch(
        "trivae.retrieval.semantic.retrieval.SemanticRetrieval.search", side_effect=SemanticIndexUnavailable("offline")
    ):
        payload, ctx = invoke(discussion, name, args)
    record = ctx.tool_results[0]
    assert record.query_scope_snapshot["start_timestamp"] == MIDNIGHT
    assert record.query_scope_snapshot["end_timestamp"] == int(NOW.timestamp() * 1000) + 1
    assert payload["data"]["resolved_time_range"]["resolved_start_time"].startswith("2026-12-12 00:00")
    assert payload["data"]["returned_hits"] == 30
    assert payload["data"]["shown_messages"] == 32
    projection = project_tool_result_structure(record)["result"]
    assert projection["resolved_time_range"]["resolved_start_timestamp"] == MIDNIGHT
    items = record.message_items
    assert len([item for item in items if item.is_hit]) == 30
    assert items[29].message.source_message_id == "anchor"
    assert [m.message.source_message_id for m in items if not m.is_hit] == ["interrupt", "qualifier"]
    assert "[m1-32]" in payload["data"]["transcript"] and "但比之前好多了" in payload["data"]["transcript"]
    final = finalize_answer_gracefully(
        "有人觉得说话还不自然，但有进步 [m1-30, m1-32]。", run_id=ctx.run_id, tool_results=(record,), scope=ctx.scope
    )
    assert final.diagnostics.status == "valid"
    assert final.diagnostics.validated_citation_count == 2


@pytest.mark.parametrize("calendar,offset,days", [("yesterday", -1, 1), ("last_week", -12, 7), ("this_week", -5, None)])
def test_calendar_recent_uses_beijing_day_and_monday(discussion, calendar, offset, days):
    result, ctx = invoke(discussion, "get_recent_messages", {"calendar": calendar})
    assert result["status"] == "ok"
    start = MIDNIGHT + 86400000 * offset
    query = ctx.tool_results[0].query_scope_snapshot
    assert query["start_timestamp"] == start
    assert query["end_timestamp"] == (start + 86400000 * days if days else int(NOW.timestamp() * 1000) + 1)


def test_neighbors_respect_time_and_capacity(discussion):
    args = {
        "keyword": "Alpha",
        "discussion": True,
        "start_timestamp": MIDNIGHT,
        "end_timestamp": MIDNIGHT + 34000,
        "limit": 30,
    }
    _, ctx = invoke(discussion, "lexical_search", args)
    assert [m.message.source_message_id for m in ctx.tool_results[0].message_items if not m.is_hit] == ["interrupt"]
    args["end_timestamp"] += 1
    _, ctx = invoke(discussion, "lexical_search", args)
    assert [m.message.source_message_id for m in ctx.tool_results[0].message_items if not m.is_hit] == [
        "interrupt",
        "qualifier",
    ]
    _, ctx = invoke(discussion, "lexical_search", args, scope=ExecutionScope(max_results=30))
    assert len(ctx.tool_results[0].message_items) == 30
    assert "retrieval_truncated" in ctx.tool_results[0].limitations
    _, ctx = invoke(discussion, "lexical_search", args, context_window_limit=0)
    assert len(ctx.tool_results[0].message_items) == 30


@pytest.mark.parametrize(
    "mixed",
    [
        {"start_timestamp": MIDNIGHT},
        {"end_timestamp": MIDNIGHT},
        {"time_range": {"kind": "relative", "amount": 1, "unit": "day", "anchor": "archive_latest"}},
    ],
)
def test_calendar_conflicting_filters_rejected(discussion, mixed):
    result, _ = invoke(discussion, "lexical_search", {"keyword": "Alpha", "calendar": "today", **mixed})
    assert result["status"] == "error" and result["error"]["code"] == "INVALID_ARGUMENT"


def test_discussion_is_opt_in_for_exact_lookup_and_keeps_explicit_neighbors(discussion):
    args = {"keyword": "Alpha", "calendar": "today", "limit": 30}
    _, ctx = invoke(discussion, "lexical_search", args)
    assert len(ctx.tool_results[0].message_items) == 30
    assert all(item.is_hit for item in ctx.tool_results[0].message_items)
    _, ctx = invoke(discussion, "lexical_search", {**args, "discussion": True})
    assert [m.message.source_message_id for m in ctx.tool_results[0].message_items if not m.is_hit] == [
        "interrupt",
        "qualifier",
        "reply",
        "late",
    ]


def test_same_second_overlapping_hits_and_batch_boundary(indexed_chat):
    items = [make_message(str(i), i, MIDNIGHT + i, "Beta", sender_uid=f"u{i}") for i in range(255)]
    items.extend(
        [
            make_message("a", 255, MIDNIGHT + 999, "Beta"),
            make_message("b", 256, MIDNIGHT + 999, "Beta"),
            {**make_message("revoked", 257, MIDNIGHT + 999, "撤回"), "recalled": True},
            {**make_message("system", 258, MIDNIGHT + 999, "通知"), "system": True},
            make_message("c", 259, MIDNIGHT + 999, "紧接着补充"),
            make_message("d", 260, MIDNIGHT + 60999, "刚好一分钟"),
            make_message("e", 261, MIDNIGHT + 60999, "第三条"),
        ]
    )
    registry = indexed_chat(items)
    args = {"keyword": "Beta", "calendar": "today", "limit": 257, "discussion": True}
    for limit, expected in [(1, ["c"]), (2, ["c", "d"])]:
        _, ctx = invoke(registry, "lexical_search", args, context_window_limit=limit)
        messages = ctx.tool_results[0].message_items
        assert sum(m.is_hit for m in messages) == 257
        assert [m.message.source_message_id for m in messages if not m.is_hit] == expected


def test_calendar_pagination_reuses_the_original_window(discussion):
    first, ctx = invoke(discussion, "get_recent_messages", {"calendar": "today", "limit": 4})
    cursor = first["data"]["next_cursor"]
    next_page, second = invoke(discussion, "get_recent_messages", {"cursor": cursor})
    assert next_page["status"] == "ok"
    records = ctx.tool_results + second.tool_results
    assert (
        len({item.message.internal_message_id for record in records for item in record.message_items})
        == first["data"]["total_hits"]
    )
    assert (
        records[0].query_scope_snapshot["resolved_time_range"] == records[1].query_scope_snapshot["resolved_time_range"]
    )
    invalid, _ = invoke(discussion, "get_recent_messages", {"cursor": cursor, "calendar": "today"})
    assert invalid["error"]["code"] == "INVALID_ARGUMENT"


def test_name_and_version_reach_model_together(indexed_chat):
    """常见产品名占满一轮预算时，版本号独有的观点和补充仍应可见。"""
    items = [
        make_message(str(i), i, 1000 + i, "Beta " + "关于批量导出和更新的讨论" * 6, sender_uid=f"u{i}")
        for i in range(1000)
    ]
    items.extend(
        [
            make_message("only-version", 1000, 2000, "8.7 开头有点慢"),
            make_message("qualifier", 1001, 3000, "第二次就快了"),
        ]
    )
    model = ScriptedModel(
        [
            ModelStep(
                output=[
                    function_call("lexical_search", {"keyword": keyword, "discussion": True}, call_id=f"call-{i}")
                    for i, keyword in enumerate(("Beta", "8.7"))
                ]
            ),
            ModelStep(output=[assistant_message("有人说开始慢，第二次就快了 [m2-1, m2-2]。")]),
        ]
    )
    runtime = OpenAIAgentsRuntimeAdapter(indexed_chat(items), model=model, settings=_dynamic_settings())
    result = asyncio.run(
        runtime.run(
            AgentRunRequest("Beta 8.7 用起来怎么样", ExecutionScope(), available_capabilities=("lexical_search",))
        )
    )
    assert result.termination == "completed"
    assert sum(call.model_result_estimated_tokens for call in result.tool_calls) <= 16_000
    outputs = [item["output"] for item in model.calls[-1].input if item.get("type") == "function_call_output"]
    assert "关于批量导出" in outputs[0]
    assert "开头有点慢" in outputs[1] and "第二次就快了" in outputs[1]


def test_try_shorter_previews_before_dropping_qualifiers(indexed_chat):
    items = [
        make_message(str(i), i, 1000 + i, "Beta " + "关于批量导出和更新的讨论" * 12, sender_uid=f"u{i}")
        for i in range(140)
    ]
    items.extend(
        [
            make_message("anchor", 200, 2000, "Beta 开头有点慢"),
            make_message("qualifier", 201, 3000, "第二次就快了"),
        ]
    )
    payload, ctx = invoke(indexed_chat(items), "lexical_search", {"keyword": "Beta", "discussion": True})
    assert payload["model_projection"]["estimated_tokens"] <= 16_000
    assert len(ctx.tool_results[0].message_items) == 142
    assert payload["data"]["shown_messages"] == 142
    assert "第二次就快了" in payload["data"]["transcript"]


@pytest.mark.parametrize("name", ["lexical_search", "hybrid_search"])
def test_empty_forward_previews_do_not_displace_own_text(indexed_chat, name):
    items = [
        make_message("a", 1, 1000, "Beta 测试"),
        make_forward_message("f1", 2000, []),
        make_forward_message("f2", 3000, [make_message("child", 1, 200, "容器内")]),
        make_forward_message("f3", 4000, [], text="附带的说明"),
        make_message("q", 5, 5000, "实际试了，很稳定"),
    ]
    args = {"keyword": "Beta", "message_types": ["text"], "discussion": True}
    if name == "hybrid_search":
        args["query"] = "Beta"
    _, ctx = invoke(indexed_chat(items), name, args)
    assert [m.message.normalized_content for m in ctx.tool_results[0].message_items] == [
        "Beta 测试",
        "附带的说明",
        "实际试了，很稳定",
    ]


@pytest.mark.parametrize("name", ["lexical_search", "hybrid_search"])
@pytest.mark.parametrize("mode", ["after", "before", "discussion"])
def test_hit_limit_is_independent_of_context_window(indexed_chat, name, mode):
    items = [
        make_message("previous", 1, MIDNIGHT, "周五截止", sender_uid="teacher"),
        make_message("anchor", 2, MIDNIGHT + 1000, "数据库作业交到哪里？", sender_uid="student"),
        make_message("next", 3, MIDNIGHT + 2000, "直接交给助教", sender_uid="tutor"),
    ]
    registry = indexed_chat(items)
    args = {
        "keyword": "数据库作业",
        "limit": 1,
        "discussion": mode == "discussion",
        "sender_user_ids": ["qq:uid:student"],
    }
    if name == "hybrid_search":
        args["query"] = "作业安排"
    if mode != "discussion":
        args["context_" + mode] = 1
    expected = {"anchor"}
    if mode != "before":
        expected.add("next")
    if mode != "after":
        expected.add("previous")
    payload, ctx = invoke(registry, name, args)
    assert payload["data"]["returned_hits"] == 1
    assert {item.message.source_message_id for item in ctx.tool_results[0].message_items} == expected
    assert [item.message.source_message_id for item in ctx.tool_results[0].message_items if item.is_hit] == ["anchor"]
    assert all(m.message.normalized_content in payload["data"]["transcript"] for m in ctx.tool_results[0].message_items)
    bounded, ctx = invoke(registry, name, args, scope=ExecutionScope(max_results=1))
    assert [item.message.source_message_id for item in ctx.tool_results[0].message_items] == ["anchor"]
    assert bounded["data"]["truncated"] is True


@pytest.mark.parametrize("name", ["lexical_search", "hybrid_search"])
def test_discussion_preserves_correction_and_late_reply_across_speakers(indexed_chat, name):
    rows = [
        make_message("a", 1, MIDNIGHT, "答辩改到周三了"),
        make_message("b", 2, MIDNIGHT + 1000, "我再确认一下"),
        make_message("c", 3, MIDNIGHT + 2000, "等教务通知"),
        make_message("d", 4, MIDNIGHT + 61000, "更正，还是周五"),
    ]
    rows.extend(make_message(f"other{i}", 5 + i, MIDNIGHT + 62000 + i, "闲聊", sender_uid="other") for i in range(30))
    rows.append(make_message("r", 36, MIDNIGHT + 86400000, "在三楼教室", sender_uid="admin", reply_to="a"))
    registry = indexed_chat(rows)
    args = {"keyword": "答辩", "limit": 1, "discussion": True}
    if name == "hybrid_search":
        args["query"] = "答辩安排"
    payload, ctx = invoke(registry, name, args)
    assert "更正，还是周五" in payload["data"]["transcript"]
    assert "在三楼教室" in payload["data"]["transcript"]
    assert "->m1-1" in payload["data"]["transcript"]
    assert len(ctx.tool_results[0].message_items) < len(rows)
    _, scoped = invoke(registry, name, {**args, "calendar": "today"})
    assert "r" not in {m.message.source_message_id for m in scoped.tool_results[0].message_items}
    _, small = invoke(registry, name, args, scope=ExecutionScope(max_results=2))
    assert {m.message.source_message_id for m in small.tool_results[0].message_items} == {"a", "r"}
    assert "retrieval_truncated" in small.tool_results[0].limitations


def test_discussion_reads_parent_without_needing_a_keyword_in_parent(indexed_chat):
    rows = [make_message("a", 1, MIDNIGHT, "实验报告要打印吗", sender_uid="student")]
    rows.extend(make_message(f"p{i}", 2 + i, MIDNIGHT + 1000 + i, "闲聊") for i in range(30))
    rows.append(make_message("r", 32, MIDNIGHT + 90000, "电子版就可以", sender_uid="teacher", reply_to="a"))
    payload, _ = invoke(indexed_chat(rows), "lexical_search", {"keyword": "电子版", "limit": 1, "discussion": True})
    assert "实验报告要打印吗" in payload["data"]["transcript"]
    assert "电子版就可以" in payload["data"]["transcript"]


@pytest.mark.parametrize("name", ["lexical_search", "hybrid_search"])
def test_visible_window_preserves_nearest_turns_across_all_hits(indexed_chat, name):
    """预算容不下完整窗口时，晚出现的命中也应保留紧邻的问答。"""
    items = []
    for i in range(2000):
        group, offset = divmod(i, 20)
        content = {8: f"前情{group}。", 9: f"Beta 进度{group}？", 10: f"回复{group}。", 11: f"补充{group}。"}.get(
            offset, "其他话题"
        )
        items.append(make_message(str(i), i, MIDNIGHT + i * 1000, content, sender_uid=f"u{offset}"))
    args = {"keyword": "Beta", "discussion": True, "limit": 100}
    if name == "hybrid_search":
        args["query"] = "Beta 进展"
    payload, ctx = invoke(indexed_chat(items), name, args)
    data = payload["data"]
    assert data["returned_hits"] == 100
    assert data["shown_messages"] < len(ctx.tool_results[0].message_items)
    assert payload["model_projection"]["estimated_tokens"] <= 16_000
    for group in range(100):
        for label in ("前情", "回复", "补充"):
            assert f"{label}{group}。" in data["transcript"]


def test_many_replies_do_not_remove_the_only_visible_hit(indexed_chat):
    items = [make_message("root", 0, MIDNIGHT, "Beta 什么时候发布")]
    items.extend(make_message(str(i), i, MIDNIGHT + i * 1000, "我也想知道", reply_to="root") for i in range(1, 1401))
    payload, _ = invoke(indexed_chat(items), "lexical_search", {"keyword": "Beta", "discussion": True})
    assert "Beta 什么时候发布" in payload["data"]["transcript"]
    assert "我也想知道" in payload["data"]["transcript"]
    assert payload["model_projection"]["omitted_hit_messages"] == 0
    assert payload["model_projection"]["omitted_context_messages"] > 0


def test_dense_unrelated_neighbors_do_not_shorten_hits_that_fit(indexed_chat):
    items = []
    for i in range(2000):
        content = "Alpha " + "说明" * 26 + "仅限试用版" if i % 20 == 9 else "无关讨论" * 18
        items.append(make_message(str(i), i, MIDNIGHT + i * 1000, content))
    registry = indexed_chat(items)
    for mode in (False, True):
        payload, _ = invoke(registry, "lexical_search", {"keyword": "Alpha", "limit": 100, "discussion": mode})
        assert payload["data"]["transcript"].count("仅限试用版") == 100
        assert payload["model_projection"]["estimated_tokens"] <= 16_000


@pytest.mark.parametrize("name", ["lexical_search", "hybrid_search"])
def test_replying_hit_keeps_its_parent_before_other_replies(indexed_chat, name):
    rows = [
        make_message("parent", 0, MIDNIGHT, "周五开会吗？"),
        make_message("answer", 1, MIDNIGHT + 1000, "Alpha 组可以", reply_to="parent"),
        make_message("extra", 2, MIDNIGHT + 2000, "还有名额吗", reply_to="answer"),
    ]
    args = {"keyword": "Alpha", "context_before": 1, "limit": 1}
    if name == "hybrid_search":
        args["query"] = "开会"
    payload, _ = invoke(indexed_chat(rows), name, args, scope=ExecutionScope(max_results=2))
    assert "周五开会吗？" in payload["data"]["transcript"]
    assert "->m1-2" in payload["data"]["transcript"]
    assert "还有名额吗" not in payload["data"]["transcript"]


def test_forward_context_retains_adjacent_turn_in_its_container(indexed_chat):
    rows = [make_message(str(i), i, i * 1000, f"上文{i}") for i in range(1, 9)]
    rows.append(make_message("hit", 9, 9000, "Alpha 提问"))
    registry = indexed_chat([make_forward_message("root", MIDNIGHT, rows)])
    payload, _ = invoke(
        registry,
        "lexical_search",
        {"keyword": "Alpha", "context_before": 8, "limit": 1},
        scope=ExecutionScope(max_results=2),
    )
    assert "Alpha 提问" in payload["data"]["transcript"]
    assert "上文8" in payload["data"]["transcript"]
    assert "上文1" not in payload["data"]["transcript"]
