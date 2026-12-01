"""Trivae CLI：只做参数解析、Application 调用和结果投影。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict

from trivae.bootstrap.application import create_application
from trivae.config.dotenv import DotenvError, load_environment_file
from trivae.config.settings import SettingsError, load_settings
from trivae.data.model import IngestionError
from trivae.evaluation import EvaluationContractError
from trivae.evaluation.benchmark.orchestrator import run_benchmark_async
from trivae.interfaces.cli.benchmark import (
    _load_cases,
    _load_variant,
    _run_benchmark_command,
    _run_benchmark_with_application,
    _run_holdout_with_application,
)
from trivae.interfaces.cli.chat import (
    _run_chat_command,
    _run_interactive_chat,
    _run_tui_chat,
    _run_web_command,
)
from trivae.interfaces.cli.chat_display import (
    _answer_limitations,
    _print_chat_commands,
    _print_evidence_block,
    _print_feedback,
    _print_history,
    _print_query_result,
    _print_readiness,
    _print_scope,
    _print_source_block,
    _print_source_detail,
    _scope_name_from_sessions,
)
from trivae.interfaces.cli.evaluation import _run_evaluation_command
from trivae.interfaces.cli.parser import build_parser
from trivae.interfaces.cli.semantic import _run_semantic_command
from trivae.observability.sqlite import ImportDiagnosticsError, TraceStoreError


def main(argv: Sequence[str] | None = None) -> int:
    """执行 CLI；已分类 ingestion error 转成非零状态，未知异常继续暴露。"""

    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "digest":
        from trivae.interfaces.digest_cli import run_digest_command

        return run_digest_command(args)
    if args.command == "import-once":
        # 轻量 Composition Root 仍使用 SharedImporter，不初始化 Evaluation 或模型。
        from trivae.interfaces.import_once_cli import run_import_once_command

        return run_import_once_command(args)
    if args.command == "auth":
        # OAuth 生命周期由独立认证模块拥有，CLI 不接触或打印 Token。
        from trivae.interfaces.auth_cli import run_auth_command

        return run_auth_command(args)
    if args.command == "chat":
        return _run_chat_command(args)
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

    if args.command == "import" and getattr(args, "import_command", None) == "diagnostics":
        try:
            with create_application(args.database) as application:
                import_projection = application.read_import_diagnostics(
                    source_file=args.source_file,
                    batch_id=args.batch_id,
                )
        except ImportDiagnosticsError as exc:
            print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps(asdict(import_projection), ensure_ascii=False, indent=2))
        return 0

    if args.command == "import-diagnostics":
        try:
            with create_application(args.database) as application:
                import_projection = application.read_import_diagnostics(
                    source_file=args.source_file,
                    batch_id=args.batch_id,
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
        # Application 负责 lifecycle，CLI 不直接创建 Parser/Store，也不复制导入语义。
        with create_application(args.database) as application:
            summary = application.import_directory(args.raw_dir)
    except IngestionError as exc:
        # 已分类错误需要给调用方可读信息；未知异常不在这里被吞掉。
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1

    print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
    return 1 if summary.has_errors else 0

__all__ = [
    "DotenvError",
    "EvaluationContractError",
    "SettingsError",
    "_answer_limitations",
    "_load_cases",
    "_load_variant",
    "_print_chat_commands",
    "_print_evidence_block",
    "_print_feedback",
    "_print_history",
    "_print_query_result",
    "_print_readiness",
    "_print_scope",
    "_print_source_block",
    "_print_source_detail",
    "_run_benchmark_command",
    "_run_benchmark_with_application",
    "_run_evaluation_command",
    "_run_holdout_with_application",
    "_run_interactive_chat",
    "_run_tui_chat",
    "_scope_name_from_sessions",
    "build_parser",
    "create_application",
    "load_environment_file",
    "load_settings",
    "main",
    "run_benchmark_async",
]
