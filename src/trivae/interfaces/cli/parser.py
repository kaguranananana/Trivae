from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

_DEFAULT_DB = Path("data/trivae.sqlite3")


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
    eval_run.add_argument("--keep-workspace", action="store_true", help="Retain the temporary database clone for debugging until workspace expiry")

    diagnose = sub.add_parser("diagnose", help="Audit message evidence in a recorded experiment")
    diagnose.add_argument("--record-dir", type=Path, required=True)
    diagnose.add_argument("--freeze-manifest", type=Path, required=True)
    diagnose.add_argument("--output", type=Path, required=True, help="New private JSON report")
    diagnose.add_argument("--judge-model", help="Optional profile for line-based answer checks")
    diagnose.add_argument("--models-config", type=Path)
    diagnose.add_argument("--cache-dir", type=Path, help="Private judge responses, required with --judge-model")
    diagnose.add_argument("--rates-cny", nargs=3, type=float, metavar=("HIT", "MISS", "OUTPUT"),
                          help="Optional single-model CNY prices per million cached, uncached and output tokens")
    diagnose.add_argument("--agent-rates-cny", nargs=3, type=float, metavar=("HIT", "MISS", "OUTPUT"),
                          help="Optional agent-model CNY prices per million cached, uncached and output tokens")
    diagnose.add_argument("--judge-rates-cny", nargs=3, type=float, metavar=("HIT", "MISS", "OUTPUT"),
                          help="Optional judge-model CNY prices per million cached, uncached and output tokens")
    diagnose.add_argument("--check-faithfulness", action="store_true",
                          help="Verify cited answer claims against bound original messages (requires --judge-model and --cache-dir)")
    diagnose.add_argument("--live", action="store_true", help="Allow paid calls for uncached answers")

    diff_parser = sub.add_parser("diff", help="Compare baseline and candidate diagnosis reports")
    diff_parser.add_argument("--baseline", type=Path, required=True, help="Baseline evidence-v1 diagnosis JSON")
    diff_parser.add_argument("--candidate", type=Path, required=True, help="Candidate evidence-v1 diagnosis JSON")
    diff_parser.add_argument("--baseline-label", default=None, help="Optional display label for baseline")
    diff_parser.add_argument("--candidate-label", default=None, help="Optional display label for candidate")
    diff_parser.add_argument("--baseline-record-dir", type=Path, default=None,
                             help="Optional baseline experiment directory to verify comparability")
    diff_parser.add_argument("--candidate-record-dir", type=Path, default=None,
                             help="Optional candidate experiment directory to verify comparability")
    diff_parser.add_argument("--allow-judge-version-change", action="store_true",
                             help="Allow differing judge_version in experiment manifests during comparability check")
    diff_parser.add_argument("--format", choices=("json", "md", "html"), default="json",
                             help="Output format (json, md, or standalone html)")
    diff_parser.add_argument("--output", type=Path, default=None, help="Create-only output path; prints to stdout if omitted")
    diff_parser.add_argument("--fail-on-regression", action="store_true",
                             help="Exit non-zero if critical, hard-check, or delivery regressions are detected")

    cal_parser = sub.add_parser("calibrate", help="Blind human calibration for LLM-as-a-Judge verdicts")
    cal_sub = cal_parser.add_subparsers(dest="calibrate_command", required=True)
    cal_export = cal_sub.add_parser("export", help="Export a blind human annotation sheet from a diagnosis report")
    cal_export.add_argument("--report", type=Path, required=True, help="Diagnosis JSON with completed judge verdicts")
    cal_export.add_argument("--output", type=Path, required=True, help="New private blind calibration sheet JSON")
    cal_export.add_argument("--sample", type=int, default=None, help="Optional stratified sample size")
    cal_export.add_argument("--seed", type=int, default=42, help="Random seed for stratified sampling")
    cal_export.add_argument("--only-critical", action="store_true", help="Only include critical findings")
    cal_score = cal_sub.add_parser("score", help="Score completed human blind annotations against Judge verdicts")
    cal_score.add_argument("--report", type=Path, required=True, help="Original diagnosis JSON with judge verdicts")
    cal_score.add_argument("--annotations", type=Path, required=True, help="Filled judge-calibration-sheet-v1 JSON")
    cal_score.add_argument("--output", type=Path, default=None, help="Optional create-only calibration report JSON path")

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

    snapshot = sub.add_parser("snapshot", help="Materialize a secret-free Canonical Dataset Snapshot manifest")
    _add_db(snapshot)
    snapshot.add_argument("--output", type=Path, default=None, help="Optional JSON output path; stdout is used when omitted")


def _configure_semantic_parser(subparsers: Any) -> None:
    semantic_parser = subparsers.add_parser("semantic", help="Inspect, rebuild, and smoke-test the local semantic derived index")
    sub = semantic_parser.add_subparsers(dest="semantic_command", required=True)
    status = sub.add_parser("status", help="Show semantic provider/index identity and readiness")
    update = sub.add_parser("update", help="Incrementally update the semantic derived index for new changes")
    update.add_argument("--scheduled", action="store_true", help="Validate changes with a daily full check at 03:00 UTC+8")
    rebuild = sub.add_parser("rebuild", help="Explicitly rebuild the semantic derived index")
    rebuild.add_argument("--resume", action="store_true", help="Resume an unfinished index with exactly matching source and index identity")
    smoke = sub.add_parser("smoke", help="Run one bounded semantic retrieval smoke against the local index")
    for p in (status, update, rebuild, smoke):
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
    parser = argparse.ArgumentParser(prog="trivae", description="Trivae high-noise chat intelligence system")
    subparsers = parser.add_subparsers(dest="command")

    from trivae.interfaces.auth_cli import configure_auth_parser
    from trivae.interfaces.digest_cli import configure_digest_parser
    from trivae.interfaces.import_once_cli import configure_import_once_parser
    from trivae.interfaces.onebot_cli import configure_onebot_parser
    from trivae.interfaces.weflow_cli import configure_weflow_parser

    configure_auth_parser(subparsers)
    configure_import_once_parser(subparsers)
    configure_weflow_parser(subparsers)
    configure_digest_parser(subparsers)
    configure_onebot_parser(subparsers)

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
    web.add_argument(
        "--weflow", action="store_true",
        help="仅在本机对指定微信专库问答。提问时所选群的相关原文会发送给当前模型。",
    )
    web.add_argument("--host", default="127.0.0.1", help="Bind host; non-localhost disables local OS integrations")
    web.add_argument("--port", type=int, default=8710, help="Bind port")
    web.add_argument("--no-open", action="store_true", help="Do not auto-open the browser")
    return parser
