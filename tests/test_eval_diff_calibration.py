from __future__ import annotations

import asyncio
import json
import os
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from evaluation.synthetic.run_demo import run_deterministic_demo
from tests.test_evaluation import _case, _trace
from tests.test_evidence import _message, _record
from trivae.config.settings import ModelSettings
from trivae.evaluation import finding_judge
from trivae.evaluation.calibration import export_calibration_sheet, score_calibration
from trivae.evaluation.checks import operational_measurements, query_result_snapshot
from trivae.evaluation.contracts import EvaluationContractError
from trivae.evaluation.diff import diff_diagnoses
from trivae.evaluation.diff_render import render_diff_html, render_diff_markdown
from trivae.evaluation.experiment_manifest import compare_experiments
from trivae.evaluation.runner import EvaluationRunner
from trivae.evaluation.store import SQLiteEvaluationStore
from trivae.evaluation.variant import ControlledVariant
from trivae.interfaces.cli import main
from trivae.observability.contracts import TraceTimelineItem
from trivae.query.contracts import QueryRequest, QueryResult
from trivae.query.evidence.recovery import finalize_answer_gracefully
from trivae.query.runtime.contracts import RuntimeResult, RuntimeToolCall
from trivae.query.runtime.model_completion import ModelCompletion


def test_variant_sandbox_contract_and_legacy_field_compat(tmp_path: Path) -> None:
    with pytest.raises(EvaluationContractError, match="run_python_analysis"):
        ControlledVariant(
            variant_id="bad-sbx",
            code_version="abc123",
            provider="deepseek",
            model="deepseek-flash",
            available_tools=("lexical_search",),
            sandbox_enabled=True,
        )

    valid = ControlledVariant.from_dict({
        "variant_id": "sbx-on",
        "code_version": "abc123",
        "provider": "deepseek",
        "model": "deepseek-flash",
        "available_tools": ["lexical_search", "run_python_analysis"],
        "sandbox_enabled": True,
        "router_configuration": {"legacy": True},
        "planner_configuration": {"legacy": True},
    })
    assert valid.sandbox_enabled is True
    assert "router_configuration" not in valid.to_dict()
    assert "planner_configuration" not in valid.to_dict()
    assert valid.to_dict()["sandbox_enabled"] is True

    captured: list[QueryRequest] = []
    case = _case()
    trace = _trace(status="completed")
    store = SQLiteEvaluationStore(tmp_path / "eval.sqlite3")
    try:
        async def _exec(req: QueryRequest) -> QueryResult:
            captured.append(req)
            rt = RuntimeResult("ok", "deepseek", "deepseek-flash", "completed", (), tool_rounds=1)
            return QueryResult(rt, trace_id=trace.trace_id)

        runner = EvaluationRunner(
            query_executor=_exec,
            trace_reader=lambda _tid: trace,
            store=store,
            snapshot_resolver=lambda: case.dataset_snapshot,
        )
        runs = asyncio.run(runner.run_case(case, valid))
    finally:
        store.close()
    assert captured[0].sandbox_enabled is True
    assert runs[0].query_request["sandbox_enabled"] is True


def test_sandbox_measurements_and_tool_behavior_capture() -> None:
    rt = RuntimeResult(
        final_answer=None,
        provider="test",
        model="m",
        termination="completed",
        tool_calls=(
            RuntimeToolCall("run_python_analysis", "ok", round=1),
            RuntimeToolCall("web_search", "ok", round=2),
        ),
        tool_rounds=2,
    )
    trace = replace(
        _trace(status="completed"),
        timeline=(
            TraceTimelineItem(
                sequence=1,
                stage="tool",
                operation="tool.call.completed",
                phase="completed",
                operation_id="op1",
                parent_operation_id=None,
                outcome="ok",
                duration_ms=42.5,
                limitations=(),
                payload={
                    "tool_name": "run_python_analysis",
                    "execution_mode": "warm_pool",
                    "slice_cache_hit": True,
                    "slice_truncated": False,
                    "exported_messages": 120,
                    "total_matching_messages": 120,
                },
            ),
            TraceTimelineItem(
                sequence=2,
                stage="tool",
                operation="tool.call.failed",
                phase="failed",
                operation_id="op2",
                parent_operation_id=None,
                outcome="error",
                duration_ms=10.0,
                limitations=(),
                payload={"tool_name": "run_python_analysis", "error_code": "SANDBOX_TIMEOUT"},
            ),
        ),
    )
    result = QueryResult(rt, trace_id=trace.trace_id)
    snap = query_result_snapshot(result)
    assert snap is not None
    tb = snap["runtime"]["tool_behavior"]  # type: ignore[index]
    assert tb["sandbox_tool_sequence"] == ["run_python_analysis"]
    assert tb["web_tool_sequence"] == ["web_search"]

    meas = operational_measurements(result, trace)
    assert meas["sandbox"] == {
        "calls": 2,
        "completed": 1,
        "failed": 1,
        "execution_modes": ("warm_pool",),
        "slice_cache_hits": 1,
        "slice_truncated_calls": 0,
        "errors": ("SANDBOX_TIMEOUT",),
    }
    assert any(f["category"] == "sandbox" for f in meas["tool_result_facts"])  # type: ignore[union-attr]


