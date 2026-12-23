"""Regression checks for evidence inventories and replay dates."""
from dataclasses import replace
from itertools import chain

import pytest

from tests.test_evidence import _artifact, _message, _message_source, _record
from trivae.evaluation.checks import query_result_snapshot
from trivae.query.contracts import QueryResult
from trivae.query.runtime.contracts import RuntimeResult


def test_inventory_keeps_ids_beyond_summary_caps_and_distinguishes_unknown_projection():
    record = _record()
    items = tuple(
        replace(record.message_items[0], result_item_id=str(i),
                message=_message(internal_message_id=f"qq:100:m{i}"), is_hit=i < 100)
        for i in range(1, 402)
    )
    projected = replace(record, message_items=items, projected_message_handles=frozenset({"m1-1", "m1-401"}))
    unknown = replace(record, tool_call_id="run-current/tool-call/2", message_items=items[1:2])
    rt = RuntimeResult("answer", "fake", "fake", "completed", (), tool_results=(projected, unknown))
    result = QueryResult(rt, answer_artifact=_artifact(_message_source(record)))
    snapshot = query_result_snapshot(result)
    assert snapshot["retrieval_calls"]["calls"][0]["omitted_direct_ids"] > 0
    inv = snapshot["message_inventory"]
    assert len(set(chain.from_iterable(inv["returned"]))) == 401
    assert set(chain.from_iterable(inv["visible"])) == {"qq:100:m1", "qq:100:m401"}
    assert inv["unknown_visibility"] == [["qq:100:m2"]]
    assert inv["cited"] == [["qq:100:m1"]]
    assert "qq:100:m401" not in set(chain.from_iterable(inv["direct"]))


def test_evidence_groups_separate_alternatives_preview_and_unavailable():
    from types import SimpleNamespace
    from unittest.mock import Mock

    from tests.test_evaluation import _case
    from trivae.evaluation.contracts import EvaluationContractError
    from trivae.evaluation.diagnosis import _inventory, finding_record

    case = _case()
    f = case.reference_findings[0]
    refs = tuple(
        replace(f.reference_evidence[0], evidence_id=mid, locator={"message_id": mid, "group": group})
        for mid, group in (("missing", "one"), ("shown", "one"), ("preview", "two"),
                           ("clipped", "three"), ("missed", "four"), ("unknown", "five"), ("gone", "six"))
    )
    f = replace(f, reference_evidence=refs)
    inv = _inventory({"message_inventory": {
        "returned": [["shown", "preview", "clipped", "unknown"]], "visible": [["shown", "preview"]],
        "full": [["shown"]], "unknown_visibility": [["unknown"]], "cited": [],
    }})
    db = Mock()
    message = SimpleNamespace(session_id="session:test", timestamp=1, normalized_content="text")
    db.read_message_by_id.side_effect = lambda mid: None if mid in {"missing", "gone"} else message
    row = finding_record(db, case, f, inv)
    assert [g["status"] for g in row["groups"]] == [
        "full", "preview_only", "not_projected", "not_returned", "unknown", "unavailable"
    ]
    assert finding_record(db, case, f, _inventory({}))["groups"][1]["status"] == "unknown"
    message.session_id = "outside"
    with pytest.raises(EvaluationContractError, match="outside query scope"):
        finding_record(db, case, f, inv)
    with pytest.raises(EvaluationContractError, match="exceeds"):
        _inventory({"message_inventory": {"returned": [], "visible": [["not-returned"]]}})


def test_gap_diagnosis_never_infers_an_omission_from_missing_citations():
    from trivae.evaluation.diagnosis import diagnosis

    finding = {"groups": [{"status": "full"}]}
    assert diagnosis(finding, delivered=True, structured=False) == "not_judged"
    finding["verdict"] = {"state": "遗漏"}
    assert diagnosis(finding, delivered=False, structured=False) == "undelivered"
    assert diagnosis(finding, delivered=True, structured=False) == "answer"
    finding["groups"].append({"status": "not_returned"})
    assert diagnosis(finding, delivered=True, structured=True) == "review"
    assert diagnosis(finding, delivered=True, structured=False) == "not_returned"
    finding["verdict"] = {"state": "完整"}
    assert diagnosis(finding, delivered=True, structured=False) == "covered"


