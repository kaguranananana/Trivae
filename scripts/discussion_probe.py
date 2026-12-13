"""Small synthetic discussion experiment. From the repo root run
uv run --extra dev python -m scripts.discussion_probe LABEL replay [pivot tail short window holdout exact]
Only replay is offline. Each additional case sends one real query. For pivot and
tail the SDK plays one or two scripted tool rounds before the live model takes over.
The fixed rounds consume the usual tool budgets and have no provider usage.
"""

import argparse
import asyncio
import json
import tempfile
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from agents.testing import ModelStep, ScriptedModel, function_call
from agents.tool_context import ToolContext
from openai.types.responses import ResponseReasoningItem

from tests.test_ingestion import make_message, write_export
from trivae.bootstrap.application import create_application
from trivae.capabilities.contracts import BEIJING_TIMEZONE, ExecutionScope
from trivae.config.dotenv import load_environment_file
from trivae.config.settings import load_settings
from trivae.evaluation.frozen_data import freeze_data
from trivae.evaluation.workspace import EvaluationWorkspace
from trivae.query.contracts import QueryRequest
from trivae.query.runtime import openai_tools as sdk
from trivae.query.runtime.contracts import RuntimeContext
from trivae.query.runtime.provider_models import _ObservedChatCompletionsModel
from trivae.retrieval.semantic.contracts import SemanticIndexStale

NOW = datetime(2026, 12, 12, 20, 43, tzinfo=BEIJING_TIMEZONE)
DAY = int(NOW.replace(hour=0, minute=0).timestamp()) * 1000
END = int(NOW.timestamp()) * 1000 + 1
CASES = {
    "short": "算法导论有啥重点",
    "window": "群里今天下午和晚上聊的算法导论的考点到底考什么？有哪些重点",
    "holdout": "夜骑活动怎么安排的？",
    "exact": "今天群里说的取件码是多少？",
}


