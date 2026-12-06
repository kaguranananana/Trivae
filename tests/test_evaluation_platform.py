"""Local evaluation export, snapshot and experiment contract tests."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from tests.test_evaluation import _case, _FailedExecutor, _snapshot, _trace, _variant
from trivae.evaluation.contracts import (
    CaseReference,
    DatasetSnapshot,
    EvaluationContractError,
    EvaluationReview,
    EvaluationSuite,
)
from trivae.evaluation.experiment_manifest import compare_experiments, finish_experiment, prepare_experiment
from trivae.evaluation.frozen_data import clone_frozen, freeze_data
from trivae.evaluation.langsmith_sync import export_experiment, sync_review
from trivae.evaluation.reporting import run_report
from trivae.evaluation.runner import EvaluationRunner
from trivae.evaluation.store import SQLiteEvaluationStore
from trivae.query.contracts import QueryResult
from trivae.query.router import RouteDecision
from trivae.query.runtime.contracts import RuntimeErrorInfo, RuntimeResult


def _suite(case):
    return EvaluationSuite("sample-suite", 1, "core", (CaseReference(case.case_id, case.version),),
                           "fixture suite", "2026-10-28T00:00:00+00:00")


def _local_run(tmp_path, case=None, variant=None):
    case = case or _case()
    variant = variant or _variant()
    store = SQLiteEvaluationStore(tmp_path / "runs.sqlite3")
    runner = EvaluationRunner(query_executor=_FailedExecutor(), trace_reader=lambda _: _trace(), store=store,
                              snapshot_resolver=lambda: case.dataset_snapshot)
    runs = asyncio.run(runner.run_suite(_suite(case), {case.identity: case}, variant))
    store.close()
    return runs[0]


def _make_data(tmp_path: Path):
    canonical = tmp_path / "trivae.sqlite3"
    con = sqlite3.connect(canonical)
    con.executescript("""
        CREATE TABLE sources(source_id TEXT, file_name TEXT, adapter TEXT, format_version TEXT, platform TEXT, external_chat_id TEXT);
        CREATE TABLE messages(timestamp INTEGER, text TEXT);
        CREATE TABLE import_batches(id INTEGER);
        CREATE TABLE messages_fts(text TEXT);
        CREATE TABLE trivae_derived_meta(key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO sources VALUES ('s', 'sample.json', 'test', '1', 'test', 'chat');
        INSERT INTO messages VALUES (10, 'original');
        INSERT INTO messages_fts VALUES ('original');
        INSERT INTO trivae_derived_meta VALUES ('canonical_revision', '1'), ('lexical_canonical_revision', '1');
    """)
    con.commit()
    con.close()
    semantic = tmp_path / "trivae.semantic.sqlite3"
    con = sqlite3.connect(semantic)
    con.execute("CREATE TABLE semantic_index_state(state_id INTEGER, status TEXT, canonical_revision INTEGER, identity_json TEXT)")
    con.execute("INSERT INTO semantic_index_state VALUES (1, 'completed', 1, ?)",
                (json.dumps({"database_identity": "trivae.sqlite3", "embedding": "fixture"}),))
    con.commit()
    con.close()
    return canonical, semantic


def test_frozen_sqlite_master_clone_and_revision_gate(tmp_path):
    canonical, semantic = _make_data(tmp_path)
    frozen = tmp_path / "master"
    info = freeze_data(canonical, semantic, frozen)
    assert info["index_state"]["canonical_revision"] == 1
    with sqlite3.connect(canonical) as con:
        con.execute("UPDATE messages SET text='new content'")
    clone = tmp_path / "clone"
    clone_frozen(frozen / "freeze.json", clone)
    with sqlite3.connect(clone / canonical.name) as con:
        assert con.execute("SELECT text FROM messages").fetchone()[0] == "original"
    with pytest.raises(EvaluationContractError, match="already exists"):
        freeze_data(canonical, semantic, frozen)
    with sqlite3.connect(semantic) as con:
        con.execute("UPDATE semantic_index_state SET canonical_revision=2")
    with pytest.raises(EvaluationContractError, match="semantic index"):
        freeze_data(canonical, semantic, tmp_path / "stale")


def test_snapshot_round_trip_preserves_large_source_inventory(tmp_path):
    canonical, _ = _make_data(tmp_path)
    with sqlite3.connect(canonical) as con:
        con.executemany("INSERT INTO sources VALUES (?, ?, 'test', '1', 'test', 'chat')",
                        [(f"s{i}", f"source{i}.json") for i in range(205)])
    snapshot = DatasetSnapshot.from_database(canonical)
    restored = DatasetSnapshot.from_dict(snapshot.to_dict())
    assert len(restored.manifest["sources"]) == 206
    assert restored.deterministic_fingerprint == snapshot.deterministic_fingerprint
    with pytest.raises(EvaluationContractError, match="snapshot_id exceeds"):
        replace(snapshot, snapshot_id="x" * 4001)


def test_sync_independent_scores_trace_and_idempotence(tmp_path):
    case = _case()
    run = _local_run(tmp_path, case)
    store = SQLiteEvaluationStore(tmp_path / "runs.sqlite3")
    store.save_review(EvaluationReview("review-1", run.run_id, "human", "rubric-v1",
                                      {"citation_validity": {"score": 0.5}}, None, None, None, False,
                                      "2026-10-28T00:00:02+00:00"))
    store.save_review(EvaluationReview("review-2", run.run_id, "model_assisted", "judge-v1",
                                      {"citation_validity": {"score": 0.8}}, None, None, None, True,
                                      "2026-10-28T00:00:03+00:00"))
    store.close()
    trace_db = tmp_path / "trace.sqlite3"
    with sqlite3.connect(trace_db) as con:
        con.executescript("CREATE TABLE traces(trace_id TEXT, request_id TEXT, terminal_at TEXT, terminal_outcome TEXT); "
                          "CREATE TABLE trace_events(trace_id TEXT, sequence INTEGER, stage TEXT, operation TEXT, "
                          "phase TEXT, outcome TEXT, duration_ms REAL, payload_json TEXT, failure_json TEXT);")
        con.execute("INSERT INTO traces VALUES (?,?,?,?)", (run.trace_id, run.query_request_id, run.completed_at, "error"))
        con.execute("INSERT INTO trace_events VALUES (?,?,?,?,?,?,?,?,?)", (run.trace_id, 1, "model", "model.request",
                    "failed", "error", 2.0, '{"secret":"private"}', '{"error_code":"MODEL_ERROR"}'))
    captures = []
    def handler(request):
        captures.append(json.loads(request.content))
        return httpx.Response(200, json={"dataset": {"id": captures[-1]["dataset_id"]},
                                         "experiment": {"id": "project-" + str(len(captures))}})
    kwargs = dict(evaluation_db=tmp_path / "runs.sqlite3", suite=_suite(case), cases={case.identity: case},
                  include_content=True, run_ids=[run.run_id], experiment="sample-exp", ledger_path=tmp_path / "ledger.sqlite3",
                  trace_db=trace_db, require_complete=True, api_key="ls_test_key", transport=httpx.MockTransport(handler))
    result = export_experiment(**kwargs)
    assert result["status"] == "synced"
    row = captures[0]["results"][0]
    assert row["inputs"]["question"] == case.query
    assert row["actual_outputs"]["local_run_id"] == run.run_id
    assert row["actual_outputs"]["trace"]["events"][0]["operation"] == "model.request"
    assert row["actual_outputs"]["trace"]["events"][0]["failure"]["error_code"] == "MODEL_ERROR"
    assert row["error"] == "Trivae termination: failed"
    assert "private" not in json.dumps(captures)
    feedback = {x["key"]: x for x in row["evaluation_scores"]}
    assert feedback["human.citation_validity"]["score"] == 0.5
    assert feedback["llm_assisted.citation_validity"]["comment"] == "needs_adjudication"
    assert not any("accuracy" in key for key in feedback)
    assert export_experiment(**kwargs)["status"] == "already_synced"
    assert len(captures) == 1
    candidate = _local_run(tmp_path, case, _variant(variant_id="candidate"))
    store = SQLiteEvaluationStore(tmp_path / "runs.sqlite3")
    candidate = replace(candidate, started_at=run.started_at, completed_at=run.completed_at,
                        trace_id="trace:candidate")
    store.save_run(candidate)
    with sqlite3.connect(trace_db) as con:
        con.execute("INSERT INTO traces VALUES (?,?,?,?)",
                    (candidate.trace_id, candidate.query_request_id, candidate.completed_at, "error"))
        con.execute("INSERT INTO trace_events VALUES (?,?,?,?,?,?,?,?,?)",
                    (candidate.trace_id, 1, "model", "model.request", "failed", "error", 2.0, "{}", None))
    with pytest.raises(EvaluationContractError, match="same experiment start time"):
        export_experiment(**{**kwargs, "experiment": "same-time", "run_ids": [candidate.run_id]})
    candidate = replace(candidate, started_at=(datetime.fromisoformat(run.started_at) + timedelta(seconds=1)).isoformat(),
                        completed_at=(datetime.fromisoformat(run.completed_at) + timedelta(seconds=1)).isoformat())
    store.save_run(candidate)
    store.close()
    result2 = export_experiment(**{**kwargs, "experiment": "candidate-exp", "run_ids": [candidate.run_id]})
    assert result2["dataset_id"] == result["dataset_id"]
    assert captures[0]["results"][0]["row_id"] == captures[1]["results"][0]["row_id"]

    with sqlite3.connect(tmp_path / "ledger.sqlite3") as con:
        con.execute("UPDATE external_runs SET remote_run_id='remote-run' WHERE local_run_id=?", (run.run_id,))
    store = SQLiteEvaluationStore(tmp_path / "runs.sqlite3")
    store.save_review(EvaluationReview("review-3", run.run_id, "human", "rubric-v1",
                                      {"evidence_coverage": {"label": "fail"}}, None, None, None, False,
                                      "2026-10-28T00:00:04+00:00"))
    store.close()
    feedback_calls = []
    def feedback_handler(request):
        feedback_calls.append(json.loads(request.content))
        return httpx.Response(200, json={})
    review_kwargs = dict(evaluation_db=tmp_path / "runs.sqlite3", ledger_path=tmp_path / "ledger.sqlite3",
                         experiment="sample-exp", review_id="review-3", api_key="ls_test_key",
                         transport=httpx.MockTransport(feedback_handler))
    assert sync_review(**review_kwargs)["axes_uploaded"] == 1
    assert sync_review(**review_kwargs)["status"] == "already_synced"
    assert len(feedback_calls) == 1
    assert run_report(tmp_path / "runs.sqlite3")["counts"]["human_quality_failed"] == 1


def test_export_failure_does_not_affect_local_runner_or_repeat_ambiguous_upload(tmp_path):
    case = _case()
    run = _local_run(tmp_path, case)
    def offline(request):
        raise httpx.ConnectError("offline", request=request)
    kwargs = dict(evaluation_db=tmp_path / "runs.sqlite3", suite=_suite(case), run_ids=[run.run_id],
                  experiment="offline", ledger_path=tmp_path / "ledger.sqlite3", api_key="ls_test_key",
                  transport=httpx.MockTransport(offline))
    with pytest.raises(EvaluationContractError, match="outcome unknown"):
        export_experiment(**kwargs)
    with pytest.raises(EvaluationContractError, match="already attempted"):
        export_experiment(**kwargs)
    second = _local_run(tmp_path, case)
    assert second.run_id != run.run_id
    store = SQLiteEvaluationStore(tmp_path / "runs.sqlite3")
    assert len(store.list_runs()) == 2
    store.close()


def test_export_refuses_configured_key_in_content(tmp_path, monkeypatch):
    case = _case()
    run = _local_run(tmp_path, case)
    monkeypatch.setenv("TRIVAE_MODEL_API_KEY", "sensitive-fixture-secret")
    path = tmp_path / "content.json"
    path.write_text(json.dumps({"cases": {case.identity: {"question": "sensitive-fixture-secret"}}}))
    with pytest.raises(EvaluationContractError, match="configured secret"):
        export_experiment(evaluation_db=tmp_path / "runs.sqlite3", suite=_suite(case), run_ids=[run.run_id],
                          experiment="safety", ledger_path=tmp_path / "ledger.sqlite3", api_key="ls_test_key",
                          content_path=path)


def test_historical_single_case_requires_benchmark_record_and_preserves_judge_failure(tmp_path):
    case = _case()
    run = _local_run(tmp_path, case)
    run = replace(run, suite_id="single_case")
    store = SQLiteEvaluationStore(tmp_path / "runs.sqlite3")
    store.save_run(run)
    store.close()
    records = tmp_path / "records.json"
    records.write_text(json.dumps([{"run_id": run.run_id, "case_id": run.case_id, "variant_id": run.variant_id,
                                    "metrics": [{"name": "evidence_recall", "value": 2 / 3, "hits": 2,
                                                 "denominator": 3, "scope": "evidence"}]}]))
    judgments = tmp_path / "judgments.json"
    judgments.write_text(json.dumps([{"run_id": run.run_id, "status": "judge_failed",
                                      "claims": [{"text": "fixture answer"}]}]))
    failures = tmp_path / "failures.json"
    failures.write_text(json.dumps([{"run_id": run.run_id, "case_id": run.case_id, "variant_id": run.variant_id,
                                    "trace_id": run.trace_id, "category": "context_missing", "detail": "missing"}]))
    captured = []
    def handler(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={"dataset": {"id": "dataset"}, "experiment": {"id": "project"}})
    kwargs = dict(evaluation_db=tmp_path / "runs.sqlite3", suite=_suite(case), run_ids=[run.run_id],
                  experiment="historical", ledger_path=tmp_path / "ledger.sqlite3", api_key="ls_test_key",
                  transport=httpx.MockTransport(handler))
    with pytest.raises(EvaluationContractError, match="does not belong"):
        export_experiment(**kwargs)
    export_experiment(**kwargs, records_path=records, judgments_path=judgments, failures_path=failures)
    row = captured[0]["results"][0]
    assert row["actual_outputs"]["recorded_local_suite"] == "single_case@v1"
    scores = {item["key"]: item for item in row["evaluation_scores"]}
    assert scores["benchmark.evidence_recall"]["score"] == 0.6667
    assert row["actual_outputs"]["benchmark_metrics"][0]["value"] == 2 / 3
    assert row["actual_outputs"]["benchmark_metrics"][0]["denominator"] == 3
    assert row["actual_outputs"]["benchmark_failure"]["category"] == "context_missing"
    assert row["actual_outputs"]["judge_record"]["status"] == "judge_failed"
    assert "detail" not in row["actual_outputs"]["benchmark_failure"]
    assert "claims" not in row["actual_outputs"]["judge_record"]
    assert scores["judge.execution_status"]["value"] == "judge_failed"
    assert run_report(tmp_path / "runs.sqlite3", judgments=judgments)["counts"]["judge_failed"] == 1
    content_kwargs = dict(kwargs, experiment="historical-content", include_content=True, cases={case.identity: case})
    export_experiment(**content_kwargs, records_path=records, judgments_path=judgments, failures_path=failures)
    content = captured[1]["results"][0]["actual_outputs"]
    assert content["benchmark_failure"]["detail"] == "missing"
    assert content["judge_record"]["claims"][0]["text"] == "fixture answer"

    judgments.write_text(json.dumps([{"run_id": run.run_id, "verification_status": "assistant_provisional",
                                      "quality_axes": {"citation_support": "fail", "core_requirements": "pass"}}]))
    export_experiment(**dict(kwargs, experiment="provisional", history_note="source: saved local review", import_time=True),
                      records_path=records, judgments_path=judgments)
    provisional = {item["key"]: item for item in captured[2]["results"][0]["evaluation_scores"]}
    assert provisional["judge.citation_support"]["value"] == "fail"
    assert provisional["judge.core_requirements"]["comment"] == "assistant_provisional"
    assert captured[2]["results"][0]["actual_outputs"]["judge_record"]["quality_axes"]["core_requirements"] == "pass"
    assert captured[2]["experiment_metadata"]["historical_note"] == "source: saved local review"
    assert captured[2]["experiment_metadata"]["time_semantics"] == "import_time"
    assert captured[2]["results"][0]["actual_outputs"]["original_started_at"] == run.started_at
    assert captured[2]["results"][0]["actual_outputs"]["original_completed_at"] == run.completed_at
    assert datetime.fromisoformat(captured[2]["experiment_start_time"]) < datetime.fromisoformat(
        captured[2]["experiment_end_time"]
    )

    failures.write_text(json.dumps([{"run_id": run.run_id, "case_id": "different-case"}]))
    with pytest.raises(EvaluationContractError, match="historical case_id differs"):
        export_experiment(**dict(kwargs, experiment="mismatch"), records_path=records, failures_path=failures)
    assert len(captured) == 3


def test_complete_export_rejects_mismatched_trace_before_network(tmp_path):
    case = _case()
    run = _local_run(tmp_path, case)
    trace_db = tmp_path / "trace.sqlite3"
    with sqlite3.connect(trace_db) as con:
        con.executescript("CREATE TABLE traces(trace_id TEXT, request_id TEXT, terminal_at TEXT, terminal_outcome TEXT); "
                          "CREATE TABLE trace_events(trace_id TEXT, sequence INTEGER, stage TEXT, operation TEXT, "
                          "phase TEXT, outcome TEXT, duration_ms REAL, failure_json TEXT);")
        con.execute("INSERT INTO traces VALUES (?,?,?,?)", (run.trace_id, "wrong-request", run.completed_at, "error"))
        con.execute("INSERT INTO trace_events VALUES (?,?,?,?,?,?,?,?)",
                    (run.trace_id, 1, "model", "model.request", "failed", "error", 2.0, None))
    sent = []
    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={})
    with pytest.raises(EvaluationContractError, match="Trace is incomplete or mismatched"):
        export_experiment(evaluation_db=tmp_path / "runs.sqlite3", suite=_suite(case), run_ids=[run.run_id],
                          cases={case.identity: case}, require_complete=True, trace_db=trace_db,
                          experiment="mismatch", ledger_path=tmp_path / "ledger.sqlite3", api_key="ls_test_key",
                          transport=httpx.MockTransport(handler))
    assert not sent
    assert not (tmp_path / "ledger.sqlite3").exists()


def test_historical_report_supplies_actual_environment_and_variant(tmp_path):
    case = _case()
    run = _local_run(tmp_path, case)
    report = tmp_path / "history.json"
    report.write_text(json.dumps({"benchmark": "fixture", "environment": {
        "canonical_snapshot_id": run.snapshot_id, "git_commit": "commit-recorded",
        "lexical_index": {"present": True}, "semantic_index": "fixture", "created_at": run.started_at},
        "variants": [_variant().to_dict()]}))
    sent = []
    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"dataset": {"id": "dataset"}, "experiment": {"id": "project"}})
    export_experiment(evaluation_db=tmp_path / "runs.sqlite3", suite=_suite(case), run_ids=[run.run_id],
                      experiment="history-metadata", ledger_path=tmp_path / "ledger.sqlite3", api_key="ls_test_key",
                      history_report_path=report, history_note="original historical run",
                      transport=httpx.MockTransport(handler))
    context = sent[0]["experiment_metadata"]["historical_context"]
    assert context["git_commit"] == "commit-recorded"
    assert context["source_suite_cases"] == [ref.to_dict() for ref in _suite(case).case_references]
    assert context["recorded_variant"]["variant_id"] == run.variant_id
    assert context["note"] == "original historical run"
    assert sent[0]["results"][0]["actual_outputs"]["local_result_status"] == "failed"


def test_eval_v1_manifest_keeps_fixed_conditions_and_gt_identity(tmp_path, monkeypatch):
    from trivae.config.settings import CHATGPT_PLAN_BASE_URL, ModelSettings
    from trivae.evaluation import experiment_manifest as module
    from trivae.evaluation.capability_conditions import (
        FORMAL_RUNTIME,
        FORMAL_TOOLS,
        effective_model_treatment,
        validate_formal_conditions,
    )

    canonical, semantic = _make_data(tmp_path)
    freeze_data(canonical, semantic, tmp_path / "master")
    clone_frozen(tmp_path / "master/freeze.json", tmp_path / "work")
    snapshot = DatasetSnapshot.from_database(tmp_path / "work" / canonical.name)
    base = _case(snapshot)
    case = replace(base, time_context={"as_of": "2026-10-28T12:00:00+08:00"},
                   suite_tags=(*base.suite_tags, "gt:eval-gt-v1"),
                   review_policy=replace(base.review_policy, rubric_version="eval-rubric-v1"))
    suite = replace(_suite(case), suite_id="eval")
    frozen = json.loads((tmp_path / "work/freeze.json").read_text())
    variant = replace(_variant(), code_version="commit1", provider="deepseek", model="deepseek-flash",
                      prompt_identity="production-default", evidence_citation_version="production-default",
                      runtime_configuration={"trace_profile": "normal"}, available_tools=FORMAL_TOOLS,
                      retrieval_configuration={"surface": "agent-facing"},
                      context_expansion_configuration={"context_window_limit": None}, budget=FORMAL_RUNTIME,
                      index_identity=json.dumps(frozen["index_state"]["semantic_index"]))
    settings = ModelSettings(api_key="key", base_url="https://example.com", provider="deepseek",
                             model_name="deepseek-flash", **FORMAL_RUNTIME)
    monkeypatch.setattr(module, "_git_commit", lambda: "commit1")
    monkeypatch.setattr(module, "load_settings", lambda: settings)
    args = dict(suite=suite, cases={case.identity: case}, variant=variant,
                database=tmp_path / "work" / canonical.name, freeze_path=tmp_path / "work/freeze.json",
                repetitions=1, judge_version="none")
    manifest = prepare_experiment(**args, output_dir=tmp_path / "eval-record")
    assert manifest["suite"]["suite_id"] == "eval"
    assert manifest["effective_model_treatment"]["tool_transport"] == "direct"
    assert manifest["effective_model_treatment"]["agent_reasoning_effort"] == "low"
    assert manifest["effective_model_treatment"]["planner_reasoning_effort"] == "none"

    prompt_candidate = replace(variant, prompt_identity="evidence-strength-claims-v1")
    with pytest.raises(EvaluationContractError, match="variant conditions differ"):
        validate_formal_conditions(prompt_candidate, FORMAL_RUNTIME, {"enabled": False})
    validate_formal_conditions(prompt_candidate, FORMAL_RUNTIME, {"enabled": False}, allow_prompt_variant=True)
    with pytest.raises(EvaluationContractError, match="model_context_window_tokens"):
        validate_formal_conditions(
            prompt_candidate, {**FORMAL_RUNTIME, "model_context_window_tokens": None},
            {"enabled": False}, allow_prompt_variant=True,
        )
    with pytest.raises(EvaluationContractError, match="tool surface"):
        validate_formal_conditions(replace(variant, available_tools=("lexical_search",)), FORMAL_RUNTIME, {"enabled": False})
    with pytest.raises(EvaluationContractError, match="router"):
        validate_formal_conditions(variant, FORMAL_RUNTIME, {"enabled": True})

    subscription = replace(
        settings, api_key="", base_url=CHATGPT_PLAN_BASE_URL, provider="chatgpt-plan",
        model_name="gpt-6.1-sol", chatgpt_reasoning_effort="medium",
    )
    sub_treatment = effective_model_treatment(subscription)
    assert sub_treatment["agent_reasoning_effort"] == "medium"
    assert sub_treatment["tool_transport"] == "namespace"
    assert sub_treatment["agent_max_tokens_sent"] is False

    changed = replace(case, suite_tags=())
    with pytest.raises(EvaluationContractError, match="case time or scoring identity differs"):
        prepare_experiment(**{**args, "cases": {changed.identity: changed}}, output_dir=tmp_path / "invalid-record")


def test_snapshot_same_id_with_different_manifest_is_rejected(tmp_path):
    case = _case()
    changed = replace(_snapshot(), deterministic_fingerprint="other manifest")
    store = SQLiteEvaluationStore(tmp_path / "runs.sqlite3")
    runner = EvaluationRunner(query_executor=_FailedExecutor(), trace_reader=lambda _: _trace(), store=store,
                              snapshot_resolver=lambda: changed)
    with pytest.raises(EvaluationContractError, match="manifest differs"):
        asyncio.run(runner.run_case(case, _variant()))
    store.close()


def test_case_version_review_and_suite_rerun_cli(tmp_path, monkeypatch, capsys):
    from trivae.interfaces import cli

    case = _case()
    source = tmp_path / "source.json"
    case.to_json(source)
    versioned = tmp_path / "cases" / "case.json"
    assert cli.main(["eval", "cases", "new-version", "--source", str(source), "--output", str(versioned)]) == 0
    from trivae.evaluation.contracts import EvaluationCaseBundle
    new_case = EvaluationCaseBundle.from_json(versioned)
    assert new_case.version == 2
    assert "pending review" in new_case.provenance.method
    suite = _suite(new_case)
    suite_path = tmp_path / "suite.json"
    suite_path.write_text(json.dumps(suite.to_dict()), encoding="utf-8")
    variant_path = tmp_path / "variant.json"
    variant_path.write_text(json.dumps(_variant().to_dict()), encoding="utf-8")
    db = tmp_path / "runs.sqlite3"

    class Application:
        def __init__(self):
            self.store = SQLiteEvaluationStore(db)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            self.store.close()
        async def evaluate_suite(self, s, cases, variant, *, repetitions):
            runner = EvaluationRunner(query_executor=_FailedExecutor(), trace_reader=lambda _: _trace(),
                                      store=self.store, snapshot_resolver=lambda: new_case.dataset_snapshot)
            return await runner.run_suite(s, cases, variant, repetitions=repetitions)

    monkeypatch.setenv("DEEPSEEK_API_KEY", "evaluation-test-fixture")
    monkeypatch.setattr(cli, "create_application", lambda *args, **kwargs: Application())
    command = ["eval", "run", "--suite", str(suite_path), "--variant", str(variant_path),
               "--cases-dir", str(versioned.parent), "--evaluation-database", str(db)]
    assert cli.main(command) == 0
    assert cli.main(command) == 0
    store = SQLiteEvaluationStore(db)
    runs = store.list_runs()
    store.close()
    assert len(runs) == 2 and all(r.case_version == 2 for r in runs)
    review_path = tmp_path / "review.json"
    review = EvaluationReview("review-fixture", runs[0].run_id, "human", "review-v1",
                              {"citation_validity": {"label": "fail"}}, None, None, None, False,
                              "2026-10-28T00:00:00+00:00")
    review_path.write_text(json.dumps(review.to_dict()), encoding="utf-8")
    assert cli.main(["eval", "review", "--evaluation-database", str(db), "--review", str(review_path)]) == 0
    assert cli.main(["eval", "review", "--evaluation-database", str(db), "--review", str(review_path)]) == 1
    assert run_report(db)["counts"]["human_quality_failed"] == 1
    capsys.readouterr()


def test_selected_cases_keep_suite_identity_and_reject_invalid_selection(tmp_path, monkeypatch, capsys):
    from trivae.interfaces import cli

    first = _case(case_id="first")
    second = _case(case_id="second")
    suite = EvaluationSuite("capability", 2, "core", (CaseReference("first", 1), CaseReference("second", 1)),
                            "fixture", "2026-10-28T00:00:00+00:00")
    cases_dir = tmp_path / "cases"
    first.to_json(cases_dir / "first.json")
    second.to_json(cases_dir / "second.json")
    suite_path = tmp_path / "suite.json"
    suite_path.write_text(json.dumps(suite.to_dict()))
    variant_path = tmp_path / "variant.json"
    variant_path.write_text(json.dumps(_variant().to_dict()))
    selection = tmp_path / "selection.json"
    selection.write_text(json.dumps([second.identity]))
    db = tmp_path / "runs.sqlite3"

    class Application:
        def __init__(self):
            self.store = SQLiteEvaluationStore(db)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            self.store.close()
        async def evaluate_suite(self, s, cases, variant, *, repetitions, selected_cases=None):
            runner = EvaluationRunner(query_executor=_FailedExecutor(), trace_reader=lambda _: _trace(),
                                      store=self.store, snapshot_resolver=lambda: second.dataset_snapshot)
            return await runner.run_suite(s, cases, variant, repetitions=repetitions, selected_cases=selected_cases)

    monkeypatch.setenv("DEEPSEEK_API_KEY", "evaluation-test-fixture")
    monkeypatch.setattr(cli, "create_application", lambda *args, **kwargs: Application())
    command = ["eval", "run", "--suite", str(suite_path), "--variant", str(variant_path),
               "--cases-dir", str(cases_dir), "--evaluation-database", str(db), "--case-list", str(selection)]
    assert cli.main(command) == 0
    store = SQLiteEvaluationStore(db)
    runs = store.list_runs()
    store.close()
    assert len(runs) == 1 and runs[0].case_id == "second"
    assert (runs[0].suite_id, runs[0].suite_version) == ("capability", 2)
    selection.write_text(json.dumps(["missing@v1"]))
    assert cli.main(command) == 1
    selection.write_text(json.dumps([second.identity, second.identity]))
    assert cli.main(command) == 1
    capsys.readouterr()


def test_suite_stops_after_terminal_runtime_provider_failure(tmp_path):
    first = _case(case_id="first")
    second = _case(snapshot=first.dataset_snapshot, case_id="second")
    suite = EvaluationSuite(
        "capability", 2, "core", (CaseReference("first", 1), CaseReference("second", 1)),
        "fixture", "2026-10-28T00:00:00+00:00",
    )
    calls = []

    async def query(_request):
        calls.append("requested")
        return QueryResult(
            runtime_result=RuntimeResult(
                final_answer=None,
                provider="deepseek",
                model="deepseek-flash",
                termination="failed",
                tool_calls=(),
                error=RuntimeErrorInfo(
                    code="RUNTIME_ERROR",
                    message="agent runtime execution failed",
                    category="terminal",
                    diagnostic_type="RateLimitError",
                    exception_type="RateLimitError",
                ),
            ),
            route_decision=RouteDecision("standard_execution", 1.0, "rule", "fixture"),
        )

    store = SQLiteEvaluationStore(tmp_path / "runs.sqlite3")
    runner = EvaluationRunner(
        query_executor=query,
        trace_reader=lambda _: _trace(),
        store=store,
        snapshot_resolver=lambda: first.dataset_snapshot,
    )
    try:
        runs = asyncio.run(
            runner.run_suite(suite, {first.identity: first, second.identity: second}, _variant())
        )
        assert len(runs) == 1
        assert runs[0].case_id == "first"
        assert runs[0].query_result["runtime"]["error"]["exception_type"] == "RateLimitError"
        assert len(calls) == 1
    finally:
        store.close()


def test_formal_selected_run_records_selection_and_compares_same_subset(tmp_path, monkeypatch):
    canonical, semantic = _make_data(tmp_path)
    freeze_data(canonical, semantic, tmp_path / "master")
    clone_frozen(tmp_path / "master/freeze.json", tmp_path / "work")
    snapshot = DatasetSnapshot.from_database(tmp_path / "work" / canonical.name)
    first, second = _case(snapshot, "first"), _case(snapshot, "second")
    suite = EvaluationSuite("capability", 2, "core", (CaseReference("first", 1), CaseReference("second", 1)),
                            "fixture", "2026-10-28T00:00:00+00:00")
    variant = replace(_variant(), code_version="commit1")
    from trivae.config.settings import ModelSettings
    from trivae.evaluation import experiment_manifest as module
    monkeypatch.setattr(module, "_git_commit", lambda: "commit1")
    monkeypatch.setattr(module, "load_settings", lambda: ModelSettings("key", "https://example.com", "test-provider", "test-model", 8))
    args = dict(suite=suite, cases={first.identity: first, second.identity: second}, variant=variant,
                database=tmp_path / "work" / canonical.name, freeze_path=tmp_path / "work/freeze.json",
                repetitions=1, judge_version="none", selected_cases=[second.identity])
    a = prepare_experiment(**args, output_dir=tmp_path / "exp-a")
    b = prepare_experiment(**args, output_dir=tmp_path / "exp-b")
    store = SQLiteEvaluationStore(tmp_path / "runs.sqlite3")
    runner = EvaluationRunner(query_executor=_FailedExecutor(), trace_reader=lambda _: _trace(),
                              store=store, snapshot_resolver=lambda: snapshot)
    run = asyncio.run(runner.run_suite(suite, args["cases"], variant, selected_cases=[second.identity]))[0]
    other = asyncio.run(runner.run_suite(suite, args["cases"], replace(variant, variant_id="candidate"),
                                         selected_cases=[second.identity]))[0]
    store.close()
    finish_experiment(tmp_path / "exp-a", a, (run,))
    finish_experiment(tmp_path / "exp-b", b, (other,))
    assert a["suite"] == suite.to_dict() and a["selected_cases"] == [second.identity]
    assert compare_experiments(tmp_path / "exp-a/experiment.json", tmp_path / "exp-b/experiment.json")["comparable"]
    sent = []
    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"dataset": {"id": "dataset"}, "experiment": {"id": "project"}})
    export_experiment(evaluation_db=tmp_path / "runs.sqlite3", suite=suite, cases=args["cases"],
                      run_ids=[run.run_id], experiment="selected", ledger_path=tmp_path / "ledger.sqlite3",
                      api_key="ls_test_key", manifest_path=tmp_path / "exp-a/experiment.json",
                      transport=httpx.MockTransport(handler))
    assert sent[0]["experiment_metadata"]["selected_cases"] == [second.identity]
    assert sent[0]["results"][0]["inputs"]["case"] == second.identity
    b["selected_cases"] = [first.identity]
    b["freeze_id"] = "different"
    finish_experiment(tmp_path / "exp-b", b, (other,))
    reasons = compare_experiments(tmp_path / "exp-a/experiment.json", tmp_path / "exp-b/experiment.json")["reasons"]
    assert "selected_cases differs" in reasons
    assert "freeze_id differs" in reasons


def test_suite_candidates_drop_old_ground_truth(tmp_path):
    from trivae.evaluation.suite_maintenance import rebase_suite

    canonical, semantic = _make_data(tmp_path)
    freeze_data(canonical, semantic, tmp_path / "master")
    original = _case()
    result = rebase_suite(suite=_suite(original), cases={original.identity: original},
                          freeze_path=tmp_path / "master/freeze.json", output_dir=tmp_path / "candidates")
    assert result["review_status"] == "pending"
    data = json.loads((tmp_path / "candidates/cases/candidate-case-test.json").read_text())
    assert data["reference_findings"] == []
    assert data["provenance"]["source"] == original.identity
    assert "review:pending" in data["suite_tags"]


def test_model_comparison_detects_budget_prompt_router_and_protocol_changes(tmp_path):
    from copy import deepcopy

    from trivae.evaluation.experiment_manifest import compare_model_experiments

    base = {
        "status": "completed", "suite": {"suite_id": "s", "version": 1},
        "cases": [{"case_id": "c", "version": 1}], "freeze_id": "f", "snapshot": {},
        "index_state": {}, "judge_version": "j", "repetitions": 1, "git_commit": "abc",
        "python": "3", "openai_agents_version": "1", "router_settings": {"enabled": False},
        "variant": {"variant_id": "a", "provider": "p", "model": "m1", "variant_fingerprint": "x",
                    "prompt_identity": "prompt-1", "available_tools": ["lexical_search"],
                    "budget": {"max_turns": 6}},
        "runtime_settings": {"provider": "p", "model_name": "m1", "base_url": "a",
                             "api_key_configured": True, "max_tool_rounds": 6},
        "runs": [{"run_id": "a", "case": "c@v1"}],
    }
    other = deepcopy(base)
    other["variant"].update(variant_id="b", provider="other", model="m2", variant_fingerprint="y")
    other["runtime_settings"].update(provider="other", model_name="m2", base_url="b")
    other["runs"][0]["run_id"] = "b"
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps(base))
    b.write_text(json.dumps(other))
    assert compare_model_experiments(a, b)["comparable"]

    other["variant"]["prompt_identity"] = "changed"
    other["variant"]["budget"]["max_turns"] = 3
    other["runtime_settings"]["protocol"] = "different"
    other["router_settings"]["enabled"] = True
    b.write_text(json.dumps(other))
    result = compare_model_experiments(a, b)
    assert not result["comparable"]
    assert set(result["reasons"]) >= {
        "variant.prompt_identity differs",
        "variant.budget differs",
        "runtime_settings.protocol differs",
        "router_settings differs",
    }

    base["suite"]["suite_id"] = other["suite"]["suite_id"] = "eval"
    a.write_text(json.dumps(base))
    b.write_text(json.dumps(other))
    assert "effective_model_treatment missing" in compare_model_experiments(a, b)["reasons"]


def test_git_commit_rejects_dirty_worktree_and_returns_clean_head(monkeypatch):
    """Formal experiment identity must reject dirty worktrees and return HEAD only when clean."""
    from types import SimpleNamespace

    from trivae.evaluation import experiment_manifest as module

    expected_kwargs = {"capture_output": True, "text": True, "check": True, "timeout": 10}
    calls: list[tuple[list[str], dict[str, object]]] = []

    def dirty_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(stdout=" M src/changed.py\n")

    monkeypatch.setattr(module.subprocess, "run", dirty_run)
    with pytest.raises(EvaluationContractError, match="git worktree is dirty"):
        module._git_commit()
    assert calls == [(["git", "status", "--porcelain", "--untracked-files=all"], expected_kwargs)]

    calls.clear()
    responses = iter([
        SimpleNamespace(stdout=""),
        SimpleNamespace(stdout="cd973588e0b5e99304770b4a159e21ff20c2baf9\n"),
    ])

    def clean_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return next(responses)

    monkeypatch.setattr(module.subprocess, "run", clean_run)
    assert module._git_commit() == "cd973588e0b5e99304770b4a159e21ff20c2baf9"
    assert calls == [
        (["git", "status", "--porcelain", "--untracked-files=all"], expected_kwargs),
        (["git", "rev-parse", "HEAD"], expected_kwargs),
    ]
