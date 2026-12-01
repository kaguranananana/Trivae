"""Trivae CLI eval 子命令实现。"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import trivae.interfaces.cli as _cli
from trivae.config.settings import SettingsError
from trivae.evaluation import (
    EvaluationCaseBundle,
    EvaluationContractError,
    EvaluationRun,
    EvaluationSuite,
)
from trivae.evaluation.contracts import select_suite_references
from trivae.evaluation.review import M6_FAILURE_REGRESSION_MAP
from trivae.evaluation.store import EvaluationStoreError
from trivae.interfaces.cli.benchmark import (
    _persist_formal_run_artifacts,
    _run_benchmark_command,
    _run_retrieval_annotation_command,
    _run_retrieval_metrics_command,
    _run_retrieval_packet_command,
    _run_router_jev_evaluation,
    _write_json_projection,
)


def _run_evaluation_command(args: argparse.Namespace) -> int:
    """Evaluation CLI 只调用 Application facade，不直接触碰 Runtime/Tool。"""

    try:
        # eval 的真实 provider run 同样需要凭据；dotenv 注入只发生在显式 CLI 边界。
        _cli.load_environment_file(getattr(args, "env_file", None))
        if args.evaluation_command == "cases":
            if args.cases_command == "new-version":
                case = EvaluationCaseBundle.from_json(args.source)
                payload = case.to_dict()
                payload["version"] = case.version + 1
                payload["provenance"] = {
                    "source": case.identity,
                    "method": "new Case version pending review",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "notes": "Copied reference evidence retains its original provenance; review changes before promotion.",
                }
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
                        "created_at": datetime.now(timezone.utc).isoformat(),
                        "notes": "Candidate only; inspect and annotate evidence before claiming verified ground truth.",
                    }
                target = EvaluationCaseBundle.from_dict(payload)
                try:
                    args.output.parent.mkdir(parents=True, exist_ok=True)
                    with args.output.open("x", encoding="utf-8") as stream:
                        json.dump(target.to_dict(), stream, ensure_ascii=False, indent=2, sort_keys=True)
                        stream.write("\n")
                except OSError as exc:
                    raise EvaluationContractError("new Case output cannot be created") from exc
                print(json.dumps({"case": target.identity, "status": "needs_review"}, ensure_ascii=False))
                return 0
            cases = _cli._load_cases(args.path)
            identities = sorted({case.identity for case in cases.values()})
            print(json.dumps({"status": "valid", "cases": identities}, ensure_ascii=False, indent=2))
            return 0

        if args.evaluation_command == "freeze-data":
            from trivae.evaluation.frozen_data import freeze_data
            frozen = freeze_data(args.database, args.semantic_index, args.output_dir)
            print(json.dumps({"status": "frozen", "freeze_id": frozen["freeze_id"]}))
            return 0

        if args.evaluation_command == "clone-data":
            from trivae.evaluation.frozen_data import clone_frozen
            print(json.dumps(clone_frozen(args.manifest, args.output_dir), ensure_ascii=False))
            return 0

        if args.evaluation_command == "cleanup-workspaces":
            from datetime import timedelta

            from trivae.evaluation.workspace import cleanup_stale_workspaces

            if args.max_age_days < 0:
                raise EvaluationContractError("--max-age-days must not be negative")
            report = cleanup_stale_workspaces(
                args.manifest,
                max_age=timedelta(days=args.max_age_days),
            )
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 1 if report["errors"] else 0

        if args.evaluation_command == "suite-candidates":
            from trivae.evaluation.suite_maintenance import rebase_suite
            result = rebase_suite(suite=EvaluationSuite.from_json(args.suite), cases=_cli._load_cases(args.cases_dir),
                                  freeze_path=args.freeze_manifest, output_dir=args.output_dir)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.evaluation_command == "compare-experiments":
            from trivae.evaluation.experiment_manifest import compare_experiments
            experiment_comparison = compare_experiments(args.baseline, args.candidate)
            print(json.dumps(experiment_comparison, ensure_ascii=False, indent=2))
            return 0 if experiment_comparison["comparable"] else 1

        if args.evaluation_command == "report":
            from trivae.evaluation.reporting import run_report
            report = run_report(args.evaluation_database, suite_id=args.suite_id, judgments=args.judgments)
            if args.output is None:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                try:
                    args.output.parent.mkdir(parents=True, exist_ok=True)
                    with args.output.open("x", encoding="utf-8") as stream:
                        json.dump(report, stream, ensure_ascii=False, indent=2)
                        stream.write("\n")
                except OSError as exc:
                    raise EvaluationContractError("report output cannot be created") from exc
                print(json.dumps({"status": "created", "counts": report["counts"]}, ensure_ascii=False))
            return 0

        if args.evaluation_command == "langsmith-map":
            from trivae.evaluation.langsmith_sync import lookup_mapping
            print(json.dumps(lookup_mapping(args.ledger, args.run_id), ensure_ascii=False, indent=2))
            return 0

        if args.evaluation_command == "langsmith-resolve":
            from trivae.evaluation.langsmith_sync import resolve_remote
            result = resolve_remote(ledger_path=args.ledger, experiment=args.experiment)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["status"] == "resolved" else 1

        if args.evaluation_command == "langsmith-review-sync":
            from trivae.evaluation.langsmith_sync import sync_review
            result = sync_review(evaluation_db=args.evaluation_database, ledger_path=args.ledger,
                                 experiment=args.experiment, review_id=args.review_id)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.evaluation_command == "review":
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

        if args.evaluation_command == "langsmith-sync":
            from trivae.evaluation.langsmith_sync import export_experiment
            suite = EvaluationSuite.from_json(args.suite)
            run_ids = args.run_id
            if args.variant_id is not None:
                if run_ids or args.records is None:
                    raise EvaluationContractError("--variant-id requires --records and cannot be combined with --run-id")
                try:
                    raw = json.loads(args.records.read_text(encoding="utf-8"))
                    case_ids = {ref.case_id for ref in suite.case_references}
                    run_ids = [record["run_id"] for record in raw if record.get("variant_id") == args.variant_id
                               and record.get("case_id") in case_ids]
                except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                    raise EvaluationContractError("benchmark records cannot be selected") from exc
            if not run_ids and args.manifest is not None:
                try:
                    record = json.loads(args.manifest.read_text(encoding="utf-8"))
                    run_ids = [item["run_id"] for item in record["runs"]]
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    raise EvaluationContractError("experiment manifest runs cannot be selected") from exc
            if not run_ids:
                raise EvaluationContractError("select --run-id, --variant-id with --records, or --manifest")
            result = export_experiment(
                evaluation_db=args.evaluation_database, suite=suite,
                cases=_cli._load_cases(args.cases_dir), include_content=not args.metadata_only and args.content is None,
                run_ids=run_ids, experiment=args.experiment, ledger_path=args.ledger,
                trace_db=args.trace_database, content_path=args.content,
                records_path=args.records, judgments_path=args.judgments, failures_path=args.failures,
                manifest_path=args.manifest,
                variant_path=args.variant_file, import_time=args.import_time,
                history_report_path=args.history_report, history_note=args.history_note,
                require_complete=args.require_complete,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.evaluation_command == "regression":
            print(json.dumps(dict(M6_FAILURE_REGRESSION_MAP), ensure_ascii=False, indent=2, sort_keys=True))
            return 0

        if args.evaluation_command == "router-jev":
            return _run_router_jev_evaluation(args)

        if args.evaluation_command == "snapshot":
            with _cli.create_application(args.database) as application:
                snapshot = application.materialize_evaluation_snapshot()
            _write_json_projection(snapshot.to_dict(), args.output)
            return 0

        if args.evaluation_command == "retrieval-packet":
            return _run_retrieval_packet_command(args)

        if args.evaluation_command == "retrieval-annotate":
            return _run_retrieval_annotation_command(args)

        if args.evaluation_command == "retrieval-metrics":
            return _run_retrieval_metrics_command(args)

        if args.evaluation_command == "benchmark":
            return _run_benchmark_command(args)

        if args.evaluation_command == "run":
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
            if args.allow_prompt_variant and (not formal or (suite.suite_id, suite.version) != ("eval", 1)):
                raise EvaluationContractError("--allow-prompt-variant requires a recorded eval@v1 experiment")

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

                workspace = EvaluationWorkspace.create(
                    args.freeze_manifest,
                    keep_debug_copy=args.keep_workspace,
                )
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
                                if selected_cases is not None:
                                    runs = await application.evaluate_suite(
                                        suite, cases, variant, repetitions=args.repeat, selected_cases=selected_cases,
                                    )
                                else:
                                    runs = await application.evaluate_suite(
                                        suite, cases, variant, repetitions=args.repeat,
                                    )
                                return runs
                            finally:
                                # Persist all completed Run and Trace records before closing and deleting the clone.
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
                            allow_prompt_variant=args.allow_prompt_variant,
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
                        if selected_cases is not None:
                            return await application.evaluate_suite(
                                suite, cases, variant, repetitions=args.repeat, selected_cases=selected_cases,
                            )
                        return await application.evaluate_suite(suite, cases, variant, repetitions=args.repeat)

                runs = asyncio.run(evaluate_exploratory_suite())
            print(
                json.dumps(
                    {"suite": suite.identity, "variant": variant.to_dict(), "runs": [run.to_dict() for run in runs]},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.evaluation_command == "show":
            with _cli.create_application(
                args.database,
                evaluation_database_path=args.evaluation_database,
            ) as application:
                run = application.read_evaluation_run(args.run_id)
            print(json.dumps(run.to_dict(), ensure_ascii=False, indent=2))
            return 0

        if args.evaluation_command == "compare":
            case = EvaluationCaseBundle.from_json(args.case)
            baseline_variant = _cli._load_variant(args.baseline_variant)
            candidate_variant = _cli._load_variant(args.candidate_variant)
            with _cli.create_application(
                args.database,
                evaluation_database_path=args.evaluation_database,
            ) as application:
                comparison = application.compare_evaluation_runs(
                    case,
                    baseline_variant,
                    candidate_variant,
                    (args.baseline,),
                    (args.candidate,),
                    randomization_seed=args.seed,
                )
            print(json.dumps(comparison.to_dict(), ensure_ascii=False, indent=2))
            return 0
    except (EvaluationContractError, EvaluationStoreError, SettingsError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    raise EvaluationContractError("unsupported eval command")
