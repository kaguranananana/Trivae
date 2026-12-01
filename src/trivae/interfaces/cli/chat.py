"""Trivae CLI 交互式聊天、TUI 与 Web 服务启动命令。"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TextIO, cast

import trivae.interfaces.cli as _cli
from trivae.bootstrap.application import TrivaeApplication
from trivae.capabilities.contracts import CapabilityContractError
from trivae.config.dotenv import DotenvError
from trivae.config.settings import SettingsError
from trivae.conversation.contracts import ConversationError
from trivae.feedback.contracts import FeedbackError
from trivae.interfaces.cli.chat_display import (
    _CallbackTextStream,
    _feedback_target,
    _print_chat_commands,
    _print_chat_list,
    _print_feedback,
    _print_history,
    _print_query_result,
    _print_readiness,
    _print_scope,
    _print_source_detail,
    _scope_name_from_sessions,
    _select_chat,
)
from trivae.interfaces.cli_renderer import CliEventRenderer
from trivae.observability.sqlite import TraceStoreError
from trivae.query.contracts import QueryContractError, QueryRequest, QueryResult
from trivae.query.evidence import AnswerArtifact, AnswerSourceSummary, answer_source_summaries
from trivae.retrieval.structured import RetrievalError


async def _run_interactive_chat(
    application: TrivaeApplication,
    *,
    input_fn: Callable[[str], str] | None = None,
    output_fn: Callable[[str], None] | None = None,
    verbose: bool = False,
) -> int:
    """运行一段固定 session scope、可复用 Conversation 的交互式 Query loop。"""

    # 只在函数调用时解析默认 I/O，便于测试注入 scripted input 而不触碰 provider。
    read_input = input if input_fn is None else input_fn
    write_output = print if output_fn is None else output_fn
    # 真实终端直接接收 token write；注入 output_fn 时用逐行 adapter 保持既有测试接口。
    terminal_stream = sys.stdout if output_fn is None else cast(TextIO, _CallbackTextStream(write_output))

    readiness_reader = getattr(application, "readiness", None)
    if callable(readiness_reader):
        _print_readiness(readiness_reader(), output_fn=write_output)

    # Session metadata 通过 Application facade 读取，CLI 不直接读 SQLite。
    sessions = application.list_sessions()
    if not sessions:
        write_output("No chats found in the Canonical Store.")
        return 1

    # 先展示稳定排序后的真实群聊，再提供 unrestricted 入口。
    write_output("Trivae interactive chat")
    write_output("")
    _print_chat_list(sessions, output_fn=write_output)

    # picker 返回的 scope 在本次 CLI 生命周期内保持不变。
    selected = _select_chat(sessions, input_fn=read_input, output_fn=write_output)
    if selected is None:
        return 0
    scope, selected_name = selected
    write_output(f"Selected: {selected_name}")
    _print_chat_commands(output_fn=write_output)

    # conversation_id 与 scope 是两个独立状态；/new 还会清空上一轮来源索引。
    conversation_id: str | None = None
    last_sources: tuple[AnswerSourceSummary, ...] = ()
    last_result: QueryResult | None = None
    while True:
        try:
            raw_query = read_input("You > ")
        except (EOFError, KeyboardInterrupt):
            write_output("Bye.")
            return 0

        # 空白输入不构造 QueryRequest，继续等待下一条真实问题。
        query = raw_query.strip()
        if not query:
            continue

        # 两个退出命令共享同一正常结束行为，不触发 Query。
        if query in {"/exit", "/quit"}:
            write_output("Bye.")
            return 0

        if query == "/help":
            # 帮助只读当前交互状态，不创建 Query 或改变 scope/conversation。
            _print_chat_commands(output_fn=write_output)
            continue

        # /new 只清空 Conversation identity，绝不改写已经选择的 trusted scope。
        if query == "/new":
            conversation_id = None
            last_sources = ()
            last_result = None
            write_output("Started a new conversation.")
            continue

        if query == "/scope":
            _print_scope(scope, selected_name, conversation_id, output_fn=write_output)
            continue

        if query == "/status":
            readiness_reader = getattr(application, "readiness", None)
            if not callable(readiness_reader):
                write_output("Status is unavailable from this application.")
                continue
            _print_readiness(readiness_reader(), output_fn=write_output)
            _print_scope(scope, selected_name, conversation_id, output_fn=write_output)
            continue

        if query == "/chats":
            _print_chat_list(sessions, output_fn=write_output)
            selected = _select_chat(sessions, input_fn=read_input, output_fn=write_output)
            if selected is None:
                return 0
            scope, selected_name = selected
            conversation_id = None
            last_sources = ()
            last_result = None
            write_output(f"Switched to: {selected_name}")
            write_output("Started a new conversation.")
            continue

        if query == "/history":
            try:
                summaries = application.list_conversations()
            except ConversationError as exc:
                write_output(f"History unavailable: {exc}")
                continue
            _print_history(summaries, sessions=sessions, output_fn=write_output)
            continue

        if query.startswith("/resume"):
            parts = query.split()
            if len(parts) != 2 or not parts[1].isdigit():
                write_output("Usage: /resume n")
                continue
            try:
                summaries = application.list_conversations()
            except ConversationError as exc:
                write_output(f"History unavailable: {exc}")
                continue
            resume_index = int(parts[1])
            if resume_index < 1 or resume_index > len(summaries):
                write_output("Conversation number is not available.")
                continue
            summary = summaries[resume_index - 1]
            try:
                resumed = application.resume_conversation(summary.conversation_id)
            except ConversationError as exc:
                write_output(f"Conversation cannot be resumed: {exc}")
                continue
            if resumed.scope is None:
                # Application contract 已检查；这里保留显式边界，防止未来 Store 破坏类型。
                write_output("Conversation cannot be resumed: scope metadata is unavailable.")
                continue
            scope = resumed.scope
            selected_name = _scope_name_from_sessions(scope, sessions)
            conversation_id = resumed.conversation_id
            last_sources = ()
            last_result = None
            write_output(f"Resumed: {summary.title}")
            _print_scope(scope, selected_name, conversation_id, output_fn=write_output)
            continue

        if query == "/feedback":
            target = _feedback_target(last_result)
            if target is None:
                write_output("Feedback is available after a completed answer.")
                continue
            try:
                _print_feedback(
                    application.read_feedback(target[0], target[1]),
                    output_fn=write_output,
                )
            except FeedbackError as exc:
                write_output(f"Feedback unavailable: {exc}")
            continue

        if query == "/good" or query.startswith("/good ") or query == "/bad" or query.startswith("/bad "):
            command, _, note = query.partition(" ")
            target = _feedback_target(last_result)
            if target is None:
                write_output("Feedback is available after a completed answer.")
                continue
            try:
                application.save_feedback(
                    conversation_id=target[0],
                    trace_id=target[1],
                    run_id=target[2],
                    scope=scope,
                    rating="good" if command == "/good" else "bad",
                    note=note or None,
                )
            except FeedbackError as exc:
                write_output(f"Feedback was not saved: {exc}")
                continue
            write_output("Feedback saved.")
            continue

        if query.startswith("/source"):
            parts = query.split()
            if len(parts) != 2 or not parts[1].isdigit():
                write_output("Usage: /source n")
                continue
            source_index = int(parts[1])
            selected_source = next(
                (summary for summary in last_sources if summary.index == source_index),
                None,
            )
            if selected_source is None:
                write_output("Source number is not available from the last answer.")
                continue
            _print_source_detail(
                selected_source,
                application=application,
                scope=scope,
                output_fn=write_output,
                verbose=verbose,
            )
            continue

        # 普通文本统一编译为正式 QueryRequest，并进入 Application Query path。
        request = QueryRequest(
            query=query,
            scope=scope,
            conversation_id=conversation_id,
            trace_profile="debug" if verbose else "normal",
        )
        renderer = CliEventRenderer(terminal_stream, verbose=verbose)
        try:
            # Application 仍执行唯一 Query 主链路；CLI 只订阅同源实时事件。
            result = await application.query(request, on_event=renderer.handle)
        except (
            CapabilityContractError,
            ConversationError,
            QueryContractError,
            RetrievalError,
            SettingsError,
            TraceStoreError,
        ) as exc:
            renderer.finish()
            write_output(f"Error: {exc}")
            trace_id = getattr(exc, "trace_id", None)
            if isinstance(trace_id, str) and trace_id:
                write_output(f"[trace: {trace_id}]")
            last_result = None
            continue
        except Exception as exc:
            # 未知异常写入日志，同时给终端一个可行动的类型诊断，不输出长 traceback。
            renderer.finish()
            logging.getLogger(__name__).exception("TRIVAE_INTERACTIVE_QUERY_FAILED")
            write_output(f"Error: unexpected query failure ({type(exc).__name__}); inspect the trace log.")
            trace_id = getattr(exc, "trace_id", None)
            if isinstance(trace_id, str) and trace_id:
                write_output(f"[trace: {trace_id}]")
            last_result = None
            continue
        finally:
            # 成功、分类错误、task cancellation 和 Ctrl+C 都必须恢复到完整终端行。
            renderer.finish()
        # QueryResult 是 Conversation identity 的正式返回边界，后续轮次复用它。
        conversation_id = result.conversation_id
        artifact = getattr(result, "answer_artifact", None)
        if result.is_successful and isinstance(artifact, AnswerArtifact):
            last_sources = answer_source_summaries(artifact)
            last_result = result
        else:
            last_sources = ()
            last_result = None
        log_path: Path | None = None
        log_error: str | None = None
        if result.trace_id is not None:
            try:
                # 使用 Application facade 从 canonical Trace 生成完整日志，不在 CLI 读取 SQLite。
                log_path = application.export_trace_log(result.trace_id)
            except TraceStoreError as exc:
                # 文本日志是诊断 projection；失败时继续显示答案并保留明确原因。
                log_error = str(exc)
        _print_query_result(
            result,
            output_fn=write_output,
            log_path=log_path,
            log_error=log_error,
            answer_already_rendered=renderer.answer_rendered,
            failure_already_rendered=renderer.failure_rendered,
            source_summaries=last_sources,
            verbose=verbose,
        )


async def _run_tui_chat(application: TrivaeApplication, *, verbose: bool) -> int:
    """以 Textual TUI 运行交互 chat；Runtime 仍由 Application 唯一执行。"""

    # macOS 中文 IME 需要终端传递完整的组字序列；Kitty 全键盘协议会打断该序列。
    # Textual 在首次 import 时读取此开关，因此必须在下方局部 import 之前固定协议选择。
    os.environ["TEXTUAL_DISABLE_KITTY_KEY"] = "1"
    # 局部 import 保持 plain 路径不加载 Textual。
    from trivae.interfaces.tui.app import TrivaeChatApp

    sessions = application.list_sessions()
    if not sessions:
        print("No chats found in the Canonical Store.")
        return 1
    readiness_lines: list[str] = []
    readiness_reader = getattr(application, "readiness", None)
    if callable(readiness_reader):
        _print_readiness(readiness_reader(), output_fn=readiness_lines.append)
    readiness_summary = " · ".join(readiness_lines) if readiness_lines else "Readiness unavailable"
    tui_app = TrivaeChatApp(
        application,
        sessions=sessions,
        readiness_summary=readiness_summary,
        verbose=verbose,
    )
    # 标准全屏（alternate screen）模式：渲染路径最成熟；退出后终端恢复原样。
    await tui_app.run_async()
    return 0


def _run_chat_command(args: argparse.Namespace) -> int:
    """创建正式 Application 并运行 chat；已分类错误可读，未知错误继续暴露。"""

    try:
        # CLI 入口负责注入工作目录配置，库层 load_settings 不隐式读取凭据文件。
        _cli.load_environment_file(args.env_file)
        # Application 统一拥有 Store、Provider、Conversation 和 Trace lifecycle。
        with _cli.create_application(args.database) as application:
            use_plain = args.plain or not sys.stdout.isatty()

            async def run_chat() -> int:
                """在 CLI 查询使用的 event loop 内退出 TUI/关闭 Async Provider。"""

                try:
                    if use_plain:
                        return await _run_interactive_chat(application, verbose=args.verbose)
                    return await _run_tui_chat(application, verbose=args.verbose)
                finally:
                    await application.aclose()

            return asyncio.run(run_chat())
    except (EOFError, KeyboardInterrupt):
        # Ctrl+D/Ctrl+C 即使发生在 Query 等待期间，也只做短退出提示。
        print("Bye.")
        return 0
    except (
        DotenvError,
        CapabilityContractError,
        ConversationError,
        QueryContractError,
        RetrievalError,
        SettingsError,
        TraceStoreError,
    ) as exc:
        # 这些错误已有稳定业务语义；只展示消息，不把它们伪装成成功答案。
        print(f"Error: {exc}")
        trace_id = getattr(exc, "trace_id", None)
        if isinstance(trace_id, str) and trace_id:
            print(f"[trace: {trace_id}]")
        return 1
    except Exception as exc:
        # 未知启动错误保留 logger traceback，终端只显示稳定诊断类型。
        logging.getLogger(__name__).exception("TRIVAE_CHAT_FAILED")
        print(f"Error: unexpected failure ({type(exc).__name__}); inspect diagnostics.")
        trace_id = getattr(exc, "trace_id", None)
        if isinstance(trace_id, str) and trace_id:
            print(f"[trace: {trace_id}]")
        return 1


def _run_web_command(args: argparse.Namespace) -> int:
    """启动 Local Web UI；执行链路仍然完全复用 Application。"""

    # 延迟导入保持其他 CLI 子命令不加载 FastAPI。
    from trivae.interfaces.web.server import WebServerSettings, run_web_server

    try:
        return run_web_server(
            WebServerSettings(
                database_path=args.database,
                host=args.host,
                port=args.port,
                open_browser=not args.no_open,
            )
        )
    except KeyboardInterrupt:
        print("Web server stopped.")
        return 0
    except (
        DotenvError,
        CapabilityContractError,
        ConversationError,
        QueryContractError,
        RetrievalError,
        SettingsError,
        TraceStoreError,
    ) as exc:
        print(f"Error: {exc}")
        return 1
