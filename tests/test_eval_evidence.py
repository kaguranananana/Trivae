"""Regression checks for evidence inventories and replay dates."""
from dataclasses import replace
from itertools import chain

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


def test_evidence_groups_separate_alternatives_preview_and_unavailable(tmp_path):
    import sqlite3
    from contextlib import closing

    import pytest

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
    with closing(sqlite3.connect(tmp_path / "test.db")) as db:
        db.execute("CREATE TABLE messages(internal_message_id, session_id, timestamp, content_text)")
        db.executemany("INSERT INTO messages VALUES (?, 'session:test', 1, 'text')", [(r.evidence_id,) for r in refs[1:-1]])
        row = finding_record(db, case, f, inv)
        assert [g["status"] for g in row["groups"]] == [
            "full", "preview_only", "not_projected", "not_returned", "unknown", "unavailable"
        ]
        assert finding_record(db, case, f, _inventory({}))["groups"][1]["status"] == "unknown"
        db.execute("UPDATE messages SET session_id='outside'")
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

    import pytest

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
    assert main(args) == 0
    report = json.loads(target.read_text())
    assert report["counts"] == {"undelivered": 1}
    assert report["estimated_run_cny"] is None and report["estimated_new_calls_cny"] == 0
    assert main(args) == 1
    assert main([*args, "--output", str(tmp_path / "new.json"), "--live"]) == 1