async def seed(root):
    raw = root / "raw"
    raw.mkdir()
    items = []

    def add(name, seconds, content, who="小陶"):
        msg = make_message(name, len(items) + 1, DAY + seconds * 1000, content, sender_uid=who)
        msg["sender"]["groupCard"] = who
        items.append(msg)

    history = [
        "去年算法导论有图论题",
        "算法导论资料在北楼",
        "算法导论我准备了贪心证明",
        "算法导论上学期考了复杂度",
        "算法导论作业交了没",
        "去年的算法导论要复习最短路",
        "算法导论的旧卷在打印店",
    ]
    for i in range(14):
        add(f"past{i}", -86400 * (16 - i), history[i % 7], "阿星")
    add("old", -43000, "取件码是1001，夜骑活动在南门碰头，去年就走这条线")
    noise = ["二食堂还有面吗", "今天不去球场", "我借的伞呢", "刚到宿舍", "带上充电器", "谁有打印纸", "先去图书馆"]
    for i in range(42):
        add(
            f"ride{i}",
            16 * 3600 + i * 8,
            {
                0: "驿站取件码是7362",
                4: "补胎包我来带，周六改到北桥八点集合，沿河骑",
                6: "老路线施工，别去南门了",
                9: "大雨就取消，出发前再确认一下",
            }.get(i, noise[i % 7]),
            "木木" if i in (4, 6, 9) else f"同学{i % 6}",
        )
    add("rideQ", 17 * 3600, "夜骑活动还照老计划吗", "阿星")
    add("rideA", 17 * 3600 + 5, "看前面带补胎包的说法", "木木")
    for i in range(65):
        line = {
            0: "这次考试我押这些，下面慢慢发，仅供参考，没收到老师通知",
            23: "分治复习一下排序和线性选择",
            25: "DP 的图像压缩、LCS 我都准备",
            27: "回溯的 01 背包值得练",
            28: "TSP 我也会看",
            29: "这种题答的时候我按四步来",
            30: "第一步，先画出完整的树",
            35: "再汇总一次：①画完整树 ②解释剪枝的约束条件和限界函数 ③画剪枝后的树 ④写答案及解向量",
        }.get(i)
        add(f"study{i}", 18 * 3600 + 300 + 8 * i - (i == 35), line or noise[i % 7], "小陶" if line else f"同学{i % 6}")
    for i in range(45):
        add(f"chat{i}", 20 * 3600 + 1200 + 20 * i, noise[i % 7], f"同学{i % 6}")
    add("clue", 20 * 3600 + 39 * 60, "回溯我还没看懂，前面有讲吗", "阿星")
    add("question", 20 * 3600 + 39 * 60 + 20, "算法导论复习抓哪些重点呀", "阿星")
    add("future", (END - DAY + 999) // 1000, "回溯 考试 算法导论 夜骑活动 取件码 越界未来")
    write_export(raw, "test(100).json", items, chat_name="小组", peer_uid=None, version="5.5.64")
    other = [make_message("private", 1, DAY + 65000000, "回溯 考试 算法导论 夜骑活动 取件码 越界他群")]
    write_export(raw, "test(200).json", other, chat_name="其他", peer_uid=None, version="5.5.64")
    db = root / "synthetic.sqlite3"
    async with create_application(db) as app:
        app.import_directory(raw)
        app.rebuild_lexical_index()
    freeze_data(db, None, root / "fixture")
    return root / "fixture" / "freeze.json"


async def replay(app, scope):
    registry = app.capability_registry
    ctx = RuntimeContext(scope, registry, QueryRequest(CASES["short"], scope).available_capabilities, query_time=NOW)
    payloads = []

    async def call(adapter, **args):
        tool = adapter(registry).as_sdk_tool()
        key = str(len(payloads) + 1)
        ctx.allocate_tool_call_id(key)
        wrapper = ToolContext(context=ctx, tool_name=tool.name, tool_call_id=key, tool_arguments=json.dumps(args))
        payloads.append(await tool.on_invoke_tool(wrapper, wrapper.tool_arguments))
        return {item.message.source_message_id: h for h, item in ctx.tool_results[-1].model_messages()}

    first = await call(sdk.LexicalSearchSDKToolAdapter, keyword="算法导论", discussion=True, context_before=2)
    second = await call(sdk.HybridSearchSDKToolAdapter, keyword="算法导论", query=CASES["short"], context_before=8)
    direct = [{i.message.source_message_id for _, i in r.model_messages() if i.is_hit} for r in ctx.tool_results]
    assert direct[0] == direct[1] and len(direct[0]) == 15
    assert "clue" in first and len(second.keys() - first.keys()) == 6
    expanded = await call(
        sdk.LexicalSearchSDKToolAdapter, keyword="回溯", discussion=True, context_before=8, context_after=8
    )
    assert {"study23", "study25", "study27", "study28", "study35"} <= expanded.keys()
    # Separate reading path so prior evidence cannot supply the missing tail.
    ctx = RuntimeContext(scope, registry, ctx.available_capabilities, query_time=NOW)
    anchors = await call(sdk.LexicalSearchSDKToolAdapter, keyword="考试", calendar="today", discussion=True)
    page = await call(
        sdk.GetMessageContextSDKToolAdapter, source_id=anchors["study0"], context_after=30, context_before=0
    )
    assert "study30" in page and "study35" not in page
    tail = await call(sdk.GetMessageContextSDKToolAdapter, source_id=page["study30"], context_after=8, context_before=0)
    assert "study35" in tail
    return {"payloads": payloads}


def prefix(case):
    if case == "pivot":
        return [
            ModelStep(
                output=[
                    function_call(
                        "lexical_search", dict(keyword="算法导论", discussion=True, context_before=2), call_id="lex"
                    ),
                    function_call(
                        "hybrid_search", dict(keyword="算法导论", query=CASES["short"], context_before=8), call_id="hyb"
                    ),
                ]
            )
        ]
    if case == "tail":
        return [
            ModelStep(output=[function_call("lexical_search", dict(keyword="考试", discussion=True), call_id="find")]),
            ModelStep(
                output=[
                    function_call(
                        "get_message_context",
                        dict(source_id="m1-1", context_before=0, context_after=30),
                        call_id="read",
                    )
                ]
            ),
        ]
    return []


async def query(app, scope, case):
    payloads = []
    serialize = sdk.serialize_projection

    def capture(payload):
        value = serialize(payload)
        payloads.append(json.loads(value))
        return value

    steps = prefix(case)
    real = _ObservedChatCompletionsModel.stream_response
    turns = 0

    async def stream(model, *args, **kwargs):
        nonlocal turns
        turns += 1
        if turns <= len(steps):
            # DeepSeek requires the field on each scripted assistant tool turn.
            blank = ResponseReasoningItem(
                id=f"fixture{turns}", type="reasoning", summary=[{"type": "summary_text", "text": "…"}]
            )
            step = ModelStep(output=[blank, *steps[turns - 1].output])
            return_stream = ScriptedModel([step]).stream_response(*args, **kwargs)
        else:
            return_stream = real(model, *args, **kwargs)
        async for event in return_stream:
            yield event

    question = CASES[{"pivot": "short", "tail": "window"}.get(case, case)]
    with (
        patch.object(sdk, "serialize_projection", capture),
        patch.object(_ObservedChatCompletionsModel, "stream_response", stream),
    ):
        start = time.monotonic()
        result = await asyncio.wait_for(app.query(QueryRequest(question, scope)), timeout=180)
        elapsed = time.monotonic() - start
    run = result.runtime_result
    calls = []
    for call, record in zip(run.tool_calls, run.tool_results, strict=True):
        shown = {}
        for handle, item in record.model_messages():
            msg = item.message
            assert msg.session_id == "qq:100" and msg.timestamp < END
            assert scope.start_timestamp is None or msg.timestamp >= scope.start_timestamp
            shown[handle] = msg.source_message_id
        calls.append(dict(tool=record.tool_name, round=call.round, query=record.query_scope_snapshot, shown=shown))
    assert len(calls) == len(payloads)
    if case == "pivot":
        assert "clue" in calls[0]["shown"].values() and "study35" not in calls[1]["shown"].values()
    if case == "tail":
        assert "study30" in calls[1]["shown"].values() and "study35" not in calls[1]["shown"].values()
    return dict(
        scripted=len(steps),
        model=run.model,
        seconds=round(elapsed, 2),
        usage=run.usage,
        rounds=run.tool_rounds,
        trace=result.trace_id,
        status=result.execution_status,
        answer=result.final_answer,
        raw=result.runtime_answer,
        calls=calls,
        payloads=payloads,
    )


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("label")
    parser.add_argument("cases", nargs="+", choices=["replay", "pivot", "tail", *CASES])
    args = parser.parse_args()
    if Path(args.label).name != args.label or args.label in ("", "..") or len(set(args.cases)) != len(args.cases):
        parser.error("Use a new directory name and distinct cases")
    output = Path("data/evaluation/followup") / args.label
    output.mkdir(parents=True, exist_ok=False)
    if args.cases != ["replay"]:
        load_environment_file()
    failed = False
    with tempfile.TemporaryDirectory() as directory:
        fixture = await seed(Path(directory))
        for case in args.cases:
            start = DAY + 43200000 if case in ("window", "tail") else DAY if case == "exact" else None
            scope = ExecutionScope(("qq:100",), start, END)
            settings = None if case == "replay" else load_settings(model_id="deepseek-flash")
            with (
                EvaluationWorkspace.create(fixture) as ws,
                patch(
                    "trivae.retrieval.semantic.retrieval.SemanticRetrieval.search",
                    side_effect=SemanticIndexStale("fixture"),
                ),
                patch("trivae.query.runtime.contracts.datetime", wraps=datetime) as clock,
            ):
                clock.now.return_value = NOW
                async with create_application(ws.database_path, agent_settings=settings) as app:
                    data = await replay(app, scope) if case == "replay" else await query(app, scope, case)
                    if trace_id := data.get("trace"):
                        trace = asdict(app.read_trace(trace_id))
                        (output / f"{case}.trace.json").write_text(json.dumps(trace, ensure_ascii=False, indent=2))
                (output / f"{case}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2))
                ws.mark_results_persisted()
                if case != "replay" and data["status"] != "completed":
                    failed = True
                print(case, {k: v for k, v in data.items() if k not in ("payloads", "calls", "raw")}, flush=True)

    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
