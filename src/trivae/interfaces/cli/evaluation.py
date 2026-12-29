from __future__ import annotations

import argparse
import asyncio
import json
import os
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast

import trivae.interfaces.cli as _cli
from trivae.bootstrap.application import TrivaeApplication
from trivae.config.settings import SettingsError
from trivae.evaluation import (
    ControlledVariant,
    EvaluationCaseBundle,
    EvaluationContractError,
    EvaluationRun,
    EvaluationSuite,
)
from trivae.evaluation.contracts import select_suite_references
from trivae.evaluation.store import EvaluationStoreError


def _load_variant(path: Path) -> ControlledVariant:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvaluationContractError(f"variant JSON cannot be read: {path}") from exc
    return ControlledVariant.from_dict(payload)


def _case_paths(path: Path) -> tuple[Path, ...]:
    if path.is_file():
        return (path,)
    if path.is_dir():
        paths = tuple(sorted(path.glob("*.json")))
        if not paths:
            raise EvaluationContractError(f"Case directory contains no JSON files: {path}")
        return paths
    raise EvaluationContractError(f"Case path does not exist: {path}")


def _load_cases(path: Path) -> dict[str, EvaluationCaseBundle]:
    cases: dict[str, EvaluationCaseBundle] = {}
    for case_path in _case_paths(path):
        case = EvaluationCaseBundle.from_json(case_path)
        cases[case.identity] = case
        cases[case.case_id] = case
    return cases


def _write_json_projection(payload: object, output_path: Path | None) -> None:
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    if output_path is None:
        print(serialized)
        return
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(serialized + "\n", encoding="utf-8")
    except OSError as exc:
        raise EvaluationContractError(f"JSON output cannot be written: {output_path}") from exc
    print(output_path.resolve())


def _write_json_checkpoint(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        raise EvaluationContractError(f"evaluation recovery projection cannot be written: {path.name}") from exc


def _persist_formal_run_artifacts(application: TrivaeApplication, record_dir: Path) -> tuple[EvaluationRun, ...]:
    from trivae.evaluation.store import SQLiteEvaluationStore

    store = cast(SQLiteEvaluationStore, application.evaluation_store)
    runs = store.list_runs()
    _write_json_checkpoint(record_dir / "runs.json", [run.to_dict() for run in runs])
    trace_directory = record_dir / "traces"
    trace_directory.mkdir(parents=True, exist_ok=True)
    for index, run in enumerate(runs, start=1):
        if run.trace_id is None:
            raise EvaluationContractError("formal run has no persisted Trace identity")
        trace = application.read_trace(run.trace_id)
        _write_json_checkpoint(trace_directory / f"trace-{index:03d}.json", asdict(trace))
    return runs


def _print_json(payload: object, *, indent: int | None = 2, sort_keys: bool = False) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=indent, sort_keys=sort_keys))


def _write_exclusive_json(path: Path, payload: object, error_message: str, *, sort_keys: bool = False) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=sort_keys)
            stream.write("\n")
    except OSError as exc:
        raise EvaluationContractError(error_message) from exc


def _run_cases_subcommand(args: argparse.Namespace) -> int:
    if args.cases_command != "new-version":
        cases = _cli._load_cases(args.path)
        _print_json({"status": "valid", "cases": sorted({case.identity for case in cases.values()})})
        return 0
    case = EvaluationCaseBundle.from_json(args.source)
    payload = case.to_dict()
    payload["version"] = case.version + 1
    now_iso = datetime.now(timezone.utc).isoformat()
    if args.snapshot is not None:
        try:
            freeze = json.loads(args.snapshot.read_text(encoding="utf-8"))
            payload["dataset_snapshot"] = freeze["snapshot"]
        except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
            raise EvaluationContractError("freeze manifest cannot be read") from exc
        payload["reference_findings"] = []
        payload["provenance"] = {
            "source": case.identity,
            "method": "new data snapshot; reference evidence removed pending review",
            "created_at": now_iso,
            "notes": "Candidate only; inspect and annotate evidence before claiming verified ground truth.",
        }
    else:
        payload["provenance"] = {
            "source": case.identity,
            "method": "new Case version pending review",
            "created_at": now_iso,
            "notes": "Copied reference evidence retains its original provenance; review changes before promotion.",
        }
    target = EvaluationCaseBundle.from_dict(payload)
    _write_exclusive_json(args.output, target.to_dict(), "new Case output cannot be created", sort_keys=True)
    _print_json({"case": target.identity, "status": "needs_review"}, indent=None)
    return 0