def test_heterogeneous_pricing_and_faithfulness_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_evaluation_platform import _local_run, _make_data
    from trivae.evaluation.contracts import DatasetSnapshot
    from trivae.evaluation.frozen_data import freeze_data

    canonical, _ = _make_data(tmp_path)
    frozen = freeze_data(canonical, None, tmp_path / "freeze")
    case = _case(snapshot=DatasetSnapshot.from_dict(frozen["snapshot"]))
    scope = case.data_access_scope
    msg = _message(
        session_id="session:test",
        internal_message_id="qq:test:1",
        content="实测预热池把冷启动降到了 42ms。",
    )
    rec = _record(scope=scope, message=msg)
    final = finalize_answer_gracefully("预热池把冷启动降到了 42ms [m1-1]。", run_id=rec.run_id, tool_results=(rec,), scope=scope)
    assert final.diagnostics.status == "valid"

    run = _local_run(tmp_path, case=case)
    run_dict = run.to_dict()
    snapshot = query_result_snapshot(
        QueryResult(
            RuntimeResult(
                "预热池把冷启动降到了 42ms [m1-1]。",
                "zhipu",
                "glm-5.4",
                "completed",
                (RuntimeToolCall("run_python_analysis", "ok", round=1),),
                tool_results=(rec,),
                tool_rounds=1,
                usage={"input_tokens": 1000, "cached_input_tokens": 500, "output_tokens": 200},
            ),
            answer_artifact=final.artifact,
            trace_id=run.trace_id,
            finalization_diagnostics=final.diagnostics,
        )
    )
    run_dict["query_result"] = snapshot
    run_dict["operational_measurements"]["provider"] = "zhipu"
    run_dict["operational_measurements"]["model"] = "glm-5.4"
    run_dict["operational_measurements"]["usage"] = {"input_tokens": 1000, "cached_input_tokens": 500, "output_tokens": 200}

    manifest = {
        "snapshot": frozen["snapshot"],
        "freeze_id": frozen["freeze_id"],
        "cases": [case.to_dict()],
        "runs": [{"run_id": run.run_id, "case": case.identity, "trace_id": run.trace_id}],
    }
    rec_dir = tmp_path / "rec"
    rec_dir.mkdir()
    (rec_dir / "experiment.json").write_text(json.dumps(manifest), encoding="utf-8")
    (rec_dir / "runs.json").write_text(json.dumps([run_dict]), encoding="utf-8")

    judge_settings = ModelSettings("secret", "https://api.deepseek.com", "deepseek", "deepseek-flash", 3)
    calls: list[str] = []

    async def fake_complete(settings: ModelSettings, *, system_prompt: str, user_prompt: str) -> ModelCompletion:
        calls.append(system_prompt[:20])
        if "引用忠实度" in system_prompt:
            body = json.dumps({"checks": [{"id": "C1", "state": "supported", "reason": "原消息明确说明 42ms"}]})
        else:
            body = json.dumps({"checks": [{"id": case.reference_findings[0].finding_id, "state": "完整", "reason": "ok", "lines": [1]}]})
        return ModelCompletion(
            body, settings.provider, settings.model_name, {}, "stop",
            {"input_tokens": 400, "cached_input_tokens": 0, "output_tokens": 100}, 15.0,
        )

    monkeypatch.setattr(finding_judge, "complete_json", fake_complete)
    # Mock canonical read so synthetic message id resolves inside frozen workspace
    monkeypatch.setattr(
        "trivae.evaluation.diagnosis._read_message",
        lambda _db, _case, _mid: msg,
    )

    cache_dir = tmp_path / "cache"
    report = asyncio.run(
        finding_judge.diagnose(
            rec_dir,
            tmp_path / "freeze/freeze.json",
            judge=judge_settings,
            cache=cache_dir,
            live=True,
            agent_prices=[0.1, 1.0, 2.0],
            judge_prices=[0.02, 1.0, 4.0],
            check_faithfulness=True,
        )
    )
    assert len(calls) == 2
    assert "_cited_claims" not in report["runs"][0]
    assert report["runs"][0]["faithfulness"]["status"] == "completed"
    assert report["runs"][0]["faithfulness"]["counts"] == {"supported": 1}
    assert report["summary"]["faithfulness"]["support_rate"] == 1.0
    assert report["estimated_run_cny"] is not None and report["estimated_run_cny"] > 0

    # Replay from cache without live calls
    replayed = asyncio.run(
        finding_judge.diagnose(
            rec_dir,
            tmp_path / "freeze/freeze.json",
            judge=judge_settings,
            cache=cache_dir,
            live=False,
            agent_prices=[0.1, 1.0, 2.0],
            judge_prices=[0.02, 1.0, 4.0],
            check_faithfulness=True,
        )
    )
    assert len(calls) == 2
    assert replayed["estimated_new_calls_cny"] == 0.0


