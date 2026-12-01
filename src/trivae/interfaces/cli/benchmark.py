"""Trivae CLI benchmark、retrieval 评测与 holdout 命令实现。"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import cast

import trivae.interfaces.cli as _cli
from trivae.bootstrap.application import TrivaeApplication
from trivae.config.settings import SettingsError, load_router_jev_settings
from trivae.evaluation import (
    BlindAnnotationPacket,
    ControlledVariant,
    EvaluationCaseBundle,
    EvaluationContractError,
    EvaluationRun,
    EvaluationSuite,
    LLMRetrievalAnnotator,
    RelevanceAnnotationSet,
    RetrievalQuerySet,
    SealedRetrievalPacket,
    build_retrieval_audit_queue,
    build_retrieval_metrics,
)
from trivae.evaluation.benchmark.closure import BenchmarkFinalFreezeRecord, HoldoutRegistrationRecord
from trivae.evaluation.benchmark.environment import capture_environment
from trivae.evaluation.benchmark.orchestrator import BenchmarkOrchestrator
from trivae.evaluation.store import EvaluationStoreError


def _load_variant(path: Path) -> ControlledVariant:
    """从 version-controlled JSON 读取 Variant；CLI 不在这里推断配置。"""

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvaluationContractError(f"variant JSON cannot be read: {path}") from exc
    return ControlledVariant.from_dict(payload)


def _case_paths(path: Path) -> tuple[Path, ...]:
    """解析单文件或 Case 目录，保持目录顺序确定。"""

    if path.is_file():
        return (path,)
    if path.is_dir():
        paths = tuple(sorted(path.glob("*.json")))
        if not paths:
            raise EvaluationContractError(f"Case directory contains no JSON files: {path}")
        return paths
    raise EvaluationContractError(f"Case path does not exist: {path}")


def _load_cases(path: Path) -> dict[str, EvaluationCaseBundle]:
    """加载 Case，并同时建立 identity 与 case_id 索引供 Suite reference 解析。"""

    cases: dict[str, EvaluationCaseBundle] = {}
    for case_path in _case_paths(path):
        case = EvaluationCaseBundle.from_json(case_path)
        cases[case.identity] = case
        cases[case.case_id] = case
    return cases


def _write_json_projection(payload: object, output_path: Path | None) -> None:
    """把 bounded JSON projection 输出到 stdout 或用户明确指定的文件。"""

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


def _write_create_only_json(path: Path, payload: object) -> None:
    """Save a complete local evaluation projection without replacing earlier evidence."""

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    except FileExistsError as exc:
        raise EvaluationContractError(f"evaluation artifact already exists: {path.name}") from exc


def _write_json_checkpoint(path: Path, payload: object) -> None:
    """Atomically refresh a recovery projection while an experiment is still running."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        raise EvaluationContractError(f"evaluation recovery projection cannot be written: {path.name}") from exc


def _persist_formal_run_artifacts(application: TrivaeApplication, record_dir: Path) -> tuple[EvaluationRun, ...]:
    """Copy durable Run and full Trace projections out before a temporary database is removed."""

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


def _run_retrieval_packet_command(args: argparse.Namespace) -> int:
    """通过 Application facade 生成 local-only blind/sealed packet。"""

    query_set = RetrievalQuerySet.from_json(args.queries)
    lexical_variant = _cli._load_variant(args.lexical_variant)
    semantic_variant = _cli._load_variant(args.semantic_variant)
    with _cli.create_application(
        args.database,
        semantic_index_path=args.semantic_index,
    ) as application:
        blind, sealed = application.generate_retrieval_annotation_packet(
            query_set,
            lexical_variant,
            semantic_variant,
        )
    output_dir: Path = args.output_dir
    _write_json_projection(blind.to_dict(), output_dir / "blind-packet.json")
    _write_json_projection(sealed.to_dict(), output_dir / "sealed-metadata.json")
    _write_json_projection(
        {
            "schema_version": "retrieval-annotation-v1",
            "packet_id": blind.packet_id,
            "snapshot_id": blind.snapshot_id,
            "query_count": len(query_set.queries),
            "candidate_count": len(blind.candidates),
            "blind_packet": "blind-packet.json",
            "sealed_metadata": "sealed-metadata.json",
            "privacy": "local_only_gitignored_contains_private_chat_content",
        },
        output_dir / "packet-summary.json",
    )
    return 0


