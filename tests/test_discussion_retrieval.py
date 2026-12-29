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
from trivae.data.storage.sqlite_read import SQLiteCanonicalReadRepository
from trivae.query.evidence.recovery import finalize_answer_gracefully
from trivae.query.runtime.contracts import AgentRunRequest, RuntimeContext
from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter
from trivae.query.runtime.openai_tools import (
    GetRecentMessagesSDKToolAdapter,
    HybridSearchSDKToolAdapter,
    LexicalSearchSDKToolAdapter,
)
from trivae.query.streaming import project_tool_result_structure
from trivae.retrieval.discussion import discussion_keywords, discussion_subject
from trivae.retrieval.semantic.contracts import SemanticIndexUnavailable
from trivae.retrieval.structured import MessageQuery, ScopeFilters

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


def invoke(registry, name, args, *, scope=None, context_window_limit=None, question=""):
    ctx = RuntimeContext(
        question=question,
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


def test_discussion_is_default_for_lexical_and_respects_explicit_zero_or_raw_neighbors(indexed_chat):
    rows = [
        make_message("anchor", 1, MIDNIGHT + 1000, "Alpha 体验不错", sender_uid="author"),
        make_message("near", 2, MIDNIGHT + 2000, "赞同", sender_uid="peer1"),
        make_message("mid1", 3, MIDNIGHT + 3000, "路人甲", sender_uid="peer2"),
        make_message("mid2", 4, MIDNIGHT + 4000, "路人乙", sender_uid="peer3"),
        make_message("far", 5, MIDNIGHT + 5000, "远处无关闲聊", sender_uid="bystander"),
    ]
    registry = indexed_chat(rows)
    args = {"keyword": "Alpha", "calendar": "today", "limit": 30}
    default_payload, ctx = invoke(registry, "lexical_search", args)
    assert len(ctx.tool_results[0].message_items) == 5
    assert "赞同" in default_payload["data"]["transcript"]
    assert "远处无关闲聊" not in default_payload["data"]["transcript"]
    _, opt_out = invoke(registry, "lexical_search", {**args, "discussion": False})
    assert len(opt_out.tool_results[0].message_items) == 1
    assert all(item.is_hit for item in opt_out.tool_results[0].message_items)
    _, explicit_zero = invoke(registry, "lexical_search", {**args, "context_before": 0, "context_after": 0})
    assert len(explicit_zero.tool_results[0].message_items) == 1
    assert all(item.is_hit for item in explicit_zero.tool_results[0].message_items)
    raw_wide, _ = invoke(registry, "lexical_search", {**args, "context_before": 0, "context_after": 8})
    assert "远处无关闲聊" in raw_wide["data"]["transcript"]


def test_scoped_neighbor_hydration_does_not_walk_group_history(indexed_chat, tmp_path):
    indexed_chat([make_message(str(i), i, MIDNIGHT + i, "turn") for i in range(3000)])
    repo = SQLiteCanonicalReadRepository(tmp_path / "discussion.sqlite3")
    steps = 0

    def count_steps():
        nonlocal steps
        steps += 100
        return 0

    try:
        anchors = repo.read_messages(MessageQuery(session_ids=("qq:100",), start_timestamp=MIDNIGHT + 1500, limit=1))
        repo._connection.set_progress_handler(count_steps, 100)
        neighbors = repo.read_search_neighbors(anchors, ScopeFilters(session_ids=("qq:100",)), 2, 2, 4)
        assert [m.source_message_id for m in neighbors] == ["1499", "1501", "1498", "1502"]
        assert steps < 10000
    finally:
        repo.close()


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


@pytest.mark.parametrize("name", ["lexical_search", "hybrid_search"])
def test_discussion_finds_version_even_if_model_only_searched_name(indexed_chat, name):
    rows = [make_message(str(i), i, i * 1000, "Orchid") for i in range(1, 25)]
    rows.extend(make_message(str(i), i, i * 1000, "其他聊天") for i in range(25, 50))
    rows += [
        make_message("version", 51, 51000, "8.7 做的导航站"),
        make_message("link", 52, 52000, "https://example.org/demo"),
        make_message("both", 53, 53000, "Orchid 8.7 稳定吗"),
        make_message("late", 54, 54000, "8.7 范围外"),
    ]
    registry = indexed_chat(rows, other=[make_message("other", 1, 52000, "8.7 其他群")])
    args = {"keyword": "Orchid", "discussion": True, "limit": 4}
    if name == "hybrid_search":
        args["query"] = "Orchid"
    model = ScriptedModel([
        ModelStep(output=[function_call(name, args, call_id="call-1")]),
        ModelStep(output=[assistant_message("有演示。")]),
    ])
    runtime = OpenAIAgentsRuntimeAdapter(registry, model=model, settings=_dynamic_settings())
    scope = ExecutionScope(allowed_session_ids=("qq:100",), end_timestamp=54000)
    result = asyncio.run(runtime.run(AgentRunRequest("Orchid 8.7 群里评价如何？", scope, available_capabilities=(name,))))
    assert result.termination == "completed"
    record, = result.tool_results
    hits = [m.message.source_message_id for m in record.message_items if m.is_hit]
    assert "version" in hits and len(set(hits)) == len(hits) == 4
    data = next(json.loads(m["output"])["data"] for m in model.calls[-1].input if m.get("type") == "function_call_output")
    assert "https://example.org/demo" in data["transcript"]
    assert "其他群" not in data["transcript"] and "范围外" not in data["transcript"]
    assert data.get("lexical_total_hits", data["total_hits"]) == 26
    assert list(data["search_keywords"]) == ["Orchid", "8.7"]


@pytest.mark.parametrize("name", ["lexical_search", "hybrid_search"])
def test_discussion_reads_long_posts_keeps_resources_and_reduces_noise(indexed_chat, name):
    rows = [make_message("a", 1, 1000, "导出体验 " + "这是过程。" * 240 + "实际花了十二分钟")]
    rows.extend(make_message(str(i), i, i * 1000, f"无关话题{i}", sender_uid=f"other{i}") for i in range(2, 7))
    rows += [
        make_message("link", 7, 7000, "https://example.org/view", sender_uid="demo"),
        make_message("turn", 8, 8000, "但是透明背景变黑了"),
        make_message("r", 9, 9000, "有修复包了", sender_uid="tech", reply_to="a"),
    ]
    args = {"keyword": "导出体验", "discussion": True}
    if name == "hybrid_search":
        args["query"] = "导出体验"
    reg = indexed_chat(rows)
    payload, ctx = invoke(reg, name, args)
    data = payload["data"]
    assert "实际花了十二分钟" in data["transcript"]
    assert "无关话题6" not in data["transcript"]
    assert "但是透明背景变黑了" in data["transcript"] and "有修复包了" in data["transcript"]
    assert data["resources"] == {"m1-7": ["https://example.org/view"]}
    assert data["shown_messages"] + payload["model_projection"]["omitted_messages"] == len(ctx.tool_results[0].message_items)
    wide, _ = invoke(reg, name, {**args, "context_after": 8})
    assert "无关话题6" in wide["data"]["transcript"]


@pytest.mark.parametrize("prefix", ["", "### 概览\n没有来源的一节。\n\n### 结果\n"])
def test_discussion_links_survive_finalization_only_when_cited(indexed_chat, prefix):
    link = "https://example.org/demo?a=2&b=1"
    rows = [
        make_message("a", 1, 1000, "分享成品 " + link),
        make_message("b", 2, 2000, "https://example.org/unrelated"),
    ]
    _, ctx = invoke(indexed_chat(rows), "lexical_search", {"keyword": "分享成品", "discussion": True})
    for shown in ("", link):
        final = finalize_answer_gracefully(
            prefix + f"群友分享了一个作品 {shown} [m1-1]。", run_id=ctx.run_id,
            tool_results=tuple(ctx.tool_results), scope=ctx.scope,
        )
        assert final.diagnostics.status == ("degraded" if prefix else "valid")
        assert final.artifact.answer_text.count(link) == 1
        assert "unrelated" not in final.artifact.answer_text


def test_room_for_a_follow_up_by_the_person_who_answered(indexed_chat):
    rows = [
        make_message("a", 1, 1000, "Orchid 动画强了？", sender_uid="a"),
        make_message("b", 2, 2000, "强了好多", sender_uid="b"),
        make_message("c", 3, 3000, "中午吃什么", sender_uid="c"),
        make_message("d", 4, 4000, "不过审美还差点", sender_uid="b"),
    ]
    payload, _ = invoke(indexed_chat(rows), "lexical_search", {"keyword": "Orchid", "discussion": True})
    assert "不过审美还差点" in payload["data"]["transcript"]


def test_combined_product_keyword_also_recovers_chinese_name_and_bare_version(indexed_chat):
    rows = [
        make_message("a", 1, 1000, "星帆发布了"),
        make_message("b", 2, 2000, "8.7 我试了一次，白屏"),
    ]
    registry = indexed_chat(rows)
    args = {"keyword": "星帆 v8.7", "discussion": True}
    model = ScriptedModel([
        ModelStep(output=[function_call("lexical_search", args, call_id="call-1")]),
        ModelStep(output=[assistant_message("测试。")]),
    ])
    runtime = OpenAIAgentsRuntimeAdapter(registry, model=model, settings=_dynamic_settings())
    request = AgentRunRequest("星帆 v8.7 怎么样", ExecutionScope(), available_capabilities=("lexical_search",))
    result = asyncio.run(runtime.run(request))
    assert {m.message.source_message_id for m in result.tool_results[0].message_items if m.is_hit} == {"a", "b"}
    exact, _ = invoke(registry, "lexical_search", {**args, "discussion": False})
    assert exact["data"]["total_hits"] == 0


def test_long_resource_tail_limited_to_visible_handles(indexed_chat):
    link = "https://example.net/end"
    rows = [make_message("a", 1, 1000, "长评 " + "说明" * 4300 + link)]
    payload, ctx = invoke(indexed_chat(rows), "lexical_search", {"keyword": "长评", "discussion": True})
    data = payload["data"]
    assert data["resources"] == {"m1-1": [link]}
    assert "next_offset=8000" in data["transcript"]
    assert link not in data["transcript"]
    final = finalize_answer_gracefully(
        "有示例 [m1-1]。", run_id=ctx.run_id, tool_results=tuple(ctx.tool_results), scope=ctx.scope
    )
    assert final.artifact.answer_text.count(link) == 1
    assert final.artifact.evidence_items[0].sources[0].reference.snapshot.excerpt_truncated


def test_name_version_coverage_is_shared_only_within_requested_group(indexed_chat):
    rows = [make_message("a", 1, 1000, "Orchid"), make_message("b", 2, 2000, "8.7 上线了")]
    reg = indexed_chat(rows, other=[make_message("c", 1, 1000, "8.7 另一个群的作品")])
    calls = [
        function_call("lexical_search", {"keyword": key, "discussion": True, "session_ids": [group]}, call_id=f"c{i}")
        for i, (key, group) in enumerate([("Orchid", "qq:100"), ("Sprout", "qq:100"), ("8.7", "qq:200")])
    ]
    model = ScriptedModel([ModelStep(output=calls), ModelStep(output=[assistant_message("已读。")])])
    runtime = OpenAIAgentsRuntimeAdapter(reg, model=model, settings=_dynamic_settings())
    question = "Orchid 8.7sprout 群里有什么评价？"
    result = asyncio.run(runtime.run(AgentRunRequest(question, ExecutionScope(), available_capabilities=("lexical_search",))))
    first, second, other = result.tool_results
    assert first.query_scope_snapshot["discussion"]["extra_keywords"] == ("8.7",)
    assert second.query_scope_snapshot["discussion"]["extra_keywords"] == ()
    assert "b" in {i.message.source_message_id for i in first.message_items if i.is_hit}
    assert set(other.query_scope_snapshot["discussion"]["extra_keywords"]) == {"Orchid", "sprout"}
    assert {i.message.source_message_id for i in other.message_items} == {"c"}


def test_discussion_expands_hit_previously_only_seen_as_preview(indexed_chat):
    rows = [make_message("a", 1, 1000, "Orchid " + "使用过程" * 200 + "最终导出失败")]
    registry = indexed_chat(rows)
    model = ScriptedModel([
        ModelStep(output=[function_call("lexical_search", {"keyword": "Orchid", "discussion": False}, call_id="a")]),
        ModelStep(output=[function_call("lexical_search", {"keyword": "Orchid", "discussion": True}, call_id="b")]),
        ModelStep(output=[assistant_message("已读。")]),
    ])
    runtime = OpenAIAgentsRuntimeAdapter(registry, model=model, settings=_dynamic_settings())
    asyncio.run(runtime.run(AgentRunRequest("Orchid 评价？", ExecutionScope(), available_capabilities=("lexical_search",))))
    texts = [json.loads(m["output"])["data"]["transcript"] for m in model.calls[-1].input if m.get("type") == "function_call_output"]
    assert "最终导出失败" not in texts[0]
    assert "最终导出失败" in texts[1]


def test_resource_index_does_not_displace_original_hit_text(indexed_chat):
    rows = [
        make_message(str(i), i, MIDNIGHT + i * 1000, f"Orchid https://example.org/{i}/" + "w" * 77 + " 适用范围限安卓")
        for i in range(274)
    ]
    reg = indexed_chat(rows)
    args = {"keyword": "Orchid", "limit": 274}
    baseline, _ = invoke(reg, "lexical_search", args)
    expanded, _ = invoke(reg, "lexical_search", {**args, "discussion": True})
    assert baseline["data"]["transcript"].count("适用范围") == 274
    assert expanded["data"]["transcript"].count("适用范围") == 274
    assert expanded["model_projection"]["estimated_tokens"] <= 16_000


def test_discussion_links_skip_unsafe_urls_and_untrusted_citations(indexed_chat):
    rows = [
        make_message("a", 1, 1000, "Orchid https://example.org/demo https://user@example.net/private https://evil.org/[m1-2]"),
        make_message("b", 2, 2000, "无关分享 https://example.org/off-topic"),
    ]
    _, ctx = invoke(indexed_chat(rows), "lexical_search", {"keyword": "Orchid", "discussion": True})
    final = finalize_answer_gracefully(
        "案例 [m1-1] [[cite:2]]。", run_id=ctx.run_id, tool_results=tuple(ctx.tool_results), scope=ctx.scope,
    )
    answer = final.artifact.answer_text
    assert "https://example.org/demo" in answer
    assert "private" not in answer and "evil.org" not in answer and "off-topic" not in answer


@pytest.mark.parametrize("question", ["Orchid 2026.12.12 发了什么", "Orchid 8.7% 是多少", "Orchid 看过 https://example.org/8.7 吗", "Orchid 和其他产品 Sprout 8.7 怎么样"])
def test_discussion_does_not_add_unrelated_numbers(indexed_chat, question):
    registry = indexed_chat([make_message("a", 1, 1000, "Orchid"), make_message("b", 2, 2000, "8.7")])
    model = ScriptedModel([
        ModelStep(output=[function_call("lexical_search", {"keyword": "Orchid", "discussion": True}, call_id="a")]),
        ModelStep(output=[assistant_message("已读。")]),
    ])
    runtime = OpenAIAgentsRuntimeAdapter(registry, model=model, settings=_dynamic_settings())
    result = asyncio.run(runtime.run(AgentRunRequest(question, ExecutionScope(), available_capabilities=("lexical_search",))))
    record, = result.tool_results
    assert record.query_scope_snapshot["discussion"]["extra_keywords"] == ()
    assert {i.message.source_message_id for i in record.message_items if i.is_hit} == {"a"}


@pytest.mark.parametrize(("question", "keyword", "extra"), [
    ("Node.js 22.14.0 评价如何", "Node.js", {"22.14.0"}),
    ("Claude Opus 4.6 群里用过吗", "Claude Opus", {"4.6"}),
    ("今天的Orchid8.7sprout怎么样", "Orchid 8.7", {"Orchid", "8.7", "sprout"}),
    ("今天的Orchid-8.7-Sprout怎么样", "Orchid 8.7", {"Orchid", "8.7", "Sprout"}),
    ("评价下orchid 8.7 sprout吧", "8.7", {"orchid", "sprout"}),
    ("Does the price change by 8.7 over time?", "8.7", set()),
    ("Orchid 8.7 报错后怎么重试", "Orchid 8.7 报错", set()),
])
def test_version_aliases_respect_spelling_and_additional_constraints(question, keyword, extra):
    assert set(discussion_keywords(question, keyword)) == extra


@pytest.mark.parametrize(("tool", "first_args", "rejected_args"), [
    ("lexical_search", {}, {"limit": 61}),
    ("hybrid_search", {"query": "Orchid 的讨论"}, {"query": " "}),
    ("hybrid_search", {"query": "8.7"}, {"query": "8.7", "keyword": ""}),
])
def test_rejected_search_does_not_cancel_valid_supplementary_search(indexed_chat, tool, first_args, rejected_args):
    rows = [make_message("a", 1, 1000, "Orchid"), make_message("b", 2, 2000, "8.7 的作品")]
    calls = [
        function_call(tool, {"keyword": "Orchid", "discussion": True, **first_args}, call_id="a"),
        function_call(tool, {"keyword": "8.7", "discussion": True, **rejected_args}, call_id="b"),
    ]
    model = ScriptedModel([ModelStep(output=calls), ModelStep(output=[assistant_message("已读。")])])
    runtime = OpenAIAgentsRuntimeAdapter(indexed_chat(rows), model=model, settings=_dynamic_settings())
    req = AgentRunRequest("Orchid 8.7 怎么样？", ExecutionScope(max_results=60), available_capabilities=(tool,))
    result = asyncio.run(runtime.run(req))
    first = result.tool_results[0]
    assert result.tool_calls[1].status == "error"
    assert {i.message.source_message_id for i in first.message_items if i.is_hit} == {"a", "b"}


def test_hidden_neighbor_cannot_be_cited_using_a_guessed_handle(indexed_chat):
    rows = [make_message("a", 1, 1000, "Orchid 首测")]
    rows.extend(make_message(str(i), i, i * 1000, f"邻居{i}", sender_uid=f"u{i}") for i in range(2, 6))
    payload, ctx = invoke(indexed_chat(rows), "lexical_search", {"keyword": "Orchid", "discussion": True})
    record, = ctx.tool_results
    assert len(record.message_items) == 5 and "m1-5" not in payload["data"]["transcript"]
    final = finalize_answer_gracefully(
        "第一条 [m1-1]。隐藏邻居 [m1-5]。", run_id=ctx.run_id, tool_results=(record,), scope=ctx.scope,
    )
    assert final.diagnostics.status != "valid"
    assert record.resolve_source_handle("m1-5") is None
    assert record.resolve_source_handle("m1-1") == ("message", record.message_items[0])
    assert final.artifact is not None and "邻居5" not in str(final.artifact.evidence_items)


def test_multiple_long_reviews_spend_remaining_budget_on_complete_posts(indexed_chat):
    rows = [make_message(str(i), i, MIDNIGHT + i, "Orchid " + "长" * 6000 + f"结论{i}") for i in range(3)]
    payload, _ = invoke(indexed_chat(rows), "lexical_search", {"keyword": "Orchid", "discussion": True})
    transcript = payload["data"]["transcript"]
    assert payload["model_projection"]["estimated_tokens"] <= 16_000
    assert transcript.count("Orchid") == 3
    assert transcript.count("结论") == 2 and transcript.count("next_offset=") == 1


def test_attached_links_preserve_markdown_punctuation(indexed_chat):
    url = "https://example.org/demo/*preview*/index.html"
    rows = [make_message("a", 1, 1000, "Orchid " + url)]
    _, ctx = invoke(indexed_chat(rows), "lexical_search", {"keyword": "Orchid", "discussion": True})
    final = finalize_answer_gracefully("演示 [m1-1]。", run_id=ctx.run_id, tool_results=tuple(ctx.tool_results), scope=ctx.scope)
    assert f"<{url}>" in final.artifact.answer_text


@pytest.mark.parametrize("name", ["lexical_search", "get_recent_messages"])
def test_calendar_window_intersects_scope_without_loosening_explicit_filters(discussion, name):
    scope = ExecutionScope(start_timestamp=MIDNIGHT + 29000, end_timestamp=MIDNIGHT + 31000)
    args = {"keyword": "Alpha"} if name == "lexical_search" else {}
    payload, ctx = invoke(discussion, name, {**args, "calendar": "today"}, scope=scope)
    assert payload["status"] == "ok"
    assert {item.message.source_message_id for item in ctx.tool_results[0].message_items} == {"hit-29", "anchor"}
    for outside in ({"calendar": "yesterday"}, {"start_timestamp": MIDNIGHT}, {"end_timestamp": MIDNIGHT + 31001}):
        error, _ = invoke(discussion, name, {**args, **outside}, scope=scope)
        assert error["error"]["code"] == "SCOPE_VIOLATION"


@pytest.mark.parametrize("name", ["lexical_search", "hybrid_search"])
def test_multi_term_zero_hit_reports_bounded_per_term_counts_within_scope(indexed_chat, name):
    rows = [
        make_message("a", 1, MIDNIGHT + 1000, "贪心算法很常考"),
        make_message("b", 2, MIDNIGHT + 2000, "动态规划要记转移方程"),
        make_message("c", 3, MIDNIGHT + 3000, "动态规划也考图像压缩"),
        make_message("old", 4, MIDNIGHT - 1000, "最短路在昨天聊过"),
    ]
    registry = indexed_chat(rows, other=[make_message("other", 1, MIDNIGHT + 1500, "最短路在别的群")])
    scope = ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=MIDNIGHT)
    args = {"keyword": "贪心 动态规划 最短路 最小生成树 分治 排序 线性选择", "discussion": True}
    if name == "hybrid_search":
        args["query"] = "考试重点"
    with patch(
        "trivae.retrieval.semantic.retrieval.SemanticRetrieval.search", side_effect=SemanticIndexUnavailable("offline")
    ):
        payload, _ = invoke(registry, name, args, scope=scope)
    assert payload["data"]["total_hits"] == 0
    counts = payload["data"]["zero_hit_term_counts"]
    assert counts == {"贪心": 1, "动态规划": 2, "最短路": 0, "最小生成树": 0, "分治": 0, "排序": 0}
    assert "线性选择" not in counts

    single, _ = invoke(registry, "lexical_search", {"keyword": "不存在词"}, scope=scope)
    assert "zero_hit_term_counts" not in single["data"]
    matched, _ = invoke(registry, "lexical_search", {"keyword": "动态规划 图像压缩"}, scope=scope)
    assert matched["data"]["total_hits"] == 1
    assert "zero_hit_term_counts" not in matched["data"]


