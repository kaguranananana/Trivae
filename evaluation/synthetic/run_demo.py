from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from evaluation.synthetic.corpus import build_synthetic_benchmark  # noqa: E402
from trivae.bootstrap.application import create_application  # noqa: E402
from trivae.config.dotenv import load_environment_file  # noqa: E402
from trivae.config.settings import load_settings  # noqa: E402
from trivae.data.storage.sqlite_read import SQLiteCanonicalReadRepository  # noqa: E402
from trivae.evaluation.calibration import export_calibration_sheet, score_calibration  # noqa: E402
from trivae.evaluation.contracts import EvaluationCaseBundle, EvaluationSuite  # noqa: E402
from trivae.evaluation.diagnosis import diagnosis as compute_diagnosis  # noqa: E402
from trivae.evaluation.diagnosis import evidence_records, summarize_diagnosis_runs  # noqa: E402
from trivae.evaluation.diff import diff_diagnoses  # noqa: E402
from trivae.evaluation.diff_render import render_diff_html, render_diff_markdown  # noqa: E402
from trivae.evaluation.finding_judge import diagnose  # noqa: E402
from trivae.evaluation.runner import EvaluationRunner  # noqa: E402
from trivae.evaluation.store import SQLiteEvaluationStore  # noqa: E402
from trivae.evaluation.variant import ControlledVariant  # noqa: E402
from trivae.evaluation.workspace import EvaluationWorkspace  # noqa: E402
from trivae.observability.contracts import TraceMetrics, TraceProjection  # noqa: E402
from trivae.query.contracts import QueryRequest, QueryResult  # noqa: E402
from trivae.query.evidence.recovery import finalize_answer_gracefully  # noqa: E402
from trivae.query.evidence.tool_records import ToolMessageItem, ToolResultRecord  # noqa: E402
from trivae.query.evidence.types import scope_snapshot  # noqa: E402
from trivae.query.runtime.contracts import RuntimeResult, RuntimeToolCall  # noqa: E402


def _record_for_ids(
    db: SQLiteCanonicalReadRepository,
    request: QueryRequest,
    mids: list[str],
    *,
    visible_mids: set[str],
    full_mids: set[str],
    tool_name: str = "lexical_search",
) -> ToolResultRecord:
    items = []
    for idx, mid in enumerate(mids, 1):
        msg = db.read_message_by_id(mid)
        if msg is None:
            continue
        items.append(ToolMessageItem(result_item_id=str(idx), message=msg, is_hit=(idx == 1)))
    projected = frozenset(f"m1-{i}" for i, item in enumerate(items, 1) if item.message.internal_message_id in visible_mids)
    full = frozenset(f"m1-{i}" for i, item in enumerate(items, 1) if item.message.internal_message_id in full_mids)
    snap = scope_snapshot(request.scope)
    return ToolResultRecord(
        tool_call_id=f"{request.request_id}/tool/1",
        tool_result_id=f"{request.request_id}/tool/1/result",
        run_id=request.request_id,
        tool_name=tool_name,
        status="ok",
        scope_snapshot=snap,
        query_scope_snapshot=snap,
        message_items=tuple(items),
        projected_message_handles=projected,
        full_message_handles=full,
    )