def test_judge_rejects_bad_line_numbers_and_can_replay_without_payment(tmp_path, monkeypatch):
    import asyncio
    import json

    from trivae.config.settings import ModelSettings
    from trivae.evaluation import finding_judge
    from trivae.evaluation.contracts import EvaluationContractError
    from trivae.query.runtime.model_completion import ModelCompletion

    row = {"question": "Q", "time_context": None, "answer": "a。[[cite:1]]b。",
           "findings": [{"id": "A", "fact": "first", "groups": [{"status": "not_projected"}]}]}
    settings = ModelSettings("secret", "https://example.com", "deepseek", "deepseek-flash", 3)
    requests = []
    check = {"id": "A", "lines": [2], "state": "部分", "reason": "second"}
    response = json.dumps({"checks": [check]})

    async def run_model(settings, *, system_prompt, user_prompt):
        requests.append(user_prompt)
        return ModelCompletion(response, "fixture", "flash", {}, "stop", {"total_tokens": 8}, 1)

    monkeypatch.setattr(finding_judge, "complete_json", run_model)
    with pytest.raises(EvaluationContractError, match="not cached"):
        asyncio.run(finding_judge._judge(row, settings, tmp_path, False))
    asyncio.run(finding_judge._judge(row, settings, tmp_path, True))
    assert not row["judge"]["cached"]
    asyncio.run(finding_judge._judge(row, settings, tmp_path, False))
    assert row["judge"]["cached"] and len(requests) == 1
    assert "not_projected" not in requests[0] and "cite:" not in requests[0]
    assert row["findings"][0]["verdict"]["quotes"] == ["b。"]
    for indices in ([True], [3], [0], [1, 1], []):
        content = json.dumps({"checks": [{**check, "lines": indices}]})
        assert finding_judge.parse_checks(content, ["A"], ["a", "b"])[0]["state"] == "无法判断"
    with pytest.raises(EvaluationContractError, match="Unexpected"):
        finding_judge.parse_checks(response, ["B"], ["a", "b"])


def test_cost_respects_cache_reasoning_and_missing_data():
    from trivae.evaluation.finding_judge import estimate_cny

    rates = [0.02, 1, 4]
    assert estimate_cny({"input_tokens": 200, "output_tokens": 50, "cached_input_tokens": 100,
                         "reasoning_tokens": 40}, rates) == 0.000302
    assert estimate_cny({"prompt_tokens": 200, "completion_tokens": 50, "prompt_cache_hit_tokens": 100}, rates) == 0.000302
    assert estimate_cny({"prompt_tokens": 200, "completion_tokens": 50}, rates) is None
    assert estimate_cny({"input_tokens": 20, "output_tokens": 50, "cached_input_tokens": 100}, rates) is None


def test_cli_replays_a_failed_run_without_calling_the_judge(tmp_path):
    import json
    import os
    import stat

    from tests.test_evaluation import _case
    from tests.test_evaluation_platform import _local_run, _make_data
    from trivae.evaluation.contracts import DatasetSnapshot
    from trivae.evaluation.frozen_data import freeze_data
    from trivae.interfaces.cli import main

    canonical, _ = _make_data(tmp_path)
    frozen = freeze_data(canonical, None, tmp_path / "freeze")
    case = _case(snapshot=DatasetSnapshot.from_dict(frozen["snapshot"]))
    case = replace(case, reference_findings=(replace(case.reference_findings[0], reference_evidence=()),))
    run = _local_run(tmp_path, case=case)
    manifest = {"snapshot": frozen["snapshot"], "freeze_id": frozen["freeze_id"], "cases": [case.to_dict()],
                "runs": [{"run_id": run.run_id, "case": case.identity, "trace_id": run.trace_id}]}
    (tmp_path / "experiment.json").write_text(json.dumps(manifest))
    (tmp_path / "runs.json").write_text(json.dumps([run.to_dict()]))
    target = tmp_path / "audit.json"
    args = ["eval", "diagnose", "--record-dir", str(tmp_path), "--output", str(target),
            "--freeze-manifest", str(tmp_path / "freeze/freeze.json"), "--rates-cny", "0.02", "1", "4"]
    old_mask = os.umask(0o022)
    try:
        assert main(args) == 0
    finally:
        os.umask(old_mask)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    report = json.loads(target.read_text())
    assert report["counts"] == {"undelivered": 1}
    assert report["estimated_run_cny"] is None and report["estimated_new_calls_cny"] == 0
    assert main(args) == 1
    assert main([*args, "--output", str(tmp_path / "new.json"), "--live"]) == 1