def test_compact_transcript_elides_same_minute_and_reports_cross_call_reuse(indexed_chat):
    rows = [
        make_message("a", 1, MIDNIGHT + 10_000, "Alpha 第一条消息"),
        make_message("b", 2, MIDNIGHT + 25_000, "Alpha 第二条消息"),
        make_message("c", 3, MIDNIGHT + 70_000, "Alpha 跨分钟消息"),
        make_message("d", 4, MIDNIGHT + 75_000, "Beta 独有消息"),
    ]
    registry = indexed_chat(rows)
    model = ScriptedModel([
        ModelStep(output=[function_call("lexical_search", {"keyword": "Alpha", "discussion": False}, call_id="c1")]),
        ModelStep(output=[function_call("lexical_search", {"keyword": "Alpha", "discussion": False}, call_id="c2")]),
        ModelStep(
            output=[function_call("lexical_search", {"keyword": "Beta", "discussion": False, "context_before": 1}, call_id="c3")]
        ),
        ModelStep(output=[assistant_message("已查到 [m1-1]。")]),
    ])
    runtime = OpenAIAgentsRuntimeAdapter(registry, model=model, settings=_dynamic_settings())
    result = asyncio.run(
        runtime.run(AgentRunRequest("查 Alpha 和 Beta", ExecutionScope(), available_capabilities=("lexical_search",)))
    )
    assert result.termination == "completed"
    outputs = [json.loads(m["output"])["data"] for m in model.calls[-1].input if m.get("type") == "function_call_output"]
    first_tx = outputs[0]["transcript"]
    assert "[m1-1*] 00:00:10 " in first_tx
    assert "[m1-2*] :25 " in first_tx
    assert "[m1-3*] 00:01:10 " in first_tx
    assert "reused_messages" not in outputs[0]
    assert outputs[1]["new_messages"] == 0 and outputs[1]["reused_messages"] == 3
    assert outputs[2]["new_messages"] == 1 and outputs[2]["reused_messages"] == 1


