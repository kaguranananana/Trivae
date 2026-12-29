"""Verify the evidence and clock sent by the shared query path, independently of model quality."""

import asyncio
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call

from tests.test_ingestion import make_message, write_export
from trivae.bootstrap.application import create_application
from trivae.capabilities.contracts import ExecutionScope
from trivae.capabilities.registry import CapabilityRegistry
from trivae.query.completion import CompletionResult
from trivae.query.contracts import QueryRequest
from trivae.query.runtime.contracts import RuntimeContext
from trivae.query.runtime.day_bounds import day_conditions
from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter
from trivae.query.runtime.prompt import build_runtime_dynamic_instructions, evidence_reminder

SWITCH = datetime(2026, 7, 31, 16, tzinfo=timezone.utc)  # Midnight in Beijing.
NOTICE = make_message("notice", 1, int(SWITCH.timestamp() * 1000) - 60_000, "值班8月1日起换小李，之前还是小周")


def _query(tmp_path, at, *, rows=(NOTICE,), channel="web", recovery=None):
    raw = tmp_path / "raw"
    raw.mkdir(parents=True)
    write_export(raw, "team(100).json", list(rows), chat_name="测试群", peer_uid=None, version="5.5.64")
    other = [make_message("x", 1, 1_700_000_000_000, "值班 越权信息")]
    write_export(raw, "other(200).json", other, chat_name="别的群", peer_uid=None, version="5.5.64")
    args = {"keyword": "值班", "context_before": 0, "context_after": 0}
    model = ScriptedModel([
        ModelStep(output=[function_call("lexical_search", args, call_id="search")]),
        ModelStep(output=[assistant_message("以群通知为准 [m1-1]。" if recovery is None else "   ")]),
    ])
    app = create_application(tmp_path / "chat.sqlite3", runtime_channel=channel)
    try:
        app.import_directory(raw)
        app.rebuild_lexical_index()
        runtime = recovery or OpenAIAgentsRuntimeAdapter
        app._agent_runtime = runtime(app.capability_registry, model=model, max_turns=3, max_tool_rounds=1)
        scope = ExecutionScope(allowed_session_ids=("qq:100",), end_timestamp=int(at.timestamp() * 1000) + 1)
        result = asyncio.run(app.query(QueryRequest(
            "现在谁值班？", scope, evaluation_time=at, available_capabilities=("lexical_search",),
        )))
        assert len(model.calls) == 2 and result.is_successful
        assert "越权信息" not in str(model.calls[1].input)
        return model.calls, result.runtime_result.tool_results[0]
    finally:
        app.close()


def _search_output(call):
    output, = [item["output"] for item in call.input if item.get("type") == "function_call_output"]
    return output


def test_same_visible_notice_distinguishes_instants_across_local_midnight(tmp_path):
    before, first = _query(tmp_path / "before", SWITCH - timedelta(milliseconds=1), channel="onebot")
    after, second = _query(tmp_path / "after", SWITCH)
    for calls, record, instant in (
        (before, first, "2026-07-31 23:59:59.999"),
        (after, second, "2026-08-01 00:00:00.000"),
    ):
        assert [item.message.source_message_id for _, item in record.model_messages()] == ["notice"]
        assert all(instant in c.input[-1]["content"] for c in calls)
        assert all(instant not in c.system_instructions for c in calls)
        assert all(c.input[0] == {"role": "user", "content": "现在谁值班？"} for c in calls)
        # The host can repeat an untrusted question after evidence without promoting its role.
        recap, = [m for m in calls[-1].input[1:] if m.get("role") == "user"]
        assert instant in recap["content"] and "现在谁值班？" in recap["content"]
        assert "现在谁值班？" not in str(calls[-1].input[-1])
        assert not any(m.get("role") == "user" for m in calls[0].input[1:])
    assert before[0].system_instructions == after[0].system_instructions
    assert _search_output(before[1]) == _search_output(after[1])


def test_empty_answer_recovery_reuses_the_original_instant(tmp_path):
    prompts = []

    class RecoveringRuntime(OpenAIAgentsRuntimeAdapter):
        @property
        def _supports_provider_completion(self) -> bool:
            return True

        async def complete_recovery_text_with_observation(self, prompt: str) -> CompletionResult:
            prompts.append(prompt)
            return CompletionResult("依据值班通知 [m1-1]。")

    calls, _ = _query(tmp_path, SWITCH, recovery=RecoveringRuntime)
    assert len(prompts) == 1
    assert "2026-08-01 00:00:00.000" in prompts[0]
    assert "2026-08-01 00:00:00.000" in calls[-1].input[-1]["content"]
    assert "越权信息" not in prompts[0] and "[m1-1]" in prompts[0]