def _run_eval_suite_subcommand(args: argparse.Namespace) -> int:
    agent_settings = _cli.load_settings(
        model_id=args.agent_model,
        role="agent",
        config_path=args.models_config,
    )
    suite = EvaluationSuite.from_json(args.suite)
    variant = _cli._load_variant(args.variant)
    cases = _cli._load_cases(args.cases_dir)
    selected_cases = None
    if args.case_list is not None:
        try:
            selection = json.loads(args.case_list.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise EvaluationContractError("selected Case list cannot be read") from exc
        selected_cases = [ref.identity for ref in select_suite_references(suite, selection)]
    formal = args.record_dir is not None or args.freeze_manifest is not None
    if formal and (args.record_dir is None or args.freeze_manifest is None):
        raise EvaluationContractError("formal evaluation requires both --record-dir and a frozen master --freeze-manifest")

    async def _invoke_suite(application: object) -> tuple[EvaluationRun, ...]:
        if variant.sandbox_enabled:
            from trivae.capabilities.python_sandbox import is_sandbox_capability_ready

            registry = getattr(application, "capability_registry", None)
            if registry is None or not is_sandbox_capability_ready(registry):
                raise EvaluationContractError(
                    "variant requires sandbox_enabled=True, but sandbox capability is not ready (set TRIVAE_SANDBOX_ENABLED=true)"
                )
        kwargs = {"repetitions": args.repeat}
        if selected_cases is not None:
            kwargs["selected_cases"] = selected_cases
        return await application.evaluate_suite(suite, cases, variant, **kwargs)  # type: ignore[attr-defined]

    if formal:
        from trivae.evaluation.experiment_manifest import finish_experiment, prepare_experiment
        from trivae.evaluation.frozen_data import _validated_master
        from trivae.evaluation.store import SQLiteEvaluationStore
        from trivae.evaluation.workspace import EvaluationWorkspace

        if args.record_dir.exists():
            raise EvaluationContractError("formal experiment record directory already exists")
        _, master_database, _ = _validated_master(args.freeze_manifest)
        if args.database is not None and args.database.resolve() != master_database.resolve():
            raise EvaluationContractError("formal --database must identify the database in --freeze-manifest")
        evaluation_database = args.evaluation_database or args.record_dir / "evaluation.sqlite3"
        if evaluation_database.exists():
            raise EvaluationContractError("formal evaluation requires a new independent Evaluation database")

        workspace = EvaluationWorkspace.create(args.freeze_manifest, keep_debug_copy=args.keep_workspace)
        with workspace:
            manifest = None
            checkpoint_persisted = False

            async def evaluate_formal_suite() -> tuple[EvaluationRun, ...]:
                nonlocal checkpoint_persisted
                async with _cli.create_application(
                    workspace.database_path,
                    agent_settings=agent_settings,
                    evaluation_database_path=evaluation_database,
                    semantic_index_path=workspace.semantic_index_path,
                ) as application:
                    try:
                        return await _invoke_suite(application)
                    finally:
                        _persist_formal_run_artifacts(application, args.record_dir)
                        checkpoint_persisted = True

            try:
                manifest = prepare_experiment(
                    suite=suite,
                    cases=cases,
                    variant=variant,
                    database=workspace.database_path,
                    freeze_path=workspace.freeze_path,
                    output_dir=args.record_dir,
                    repetitions=args.repeat,
                    judge_version=args.judge_version,
                    selected_cases=selected_cases,
                    model_settings=agent_settings,
                    workspace_storage=workspace.record_storage(),
                    evaluation_database_path=evaluation_database,
                )
                runs = asyncio.run(evaluate_formal_suite())
                finish_experiment(args.record_dir, manifest, runs)
                workspace.mark_results_persisted()
            except BaseException as exc:
                if manifest is not None:
                    saved: tuple[EvaluationRun, ...] = ()
                    if evaluation_database.is_file():
                        store = SQLiteEvaluationStore(evaluation_database)
                        try:
                            saved = store.list_runs()
                        finally:
                            store.close()
                    interruption = isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError))
                    finish_experiment(
                        args.record_dir,
                        manifest,
                        saved,
                        error_type=type(exc).__name__,
                        status="interrupted" if interruption else "failed",
                    )
                    if checkpoint_persisted:
                        workspace.mark_results_persisted()
                raise
    else:
        database = args.database or Path("data/trivae.sqlite3")

        async def evaluate_exploratory_suite() -> tuple[EvaluationRun, ...]:
            async with _cli.create_application(
                database,
                agent_settings=agent_settings,
                evaluation_database_path=args.evaluation_database,
            ) as application:
                return await _invoke_suite(application)

        runs = asyncio.run(evaluate_exploratory_suite())
    _print_json({"suite": suite.identity, "variant": variant.to_dict(), "runs": [run.to_dict() for run in runs]})
    return 0