def _sample_report(states: dict[str, tuple[str, str]], *, repeat: int = 1, run_prefix: str = "run") -> dict[str, object]:
    runs = []
    for rep in range(repeat):
        for cid, (state, diag) in states.items():
            runs.append({
                "case": cid,
                "run_id": f"{run_prefix}-{cid}-{rep}",
                "trace_id": f"trace-{run_prefix}-{cid}-{rep}",
                "question": f"Question {cid}",
                "suite_tags": ["exact_lookup"] if cid.startswith("c1") else ["discussion"],
                "repetition": rep,
                "time_context": None,
                "terminal_status": "completed",
                "finalization_status": "valid",
                "hard_checks_passed": True,
                "failed_hard_checks": [],
                "latency_ms": 1000.0 if state == "完整" else 2000.0,
                "delivered": True,
                "answer": "回答正文第一句。回答正文第二句。",
                "usage": {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 200},
                "tool_behavior": {"tool_call_count": 2, "sql_tool_sequence": [], "sandbox_tool_sequence": []},
                "findings": [{
                    "id": "F1",
                    "fact": f"Fact for {cid}",
                    "critical": True,
                    "groups": [{"group": "g1", "status": "full" if diag in ("covered", "answer") else diag, "sources": []}],
                    "verdict": {"state": state, "reason": "r", "lines": [1] if state != "遗漏" else []},
                    "diagnosis": diag,
                }],
            })
    return {"version": "evidence-v1", "counts": {}, "runs": runs}


def test_diff_render_regression_gate_and_cli(tmp_path: Path) -> None:
    base = _sample_report({"c1@v1": ("部分", "not_returned"), "c2@v1": ("完整", "covered")}, repeat=2, run_prefix="base")
    cand = _sample_report({"c1@v1": ("完整", "covered"), "c2@v1": ("遗漏", "answer")}, repeat=2, run_prefix="cand")

    diff = diff_diagnoses(base, cand, baseline_label="<base>", candidate_label="cand")
    assert diff["regression_gate"]["passed"] is False
    assert diff["regression_gate"]["critical_regressions"] == 2
    assert diff["regression_gate"]["critical_improvements"] == 2
    assert diff["overview"]["repeat_stability"]["baseline"]["pass_all_k"] == 0.5
    assert "exact_lookup" in diff["by_tag"] and "discussion" in diff["by_tag"]

    md = render_diff_markdown(diff)
    assert "REGRESSION DETECTED" in md and "exact_lookup" in md
    html = render_diff_html(diff)
    assert "&lt;base&gt;" in html and "<base>" not in html

    base_p, cand_p, out_p = tmp_path / "base.json", tmp_path / "cand.json", tmp_path / "diff.html"
    base_p.write_text(json.dumps(base), encoding="utf-8")
    cand_p.write_text(json.dumps(cand), encoding="utf-8")
    old_mask = os.umask(0o022)
    try:
        rc = main([
            "eval", "diff",
            "--baseline", str(base_p),
            "--candidate", str(cand_p),
            "--format", "html",
            "--output", str(out_p),
            "--fail-on-regression",
        ])
    finally:
        os.umask(old_mask)
    assert rc == 2
    assert stat.S_IMODE(out_p.stat().st_mode) == 0o600
    assert "Trivae Evaluation Diff" in out_p.read_text(encoding="utf-8")