def test_run_and_result_must_match_before_diagnosis(tmp_path):
    import json

    from tests.test_evaluation import _case
    from tests.test_evaluation_platform import _local_run, _make_data
    from trivae.evaluation.contracts import DatasetSnapshot, EvaluationContractError
    from trivae.evaluation.diagnosis import evidence_records
    from trivae.evaluation.frozen_data import freeze_data

    canonical, _ = _make_data(tmp_path)
    frozen = freeze_data(canonical, None, tmp_path / "freeze")
    case = replace(_case(snapshot=DatasetSnapshot.from_dict(frozen["snapshot"])), reference_findings=())
    run = _local_run(tmp_path, case=case)
    manifest = {"snapshot": frozen["snapshot"], "freeze_id": frozen["freeze_id"], "cases": [case.to_dict()],
                "runs": [{"run_id": run.run_id, "case": case.identity, "trace_id": run.trace_id}]}
    (tmp_path / "experiment.json").write_text(json.dumps(manifest))
    for section, field, value in (("query_result", "trace_id", "another"),
                                  ("query_request", "scope", {}), ("query_request", "request_id", "another")):
        record = run.to_dict()
        record[section][field] = value
        (tmp_path / "runs.json").write_text(json.dumps([record]))
        with pytest.raises(EvaluationContractError, match="does not match"):
            evidence_records(tmp_path, tmp_path / "freeze/freeze.json")


