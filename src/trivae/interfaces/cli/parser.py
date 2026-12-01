"""Trivae CLI 参数解析器构建。"""

from __future__ import annotations

import argparse
from pathlib import Path


def build_parser() -> argparse.ArgumentParser:
    """构造 CLI parser，不在 import 时初始化数据库或外部服务。"""

    parser = argparse.ArgumentParser(prog="trivae", description="Trivae high-noise chat intelligence system")
    subparsers = parser.add_subparsers(dest="command")
    # 认证入口只配置命令，不在解析阶段读取凭证、创建数据库或打开浏览器。
    from trivae.interfaces.auth_cli import configure_auth_parser

    configure_auth_parser(subparsers)
    # 无人值守导入入口保持独立适配，避免影响交互式 Query 或原 import 命令。
    from trivae.interfaces.import_once_cli import configure_import_once_parser

    configure_import_once_parser(subparsers)
    # 日报复用现有模型配置，但拥有独立的数据选择和邮件交付入口。
    from trivae.interfaces.digest_cli import configure_digest_parser

    configure_digest_parser(subparsers)
    import_parser = subparsers.add_parser("import", help="Import QQ chat exports into the Canonical Store")
    import_parser.add_argument(
        "--raw-dir",
        type=Path,
        default=Path("data/raw"),
        help="Directory containing QQChatExporter JSON files",
    )
    import_parser.add_argument(
        "--database",
        type=Path,
        default=Path("data/trivae.sqlite3"),
        help="SQLite Canonical Store path",
    )
    import_subparsers = import_parser.add_subparsers(dest="import_command")
    import_diagnostics_parser = import_subparsers.add_parser(
        "diagnostics",
        help="Read existing ImportBatch and ImportError diagnostics",
    )
    import_diagnostics_parser.add_argument("--batch-id", help="Filter one import batch")
    import_diagnostics_parser.add_argument("--source-file", help="Filter one source file")
    import_diagnostics_parser.add_argument(
        "--database",
        type=Path,
        default=Path("data/trivae.sqlite3"),
        help="SQLite database path",
    )
    chat_parser = subparsers.add_parser("chat", help="Interactively query the Canonical chat store")
    chat_parser.add_argument(
        "--database",
        type=Path,
        default=Path("data/trivae.sqlite3"),
        help="SQLite Canonical Store path",
    )
    chat_parser.add_argument(
        "--verbose",
        action="store_true",
        help="Show detailed route, plan, tool, retrieval, usage, and normalized event metadata (plain mode only)",
    )
    chat_parser.add_argument(
        "--plain",
        action="store_true",
        help="Use the streaming stdout renderer instead of the interactive Textual TUI",
    )
    chat_parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional dotenv path; defaults to .env in the current directory when present",
    )
    trace_parser = subparsers.add_parser("trace", help="Read a persisted Trace projection")
    trace_subparsers = trace_parser.add_subparsers(dest="trace_command", required=True)
    trace_show_parser = trace_subparsers.add_parser("show", help="Show one Trace projection")
    trace_show_parser.add_argument("trace_id", help="Trace identity returned by QueryResult")
    trace_show_parser.add_argument(
        "--database",
        type=Path,
        default=Path("data/trivae.sqlite3"),
        help="SQLite database path",
    )
    trace_export_parser = trace_subparsers.add_parser(
        "export",
        help="Export one Trace as a human-readable text log",
    )
    trace_export_parser.add_argument("trace_id", help="Trace identity returned by QueryResult")
    trace_export_parser.add_argument(
        "--database",
        type=Path,
        default=Path("data/trivae.sqlite3"),
        help="SQLite database path",
    )
    trace_export_parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional text log output path",
    )
    trace_export_parser.add_argument(
        "--view",
        choices=("transcript", "raw"),
        default="transcript",
        help="Text projection view; raw keeps normalized events instead of the human transcript",
    )
    trace_export_parser.add_argument(
        "--context",
        choices=("delta", "full"),
        default="delta",
        help="Model context detail for transcript view; full keeps every captured input per turn",
    )
    evaluation_parser = subparsers.add_parser("eval", help="Run local Evaluation against the production Query path")
    evaluation_parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional dotenv path; defaults to .env in the current directory when present",
    )
    evaluation_subparsers = evaluation_parser.add_subparsers(dest="evaluation_command", required=True)
    eval_cases_parser = evaluation_subparsers.add_parser("cases", help="Validate versioned Evaluation Cases")
    eval_cases_subparsers = eval_cases_parser.add_subparsers(dest="cases_command", required=True)
    eval_cases_validate_parser = eval_cases_subparsers.add_parser("validate", help="Validate one Case or directory")
    eval_cases_validate_parser.add_argument("path", type=Path, help="Case JSON file or directory")
    eval_cases_version_parser = eval_cases_subparsers.add_parser("new-version", help="Create a new Case version")
    eval_cases_version_parser.add_argument("--source", type=Path, required=True)
    eval_cases_version_parser.add_argument("--output", type=Path, required=True)
    eval_cases_version_parser.add_argument("--snapshot", type=Path, help="Freeze manifest for a new unreviewed data version")
    eval_run_parser = evaluation_subparsers.add_parser("run", help="Execute a versioned Suite")
    eval_run_parser.add_argument("--suite", type=Path, required=True, help="Evaluation Suite JSON")
    eval_run_parser.add_argument("--variant", type=Path, required=True, help="Controlled Variant JSON")
    eval_run_parser.add_argument("--agent-model", help="Named model profile; defaults to evaluation.agent")
    eval_run_parser.add_argument("--models-config", type=Path, help="Model registry YAML; defaults to config/models.yaml")
    eval_run_parser.add_argument(
        "--cases-dir",
        type=Path,
        default=Path("evaluation/cases"),
        help="Directory containing versioned Case JSON files",
    )
    eval_run_parser.add_argument(
        "--database",
        type=Path,
        default=None,
        help="Canonical database for exploratory runs; formal runs use the supplied master freeze",
    )
    eval_run_parser.add_argument(
        "--evaluation-database",
        type=Path,
        default=None,
        help="Independent SQLite Evaluation Store path",
    )
    eval_run_parser.add_argument("--repeat", type=int, default=1, help="Number of repetitions per Case")
    eval_run_parser.add_argument("--case-list", type=Path,
                                 help="JSON array of exact Case identities to run within the Suite")
    eval_run_parser.add_argument("--record-dir", type=Path, help="Create a formal experiment record")
    eval_run_parser.add_argument("--freeze-manifest", type=Path, help="Validated frozen master manifest for a formal run")
    eval_run_parser.add_argument("--judge-version", default="none", help="Judge identity or none")
    eval_run_parser.add_argument("--allow-prompt-variant", action="store_true",
                                 help="Allow a named prompt candidate while keeping other eval@v1 conditions fixed")
    eval_run_parser.add_argument("--keep-workspace", action="store_true",
                                 help="Retain the temporary database clone for debugging until workspace expiry")
    eval_freeze = evaluation_subparsers.add_parser("freeze-data", help="Freeze private canonical and index databases")
    eval_freeze.add_argument("--database", type=Path, required=True)
    eval_freeze.add_argument("--semantic-index", type=Path, default=None)
    eval_freeze.add_argument("--output-dir", type=Path, required=True)
    eval_clone = evaluation_subparsers.add_parser("clone-data", help="Create a working copy of a frozen master")
    eval_clone.add_argument("--manifest", type=Path, required=True)
    eval_clone.add_argument("--output-dir", type=Path, required=True)
    eval_cleanup = evaluation_subparsers.add_parser("cleanup-workspaces", help="Remove expired managed evaluation workspaces")
    eval_cleanup.add_argument("--manifest", type=Path, required=True, help="Validated frozen master manifest")
    eval_cleanup.add_argument("--max-age-days", type=float, default=7.0,
                              help="Expiry for abandoned workspaces; retained debug copies have their own expiry")
    eval_candidates = evaluation_subparsers.add_parser("suite-candidates", help="Prepare unreviewed Cases on new data")
    eval_candidates.add_argument("--suite", type=Path, required=True)
    eval_candidates.add_argument("--cases-dir", type=Path, required=True)
    eval_candidates.add_argument("--freeze-manifest", type=Path, required=True)
    eval_candidates.add_argument("--output-dir", type=Path, required=True)
    eval_exp_compare = evaluation_subparsers.add_parser("compare-experiments", help="Check experiment comparability")
    eval_exp_compare.add_argument("--baseline", type=Path, required=True)
    eval_exp_compare.add_argument("--candidate", type=Path, required=True)
    eval_report = evaluation_subparsers.add_parser("report", help="Report run, review and judge failures separately")
    eval_report.add_argument("--evaluation-database", type=Path, required=True)
    eval_report.add_argument("--suite-id")
    eval_report.add_argument("--judgments", type=Path)
    eval_report.add_argument("--output", type=Path, help="Create-only local JSON output")
    eval_review = evaluation_subparsers.add_parser("review", help="Save a structured human or model-assisted Review")
    eval_review.add_argument("--evaluation-database", type=Path, required=True)
    eval_review.add_argument("--review", type=Path, required=True)
    eval_sync = evaluation_subparsers.add_parser("langsmith-sync", help="Upload saved runs as a LangSmith experiment")
    eval_sync.add_argument("--suite", type=Path, required=True)
    eval_sync.add_argument("--cases-dir", type=Path, required=True)
    eval_sync.add_argument("--evaluation-database", type=Path, required=True)
    eval_sync.add_argument("--run-id", action="append", help="Select one persisted Run; repeat for a suite")
    eval_sync.add_argument("--variant-id", help="Select this variant from benchmark --records")
    eval_sync.add_argument("--variant-file", type=Path, help="Declared historical Variant configuration")
    eval_sync.add_argument("--experiment", required=True)
    eval_sync.add_argument("--trace-database", type=Path)
    eval_sync.add_argument("--records", type=Path, help="Existing benchmark raw-records.json")
    eval_sync.add_argument("--judgments", type=Path, help="Existing benchmark judge results")
    eval_sync.add_argument("--failures", type=Path, help="Existing benchmark failure details")
    eval_sync.add_argument("--manifest", type=Path, help="Formal experiment.json with runtime conditions")
    eval_sync.add_argument("--history-report", type=Path, help="Original benchmark report with environment and Variant")
    eval_sync.add_argument("--history-note", help="Historical stage and comparison limitations")
    eval_sync.add_argument("--require-complete", action="store_true", help="Require matching Case, Result and complete Trace")
    eval_sync.add_argument("--import-time", action="store_true",
                           help="Use import time on LangSmith; keep original run times and duration in outputs")
    eval_sync.add_argument("--content", type=Path, help="Optional explicitly prepared case/run text")
    eval_sync.add_argument("--metadata-only", action="store_true", help="Do not export original questions/answers")
    eval_sync.add_argument("--ledger", type=Path, default=Path("data/evaluation/langsmith-external.sqlite3"))
    eval_map = evaluation_subparsers.add_parser("langsmith-map", help="Look up LangSmith IDs for a local Run")
    eval_map.add_argument("--run-id", required=True)
    eval_map.add_argument("--ledger", type=Path, default=Path("data/evaluation/langsmith-external.sqlite3"))
    eval_resolve = evaluation_subparsers.add_parser("langsmith-resolve", help="Resolve remote Run IDs after ingestion")
    eval_resolve.add_argument("--experiment", required=True)
    eval_resolve.add_argument("--ledger", type=Path, default=Path("data/evaluation/langsmith-external.sqlite3"))
    eval_review_sync = evaluation_subparsers.add_parser("langsmith-review-sync", help="Upload a later local Review")
    eval_review_sync.add_argument("--evaluation-database", type=Path, required=True)
    eval_review_sync.add_argument("--review-id", required=True)
    eval_review_sync.add_argument("--experiment", required=True)
    eval_review_sync.add_argument("--ledger", type=Path, default=Path("data/evaluation/langsmith-external.sqlite3"))
    eval_show_parser = evaluation_subparsers.add_parser("show", help="Show one persisted Evaluation Run")
    eval_show_parser.add_argument("run_id", help="Evaluation Run identity")
    eval_show_parser.add_argument(
        "--database",
        type=Path,
        default=Path("data/trivae.sqlite3"),
        help="SQLite Canonical Store path",
    )
    eval_show_parser.add_argument(
        "--evaluation-database",
        type=Path,
        default=None,
        help="Independent SQLite Evaluation Store path",
    )
    eval_compare_parser = evaluation_subparsers.add_parser("compare", help="Build a blind paired comparison")
    eval_compare_parser.add_argument("--case", type=Path, required=True, help="Evaluation Case JSON")
    eval_compare_parser.add_argument("--baseline", required=True, help="Baseline Run identity")
    eval_compare_parser.add_argument("--candidate", required=True, help="Candidate Run identity")
    eval_compare_parser.add_argument("--baseline-variant", type=Path, required=True, help="Baseline Variant JSON")
    eval_compare_parser.add_argument("--candidate-variant", type=Path, required=True, help="Candidate Variant JSON")
    eval_compare_parser.add_argument("--seed", default=None, help="Blind randomization seed")
    eval_compare_parser.add_argument(
        "--database",
        type=Path,
        default=Path("data/trivae.sqlite3"),
        help="SQLite Canonical Store path",
    )
    eval_compare_parser.add_argument(
        "--evaluation-database",
        type=Path,
        default=None,
        help="Independent SQLite Evaluation Store path",
    )
    evaluation_subparsers.add_parser("regression", help="Show M6 failure regression coverage")
    eval_router_jev_parser = evaluation_subparsers.add_parser(
        "router-jev",
        help="Run a paired ambiguous-Router evaluation against the existing LLM and OpenRouter Jev",
    )
    eval_router_jev_parser.add_argument(
        "--cases",
        type=Path,
        default=Path("evaluation/router-jev/cases-v1.json"),
        help="Versioned Router case manifest",
    )
    eval_router_jev_parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Create-only path for the secret-free diagnostic report",
    )
    eval_router_jev_parser.add_argument("--repeat", type=int, default=1, help="Paired repetitions per case")
    eval_snapshot_parser = evaluation_subparsers.add_parser(
        "snapshot",
        help="Materialize a secret-free Canonical Dataset Snapshot manifest",
    )
    eval_snapshot_parser.add_argument(
        "--database",
        type=Path,
        default=Path("data/trivae.sqlite3"),
        help="SQLite Canonical Store path",
    )
    eval_snapshot_parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional JSON output path; stdout is used when omitted",
    )
    retrieval_packet_parser = evaluation_subparsers.add_parser(
        "retrieval-packet",
        help="Generate local-only blind and sealed lexical/semantic annotation packets",
    )
    retrieval_packet_parser.add_argument("--queries", type=Path, required=True)
    retrieval_packet_parser.add_argument("--lexical-variant", type=Path, required=True)
    retrieval_packet_parser.add_argument("--semantic-variant", type=Path, required=True)
    retrieval_packet_parser.add_argument(
        "--database",
        type=Path,
        default=Path("data/trivae.sqlite3"),
        help="SQLite Canonical Store path",
    )
    retrieval_packet_parser.add_argument(
        "--semantic-index",
        type=Path,
        default=None,
        help="Optional independent semantic SQLite path",
    )
    retrieval_packet_parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("data/evaluation/semantic-vs-lexical-provisional-v1"),
        help="Gitignored local artifact directory",
    )
    retrieval_annotate_parser = evaluation_subparsers.add_parser(
        "retrieval-annotate",
        help="Create LLM-assisted provisional blind labels and a human audit queue",
    )
    retrieval_annotate_parser.add_argument("--packet", type=Path, required=True)
    retrieval_annotate_parser.add_argument("--sealed", type=Path, required=True)
    retrieval_annotate_parser.add_argument("--batch-size", type=int, default=12)
    retrieval_annotate_parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("data/evaluation/semantic-vs-lexical-provisional-v1"),
        help="Gitignored local artifact directory",
    )
    retrieval_metrics_parser = evaluation_subparsers.add_parser(
        "retrieval-metrics",
    )
    benchmark_parser = evaluation_subparsers.add_parser(
        "benchmark",
        help="resume-benchmark orchestration: environment gate, end-to-end runs, scoring and report",
    )
    benchmark_subparsers = benchmark_parser.add_subparsers(dest="benchmark_command", required=True)
    benchmark_gate_parser = benchmark_subparsers.add_parser(
        "gate", help="Verify the pinned environment manifest against the live environment"
    )
    benchmark_gate_parser.add_argument("--database", type=Path, default=Path("data/trivae.sqlite3"))
    benchmark_gate_parser.add_argument("--manifest", type=Path, required=True)
    benchmark_capture_parser = benchmark_subparsers.add_parser(
        "capture-environment", help="Capture and persist a BenchmarkEnvironmentManifest"
    )
    benchmark_capture_parser.add_argument("--database", type=Path, default=Path("data/trivae.sqlite3"))
    benchmark_capture_parser.add_argument("--benchmark", required=True, help="Benchmark name, e.g. resume-benchmark-v1")
    benchmark_capture_parser.add_argument("--output", type=Path, required=True)
    benchmark_run_parser = benchmark_subparsers.add_parser(
        "run", help="Run a benchmark suite across variants and write scoring outputs"
    )
    benchmark_run_parser.add_argument("--database", type=Path, default=Path("data/trivae.sqlite3"))
    benchmark_run_parser.add_argument("--evaluation-database", type=Path, default=None)
    benchmark_run_parser.add_argument("--manifest", type=Path, required=True)
    benchmark_run_parser.add_argument("--suite", type=Path, required=True)
    benchmark_run_parser.add_argument("--cases-dir", type=Path, action="append", required=True)
    benchmark_run_parser.add_argument("--variant", type=Path, action="append", required=True)
    benchmark_run_parser.add_argument("--output-dir", type=Path, required=True)
    benchmark_run_parser.add_argument("--repeat", type=int, default=1)
    benchmark_run_parser.add_argument(
        "--paired-by-case",
        action="store_true",
        help="Interleave variants for each Case to limit time-window drift in paired experiments",
    )
    benchmark_run_parser.add_argument(
        "--paired-order",
        choices=("fixed", "counterbalanced"),
        default="fixed",
        help="Use an opt-in deterministic AB/BA order for paired-by-case runs",
    )
    benchmark_retrieval_score_parser = benchmark_subparsers.add_parser(
        "retrieval-score", help="Deterministic module-level lexical/semantic scoring against benchmark GT"
    )
    benchmark_retrieval_score_parser.add_argument("--database", type=Path, default=Path("data/trivae.sqlite3"))
    benchmark_retrieval_score_parser.add_argument("--manifest", type=Path, required=True)
    benchmark_retrieval_score_parser.add_argument("--queries", type=Path, required=True)
    benchmark_retrieval_score_parser.add_argument("--cases-dir", type=Path, required=True)
    benchmark_retrieval_score_parser.add_argument("--lexical-variant", type=Path, required=True)
    benchmark_retrieval_score_parser.add_argument("--semantic-variant", type=Path, required=True)
    benchmark_retrieval_score_parser.add_argument("--output", type=Path, required=True)
    benchmark_judge_parser = benchmark_subparsers.add_parser(
        "judge", help="Tier 2 atomic-claim/citation judgment over persisted benchmark runs"
    )
    benchmark_judge_parser.add_argument("--database", type=Path, default=Path("data/trivae.sqlite3"))
    benchmark_judge_parser.add_argument("--evaluation-database", type=Path, default=None)
    benchmark_judge_parser.add_argument("--records", type=Path, required=True, help="raw-records.json from a benchmark run")
    benchmark_judge_parser.add_argument("--cases-dir", type=Path, required=True)
    benchmark_judge_parser.add_argument("--output", type=Path, required=True)
    benchmark_freeze_parser = benchmark_subparsers.add_parser(
        "freeze-final", help="Capture the Gate 3 Development identity after final review"
    )
    benchmark_freeze_parser.add_argument("--database", type=Path, default=Path("data/trivae.sqlite3"))
    benchmark_freeze_parser.add_argument("--manifest", type=Path, required=True)
    benchmark_freeze_parser.add_argument("--suite", type=Path, required=True)
    benchmark_freeze_parser.add_argument("--cases-dir", type=Path, required=True)
    benchmark_freeze_parser.add_argument("--variant", type=Path, action="append", required=True)
    benchmark_freeze_parser.add_argument(
        "--development-dir",
        type=Path,
        required=True,
        help="Completed final Development output directory to bind into the Gate 3 review",
    )
    benchmark_freeze_parser.add_argument("--output", type=Path, required=True)
    benchmark_freeze_parser.add_argument("--gate2-freeze", type=Path, default=None)
    benchmark_holdout_parser = benchmark_subparsers.add_parser(
        "seal-holdout", help="Register manually adjudicated holdout cases after Gate 3"
    )
    benchmark_holdout_parser.add_argument("--freeze", type=Path, required=True)
    benchmark_holdout_parser.add_argument("--suite", type=Path, required=True)
    benchmark_holdout_parser.add_argument("--cases-dir", type=Path, required=True)
    benchmark_holdout_parser.add_argument("--output", type=Path, required=True)
    benchmark_holdout_run_parser = benchmark_subparsers.add_parser(
        "run-holdout", help="Run the sealed holdout once through the production query path"
    )
    benchmark_holdout_run_parser.add_argument("--database", type=Path, default=Path("data/trivae.sqlite3"))
    benchmark_holdout_run_parser.add_argument("--evaluation-database", type=Path, default=None)
    benchmark_holdout_run_parser.add_argument("--manifest", type=Path, required=True)
    benchmark_holdout_run_parser.add_argument("--freeze", type=Path, required=True)
    benchmark_holdout_run_parser.add_argument("--registration", type=Path, required=True)
    benchmark_holdout_run_parser.add_argument("--suite", type=Path, required=True)
    benchmark_holdout_run_parser.add_argument("--cases-dir", type=Path, required=True)
    benchmark_holdout_run_parser.add_argument("--variant", type=Path, action="append", required=True)
    benchmark_holdout_run_parser.add_argument("--output-dir", type=Path, required=True)
    benchmark_holdout_run_parser.add_argument("--repeat", type=int, default=1)
    benchmark_merge_parser = benchmark_subparsers.add_parser(
        "merge-report", help="Merge sealed Development and holdout reports when identities match"
    )
    benchmark_merge_parser.add_argument("--development-dir", type=Path, required=True)
    benchmark_merge_parser.add_argument("--holdout-dir", type=Path, required=True)
    benchmark_merge_parser.add_argument("--freeze", type=Path, required=True)
    benchmark_merge_parser.add_argument("--output-dir", type=Path, required=True)
    benchmark_audit_parser = benchmark_subparsers.add_parser(
        "audit", help="Deterministic GT consistency audit over version-controlled benchmark cases"
    )
    benchmark_audit_parser.add_argument("--database", type=Path, default=Path("data/trivae.sqlite3"))
    benchmark_audit_parser.add_argument("--cases-dir", type=Path, action="append", required=True)
    benchmark_audit_parser.add_argument("--output", type=Path, default=None)
    retrieval_metrics_parser.add_argument("--sealed", type=Path, required=True)
    retrieval_metrics_parser.add_argument("--annotations", type=Path, required=True)
    retrieval_metrics_parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional metrics JSON path; stdout is used when omitted",
    )
    semantic_parser = subparsers.add_parser(
        "semantic",
        help="Inspect, rebuild, and smoke-test the local semantic derived index",
    )
    semantic_subparsers = semantic_parser.add_subparsers(dest="semantic_command", required=True)
    semantic_status_parser = semantic_subparsers.add_parser(
        "status",
        help="Show semantic provider/index identity and readiness",
    )
    semantic_rebuild_parser = semantic_subparsers.add_parser(
        "rebuild",
        help="Explicitly rebuild the semantic derived index",
    )
    semantic_rebuild_parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume an unfinished index with exactly matching source and index identity",
    )
    semantic_smoke_parser = semantic_subparsers.add_parser(
        "smoke",
        help="Run one bounded semantic retrieval smoke against the local index",
    )
    for semantic_command_parser in (
        semantic_status_parser,
        semantic_rebuild_parser,
        semantic_smoke_parser,
    ):
        semantic_command_parser.add_argument(
            "--database",
            type=Path,
            default=Path("data/trivae.sqlite3"),
            help="SQLite Canonical Store path",
        )
        semantic_command_parser.add_argument(
            "--semantic-index",
            type=Path,
            default=None,
            help="Optional independent semantic SQLite path",
        )
    semantic_smoke_parser.add_argument("--query", required=True, help="Semantic retrieval query")
    semantic_smoke_parser.add_argument(
        "--session-id",
        action="append",
        default=None,
        help="Optional trusted session ID; repeat to restrict the smoke scope",
    )
    semantic_smoke_parser.add_argument("--start-timestamp", type=int, default=None)
    semantic_smoke_parser.add_argument("--end-timestamp", type=int, default=None)
    semantic_smoke_parser.add_argument("--limit", type=int, default=5)
    semantic_smoke_parser.add_argument("--context-before", type=int, default=2)
    semantic_smoke_parser.add_argument("--context-after", type=int, default=2)
    semantic_smoke_parser.add_argument("--dense-top-k", type=int, default=40)
    semantic_smoke_parser.add_argument(
        "--rebuild",
        action="store_true",
        help="Rebuild the derived index before the smoke; otherwise an existing ready index is required",
    )
    diagnostics_parser = subparsers.add_parser(
        "import-diagnostics",
        help="Read existing ImportBatch and ImportError diagnostics",
    )
    diagnostics_parser.add_argument("--batch-id", help="Filter one import batch")
    diagnostics_parser.add_argument("--source-file", help="Filter one source file")
    diagnostics_parser.add_argument(
        "--database",
        type=Path,
        default=Path("data/trivae.sqlite3"),
        help="SQLite database path",
    )
    web_parser = subparsers.add_parser(
        "web",
        help="Start the local ChatLab-style Web UI (primary interaction surface)",
    )
    web_parser.add_argument(
        "--database",
        type=Path,
        default=Path("data/trivae.sqlite3"),
        help="SQLite Canonical Store path",
    )
    web_parser.add_argument("--host", default="127.0.0.1", help="Bind host; non-localhost disables local OS integrations")
    web_parser.add_argument("--port", type=int, default=8710, help="Bind port")
    web_parser.add_argument("--no-open", action="store_true", help="Do not auto-open the browser")
    return parser