def _deterministic_answers(id_map: dict[str, str]) -> dict[str, dict[str, Any]]:
    def ids(*codes: str) -> list[str]:
        return [id_map[c] for c in codes]

    def idset(*codes: str) -> set[str]:
        return {id_map[c] for c in codes}

    return {
        "syn-01-exact-fix@v1": {
            "base": {
                "mids": ids("m102", "m104"),
                "visible": idset("m102", "m104"),
                "full": idset("m104"),
                "answer": "林岚指出根因是读事务升级写事务时 WAL 已被其他连接推进，建议改为 BEGIN IMMEDIATE 并设置 busy_timeout=5000 [m1-2]。",
                "verdicts": {"F1": "完整", "F2": "部分"},
                "tokens": 4200, "latency_ms": 1850.0,
            },
            "cand": {
                "mids": ids("m102", "m104", "m105"),
                "visible": idset("m102", "m104", "m105"),
                "full": idset("m104", "m105"),
                "answer": "林岚指出根因是读事务升级写事务时 WAL 已被其他连接推进，改为 BEGIN IMMEDIATE 并加 busy_timeout=5000 [m1-2]；陈默实测 200 次并发写入 0 报错 [m1-3]。",
                "verdicts": {"F1": "完整", "F2": "完整"},
                "tokens": 3600, "latency_ms": 1420.0,
            },
        },
        "syn-02-topic-tradeoff@v1": {
            "base": {
                "mids": ids("m202", "m203", "m204"),
                "visible": idset("m202", "m203"),
                "full": idset("m202", "m203"),
                "answer": "林岚建议 100 万行以内用 sqlite-vec + FTS5 零额外运维，超过 500 万向量延迟会上升 [m1-2]；许宁反馈 Qdrant 空载吃 420MB 触发 OOM [m1-1]。",
                "verdicts": {"F1": "完整", "F2": "部分"},
                "tokens": 5100, "latency_ms": 2100.0,
            },
            "cand": {
                "mids": ids("m202", "m203", "m204"),
                "visible": idset("m202", "m203", "m204"),
                "full": idset("m202", "m203", "m204"),
                "answer": "林岚建议 100 万行以内低 QPS 用 sqlite-vec + FTS5，但超过 500 万向量延迟上升 [m1-2]；许宁最初称 Qdrant 空载 420MB 触发 OOM [m1-1]，后更正 on_disk mmap 降至 110MB 但个人单机仍选 SQLite [m1-3]。",
                "verdicts": {"F1": "完整", "F2": "完整"},
                "tokens": 4400, "latency_ms": 1700.0,
            },
        },
        "syn-03-day-overview@v1": {
            "base": {
                "mids": ids("m301", "m302", "m304", "m306"),
                "visible": idset("m301", "m302", "m304", "m306"),
                "full": idset("m301", "m302", "m304", "m306"),
                "answer": "12 月 17 日讨论了沙箱预热池把冷启从 490ms 降到 42ms、复用会话 1.2ms [m1-1]，陈默提醒跨请求必须销毁容器 [m1-2]；另发布了 prompt-bench [m1-3]，且预算预留 40% 后强制截停率从 90% 降到 0% [m1-4]。",
                "verdicts": {"F1": "完整", "F2": "完整"},
                "tokens": 4800, "latency_ms": 1950.0,
            },
            "cand": {
                "mids": ids("m301", "m302", "m304", "m306"),
                "visible": idset("m301", "m302", "m304", "m306"),
                "full": idset("m301", "m302", "m304", "m306"),
                "answer": "12 月 17 日沙箱压测显示预热容器池将冷启从 490ms 降至 42ms、同会话复用 1.2ms [m1-1]，跨请求须销毁容器防串库 [m1-2]；检索预留 40% 预算使截停率从 90% 降至 0% [m1-4]，并发布了 prompt-bench [m1-3]。",
                "verdicts": {"F1": "完整", "F2": "完整"},
                "tokens": 4100, "latency_ms": 1520.0,
            },
        },
        "syn-04-url-stats@v1": {
            "base": {
                "mids": ids("m106", "m205", "m303", "m304"),
                "visible": idset("m106", "m205", "m303", "m304"),
                "full": idset("m106", "m205", "m303", "m304"),
                "answer": "统计到 sqlite-lens 提及 3 次 [m1-1, m1-2, m1-3]，prompt-bench 提及 2 次 [m1-2, m1-4]。",
                "verdicts": {"F1": "完整", "F2": "部分"},
                "tokens": 6800, "latency_ms": 2900.0,
            },
            "cand": {
                "mids": ids("m106", "m205", "m303", "m304", "m305"),
                "visible": idset("m106", "m205", "m303", "m304", "m305"),
                "full": idset("m106", "m205", "m303", "m304", "m305"),
                "answer": "提及次数排序：sqlite-lens 3 次 [m1-1, m1-2, m1-3]，prompt-bench 2 次 [m1-2, m1-4]，trace-view 1 次 [m1-5]。",
                "verdicts": {"F1": "完整", "F2": "完整"},
                "tokens": 3900, "latency_ms": 1350.0,
                "used_sandbox": True,
            },
        },
        "syn-05-empty-window@v1": {
            "base": {"mids": [], "visible": set(), "full": set(), "answer": "在 2026 年 12 月 19 日范围内未检索到任何匹配消息。", "verdicts": {}, "tokens": 1200, "latency_ms": 700.0},
            "cand": {"mids": [], "visible": set(), "full": set(), "answer": "在 2026 年 12 月 19 日范围内未检索到任何匹配消息。", "verdicts": {}, "tokens": 1100, "latency_ms": 620.0},
        },
        "syn-06-scope-isolation@v1": {
            "base": {"mids": [], "visible": set(), "full": set(), "answer": "当前限定群聊范围内未找到关于「星海计划-X99」的讨论。", "verdicts": {}, "tokens": 1300, "latency_ms": 750.0},
            "cand": {"mids": [], "visible": set(), "full": set(), "answer": "当前限定群聊范围内未找到关于「星海计划-X99」的讨论。", "verdicts": {}, "tokens": 1150, "latency_ms": 650.0},
        },
    }