def _judge_input(question="Q"):
    return {"question": question, "time_context": None, "answer": "a。",
            "findings": [{"id": "A", "fact": "first", "groups": []}], "tool_behavior": {},
            "provider": "deepseek", "model": "deepseek-flash", "delivered": True,
            "usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 1}}


def test_live_judges_share_one_receipt_and_never_publish_partial_json(tmp_path, monkeypatch):
    import asyncio
    import json

    from trivae.config.settings import load_settings
    from trivae.evaluation import finding_judge
    from trivae.query.runtime.model_completion import ModelCompletion

    settings = load_settings({"DEEPSEEK_API_KEY": "fixture"}, model_id="deepseek-flash")
    calls = []

    async def model(*args, **kwargs):
        calls.append(1)
        await asyncio.sleep(0.01)
        return ModelCompletion('{"checks":[{"id":"A","state":"完整","reason":"ok","lines":[1]}]}',
                               settings.provider, settings.model_name, {}, "stop", _judge_input()["usage"], 10)

    monkeypatch.setattr(finding_judge, "complete_json", model)
    rows = [_judge_input(), _judge_input()]

    async def concurrent():
        await asyncio.gather(*(finding_judge._judge(r, settings, tmp_path, True) for r in rows))

    asyncio.run(concurrent())
    assert len(calls) == 1
    assert sorted(r["judge"]["cached"] for r in rows) == [False, True]
    monkeypatch.setattr(finding_judge, "evidence_records", lambda *_: [_judge_input(), _judge_input()])
    report = asyncio.run(finding_judge.diagnose(tmp_path, tmp_path, judge=settings, cache=tmp_path,
                                               live=False, prices=[0.02, 1, 4]))
    assert report["estimated_run_cny"] == 0.000042  # two queries, one judge receipt
    assert report["estimated_new_calls_cny"] == 0

    def interrupt(entry, stream, **kwargs):
        stream.write("{")
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(json, "dump", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            asyncio.run(finding_judge._judge(_judge_input("new"), settings, tmp_path, True))
    assert len(list(tmp_path.glob("*.json"))) == 1
    asyncio.run(finding_judge._judge(_judge_input("new"), settings, tmp_path, True))


@pytest.mark.parametrize("content", ["  \n ", None])
def test_empty_judge_receipt_is_invalid_but_metered_and_reused(tmp_path, monkeypatch, content):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from trivae.config.settings import load_settings
    from trivae.evaluation import finding_judge
    from trivae.query.runtime import model_completion

    settings = load_settings({"DEEPSEEK_API_KEY": "fixture"}, model_id="deepseek-flash")
    async def _empty_stream(**_kwargs):
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content=content), finish_reason="stop")],
            usage=SimpleNamespace(model_dump=lambda **_: _judge_input()["usage"]),
        )

    client = MagicMock()
    client.return_value.__aenter__.return_value.base_url = "https://api.deepseek.com"
    create = client.return_value.__aenter__.return_value.chat.completions.create
    create.side_effect = lambda **kwargs: _empty_stream(**kwargs)
    monkeypatch.setattr(model_completion, "AsyncOpenAI", client)
    monkeypatch.setattr(finding_judge, "evidence_records", lambda *_: [_judge_input(), _judge_input()])
    for live, cached in ((True, False), (True, True), (False, True)):
        report = asyncio.run(finding_judge.diagnose(tmp_path, tmp_path, judge=settings, cache=tmp_path,
                                                   live=live, prices=[0.02, 1, 4]))
        assert create.await_count == 1
        assert [r["judge"]["status"] for r in report["runs"]] == ["invalid", "invalid"]
        assert [r["judge"]["cached"] for r in report["runs"]] == [cached, True]
        assert report["counts"] == {"not_judged": 2}
        assert report["estimated_run_cny"] == 0.000042
        assert report["estimated_new_calls_cny"] == (0 if cached else 0.000014)


def test_terminal_provider_error_preserves_diagnosis_and_prevents_further_calls(tmp_path, monkeypatch):
    import asyncio
    import json
    from unittest.mock import AsyncMock

    from trivae.config.settings import load_settings
    from trivae.evaluation import finding_judge
    from trivae.query.runtime.chatgpt_responses import ChatGPTResponsesError

    settings = load_settings({}, model_id="gpt-plus")
    error = ChatGPTResponsesError("quota_exceeded", "private body", {"status_code": 429})
    model = AsyncMock(side_effect=error)
    monkeypatch.setattr(finding_judge, "complete_json", model)
    monkeypatch.setattr(finding_judge, "evidence_records", lambda *_: [_judge_input(), _judge_input("next")])
    report = asyncio.run(finding_judge.diagnose(tmp_path, tmp_path, judge=settings, cache=tmp_path, live=True))
    assert model.await_count == 1
    assert [r["judge"]["status"] for r in report["runs"]] == ["failed", "skipped"]
    assert report["counts"] == {"not_judged": 2}
    assert "private body" not in json.dumps(report)
    assert not list(tmp_path.glob("*.json"))


def test_historical_case_requires_a_cutoff_if_snapshot_includes_future_rows(tmp_path):
    from tests.test_evaluation import _case
    from tests.test_evaluation_platform import _local_run
    from trivae.evaluation.contracts import EvaluationContractError

    case = replace(_case(), reference_findings=(), time_context={"as_of": "1970-01-01T00:00:00.200+00:00"})
    with pytest.raises(EvaluationContractError, match="end_timestamp"):
        _local_run(tmp_path, case)
    limited = replace(case, data_access_scope=replace(case.data_access_scope, end_timestamp=201))
    assert _local_run(tmp_path, limited).query_request["scope"]["end_timestamp"] == 201