def test_calibration_blind_export_and_kappa_scoring(tmp_path: Path) -> None:
    report = _sample_report({
        "c1@v1": ("完整", "covered"),
        "c2@v1": ("部分", "answer"),
        "c3@v1": ("遗漏", "not_returned"),
        "c4@v1": ("完整", "covered"),
    })
    sheet = export_calibration_sheet(report, sample=4, seed=7)
    raw = json.dumps(sheet, ensure_ascii=False)
    assert '"verdict"' not in raw
    assert '"judge_state"' not in raw
    assert '"not_returned"' not in raw
    assert sheet["blind"] is True and sheet["total_items"] == 4

    # Incomplete annotations must fail strictly
    with pytest.raises(EvaluationContractError, match="invalid or empty human_state"):
        score_calibration(report, sheet)

    # Fill 3 matches + 1 judge_lenient disagreement (human='部分' vs judge='完整')
    for item in sheet["items"]:
        cid = item["case"]
        item["human_state"] = {
            "c1@v1": "完整",
            "c2@v1": "部分",
            "c3@v1": "遗漏",
            "c4@v1": "部分",
        }[cid]
        item["human_notes"] = "checked"

    scored = score_calibration(report, sheet)
    assert scored["total_items"] == 4
    assert scored["five_class"]["exact_agreement"] == 0.75
    assert scored["five_class"]["cohens_kappa"] > 0.5
    assert scored["bias_breakdown"]["judge_lenient"] == 1
    assert scored["bias_breakdown"]["judge_strict"] == 0
    assert len(scored["disagreements"]) == 1 and scored["disagreements"][0]["case"] == "c4@v1"

    rep_p, sheet_p, out_p = tmp_path / "r.json", tmp_path / "s.json", tmp_path / "c.json"
    rep_p.write_text(json.dumps(report), encoding="utf-8")
    assert main(["eval", "calibrate", "export", "--report", str(rep_p), "--output", str(sheet_p)]) == 0
    exported = json.loads(sheet_p.read_text(encoding="utf-8"))
    for item in exported["items"]:
        item["human_state"] = "完整"
    sheet_p.write_text(json.dumps(exported), encoding="utf-8")
    assert main(["eval", "calibrate", "score", "--report", str(rep_p), "--annotations", str(sheet_p), "--output", str(out_p)]) == 0
    assert json.loads(out_p.read_text(encoding="utf-8"))["total_items"] == 4


def test_compare_experiments_allows_optional_judge_version_change(tmp_path: Path) -> None:
    base = {
        "status": "completed", "suite": {"id": "s"}, "cases": [{"case_id": "c1", "version": 1}],
        "freeze_id": "f1", "snapshot": {"id": "sn"}, "index_state": {}, "repetitions": 1,
        "judge_version": "none", "runs": [{"run_id": "r1", "case": "c1@v1"}],
    }
    cand = {**base, "judge_version": "evidence-v1", "runs": [{"run_id": "r2", "case": "c1@v1"}]}
    bp, cp = tmp_path / "a.json", tmp_path / "b.json"
    bp.write_text(json.dumps(base), encoding="utf-8")
    cp.write_text(json.dumps(cand), encoding="utf-8")
    assert compare_experiments(bp, cp)["comparable"] is False
    assert compare_experiments(bp, cp, allow_judge_version_change=True)["comparable"] is True