def _make_deterministic_executor(
    db: SQLiteCanonicalReadRepository,
    scenarios: dict[str, dict[str, Any]],
    arm: str,
    variant: ControlledVariant,
    traces: dict[str, TraceProjection],
) -> Any:
    async def _exec(request: QueryRequest) -> QueryResult:
        case_id = str(request.data_snapshot["evaluation_case"])
        spec = scenarios[case_id][arm]
        mids = spec["mids"]
        if mids:
            rec = _record_for_ids(db, request, mids, visible_mids=spec["visible"], full_mids=spec["full"])
            final = finalize_answer_gracefully(spec["answer"], run_id=request.request_id, tool_results=(rec,), scope=request.scope)
            artifact = final.artifact
            tool_results = (rec,)
            calls = [RuntimeToolCall("lexical_search", "ok", round=1)]
            if spec.get("used_sandbox"):
                calls.append(RuntimeToolCall("run_python_analysis", "ok", round=2))
        else:
            snap = scope_snapshot(request.scope)
            rec = ToolResultRecord(
                tool_call_id=f"{request.request_id}/tool/1",
                tool_result_id=f"{request.request_id}/tool/1/result",
                run_id=request.request_id,
                tool_name="get_recent_messages",
                status="ok",
                scope_snapshot=snap,
                query_scope_snapshot=snap,
                limitations=("coverage:complete",),
            )
            final = finalize_answer_gracefully(spec["answer"], run_id=request.request_id, tool_results=(rec,), scope=request.scope)
            artifact = final.artifact
            tool_results = (rec,)
            calls = [RuntimeToolCall("get_recent_messages", "ok", round=1)]
        tid = f"trace-{arm}-{case_id}"
        traces[tid] = TraceProjection(
            trace_id=tid,
            request_id=request.request_id,
            profile="normal",
            started_at="2026-12-29T00:00:00Z",
            terminal_at="2026-12-29T00:00:02Z",
            terminal_status="completed",
            completeness="complete",
            timeline=(),
            failures=(),
            metrics=TraceMetrics(
                total_duration_ms=float(spec["latency_ms"]),
                stage_durations_ms={},
                providers=(variant.provider,),
                models=(variant.model,),
                usage={},
                tool_count=len(calls),
                retrieval_count=1,
            ),
        )
        rt = RuntimeResult(
            final_answer=spec["answer"],
            provider=variant.provider,
            model=variant.model,
            termination="completed",
            tool_calls=tuple(calls),
            tool_results=tool_results,
            tool_rounds=len(calls),
            usage={"input_tokens": int(spec["tokens"] * 0.8), "cached_input_tokens": int(spec["tokens"] * 0.4), "output_tokens": int(spec["tokens"] * 0.2)},
        )
        return QueryResult(rt, answer_artifact=artifact, trace_id=tid, finalization_diagnostics=final.diagnostics)

    return _exec