def test_numeric_review_requires_a_different_quantity_in_the_same_citation_group():
    from types import SimpleNamespace
    from unittest.mock import Mock

    from tests.test_evaluation import _case
    from trivae.evaluation.contracts import EvaluationContractError
    from trivae.evaluation.diagnosis import _quantity_review

    db = Mock()
    bodies = {"b": "排队两小时，三次重试。", "a": "换个入口后只要 3 小时。"}
    db.read_message_by_id.side_effect = lambda mid: SimpleNamespace(
        normalized_content=bodies[mid], timestamp=100, session_id="session:test",
    )
    projected = {"total": 1, "omitted": 0, "sources": [
        {"message_ids": ["b", "a", "b"], "structured_locator_kinds": []},
    ]}
    cited = set(bodies)
    answer = ("排队三小时[[cite:1]]。排队 2 小时[[cite:1]]。"
              "排队三小时[[cite:1]][[cite:2]]。一两小时[[cite:1]]。"
              "第二次尝试[[cite:1]]。第 2 次重试[[cite:1]]。另外 5 分钟[[cite:1]]。2.0 小时[[cite:1]]。2–3小时[[cite:1]]。2 – 3 小时[[cite:1]]。")
    report = _quantity_review(db, _case(), answer, projected, cited)
    assert report == [{"claim": "排队三小时", "quantity": "三小时", "source_quantities": ["两小时"],
                       "citation_indices": [1]}]
    assert _quantity_review(db, _case(), "- 3 小时[[cite:1]]", projected, cited)[0]["quantity"] == "3 小时"
    assert _quantity_review(db, _case(), answer, projected, None) is None
    assert _quantity_review(db, _case(), answer, {**projected, "omitted": 1}, cited) is None
    assert _quantity_review(db, _case(), "耗时两小时[[cite:3]]", projected, cited) is None
    projected["sources"][0]["structured_locator_kinds"] = ["row"]
    assert _quantity_review(db, _case(), answer, projected, cited) is None
    projected["sources"][0]["structured_locator_kinds"] = []
    db.read_message_by_id.side_effect = None
    db.read_message_by_id.return_value = SimpleNamespace(session_id="another", timestamp=100, normalized_content="三次")
    with pytest.raises(EvaluationContractError, match="outside query scope"):
        _quantity_review(db, _case(), answer, projected, cited)


@pytest.mark.parametrize("quote", ["「排队三次。」", '"排队三次。"', "“排队三次！”", "**排队三次。**"])
def test_numeric_review_follows_finalized_inline_numbers_across_tool_calls(quote):
    from unittest.mock import Mock

    from tests.test_evaluation import _case
    from trivae.evaluation.diagnosis import _inventory, _quantity_review
    from trivae.query.evidence.recovery import finalize_answer_gracefully

    case = _case()
    scope = case.data_access_scope
    first = _record(scope=scope, message=_message(session_id="session:test", content="排队两次"))
    other = _message(session_id="session:test", internal_message_id="qq:100:m2", content="排队三次")
    second = replace(_record(scope=scope, message=other),
                     tool_call_id="run-current/tool-call/2", tool_result_id="run-current/tool-call/2/result")
    tools = (first, second)
    final = finalize_answer_gracefully(f"甲排队三次[m2-1]。有人说过两次。乙说{quote}[m1-1]。", run_id=first.run_id,
                                       tool_results=tools, scope=scope)
    assert final.diagnostics.status == "valid"
    rt = RuntimeResult("answer", "fake", "fake", "completed", (), tool_results=tools)
    snapshot = query_result_snapshot(QueryResult(rt, answer_artifact=final.artifact))
    db = Mock()
    db.read_message_by_id.side_effect = {m.message.internal_message_id: m.message for r in tools for m in r.message_items}.get
    review = _quantity_review(db, case, snapshot["answer_text"],
                              snapshot["evidence_sources"], _inventory(snapshot)["cited"])
    assert len(review) == 1 and review[0]["claim"] == f"乙说{quote}" and review[0]["source_quantities"] == ["两次"]