def test_cross_call_reuse_counts_expanded_long_message_while_rendering_full_body(indexed_chat):
    long_tail = "关键结尾结论：仅 medium 强度即可稳定通过。"
    long_body = "Alpha 长评开头 " + ("详述细节 " * 60) + long_tail
    rows = [make_message("long1", 1, MIDNIGHT + 10_000, long_body)]
    registry = indexed_chat(rows)
    model = ScriptedModel([
        ModelStep(
            output=[function_call("lexical_search", {"keyword": "Alpha", "discussion": False, "detail": "index"}, call_id="c1")]
        ),
        ModelStep(
            output=[function_call("lexical_search", {"keyword": "Alpha", "discussion": False, "detail": "full"}, call_id="c2")]
        ),
        ModelStep(output=[assistant_message("已查到 [m2-1]。")]),
    ])
    runtime = OpenAIAgentsRuntimeAdapter(registry, model=model, settings=_dynamic_settings())
    result = asyncio.run(
        runtime.run(AgentRunRequest("展开长评", ExecutionScope(), available_capabilities=("lexical_search",)))
    )
    assert result.termination == "completed"
    outputs = [json.loads(m["output"])["data"] for m in model.calls[-1].input if m.get("type") == "function_call_output"]
    assert long_tail not in outputs[0]["transcript"]
    assert outputs[1]["new_messages"] == 0 and outputs[1]["reused_messages"] == 1
    assert long_tail in outputs[1]["transcript"]
    assert "same_as=" not in outputs[1]["transcript"]