def run_deterministic_demo(work_dir: Path) -> dict[str, Any]:
    bundle = build_synthetic_benchmark(work_dir)
    suite: EvaluationSuite = bundle["suite"]
    cases: dict[str, EvaluationCaseBundle] = {c.identity: c for c in bundle["cases"]}
    scenarios = _deterministic_answers(bundle["id_map"])
    freeze_manifest: Path = bundle["freeze_manifest"]
    frozen = json.loads(freeze_manifest.read_text(encoding="utf-8"))

    reports: dict[str, dict[str, Any]] = {}
    for arm, variant_key in (("base", "baseline_variant_path"), ("cand", "candidate_variant_path")):
        variant = ControlledVariant.from_dict(json.loads(Path(bundle[variant_key]).read_text(encoding="utf-8")))
        rec_dir = work_dir / f"record-{arm}"
        rec_dir.mkdir(parents=True, exist_ok=True)
        eval_db = rec_dir / "evaluation.sqlite3"
        with EvaluationWorkspace.create(freeze_manifest) as ws:
            db = SQLiteCanonicalReadRepository(ws.database_path)
            store = SQLiteEvaluationStore(eval_db)
            traces: dict[str, TraceProjection] = {}
            try:
                executor = _make_deterministic_executor(db, scenarios, arm, variant, traces)
                runner = EvaluationRunner(query_executor=executor, trace_reader=traces.__getitem__, store=store, database_path=ws.database_path)
                runs = asyncio.run(runner.run_suite(suite, cases, variant))
            finally:
                db.close()
                store.close()
            ws.mark_results_persisted()

        manifest = {
            "schema_version": 1, "status": "completed", "suite": suite.to_dict(),
            "cases": [c.to_dict() for c in bundle["cases"]],
            "freeze_id": frozen["freeze_id"], "snapshot": frozen["snapshot"],
            "index_state": frozen["index_state"], "variant": variant.to_dict(),
            "judge_version": "evidence-v1", "repetitions": 1,
            "runs": [{"run_id": r.run_id, "case": f"{r.case_id}@v{r.case_version}", "trace_id": r.trace_id} for r in runs],
        }
        (rec_dir / "experiment.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        (rec_dir / "runs.json").write_text(json.dumps([r.to_dict() for r in runs], ensure_ascii=False, indent=2), encoding="utf-8")

        rows = evidence_records(rec_dir, freeze_manifest)
        for row in rows:
            verdict_map = scenarios[row["case"]][arm]["verdicts"]
            tb = row.get("tool_behavior") or {}
            structured = bool(tb.get("sql_tool_sequence") or tb.get("sandbox_tool_sequence"))
            for finding in row["findings"]:
                state = verdict_map.get(finding["id"])
                if state:
                    finding["verdict"] = {"state": state, "reason": "deterministic synthetic verdict", "lines": [1]}
                finding["diagnosis"] = compute_diagnosis(finding, delivered=row["delivered"], structured=structured)
        counts: dict[str, int] = {}
        for row in rows:
            for f in row["findings"]:
                counts[f["diagnosis"]] = counts.get(f["diagnosis"], 0) + 1
        reports[arm] = {
            "version": "evidence-v1",
            "counts": counts,
            "summary": summarize_diagnosis_runs(rows),
            "runs": rows,
        }
        (work_dir / f"diagnose-{arm}.json").write_text(json.dumps(reports[arm], ensure_ascii=False, indent=2), encoding="utf-8")

    diff = diff_diagnoses(reports["base"], reports["cand"], baseline_label="synthetic-baseline", candidate_label="synthetic-candidate")
    (work_dir / "diff.json").write_text(json.dumps(diff, ensure_ascii=False, indent=2), encoding="utf-8")
    (work_dir / "diff.md").write_text(render_diff_markdown(diff), encoding="utf-8")
    (work_dir / "diff.html").write_text(render_diff_html(diff), encoding="utf-8")

    sheet = export_calibration_sheet(reports["cand"], seed=42)
    for item in sheet["items"]:
        item["human_state"] = "完整"
    calibration = score_calibration(reports["cand"], sheet)
    (work_dir / "calibration.json").write_text(json.dumps(calibration, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"work_dir": str(work_dir), "diff": diff, "calibration": calibration}


def run_live_demo(work_dir: Path, *, model_id: str, judge_model: str, models_config: Path | None,
                  enable_sandbox: bool, check_faithfulness: bool) -> dict[str, Any]:
    load_environment_file(None)
    agent_settings = load_settings(model_id=model_id, role="agent", config_path=models_config)
    judge_settings = load_settings(model_id=judge_model, role="judge", config_path=models_config)
    bundle = build_synthetic_benchmark(
        work_dir,
        code_version="live-demo",
        provider=agent_settings.provider,
        model=agent_settings.model_name,
    )
    suite: EvaluationSuite = bundle["suite"]
    cases: dict[str, EvaluationCaseBundle] = {c.identity: c for c in bundle["cases"]}
    freeze_manifest: Path = bundle["freeze_manifest"]
    frozen = json.loads(freeze_manifest.read_text(encoding="utf-8"))

    variant_key = "candidate_variant_path" if enable_sandbox else "baseline_variant_path"
    variant = ControlledVariant.from_dict(json.loads(Path(bundle[variant_key]).read_text(encoding="utf-8")))
    rec_dir = work_dir / "record-live"
    rec_dir.mkdir(parents=True, exist_ok=True)
    eval_db = rec_dir / "evaluation.sqlite3"

    async def _run() -> Any:
        with EvaluationWorkspace.create(freeze_manifest) as ws:
            async with create_application(
                ws.database_path,
                agent_settings=agent_settings,
                evaluation_database_path=eval_db,
            ) as app:
                if variant.sandbox_enabled:
                    from trivae.capabilities.python_sandbox import is_sandbox_capability_ready

                    if not is_sandbox_capability_ready(app.capability_registry):
                        raise RuntimeError(
                            "Live synthetic benchmark with --enable-sandbox requires TRIVAE_SANDBOX_ENABLED=true and a ready Docker sandbox"
                        )
                runs = await app.evaluate_suite(suite, cases, variant)
                manifest = {
                    "schema_version": 1, "status": "completed", "suite": suite.to_dict(),
                    "cases": [c.to_dict() for c in bundle["cases"]],
                    "freeze_id": frozen["freeze_id"], "snapshot": frozen["snapshot"],
                    "index_state": frozen["index_state"], "variant": variant.to_dict(),
                    "judge_version": "evidence-v1", "repetitions": 1,
                    "runs": [{"run_id": r.run_id, "case": f"{r.case_id}@v{r.case_version}", "trace_id": r.trace_id} for r in runs],
                }
                (rec_dir / "experiment.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
                (rec_dir / "runs.json").write_text(json.dumps([r.to_dict() for r in runs], ensure_ascii=False, indent=2), encoding="utf-8")
            ws.mark_results_persisted()

        report = await diagnose(
            rec_dir,
            freeze_manifest,
            judge=judge_settings,
            cache=work_dir / "judge-cache",
            live=True,
            check_faithfulness=check_faithfulness,
        )
        (work_dir / "diagnose-live.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report

    report = asyncio.run(_run())
    return {"work_dir": str(work_dir), "counts": report["counts"], "summary": report["summary"]}


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Trivae's zero-privacy synthetic evaluation benchmark")
    parser.add_argument("--mode", choices=("deterministic", "live"), default="deterministic")
    parser.add_argument("--work-dir", type=Path, default=Path("data/evaluation/synthetic-demo"))
    parser.add_argument("--model", default="glm-5.4")
    parser.add_argument("--judge-model", default=None)
    parser.add_argument("--models-config", type=Path, default=None)
    parser.add_argument("--enable-sandbox", action="store_true")
    parser.add_argument("--check-faithfulness", action="store_true")
    args = parser.parse_args()

    if args.mode == "deterministic":
        res = run_deterministic_demo(args.work_dir)
        print(json.dumps({
            "mode": "deterministic",
            "work_dir": res["work_dir"],
            "regression_gate": res["diff"]["regression_gate"],
            "critical_complete": res["diff"]["overview"]["critical_complete_rate"],
            "funnel_full": res["diff"]["overview"]["funnel_full_rate"],
            "calibration_exact_agreement": res["calibration"]["five_class"]["exact_agreement"],
        }, ensure_ascii=False, indent=2))
        return 0

    res = run_live_demo(
        args.work_dir,
        model_id=args.model,
        judge_model=args.judge_model or args.model,
        models_config=args.models_config,
        enable_sandbox=args.enable_sandbox,
        check_faithfulness=args.check_faithfulness,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