def _write_exclusive_text(path: Path, text: str, error_message: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
            stream.write(text)
    except OSError as exc:
        raise EvaluationContractError(error_message) from exc


def _run_diff_subcommand(args: argparse.Namespace) -> int:
    from trivae.evaluation.diff import diff_diagnoses
    from trivae.evaluation.diff_render import render_diff_html, render_diff_markdown
    from trivae.evaluation.experiment_manifest import compare_experiments

    if (args.baseline_record_dir is None) != (args.candidate_record_dir is None):
        raise EvaluationContractError("Specify both --baseline-record-dir and --candidate-record-dir together")
    comparability = None
    if args.baseline_record_dir is not None and args.candidate_record_dir is not None:
        comparability = compare_experiments(
            args.baseline_record_dir / "experiment.json",
            args.candidate_record_dir / "experiment.json",
            allow_judge_version_change=args.allow_judge_version_change,
        )
        if not comparability["comparable"]:
            raise EvaluationContractError(
                "Experiments are not comparable: " + "; ".join(comparability["reasons"])
            )
    try:
        baseline_report = json.loads(args.baseline.read_text(encoding="utf-8"))
        candidate_report = json.loads(args.candidate.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvaluationContractError("Diagnosis report JSON cannot be read") from exc
    diff = diff_diagnoses(
        baseline_report,
        candidate_report,
        baseline_label=args.baseline_label or args.baseline.stem,
        candidate_label=args.candidate_label or args.candidate.stem,
        comparability=comparability,
    )
    if args.format == "md":
        rendered = render_diff_markdown(diff)
    elif args.format == "html":
        rendered = render_diff_html(diff)
    else:
        rendered = json.dumps(diff, ensure_ascii=False, indent=2) + "\n"
    if args.output is not None:
        _write_exclusive_text(args.output, rendered, "Cannot create diff output")
        _print_json({
            "status": "created",
            "format": args.format,
            "output": str(args.output),
            "regression_gate": diff["regression_gate"],
        })
    else:
        print(rendered, end="")
    if args.fail_on_regression and not diff["regression_gate"]["passed"]:
        return 2
    return 0


def _run_calibrate_subcommand(args: argparse.Namespace) -> int:
    from trivae.evaluation.calibration import export_calibration_sheet, score_calibration

    try:
        report = json.loads(args.report.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvaluationContractError("Diagnosis report JSON cannot be read") from exc
    if args.calibrate_command == "export":
        sheet = export_calibration_sheet(
            report,
            sample=args.sample,
            seed=args.seed,
            only_critical=args.only_critical,
        )
        _write_exclusive_json(args.output, sheet, "Cannot create calibration sheet")
        _print_json({"status": "exported", "total_items": sheet["total_items"], "output": str(args.output)})
        return 0
    try:
        annotations = json.loads(args.annotations.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvaluationContractError("Annotations JSON cannot be read") from exc
    scored = score_calibration(report, annotations)
    if args.output is not None:
        _write_exclusive_json(args.output, scored, "Cannot create calibration score report")
        _print_json({
            "status": "scored",
            "total_items": scored["total_items"],
            "exact_agreement": scored["five_class"]["exact_agreement"],
            "cohens_kappa": scored["five_class"]["cohens_kappa"],
            "binary_f1": scored["binary_covered"]["f1"],
            "output": str(args.output),
        })
    else:
        _print_json(scored)
    return 0


def _run_evaluation_command(args: argparse.Namespace) -> int:
    try:
        _cli.load_environment_file(getattr(args, "env_file", None))
        cmd = args.evaluation_command
        if cmd == "cases":
            return _run_cases_subcommand(args)
        if cmd == "diff":
            return _run_diff_subcommand(args)
        if cmd == "calibrate":
            return _run_calibrate_subcommand(args)
        if cmd == "diagnose":
            from trivae.evaluation.finding_judge import diagnose

            if args.output.exists():
                raise EvaluationContractError("Diagnosis output already exists")
            settings = None if args.judge_model is None else _cli.load_settings(
                model_id=args.judge_model, role="judge", config_path=args.models_config,
            )
            try:
                report = asyncio.run(diagnose(
                    args.record_dir, args.freeze_manifest, judge=settings, cache=args.cache_dir, live=args.live,
                    prices=args.rates_cny,
                    agent_prices=args.agent_rates_cny,
                    judge_prices=args.judge_rates_cny,
                    check_faithfulness=args.check_faithfulness,
                ))
            except EvaluationContractError:
                raise
            except (OSError, KeyError, TypeError, ValueError) as exc:
                raise EvaluationContractError("Invalid evaluation records, workspace or judge cache") from exc
            _write_exclusive_json(args.output, report, "Cannot create diagnosis output")
            failed = sum(row["judge"]["status"] != "completed" for row in report["runs"] if "judge" in row)
            faith_failed = sum(
                row["faithfulness"]["status"] not in ("completed", "not_applicable", "empty")
                for row in report["runs"] if "faithfulness" in row
            )
            summary = {k: v for k, v in report.items() if k != "runs"}
            _print_json({
                **summary,
                "runs": len(report["runs"]),
                "judge_failures": failed,
                "faithfulness_failures": faith_failed,
                "output": str(args.output),
            })
            return 1 if (failed or faith_failed) else 0
        if cmd == "freeze-data":
            from trivae.evaluation.frozen_data import freeze_data
            frozen = freeze_data(args.database, args.semantic_index, args.output_dir)
            print(json.dumps({"status": "frozen", "freeze_id": frozen["freeze_id"]}))
            return 0
        if cmd == "clone-data":
            from trivae.evaluation.frozen_data import clone_frozen
            _print_json(clone_frozen(args.manifest, args.output_dir), indent=None)
            return 0
        if cmd == "cleanup-workspaces":
            from trivae.evaluation.workspace import cleanup_stale_workspaces
            if args.max_age_days < 0:
                raise EvaluationContractError("--max-age-days must not be negative")
            report = cleanup_stale_workspaces(args.manifest, max_age=timedelta(days=args.max_age_days))
            _print_json(report)
            return 1 if report["errors"] else 0
        if cmd == "compare-experiments":
            from trivae.evaluation.experiment_manifest import compare_experiments
            comparison = compare_experiments(args.baseline, args.candidate)
            _print_json(comparison)
            return 0 if comparison["comparable"] else 1
        if cmd == "report":
            from trivae.evaluation.reporting import run_report
            report = run_report(args.evaluation_database, suite_id=args.suite_id, judgments=args.judgments)
            if args.output is None:
                _print_json(report)
            else:
                _write_exclusive_json(args.output, report, "report output cannot be created")
                _print_json({"status": "created", "counts": report["counts"]}, indent=None)
            return 0
        if cmd == "review":
            from trivae.evaluation.contracts import EvaluationReview
            from trivae.evaluation.store import SQLiteEvaluationStore
            if not args.evaluation_database.is_file():
                raise EvaluationContractError("evaluation database does not exist")
            try:
                review = EvaluationReview.from_dict(json.loads(args.review.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError) as exc:
                raise EvaluationContractError("review JSON cannot be read") from exc
            store = SQLiteEvaluationStore(args.evaluation_database)
            try:
                store.get_run(review.run_id)
                try:
                    store.get_review(review.review_id)
                except EvaluationStoreError as exc:
                    if not str(exc).startswith("evaluation review not found:"):
                        raise
                else:
                    raise EvaluationContractError("review ID already exists; create a new review")
                store.save_review(review)
            finally:
                store.close()
            print(json.dumps({"status": "saved", "review_id": review.review_id}))
            return 0
        if cmd == "snapshot":
            with _cli.create_application(args.database) as application:
                snapshot = application.materialize_evaluation_snapshot()
            _write_json_projection(snapshot.to_dict(), args.output)
            return 0
        if cmd == "run":
            return _run_eval_suite_subcommand(args)
        if cmd == "show":
            with _cli.create_application(args.database, evaluation_database_path=args.evaluation_database) as application:
                run = application.read_evaluation_run(args.run_id)
            _print_json(run.to_dict())
            return 0
        if cmd == "compare":
            case = EvaluationCaseBundle.from_json(args.case)
            baseline_variant = _cli._load_variant(args.baseline_variant)
            candidate_variant = _cli._load_variant(args.candidate_variant)
            with _cli.create_application(args.database, evaluation_database_path=args.evaluation_database) as application:
                paired_comparison = application.compare_evaluation_runs(
                    case,
                    baseline_variant,
                    candidate_variant,
                    (args.baseline,),
                    (args.candidate,),
                    randomization_seed=args.seed,
                )
            _print_json(paired_comparison.to_dict())
            return 0
    except (EvaluationContractError, EvaluationStoreError, SettingsError) as exc:
        _print_json({"status": "error", "error": str(exc)})
        return 1
    raise EvaluationContractError("unsupported eval command")