def test_lexical_default_runs_version_expansion_and_partial_recent_reports_shown_time_span(indexed_chat):
    rows = [
        make_message("a", 1, MIDNIGHT + 60_000, "Orchid 发布说明"),
        make_message("b", 2, MIDNIGHT + 3_600_000, "8.7 一次就改到满意 https://example.org/notes"),
        make_message("c", 3, MIDNIGHT + 7_200_000, "下午继续聊"),
    ]
    registry = indexed_chat(rows)
    model = ScriptedModel([
        ModelStep(output=[function_call("lexical_search", {"keyword": "Orchid 8.7"}, call_id="c1")]),
        ModelStep(output=[assistant_message("已查到 [m1-2]。")]),
    ])
    runtime = OpenAIAgentsRuntimeAdapter(registry, model=model, settings=_dynamic_settings())
    result = asyncio.run(
        runtime.run(AgentRunRequest("Orchid 8.7 群里评价如何", ExecutionScope(), available_capabilities=("lexical_search",)))
    )
    assert result.termination == "completed"
    hits = {item.message.source_message_id for item in result.tool_results[0].message_items if item.is_hit}
    assert hits == {"a", "b"}
    out = next(json.loads(m["output"])["data"] for m in model.calls[-1].input if m.get("type") == "function_call_output")
    assert "https://example.org/notes" in str(out.get("resources"))

    partial_recent, _ = invoke(registry, "get_recent_messages", {"calendar": "today", "limit": 2})
    assert partial_recent["status"] == "partial"
    assert "2026-12-12 01:00:00" in partial_recent["data"]["shown_time_span"]
    assert "2026-12-12 02:00:00" in partial_recent["data"]["shown_time_span"]
    assert partial_recent["data"]["resources"] == {"m1-1": ["https://example.org/notes"]}
    full_recent, _ = invoke(registry, "get_recent_messages", {"calendar": "today", "limit": 10})
    assert full_recent["status"] == "ok"
    assert "shown_time_span" not in full_recent["data"]


