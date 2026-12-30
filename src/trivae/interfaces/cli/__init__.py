from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from dataclasses import asdict

from trivae.bootstrap.application import create_application
from trivae.capabilities.contracts import CapabilityContractError
from trivae.config.dotenv import DotenvError, load_environment_file
from trivae.config.settings import SettingsError, load_settings
from trivae.conversation.contracts import ConversationError
from trivae.data.model import IngestionError
from trivae.evaluation import EvaluationContractError
from trivae.interfaces.cli.evaluation import _load_cases, _load_variant, _run_evaluation_command
from trivae.interfaces.cli.parser import build_parser
from trivae.interfaces.cli.semantic import _run_semantic_command
from trivae.observability.sqlite import ImportDiagnosticsError, TraceStoreError
from trivae.query.contracts import QueryContractError
from trivae.retrieval.structured import RetrievalError

_WEB_CLASSIFIED_ERRORS = (
    DotenvError,
    IngestionError,
    CapabilityContractError,
    ConversationError,
    QueryContractError,
    RetrievalError,
    SettingsError,
    TraceStoreError,
)


def _run_web_command(args: argparse.Namespace) -> int:
    from trivae.interfaces.web.server import WebServerSettings, run_web_server

    try:
        return run_web_server(
            WebServerSettings(
                database_path=args.database,
                host=args.host,
                port=args.port,
                open_browser=not args.no_open,
                weflow=args.weflow,
            )
        )
    except KeyboardInterrupt:
        print("Web server stopped.")
        return 0
    except _WEB_CLASSIFIED_ERRORS as exc:
        print(f"Error: {exc}")
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "digest":
        from trivae.interfaces.digest_cli import run_digest_command

        return run_digest_command(args)
    if args.command == "search-weflow":
        from trivae.interfaces.weflow_cli import run_weflow_search

        return run_weflow_search(args)
    if args.command == "import-weflow":
        from trivae.interfaces.weflow_cli import run_weflow_command

        return run_weflow_command(args)
    if args.command == "import-once":
        from trivae.interfaces.import_once_cli import run_import_once_command

        return run_import_once_command(args)
    if args.command == "auth":
        from trivae.interfaces.auth_cli import run_auth_command

        return run_auth_command(args)
    if args.command == "onebot":
        from trivae.interfaces.onebot_cli import run_onebot_command

        return run_onebot_command(args)
    if args.command == "web":
        return _run_web_command(args)
    if args.command == "eval":
        return _run_evaluation_command(args)
    if args.command == "semantic":
        return _run_semantic_command(args)
    if args.command == "trace":
        try:
            with create_application(args.database) as application:
                if args.trace_command == "show":
                    trace_projection = application.read_trace(args.trace_id)
                elif args.trace_command == "export":
                    log_path = application.export_trace_log(
                        args.trace_id,
                        output_path=args.output,
                        view=args.view,
                        context_mode=args.context,
                    )
                else:
                    raise TraceStoreError(f"unsupported trace command: {args.trace_command}")
        except TraceStoreError as exc:
            print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
            return 1
        if args.trace_command == "show":
            print(json.dumps(asdict(trace_projection), ensure_ascii=False, indent=2))
        else:
            print(log_path)
        return 0

    if (args.command == "import" and getattr(args, "import_command", None) == "diagnostics") or args.command == "import-diagnostics":
        from trivae.bootstrap.ingestion import read_import_diagnostics

        try:
            import_projection = read_import_diagnostics(
                args.database, source_file=args.source_file, batch_id=args.batch_id,
            )
        except ImportDiagnosticsError as exc:
            print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps(asdict(import_projection), ensure_ascii=False, indent=2))
        return 0

    if args.command != "import":
        parser.print_help()
        return 0

    try:
        with create_application(args.database) as application:
            summary = application.import_directory(args.raw_dir)
    except IngestionError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1

    print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
    return 1 if summary.has_errors else 0

__all__ = [
    "DotenvError",
    "EvaluationContractError",
    "SettingsError",
    "_load_cases",
    "_load_variant",
    "_run_evaluation_command",
    "build_parser",
    "create_application",
    "load_environment_file",
    "load_settings",
    "main",
]