def test_review_round1_contract_and_regression_gate_guards(tmp_path: Path) -> None:
    from trivae.evaluation.diagnosis import summarize_diagnosis_runs

    # Important #3: bidirectional sandbox_enabled contract
    with pytest.raises(EvaluationContractError, match="sandbox_enabled=True"):
        ControlledVariant(
            variant_id="bad-off",
            code_version="abc123",
            provider="deepseek",
            model="deepseek-flash",
            available_tools=("lexical_search", "run_python_analysis"),
            sandbox_enabled=False,
        )

    # Important #1: diff rejects shared run_ids and mismatched comparability manifests
    base = _sample_report({"c1@v1": ("完整", "covered")}, run_prefix="same")
    cand_same = _sample_report({"c1@v1": ("完整", "covered")}, run_prefix="same")
    with pytest.raises(EvaluationContractError, match="share run IDs"):
        diff_diagnoses(base, cand_same)

    cand_other = _sample_report({"c1@v1": ("完整", "covered")}, run_prefix="cand")
    swapped_comp = {
        "comparable": True,
        "baseline_runs": [{"run_id": "cand-c1@v1-0", "case": "c1@v1", "trace_id": "trace-cand-c1@v1-0"}],
        "candidate_runs": [{"run_id": "same-c1@v1-0", "case": "c1@v1", "trace_id": "trace-same-c1@v1-0"}],
    }
    with pytest.raises(EvaluationContractError, match="do not match baseline experiment manifest"):
        diff_diagnoses(base, cand_other, comparability=swapped_comp)

    # Important #2: 完整 -> 无法判断 / None must trigger critical regression; hard-check regression on 0-finding case
    cand_unjudgeable = _sample_report({"c1@v1": ("无法判断", "review")}, run_prefix="u1")
    d_unj = diff_diagnoses(base, cand_unjudgeable)
    assert d_unj["regression_gate"]["passed"] is False
    assert d_unj["regression_gate"]["critical_regressions"] == 1

    cand_none = _sample_report({"c1@v1": ("完整", "not_judged")}, run_prefix="n1")
    cand_none["runs"][0]["findings"][0].pop("verdict")  # type: ignore[index]
    d_none = diff_diagnoses(base, cand_none)
    assert d_none["regression_gate"]["passed"] is False
    assert d_none["regression_gate"]["critical_regressions"] == 1

    b_zero = {
        "version": "evidence-v1",
        "counts": {},
        "runs": [{
            "case": "neg@v1", "run_id": "b1", "trace_id": "tb1", "delivered": True,
            "hard_checks_passed": True, "findings": [], "tool_behavior": {},
        }],
    }
    c_zero = {
        "version": "evidence-v1",
        "counts": {},
        "runs": [{
            "case": "neg@v1", "run_id": "c1", "trace_id": "tc1", "delivered": True,
            "hard_checks_passed": False, "findings": [], "tool_behavior": {},
        }],
    }
    d_zero = diff_diagnoses(b_zero, c_zero)
    assert d_zero["regression_gate"]["passed"] is False
    assert d_zero["cases"][0]["status"] == "regressed"

    # Nit #2: duplicate explicit repetition must fail rather than silently reindex
    dup_base = _sample_report({"c1@v1": ("完整", "covered")}, repeat=2, run_prefix="dup")
    dup_base["runs"][1]["repetition"] = 0  # type: ignore[index]
    with pytest.raises(EvaluationContractError, match="Duplicate"):
        diff_diagnoses(dup_base, _sample_report({"c1@v1": ("完整", "covered")}, repeat=2, run_prefix="ok"))

    # Nit #1: unjudged repeated runs must not report fake 0.0 verdict pass_at_k
    unjudged_rep = _sample_report({"c1@v1": ("完整", "not_judged")}, repeat=2, run_prefix="rep")
    for r in unjudged_rep["runs"]:  # type: ignore[attr-defined]
        r["findings"][0].pop("verdict")
    rep_summary = summarize_diagnosis_runs(unjudged_rep["runs"])  # type: ignore[arg-type]
    assert rep_summary["repeat_stability"]["judged_complete"] is False
    assert rep_summary["repeat_stability"]["pass_at_k"] is None
    assert rep_summary["repeat_stability"]["deterministic_pass_all_k"] == 1.0

    # Important #4: partial split pricing when --judge-model is set must fail strictly
    judge_settings = ModelSettings("secret", "https://api.deepseek.com", "deepseek", "deepseek-flash", 3)
    with pytest.raises(EvaluationContractError, match="Specify both --agent-rates-cny and --judge-rates-cny"):
        asyncio.run(
            finding_judge.diagnose(
                tmp_path, tmp_path, judge=judge_settings, cache=tmp_path, live=False,
                agent_prices=[0.1, 1.0, 2.0],
            )
        )


def test_public_synthetic_benchmark_deterministic_pipeline(tmp_path: Path) -> None:
    res = run_deterministic_demo(tmp_path / "synth")
    diff = res["diff"]
    assert diff["regression_gate"]["passed"] is True
    assert diff["overview"]["critical_complete_rate"]["baseline_counts"] == "5/8"
    assert diff["overview"]["critical_complete_rate"]["candidate_counts"] == "8/8"
    assert diff["overview"]["funnel_full_rate"]["candidate_counts"] == "16/16"
    assert (tmp_path / "synth" / "diff.html").is_file()
    assert (tmp_path / "synth" / "diff.md").is_file()
    assert res["calibration"]["five_class"]["exact_agreement"] == 1.0