@pytest.mark.parametrize("name", ["lexical_search", "hybrid_search"])
def test_discussion_can_recover_a_single_selective_term_without_broadening_scope(indexed_chat, name):
    rows = [
        make_message("old", 1, MIDNIGHT - 1, "轮班 值守表"),
        make_message("current", 2, MIDNIGHT, "轮班明天换人"),
        make_message("future", 3, MIDNIGHT + 1, "轮班之后再议"),
    ]
    registry = indexed_chat(rows, other=[make_message("private", 1, MIDNIGHT, "轮班 值守表")])
    scope = ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=MIDNIGHT, end_timestamp=MIDNIGHT + 1)
    args = {"keyword": "轮班 值守表", "limit": 3}
    if name == "hybrid_search":
        args["query"] = "谁负责？"
    with patch(
        "trivae.retrieval.semantic.retrieval.SemanticRetrieval.search", side_effect=SemanticIndexUnavailable("offline")
    ):
        payload, ctx = invoke(registry, name, args, scope=scope, question="“轮班”值守表怎么安排？")
        strict, _ = invoke(registry, name, {**args, "discussion": False}, scope=scope)
    assert strict["data"]["total_hits"] == 0
    assert strict["data"]["zero_hit_term_counts"] == {"轮班": 1, "值守表": 0}
    data = payload["data"]
    assert data["total_hits"] == 1
    assert data["discussion_fallback"] == "轮班"
    assert data["search_keywords"] == ("轮班 值守表", "轮班")
    snapshot = ctx.tool_results[0].query_scope_snapshot
    assert snapshot["keyword"] == "轮班 值守表"
    assert snapshot["discussion_fallback"] == "轮班"
    assert data["zero_hit_term_counts"] == {"轮班": 1, "值守表": 0}
    assert {item.message.source_message_id for item in ctx.tool_results[0].message_items} == {"current"}