def _run_retrieval_annotation_command(args: argparse.Namespace) -> int:
    """执行 blind LLM 初筛；输出始终是 provisional，并同时生成 audit queue。"""

    packet = BlindAnnotationPacket.from_json(args.packet)
    sealed = SealedRetrievalPacket.from_json(args.sealed)
    if packet.packet_id != sealed.packet_id:
        raise EvaluationContractError("blind packet does not match sealed metadata")
    annotator = LLMRetrievalAnnotator(_cli.load_settings())
    annotations = asyncio.run(annotator.annotate(packet, batch_size=args.batch_size))
    audit_queue = build_retrieval_audit_queue(sealed, annotations)
    output_dir: Path = args.output_dir
    _write_json_projection(annotations.to_dict(), output_dir / "annotations.json")
    _write_json_projection(audit_queue, output_dir / "audit-queue.json")
    return 0


def _run_router_jev_evaluation(args: argparse.Namespace) -> int:
    """配对运行 Router provider 并只写入不含 query/secret 的诊断 projection。"""

    from trivae.evaluation.router_jev import (
        RouterEvaluationError,
        load_router_evaluation_cases,
        run_paired_router_evaluation,
        write_router_evaluation_report,
    )
    from trivae.query.jev_provider import JevRouteDecisionProvider
    from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter

    jev_settings = load_router_jev_settings()
    if not jev_settings.enabled:
        raise EvaluationContractError("Router Jev evaluation requires TRIVIAE_ROUTER_JEV_ENABLED=true")
    if not jev_settings.api_key:
        raise EvaluationContractError("Router Jev evaluation requires OPENROUTER_API_KEY in the environment")
    if args.repeat <= 0:
        raise EvaluationContractError("Router Jev evaluation --repeat must be positive")

    try:
        suite_id, cases = load_router_evaluation_cases(args.cases)
        primary_settings = _cli.load_settings()
        baseline = OpenAIAgentsRuntimeAdapter(settings=primary_settings)
        jev_provider = JevRouteDecisionProvider(jev_settings)

        async def run() -> dict[str, object]:
            """在同一异步边界内运行两种 provider，并明确释放各自的 transport。"""

            try:
                return await run_paired_router_evaluation(
                    suite_id=suite_id,
                    cases=cases,
                    llm_completion=baseline.complete_text_with_observation,
                    jev_provider=jev_provider,
                    llm_identity={
                        "provider": primary_settings.provider,
                        "model": primary_settings.model_name,
                    },
                    jev_model=jev_settings.model,
                    repetitions=args.repeat,
                )
            finally:
                await jev_provider.aclose()
                await baseline.aclose()

        report = asyncio.run(run())
        # 记录本次 Router 专属配置，始终排除 OPENROUTER_API_KEY。
        report["configured_router_jev"] = {
            "enabled": jev_settings.enabled,
            "model": jev_settings.model,
            "endpoint": jev_settings.endpoint,
            "mode": jev_settings.mode,
        }
        write_router_evaluation_report(report, args.output)
    except RouterEvaluationError as exc:
        raise EvaluationContractError(str(exc)) from exc
    summary = {
        "status": report["status"],
        "suite_id": suite_id,
        "case_count": len(cases),
        "repetitions": args.repeat,
        "output": str(args.output),
        "promotion_recommendation": report["promotion_recommendation"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _run_retrieval_metrics_command(args: argparse.Namespace) -> int:
    """读取 sealed provenance 与标签，生成不含聊天正文的 paired metrics。"""

    sealed = SealedRetrievalPacket.from_json(args.sealed)
    annotations = RelevanceAnnotationSet.from_json(args.annotations)
    report = build_retrieval_metrics(sealed, annotations)
    _write_json_projection(report, args.output)
    return 0


async def _run_benchmark_with_application(args: argparse.Namespace) -> dict[str, object]:
    """在同一个 async context 内运行 benchmark 并关闭 Application。"""

    # create-only 检查必须早于 Application 初始化，防止新实验污染已有评测库或覆盖旧报告。
    if args.output_dir.exists():
        raise EvaluationContractError(f"benchmark output directory already exists: {args.output_dir}")
    if args.evaluation_database is not None and args.evaluation_database.exists():
        raise EvaluationContractError(f"evaluation database already exists: {args.evaluation_database}")
    # Provider 配置必须在创建 Application 前校验，避免缺配置时逐 Case 重复写失败记录。
    _cli.load_settings()
    suite = EvaluationSuite.from_json(args.suite)
    variant_paths = tuple(args.variant)
    # Application 的异步 client 在同一 loop 中完成请求与关闭，避免跨 loop 释放连接。
    async with _cli.create_application(
        args.database,
        evaluation_database_path=args.evaluation_database,
    ) as application:
        return await _cli.run_benchmark_async(
            application=application,
            database_path=args.database,
            manifest_path=args.manifest,
            suite=suite,
            cases_dir=args.cases_dir,
            variant_paths=variant_paths,
            output_dir=args.output_dir,
            repetitions=args.repeat,
            paired_by_case=args.paired_by_case,
            paired_order=args.paired_order,
        )


async def _run_holdout_with_application(args: argparse.Namespace) -> dict[str, object]:
    """在 Gate 3 identity 复核后执行一次性 holdout，并持久化 claim 状态。"""

    from trivae.evaluation.benchmark.closure import (
        assert_finalized_run_inputs,
        begin_holdout_run,
        complete_holdout_run,
        fail_holdout_run,
    )

    # Holdout 是一次性运行；先校验 Provider，不能先创建 claim 再发现本地配置缺失。
    _cli.load_settings()
    if isinstance(args.repeat, bool) or not isinstance(args.repeat, int) or args.repeat <= 0:
        raise EvaluationContractError("holdout repetitions must be a positive integer")
    suite = EvaluationSuite.from_json(args.suite)
    cases = _cli._load_cases(args.cases_dir)
    variants = tuple(_cli._load_variant(path) for path in args.variant)
    freeze = _load_final_freeze(args.freeze)
    registration = _load_holdout_registration(args.registration)
    async with _cli.create_application(
        args.database,
        evaluation_database_path=args.evaluation_database,
    ) as application:
        orchestrator = BenchmarkOrchestrator(application=application, database_path=args.database)
        manifest = orchestrator.load_manifest(args.manifest)
        gate = orchestrator.preflight_gate(manifest)
        if not gate.passed:
            return {"status": "gate_failed", "gate": gate.to_dict()}
        # 所有 identity 检查都发生在 claim 和 provider 请求前，失败时不会留下“已开始”的假象。
        assert_finalized_run_inputs(
            freeze=freeze,
            manifest=manifest,
            suite=suite,
            cases=cases,
            variants=variants,
            split="holdout",
            registration=registration,
            freeze_path=args.freeze,
        )
        claim_path, _claim = begin_holdout_run(
            freeze=freeze,
            freeze_path=args.freeze,
            registration_path=args.registration,
            output_dir=args.output_dir,
        )
        try:
            outcome = await _cli.run_benchmark_async(
                application=application,
                database_path=args.database,
                manifest_path=args.manifest,
                suite=suite,
                cases_dir=args.cases_dir,
                variant_paths=tuple(args.variant),
                output_dir=args.output_dir,
                repetitions=args.repeat,
                holdout_sealed=True,
            )
            if outcome.get("status") != "completed":
                raise EvaluationContractError(
                    f"holdout benchmark did not complete: {outcome.get('status')}"
                )
            completed_claim = complete_holdout_run(claim_path, args.output_dir / "report.json")
        except Exception as exc:  # noqa: BLE001 - claim 必须保留真实失败原因
            fail_holdout_run(claim_path, exc)
            raise
    outcome["holdout_run_claim"] = completed_claim.to_dict()
    return outcome


def _load_final_freeze(path: Path) -> BenchmarkFinalFreezeRecord:
    """读取 final freeze；schema 或 identity 损坏由 contract 显式拒绝。"""

    return BenchmarkFinalFreezeRecord.from_json(path)


def _load_holdout_registration(path: Path) -> HoldoutRegistrationRecord:
    """读取 holdout registration；损坏或 schema 漂移由 contract 显式拒绝。"""

    return HoldoutRegistrationRecord.from_json(path)


def _run_benchmark_command(args: argparse.Namespace) -> int:
    """Benchmark 编排 CLI：gate、冻结、封存、运行、评分和报告合并。"""

    try:
        if args.benchmark_command == "gate":
            with _cli.create_application(args.database) as application:
                orchestrator = BenchmarkOrchestrator(application=application, database_path=args.database)
                manifest = orchestrator.load_manifest(args.manifest)
                gate = orchestrator.preflight_gate(manifest)
            print(json.dumps({"status": "passed" if gate.passed else "failed", "gate": gate.to_dict()}, ensure_ascii=False, indent=2))
            return 0 if gate.passed else 1

        if args.benchmark_command == "capture-environment":
            with _cli.create_application(args.database) as application:
                snapshot = application.materialize_evaluation_snapshot()
                status = application.semantic_index_status()
                persisted = status.persisted_identity
                if persisted is None:
                    raise EvaluationContractError("semantic index is missing; cannot capture environment")
                manifest = capture_environment(
                    benchmark=args.benchmark,
                    database_path=args.database,
                    snapshot=snapshot,
                    semantic_index_identity=persisted.serialized,
                )
            manifest.to_json(args.output)
            print(json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2))
            return 0

        if args.benchmark_command == "freeze-final":
            from trivae.evaluation.benchmark.closure import assert_development_acceptance, capture_final_freeze

            if args.output.exists():
                raise EvaluationContractError(f"final freeze already exists: {args.output}")
            if args.gate2_freeze is not None and not args.gate2_freeze.is_file():
                raise EvaluationContractError(f"Gate 2 freeze does not exist: {args.gate2_freeze}")
            suite = EvaluationSuite.from_json(args.suite)
            cases = _cli._load_cases(args.cases_dir)
            variants = tuple(_cli._load_variant(path) for path in args.variant)
            with _cli.create_application(args.database) as application:
                orchestrator = BenchmarkOrchestrator(application=application, database_path=args.database)
                manifest = orchestrator.load_manifest(args.manifest)
                gate = orchestrator.preflight_gate(manifest)
                if not gate.passed:
                    print(json.dumps({"status": "gate_failed", "gate": gate.to_dict()}, ensure_ascii=False, indent=2))
                    return 1
                development_acceptance = assert_development_acceptance(
                    output_dir=args.development_dir,
                    manifest=manifest,
                    suite=suite,
                    variants=variants,
                )
                freeze = capture_final_freeze(
                    manifest=manifest,
                    suite=suite,
                    dev_cases=cases,
                    variants=variants,
                    gate2_freeze_path=args.gate2_freeze,
                )
            freeze.to_json(args.output)
            print(
                json.dumps(
                    {
                        "status": "completed",
                        "development_acceptance": development_acceptance,
                        "freeze": freeze.to_dict(),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.benchmark_command == "seal-holdout":
            from trivae.evaluation.benchmark.closure import register_holdout

            if args.output.exists():
                raise EvaluationContractError(f"holdout registration already exists: {args.output}")
            freeze = _load_final_freeze(args.freeze)
            suite = EvaluationSuite.from_json(args.suite)
            cases = _cli._load_cases(args.cases_dir)
            registration = register_holdout(
                freeze=freeze,
                freeze_path=args.freeze,
                suite=suite,
                holdout_cases=cases,
            )
            registration.to_json(args.output)
            print(
                json.dumps(
                    {"status": "completed", "registration": registration.to_dict()},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.benchmark_command == "run-holdout":
            outcome = asyncio.run(_run_holdout_with_application(args))
            summary = {
                "status": outcome["status"],
                "gate": outcome.get("gate"),
                "report_path": str(args.output_dir / "report.json"),
                "markdown_path": str(args.output_dir / "report.md"),
                "failures_path": str(args.output_dir / "failures" / "failures.json"),
                "holdout_run_claim": outcome.get("holdout_run_claim"),
            }
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0 if outcome["status"] == "completed" else 1

        if args.benchmark_command == "merge-report":
            from trivae.evaluation.benchmark.closure import merge_reports, read_holdout_run_claim

            freeze = _load_final_freeze(args.freeze)
            claim = read_holdout_run_claim(args.freeze)
            if claim.status != "completed":
                raise EvaluationContractError(
                    f"holdout run claim is not completed: {claim.status}"
                )
            if claim.benchmark != freeze.benchmark:
                raise EvaluationContractError("holdout run claim benchmark differs from final freeze")
            if claim.output_dir != str(args.holdout_dir.resolve()):
                raise EvaluationContractError("holdout run claim output_dir differs from --holdout-dir")
            expected_report = str((args.holdout_dir / "report.json").resolve())
            if claim.report_path != expected_report:
                raise EvaluationContractError("holdout run claim report_path differs from holdout report")
            report = merge_reports(
                development_dir=args.development_dir,
                holdout_dir=args.holdout_dir,
                output_dir=args.output_dir,
                freeze=freeze,
            )
            metadata = report.get("metadata")
            full_available = metadata.get("full_available") if isinstance(metadata, Mapping) else None
            print(
                json.dumps(
                    {
                        "status": "completed",
                        "full_available": full_available,
                        "report_path": str(args.output_dir / "report.json"),
                        "markdown_path": str(args.output_dir / "report.md"),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.benchmark_command == "retrieval-score":
            from trivae.evaluation.benchmark.orchestrator import run_module_retrieval_scoring

            with _cli.create_application(args.database) as application:
                outcome = run_module_retrieval_scoring(
                    application=application,
                    database_path=args.database,
                    manifest_path=args.manifest,
                    query_set_path=args.queries,
                    cases_dir=args.cases_dir,
                    lexical_variant_path=args.lexical_variant,
                    semantic_variant_path=args.semantic_variant,
                    output_path=args.output,
                )
            print(json.dumps({"status": outcome["status"]}, ensure_ascii=False, indent=2))
            return 0 if outcome["status"] == "completed" else 1

        if args.benchmark_command == "judge":
            from trivae.evaluation.benchmark.orchestrator import judge_records

            records = json.loads(Path(args.records).read_text(encoding="utf-8"))
            settings = _cli.load_settings()
            with _cli.create_application(
                args.database,
                evaluation_database_path=args.evaluation_database,
            ) as application:
                outcome = judge_records(
                    application=application,
                    records=records,
                    cases_dir=args.cases_dir,
                    settings=settings,
                    output_path=args.output,
                )
            print(json.dumps(outcome, ensure_ascii=False, indent=2))
            return 0 if outcome["status"] == "completed" else 1

        if args.benchmark_command == "audit":
            from trivae.evaluation.benchmark.audit import CaseAudit

            audit = CaseAudit(database_path=args.database, case_dirs=tuple(args.cases_dir))
            try:
                result = audit.audit()
            finally:
                audit.close()
            if args.output is not None:
                Path(args.output).parent.mkdir(parents=True, exist_ok=True)
                Path(args.output).write_text(
                    json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["passed"] else 1

        if args.benchmark_command == "run":
            outcome = asyncio.run(_run_benchmark_with_application(args))
            summary = {
                "status": outcome["status"],
                "gate": outcome.get("gate"),
                "report_path": str(args.output_dir / "report.json"),
                "markdown_path": str(args.output_dir / "report.md"),
                "failures_path": str(args.output_dir / "failures" / "failures.json"),
            }
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0 if outcome["status"] == "completed" else 1
    except (EvaluationContractError, EvaluationStoreError, SettingsError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    raise EvaluationContractError("unsupported benchmark command")