def test_months_exclude_unprojected_messages_hidden_groups_and_future(tmp_path):
    rows = [
        make_message(str(i), i, int(datetime(2026, m, 1, tzinfo=timezone.utc).timestamp() * 1000), "值班调整")
        for i, m in enumerate((3, 3, 6, 10), 1)
    ]
    calls, record = _query(tmp_path, SWITCH, rows=rows)
    transcript = json.loads(_search_output(calls[1]))["data"]["transcript"]
    assert "2026-10" not in transcript
    tail = calls[1].input[-1]["content"]
    assert "2026-03, 2026-06" in tail
    assert "2026-10" not in tail and "2023-11" not in tail

    visible = frozenset(h for h, item in record.model_messages() if item.message.source_message_id == "3")
    assert len(visible) == 1
    note = build_runtime_dynamic_instructions(
        query_time=SWITCH, consumed_tool_rounds=1, max_tool_rounds=3,
        tool_results=(replace(record, projected_message_handles=visible),),
        finalizing=False, tool_result_budget_exhausted=False,
    )
    assert "2026-06" in note
    assert "2026-03" not in note
    hidden = replace(record, projected_message_handles=frozenset())
    assert evidence_reminder(_context("哪天？谁去？", [hidden])) is None
    assert evidence_reminder(_context("长" * 513, [record])) is None


def _context(question, records=(), available=("lexical_search",)):
    return RuntimeContext(
        question=question, query_time=SWITCH, scope=ExecutionScope(), capability_registry=CapabilityRegistry(),
        available_capabilities=available, tool_results=list(records),
    )


def test_search_reminder_only_for_short_multi_question_requests_with_lexical_search():
    question = "两场会议分别在哪？有几个人参加？"
    assert evidence_reminder(_context(question)) is not None
    assert evidence_reminder(_context(question, available=("get_recent_messages",))) is None
    for single in ("这是什么？？？", "这是什么？谢谢", "查 https://example.org?q=x 的反馈？"):
        assert evidence_reminder(_context(single)) is None


def test_day_conditions_apply_until_but_not_including_the_first_day(tmp_path):
    _, record = _query(tmp_path, SWITCH, rows=[
        make_message("date", 1, 1_780_000_000_000, "值班十月二十一号之前找小李，从10月21日起改为小周"),
    ])
    day = date(2026, 10, 21)
    for offset, expected in ((-30, [True, False]), (-1, [True, False]), (0, [False, True]), (15, [False, True])):
        facts = day_conditions([record], day + timedelta(days=offset))
        assert [f.includes_query_day for f in facts] == expected
        assert all(f.assumed_year and f.day == day and f.handle == "m1-1" for f in facts)
    assert not day_conditions([record], date(2027, 1, 1))
    assert not day_conditions([replace(record, projected_message_handles=frozenset())], day)
    assert not day_conditions([replace(record, full_message_handles=frozenset())], day)


def test_explicit_year_invalid_dates_and_ordinary_mentions(tmp_path):
    _, record = _query(tmp_path, SWITCH, rows=[
        make_message("explicit", 1, 1_780_000_000_000, "值班从2027年1月1日起调整"),
        make_message("invalid", 2, 1_780_000_001_000, "值班2月30日之前"),
        make_message("relative", 3, 1_780_000_002_000, "值班明年1月1日起"),
        make_message("hour", 4, 1_780_000_003_000, "值班8月1日15时开始"),
    ])
    for day, expected in ((date(2026, 12, 31), False), (date(2027, 1, 1), True)):
        fact, = day_conditions([record], day)
        assert fact.day == date(2027, 1, 1) and not fact.assumed_year
        assert fact.includes_query_day is expected
        assert record.resolve_source_handle(fact.handle)[1].message.source_message_id == "explicit"


def test_date_mentions_in_leads_do_not_establish_an_effective_rule(tmp_path):
    _, record = _query(tmp_path, SWITCH, rows=[
        make_message("date", 1, 1_780_000_000_000, "值班八月二号有变化"),
    ])
    day = date(2026, 8, 2)
    assert not day_conditions([record], day)
    lead = replace(record, query_scope_snapshot={**record.query_scope_snapshot, "discussion_fallback": "值班"})
    fact, = day_conditions([lead], day)
    assert fact.day == day and fact.includes_query_day is None


def test_reply_lookup_needs_both_tools_and_does_not_prompt_for_an_ordinary_statement():
    capabilities = ("lexical_search", "get_message_context")
    assert evidence_reminder(_context("有直接回复吗？", available=capabilities)) is not None
    assert evidence_reminder(_context("有直接回复吗？")) is None
    assert evidence_reminder(_context("不用回复。", available=capabilities)) is None


def test_year_rollover_and_finite_ranges_never_become_open_ended_rules(tmp_path):
    _, record = _query(tmp_path, SWITCH)
    handle, original = next(record.model_messages())
    assert handle in record.full_message_handles

    def conditions(posted, as_of, text):
        message = replace(
            original.message, timestamp=int(posted.timestamp() * 1000), normalized_content=text,
        )
        item = replace(original, message=message)
        return day_conditions([replace(record, message_items=(item,))], as_of)

    dec = datetime(2026, 12, 20, tzinfo=timezone.utc)
    for expression in ("1月5日起换小李", "一月五号之前仍是小周"):
        assert not conditions(dec, date(2026, 12, 29), expression)
    explicit, = conditions(dec, date(2026, 12, 29), "从2027年1月5日起换小李")
    assert explicit.includes_query_day is False
    for text in ("值班9月29日起至10月8日由小李负责", "10月1日起，至8日结束", "9月29日起为期十天"):
        assert not conditions(SWITCH, date(2026, 10, 20), text)