@pytest.mark.parametrize("name", ["lexical_search", "hybrid_search"])
def test_discussion_never_broadens_exact_ambiguous_or_large_queries(indexed_chat, name):
    registry = indexed_chat([
        make_message("a", 1, MIDNIGHT, "轮班 早班"),
        make_message("b", 2, MIDNIGHT + 10, "轮班 晚班"),
        make_message("c", 3, MIDNIGHT + 20, "另一个话题 0123"),
    ])
    params = {"query": "谁负责？"} if name == "hybrid_search" else {}
    with patch(
        "trivae.retrieval.semantic.retrieval.SemanticRetrieval.search", side_effect=SemanticIndexUnavailable("offline")
    ):
        for keyword, overrides, expected in (
            ("轮班 早班", {}, 1),
            ("早班 晚班", {}, 0),
            ("轮班 未知", {"limit": 1}, 0),
            ("轮班 未知", {"context_before": 0}, 0),
            ("轮班 未知", {"context_after": 1}, 0),
            ("轮班 一二 三四 五六 七八 九十 未知", {}, 0),
            ("轮 未知", {}, 0),
            ("0123 未知", {}, 0),
        ):
            args = {**params, "keyword": keyword, **overrides}
            data = invoke(registry, name, args, question="“轮班”值守表怎么安排？")[0]["data"]
            assert data["total_hits"] == expected, args
            assert "discussion_fallback" not in data


