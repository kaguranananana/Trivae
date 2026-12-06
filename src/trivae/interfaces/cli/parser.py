"""Trivae CLI 参数解析器构建。"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

_DEFAULT_DB = Path("data/trivae.sqlite3")
_DEFAULT_LANGSMITH_LEDGER = Path("data/evaluation/langsmith-external.sqlite3")


def _add_db(parser: argparse.ArgumentParser, *, default: Path | None = _DEFAULT_DB, help_text: str = "SQLite Canonical Store path") -> None:
    parser.add_argument("--database", type=Path, default=default, help=help_text)


def _add_eval_db(parser: argparse.ArgumentParser, *, required: bool = False) -> None:
    if required:
        parser.add_argument("--evaluation-database", type=Path, required=True)
    else:
        parser.add_argument("--evaluation-database", type=Path, default=None, help="Independent SQLite Evaluation Store path")


def _add_env_file(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional dotenv path; defaults to .env in the current directory when present",
    )


def _configure_eval_parser(subparsers: Any) -> None:
    evaluation_parser = subparsers.add_parser("eval", help="Run local Evaluation against the production Query path")
    _add_env_file(evaluation_parser)
    sub = evaluation_parser.add_subparsers(dest="evaluation_command", required=True)

    cases_parser = sub.add_parser("cases", help="Validate versioned Evaluation Cases")
    cases_sub = cases_parser.add_subparsers(dest="cases_command", required=True)
    cases_validate = cases_sub.add_parser("validate", help="Validate one Case or directory")
    cases_validate.add_argument("path", type=Path, help="Case JSON file or directory")
    cases_version = cases_sub.add_parser("new-version", help="Create a new Case version")
    cases_version.add_argument("--source", type=Path, required=True)
    cases_version.add_argument("--output", type=Path, required=True)
    cases_version.add_argument("--snapshot", type=Path, help="Freeze manifest for a new unreviewed data version")

    eval_run = sub.add_parser("run", help="Execute a versioned Suite")
    eval_run.add_argument("--suite", type=Path, required=True, help="Evaluation Suite JSON")
    eval_run.add_argument("--variant", type=Path, required=True, help="Controlled Variant JSON")
    eval_run.add_argument("--agent-model", help="Named model profile; defaults to evaluation.agent")
    eval_run.add_argument("--models-config", type=Path, help="Model registry YAML; defaults to config/models.yaml")
    eval_run.add_argument("--cases-dir", type=Path, default=Path("evaluation/cases"), help="Directory containing versioned Case JSON files")
    _add_db(eval_run, default=None, help_text="Canonical database for exploratory runs; formal runs use the supplied master freeze")
    _add_eval_db(eval_run)
    eval_run.add_argument("--repeat", type=int, default=1, help="Number of repetitions per Case")
    eval_run.add_argument("--case-list", type=Path, help="JSON array of exact Case identities to run within the Suite")
    eval_run.add_argument("--record-dir", type=Path, help="Create a formal experiment record")
    eval_run.add_argument("--freeze-manifest", type=Path, help="Validated frozen master manifest for a formal run")
    eval_run.add_argument("--judge-version", default="none", help="Judge identity or none")
    eval_run.add_argument("--allow-prompt-variant", action="store_true", help="Allow a named prompt candidate while keeping other eval@v1 conditions fixed")
    eval_run.add_argument("--keep-workspace", action="store_true", help="Retain the temporary database clone for debugging until workspace expiry")

    freeze = sub.add_parser("freeze-data", help="Freeze private canonical and index databases")
    freeze.add_argument("--database", type=Path, required=True)
    freeze.add_argument("--semantic-index", type=Path, default=None)
    freeze.add_argument("--output-dir", type=Path, required=True)

    clone = sub.add_parser("clone-data", help="Create a working copy of a frozen master")
    clone.add_argument("--manifest", type=Path, required=True)
    clone.add_argument("--output-dir", type=Path, required=True)

    cleanup = sub.add_parser("cleanup-workspaces", help="Remove expired managed evaluation workspaces")
    cleanup.add_argument("--manifest", type=Path, required=True, help="Validated frozen master manifest")
    cleanup.add_argument("--max-age-days", type=float, default=7.0, help="Expiry for abandoned workspaces; retained debug copies have their own expiry")

    candidates = sub.add_parser("suite-candidates", help="Prepare unreviewed Cases on new data")
    for flag in ("--suite", "--cases-dir", "--freeze-manifest", "--output-dir"):
        candidates.add_argument(flag, type=Path, required=True)

    exp_compare = sub.add_parser("compare-experiments", help="Check experiment comparability")
    exp_compare.add_argument("--baseline", type=Path, required=True)
    exp_compare.add_argument("--candidate", type=Path, required=True)

    report = sub.add_parser("report", help="Report run, review and judge failures separately")
    _add_eval_db(report, required=True)
    report.add_argument("--suite-id")
    report.add_argument("--judgments", type=Path)
    report.add_argument("--output", type=Path, help="Create-only local JSON output")

    review = sub.add_parser("review", help="Save a structured human or model-assisted Review")
    _add_eval_db(review, required=True)
    review.add_argument("--review", type=Path, required=True)

    sync = sub.add_parser("langsmith-sync", help="Upload saved runs as a LangSmith experiment")
    sync.add_argument("--suite", type=Path, required=True)
    sync.add_argument("--cases-dir", type=Path, required=True)
    _add_eval_db(sync, required=True)
    sync.add_argument("--run-id", action="append", help="Select one persisted Run; repeat for a suite")
    sync.add_argument("--variant-id", help="Select this variant from benchmark --records")
    sync.add_argument("--variant-file", type=Path, help="Declared historical Variant configuration")
    sync.add_argument("--experiment", required=True)
    sync.add_argument("--trace-database", type=Path)
    sync.add_argument("--records", type=Path, help="Existing benchmark raw-records.json")
    sync.add_argument("--judgments", type=Path, help="Existing benchmark judge results")
    sync.add_argument("--failures", type=Path, help="Existing benchmark failure details")
    sync.add_argument("--manifest", type=Path, help="Formal experiment.json with runtime conditions")
    sync.add_argument("--history-report", type=Path, help="Original benchmark report with environment and Variant")
    sync.add_argument("--history-note", help="Historical stage and comparison limitations")
    sync.add_argument("--require-complete", action="store_true", help="Require matching Case, Result and complete Trace")
    sync.add_argument("--import-time", action="store_true", help="Use import time on LangSmith; keep original run times and duration in outputs")
    sync.add_argument("--content", type=Path, help="Optional explicitly prepared case/run text")
    sync.add_argument("--metadata-only", action="store_true", help="Do not export original questions/answers")
    sync.add_argument("--ledger", type=Path, default=_DEFAULT_LANGSMITH_LEDGER)

    for cmd_name, help_text, req_flags in (
        ("langsmith-map", "Look up LangSmith IDs for a local Run", ("--run-id",)),
        ("langsmith-resolve", "Resolve remote Run IDs after ingestion", ("--experiment",)),
        ("langsmith-review-sync", "Upload a later local Review", ("--review-id", "--experiment")),
    ):
        p = sub.add_parser(cmd_name, help=help_text)
        if cmd_name == "langsmith-review-sync":
            _add_eval_db(p, required=True)
        for flag in req_flags:
            p.add_argument(flag, required=True)
        p.add_argument("--ledger", type=Path, default=_DEFAULT_LANGSMITH_LEDGER)

    show = sub.add_parser("show", help="Show one persisted Evaluation Run")
    show.add_argument("run_id", help="Evaluation Run identity")
    _add_db(show)
    _add_eval_db(show)

    compare = sub.add_parser("compare", help="Build a blind paired comparison")
    compare.add_argument("--case", type=Path, required=True, help="Evaluation Case JSON")
    compare.add_argument("--baseline", required=True, help="Baseline Run identity")
    compare.add_argument("--candidate", required=True, help="Candidate Run identity")
    compare.add_argument("--baseline-variant", type=Path, required=True, help="Baseline Variant JSON")
    compare.add_argument("--candidate-variant", type=Path, required=True, help="Candidate Variant JSON")
    compare.add_argument("--seed", default=None, help="Blind randomization seed")
    _add_db(compare)
    _add_eval_db(compare)

    sub.add_parser("regression", help="Show M6 failure regression coverage")

    snapshot = sub.add_parser("snapshot", help="Materialize a secret-free Canonical Dataset Snapshot manifest")
    _add_db(snapshot)
    snapshot.add_argument("--output", type=Path, default=None, help="Optional JSON output path; stdout is used when omitted")


def _configure_semantic_parser(subparsers: Any) -> None:
    semantic_parser = subparsers.add_parser("semantic", help="Inspect, rebuild, and smoke-test the local semantic derived index")
    sub = semantic_parser.add_subparsers(dest="semantic_command", required=True)
    status = sub.add_parser("status", help="Show semantic provider/index identity and readiness")
    rebuild = sub.add_parser("rebuild", help="Explicitly rebuild the semantic derived index")
    rebuild.add_argument("--resume", action="store_true", help="Resume an unfinished index with exactly matching source and index identity")
    smoke = sub.add_parser("smoke", help="Run one bounded semantic retrieval smoke against the local index")
    for p in (status, rebuild, smoke):
        _add_db(p)
        p.add_argument("--semantic-index", type=Path, default=None, help="Optional independent semantic SQLite path")
    smoke.add_argument("--query", required=True, help="Semantic retrieval query")
    smoke.add_argument("--session-id", action="append", default=None, help="Optional trusted session ID; repeat to restrict the smoke scope")
    smoke.add_argument("--start-timestamp", type=int, default=None)
    smoke.add_argument("--end-timestamp", type=int, default=None)
    smoke.add_argument("--limit", type=int, default=5)
    smoke.add_argument("--context-before", type=int, default=2)
    smoke.add_argument("--context-after", type=int, default=2)
    smoke.add_argument("--dense-top-k", type=int, default=40)
    smoke.add_argument("--rebuild", action="store_true", help="Rebuild the derived index before the smoke; otherwise an existing ready index is required")


def _add_import_diagnostics_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--batch-id", help="Filter one import batch")
    parser.add_argument("--source-file", help="Filter one source file")
    _add_db(parser, help_text="SQLite database path")


def build_parser() -> argparse.ArgumentParser:
    """构造 CLI parser，不在 import 时初始化数据库或外部服务。"""

    parser = argparse.ArgumentParser(prog="trivae", description="Trivae high-noise chat intelligence system")
    subparsers = parser.add_subparsers(dest="command")

    from trivae.interfaces.auth_cli import configure_auth_parser
    from trivae.interfaces.digest_cli import configure_digest_parser
    from trivae.interfaces.import_once_cli import configure_import_once_parser

    configure_auth_parser(subparsers)
    configure_import_once_parser(subparsers)
    configure_digest_parser(subparsers)

    import_parser = subparsers.add_parser("import", help="Import QQ chat exports into the Canonical Store")
    import_parser.add_argument("--raw-dir", type=Path, default=Path("data/raw"), help="Directory containing QQChatExporter JSON files")
    _add_db(import_parser)
    import_sub = import_parser.add_subparsers(dest="import_command")
    _add_import_diagnostics_args(
        import_sub.add_parser("diagnostics", help="Read existing ImportBatch and ImportError diagnostics")
    )

    trace_parser = subparsers.add_parser("trace", help="Read a persisted Trace projection")
    trace_sub = trace_parser.add_subparsers(dest="trace_command", required=True)
    trace_show = trace_sub.add_parser("show", help="Show one Trace projection")
    trace_show.add_argument("trace_id", help="Trace identity returned by QueryResult")
    _add_db(trace_show, help_text="SQLite database path")
    trace_export = trace_sub.add_parser("export", help="Export one Trace as a human-readable text log")
    trace_export.add_argument("trace_id", help="Trace identity returned by QueryResult")
    _add_db(trace_export, help_text="SQLite database path")
    trace_export.add_argument("--output", type=Path, default=None, help="Optional text log output path")
    trace_export.add_argument("--view", choices=("transcript", "raw"), default="transcript", help="Text projection view; raw keeps normalized events instead of the human transcript")
    trace_export.add_argument("--context", choices=("delta", "full"), default="delta", help="Model context detail for transcript view; full keeps every captured input per turn")

    _configure_eval_parser(subparsers)
    _configure_semantic_parser(subparsers)

    _add_import_diagnostics_args(
        subparsers.add_parser("import-diagnostics", help="Read existing ImportBatch and ImportError diagnostics")
    )

    web = subparsers.add_parser("web", help="Start the local ChatLab-style Web UI (primary interaction surface)")
    _add_db(web)
    web.add_argument("--host", default="127.0.0.1", help="Bind host; non-localhost disables local OS integrations")
    web.add_argument("--port", type=int, default=8710, help="Bind port")
    web.add_argument("--no-open", action="store_true", help="Do not auto-open the browser")
    return parser