def test_overlapping_discussion_searches_keep_unseen_hits_before_repeating_text(indexed_chat):
    rows = [
        make_message(str(i), i, MIDNIGHT + i * 1000, f"Nova 第{i:02d}期的读书会已经确定日期了")
        for i in range(1, 41)
    ]
    registry = indexed_chat(rows)
    params = {"keyword": "Nova", "limit": 40}
    model = ScriptedModel([
        ModelStep(output=[
            function_call("lexical_search", params, call_id="a"),
            function_call("lexical_search", {**params, "start_timestamp": MIDNIGHT}, call_id="b"),
        ]),
        ModelStep(output=[assistant_message("有读书会。")]),
    ])
    runtime = OpenAIAgentsRuntimeAdapter(registry, model=model, settings=_dynamic_settings(8_000))
    result = asyncio.run(runtime.run(AgentRunRequest(
        "查查 Nova 的读书会", ExecutionScope(), available_capabilities=("lexical_search",),
    )))
    assert result.termination == "completed"
    first, second = result.tool_results
    ids = [{item.message.source_message_id for _, item in record.model_messages()} for record in (first, second)]
    assert all(0 < len(batch) < len(rows) // 2 for batch in ids)
    assert ids[0].isdisjoint(ids[1])
    # Reranking for space must not renumber the retained handles or make omissions citable.
    for record in (first, second):
        handles = dict(record.model_messages())
        for i, item in enumerate(record.message_items, 1):
            handle = f"m{record.model_scope_id}-{i}"
            if handle in handles:
                assert record.resolve_source_handle(handle) == ("message", item)
            else:
                assert record.resolve_source_handle(handle) is None


@pytest.mark.parametrize("name", ["lexical_search", "hybrid_search"])
def test_discussion_retries_only_one_unambiguous_anchor_in_a_compound_search(indexed_chat, name):
    rows = [
        make_message("a", 1, MIDNIGHT, "Orchid 工具的清单"),
        make_message("b", 2, MIDNIGHT + 5_000, "Orchid 工具账目"),
        make_message("c", 3, MIDNIGHT + 10_000, "交接单今天生效"),
    ]
    registry = indexed_chat(rows)
    args = {"keyword": "Orchid 工具 交接单"}
    if name == "hybrid_search":
        args["query"] = "谁在接手？"
    with patch(
        "trivae.retrieval.semantic.retrieval.SemanticRetrieval.search", side_effect=SemanticIndexUnavailable("offline")
    ):
        payload, ctx = invoke(registry, name, args)
    assert payload["data"]["discussion_fallback"] == "交接单"
    assert payload["data"]["zero_hit_term_counts"] == {"Orchid": 2, "工具": 2, "交接单": 1}
    assert [i.message.source_message_id for i in ctx.tool_results[0].message_items if i.is_hit] == ["c"]


@pytest.mark.parametrize("keyword", ["开源日 报名人数", "报名 人数 开源日"])
def test_discussion_keeps_two_explicit_questions_in_scope(indexed_chat, keyword):
    rows = [
        make_message("event", 1, MIDNIGHT, "开源日的主题是图形学"),
        make_message("count", 2, MIDNIGHT + 1, "上一场报名人数是23"),
        make_message("other", 3, MIDNIGHT + 2, "另有报名链接"),
        make_message("later", 4, MIDNIGHT + 3, "报名人数更新"),
    ]
    registry = indexed_chat(rows, other=[make_message("outside", 1, MIDNIGHT, "开源日 报名人数")])
    model = ScriptedModel([
        ModelStep(output=[function_call("lexical_search", {"keyword": keyword}, call_id="search")]),
        ModelStep(output=[assistant_message("按活动记录核对。")]),
    ])
    scope = ExecutionScope(allowed_session_ids=("qq:100",), end_timestamp=MIDNIGHT + 3)
    runtime = OpenAIAgentsRuntimeAdapter(registry, model=model, settings=_dynamic_settings())
    question = "“开源日”讲了什么？两次活动的报名人数相差多少？"
    result = asyncio.run(runtime.run(AgentRunRequest(question, scope, available_capabilities=("lexical_search",))))
    record, = result.tool_results
    assert {i.message.source_message_id for i in record.message_items if i.is_hit} == {"event", "count"}
    assert "报名人数更新" not in str(model.calls[-1].input)
    assert "开源日 报名人数" not in {it.message.normalized_content for _, it in record.model_messages()}


@pytest.mark.parametrize(("question", "keyword"), [
    ("搜同时提到“开源日”和报名人数的原文", "开源日 报名人数"),
    ("“开源日”讲什么？上次多少人报名？", "开源日 报名人数"),
    ("开源日讲了什么？报名人数呢？", "开源日 报名人数"),
    ("“开源日”讲什么？2026年的呢？", "开源日 2026"),
])
def test_separate_phrase_expansion_requires_a_quoted_name_and_an_independent_literal(question, keyword):
    assert discussion_keywords(question, keyword) == ()


def test_tight_discussion_budget_keeps_months_and_substantive_hits(indexed_chat):
    day = 86_400_000
    rows = [make_message(f"ping{i}", i, MIDNIGHT + i * 1000, "Nova") for i in range(1, 36)]
    rows += [
        make_message("first", 36, MIDNIGHT + day, "Nova 第一期的主题是能源调度"),
        make_message("later", 37, MIDNIGHT + 60 * day, "Nova 第二期主题变更成环境保护"),
    ]
    registry = indexed_chat(rows)
    model = ScriptedModel([
        ModelStep(output=[function_call("lexical_search", {"keyword": "Nova"}, call_id="a")]),
        ModelStep(output=[assistant_message("按各期通知核对。")]),
    ])
    runtime = OpenAIAgentsRuntimeAdapter(registry, model=model, settings=_dynamic_settings(3_200))
    result = asyncio.run(runtime.run(AgentRunRequest(
        "Nova 两次分别讲什么？", ExecutionScope(), available_capabilities=("lexical_search",),
    )))
    record, = result.tool_results
    shown = {i.message.source_message_id for _, i in record.model_messages()}
    assert len(shown) < len(rows)
    assert {"ping1", "first", "later"} <= shown
    data = next(json.loads(m["output"]) for m in model.calls[-1].input if m.get("type") == "function_call_output")
    metrics = data["model_projection"]
    assert metrics["estimated_tokens"] <= metrics["token_budget"]
    assert metrics["omitted_hit_messages"] == len(rows) - len(shown)
    transcript = data["data"]["transcript"]
    assert transcript.index("能源调度") < transcript.index("环境保护")


def test_missing_named_topic_does_not_turn_unrelated_activity_into_evidence(indexed_chat):
    from trivae.query.evidence.zero_result import classify_empty_result

    registry = indexed_chat([make_message("a", 1, MIDNIGHT, "另一个组件部署成功")])
    for keyword in ("Atlas 部署", "部署 Atlas", "星船 部署", "星船 部署 步骤"):
        question = "Atlas 部署过吗？" if "Atlas" in keyword else "“星船”的部署有进展吗？"
        payload, ctx = invoke(registry, "lexical_search", {"keyword": keyword}, question=question)
        assert payload["data"]["total_hits"] == 0
        assert payload["data"]["zero_hit_term_counts"]["部署"] == 1
        assert classify_empty_result(tuple(ctx.tool_results)) == "no_result"


@pytest.mark.parametrize(("text", "subject"), [
    ("“轮班”在哪里查？", "轮班"),
    ("目前 Orion 服务由谁维护？", "orion"),
    ("Orion 和 Lyra 的上线计划", None),
    ("Atlas 的“部署”呢？", None),
    ("部署进度如何？", None),
    ("https://example.org/alpha", None),
])
def test_only_one_user_supplied_literal_can_anchor_missing_terms(text, subject):
    assert discussion_subject(text) == subject
