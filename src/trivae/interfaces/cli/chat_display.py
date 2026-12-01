"""Trivae CLI 交互式聊天与来源展示格式化辅助函数。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path

from trivae.bootstrap.application import TrivaeApplication
from trivae.capabilities.contracts import ExecutionScope
from trivae.conversation.contracts import ConversationSummary
from trivae.data.model import ChatSession
from trivae.feedback.contracts import FeedbackRecord
from trivae.query.contracts import QueryResult
from trivae.query.evidence import (
    AnswerArtifact,
    AnswerSourceSummary,
    MessageSource,
    SourceHandleReference,
    SourceInspectionError,
    StructuredSource,
    extract_urls,
    source_reference_key,
)
from trivae.retrieval.structured import ForwardProvenance


def _select_chat(
    sessions: tuple[ChatSession, ...],
    *,
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
) -> tuple[ExecutionScope, str] | None:
    """读取一次可信群聊选择，并把选择编译成固定的 ExecutionScope。"""

    while True:
        try:
            # 选择发生在进入 Query 前，模型不会参与 scope 的派生。
            raw_choice = input_fn("Select chat > ").strip()
        except (EOFError, KeyboardInterrupt):
            # 选择阶段的 EOF/Ctrl+C 与聊天阶段一样属于正常退出。
            output_fn("Bye.")
            return None

        # 0 是 contract 约定的 unrestricted 选择，不创造特殊 session id。
        if raw_choice == "0":
            return ExecutionScope(allowed_session_ids=None), "All chats"

        # 只接受整数序号，错误输入留在 picker 内让用户重新选择。
        try:
            selected_number = int(raw_choice)
        except ValueError:
            output_fn("Invalid selection.")
            continue

        # 序号从 1 开始，映射到已排序的真实 ChatSession 列表。
        if 1 <= selected_number <= len(sessions):
            selected_session = sessions[selected_number - 1]
            # session id 是 trusted application state，不从用户自然语言或模型输出推导。
            scope = ExecutionScope(allowed_session_ids=(selected_session.session_id,))
            return scope, selected_session.name

        # 越界选择不改变 scope，也不离开交互模式。
        output_fn("Invalid selection.")


def _print_chat_list(
    sessions: tuple[ChatSession, ...],
    *,
    output_fn: Callable[[str], None],
) -> None:
    """输出稳定排序的群聊清单，序号只在当前 CLI 生命周期内有效。"""

    output_fn("Available chats:")
    for index, session in enumerate(sessions, start=1):
        output_fn(f"{index}. {session.name}")
    output_fn("0. All chats")


def _print_chat_commands(*, output_fn: Callable[[str], None]) -> None:
    """输出交互模式支持的命令，供启动提示和 /help 复用。"""

    # 命令清单只描述当前 CLI 已实现的动作，避免帮助文本与分支逻辑漂移。
    output_fn("/help  Show available commands")
    output_fn("/new   Start a new conversation")
    output_fn("/scope  Show current scope")
    output_fn("/chats  Switch chat scope")
    output_fn("/status Show local readiness")
    output_fn("/history  List saved conversations")
    output_fn("/resume n  Resume a saved conversation")
    output_fn("/good [note]  Mark the last answer helpful")
    output_fn("/bad [note]  Mark the last answer unhelpful")
    output_fn("/feedback  Show feedback for the last answer")
    output_fn("/source n  Inspect a cited source")
    output_fn("/exit  Exit")


def _scope_label(scope: ExecutionScope, selected_name: str) -> str:
    """将 trusted scope 投影为不泄漏内部 locator 的人类标签。"""

    return selected_name if scope.allowed_session_ids is not None else "All chats"


def _print_scope(
    scope: ExecutionScope,
    selected_name: str,
    conversation_id: str | None,
    *,
    output_fn: Callable[[str], None],
) -> None:
    """展示当前 scope/conversation 边界，避免用户猜测历史是否会复用。"""

    output_fn(f"Scope: {_scope_label(scope, selected_name)}")
    output_fn(f"Time range: {_scope_time_label(scope)}")
    output_fn(f"Result limit: {scope.max_results}")
    output_fn(f"Conversation: {'active' if conversation_id else 'new'}")


def _scope_time_label(scope: ExecutionScope) -> str:
    """输出半开时间区间的稳定描述。"""

    start = "beginning" if scope.start_timestamp is None else str(scope.start_timestamp)
    end = "end" if scope.end_timestamp is None else str(scope.end_timestamp)
    return f"[{start}, {end})"


def _print_readiness(
    readiness: object,
    *,
    output_fn: Callable[[str], None],
) -> None:
    """用少量稳定字段展示本地 readiness，不把 safe dict 当作普通终端输出。"""

    database_status = getattr(readiness, "database_status", "unavailable")
    session_count = getattr(readiness, "session_count", None)
    message_count = getattr(readiness, "message_count", None)
    output_fn(
        f"Ready: database={database_status}, sessions={session_count}, messages={message_count}"
    )
    provider = getattr(readiness, "provider", None)
    if provider is not None:
        provider_status = getattr(provider, "status", "unknown")
        provider_name = getattr(provider, "provider", None)
        model_name = getattr(provider, "model", None)
        detail = ", ".join(value for value in (provider_name, model_name) if isinstance(value, str))
        output_fn(f"Provider: {provider_status}{f' ({detail})' if detail else ''}")
    semantic = getattr(readiness, "semantic", None)
    if semantic is not None:
        identity = getattr(semantic, "configured_identity", None)
        embedding = getattr(identity, "embedding", None)
        semantic_parts = [
            value
            for value in (
                getattr(embedding, "provider", None),
                getattr(embedding, "model", None),
            )
            if isinstance(value, str)
        ]
        dimension = getattr(embedding, "dimension", None)
        if isinstance(dimension, int):
            semantic_parts.append(f"dim={dimension}")
        chunker_version = getattr(identity, "chunker_version", None)
        if isinstance(chunker_version, str):
            semantic_parts.append(f"chunker={chunker_version}")
        semantic_detail = ", ".join(semantic_parts)
        suffix = f" ({semantic_detail})" if semantic_detail else ""
        output_fn(f"Semantic index: {semantic.status}{suffix}")
    else:
        error = getattr(readiness, "semantic_message", None)
        output_fn(f"Semantic index: unavailable{f' ({error})' if error else ''}")


def _print_history(
    summaries: tuple[ConversationSummary, ...],
    *,
    sessions: tuple[ChatSession, ...],
    output_fn: Callable[[str], None],
) -> None:
    """以序号展示 bounded history、更新时间和 scope，只有完整 scope 才允许恢复。"""

    if not summaries:
        output_fn("No saved conversations.")
        return
    output_fn("Conversation history:")
    for index, summary in enumerate(summaries, start=1):
        resumable = "resumable" if summary.scope is not None else "scope unavailable"
        scope_name = (
            _scope_name_from_sessions(summary.scope, sessions)
            if summary.scope is not None
            else "scope unavailable"
        )
        # 只展示 Store 提供的更新时间和首问标题，不为历史列表额外调用 Provider。
        output_fn(
            f"{index}. {summary.title} · {summary.updated_at} · {scope_name} · "
            f"{summary.message_count} messages · {resumable}"
        )


def _scope_name_from_sessions(scope: ExecutionScope, sessions: tuple[ChatSession, ...]) -> str:
    """仅在 session metadata 精确匹配时显示名称，否则使用不带猜测的通用标签。"""

    if scope.allowed_session_ids is None:
        return "All chats"
    if len(scope.allowed_session_ids) == 1:
        selected_id = scope.allowed_session_ids[0]
        for session in sessions:
            if session.session_id == selected_id:
                return session.name
    return "Saved scope"


def _feedback_target(result: QueryResult | None) -> tuple[str, str, str] | None:
    """从最后一轮成功 Query 提取 feedback 所需的完整关联 identity。"""

    if result is None or not result.is_successful:
        return None
    if result.conversation_id is None or result.trace_id is None or result.runtime_result.run_id is None:
        return None
    return result.conversation_id, result.trace_id, result.runtime_result.run_id


def _print_feedback(record: FeedbackRecord | None, *, output_fn: Callable[[str], None]) -> None:
    """展示反馈状态，不输出内部 feedback id。"""

    if record is None:
        output_fn("No feedback saved for the last answer.")
        return
    output_fn(f"Feedback: {record.rating}")
    if record.note:
        output_fn(f"Note: {record.note}")
    output_fn(f"Updated: {record.updated_at}")


class _CallbackTextStream:
    """把 write/flush 文本流适配到旧的逐行 output_fn，专供可注入 CLI 测试使用。"""

    def __init__(self, output_fn: Callable[[str], None]) -> None:
        """保存逐行回调和仍未遇到换行的流式片段。"""

        self._output_fn = output_fn
        self._buffer = ""

    def write(self, content: str) -> int:
        """按换行边界交付完整行，连续 token 在测试投影中仍保持同一文本段。"""

        self._buffer += content
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", maxsplit=1)
            self._output_fn(line)
        return len(content)

    def flush(self) -> None:
        """回调没有独立缓冲设备；开放行由 Renderer 在段完成时显式关闭。"""


def _query_failure_message(result: QueryResult) -> str:
    """从 QueryResult 的正式错误投影生成可读失败信息，不读取 runtime_answer。"""

    # Finalization failure 是正式答案边界上的第一优先错误来源。
    if result.finalization_error is not None:
        return result.finalization_error.message
    # Runtime terminal error 已是 secret-safe projection，可直接展示给人工用户。
    if result.runtime_result.error is not None:
        return result.runtime_result.error.message
    # 没有更细错误时只展示稳定 termination，不猜测底层原因。
    return f"query did not complete: {result.termination}"


def _print_query_result(
    result: QueryResult,
    *,
    output_fn: Callable[[str], None],
    log_path: Path | None = None,
    log_error: str | None = None,
    answer_already_rendered: bool = False,
    failure_already_rendered: bool = False,
    source_summaries: tuple[AnswerSourceSummary, ...] = (),
    verbose: bool = False,
) -> None:
    """补齐未被 stream 投影的结果，并始终展示 Trace 与文本日志位置。"""

    # `is_successful` 与 `final_answer` 同时成立，才允许展示正式回答。
    if result.is_successful and result.final_answer is not None and not answer_already_rendered:
        output_fn("Trivae >")
        output_fn(result.final_answer)
    elif not result.is_successful and not failure_already_rendered:
        # 失败时明确暴露状态，绝不把 Runtime 原始文本当成用户答案。
        output_fn("Trivae >")
        output_fn(f"Error: {_query_failure_message(result)}")

    artifact = getattr(result, "answer_artifact", None)
    if result.is_successful and isinstance(artifact, AnswerArtifact):
        # Evidence 与 Sources 必须从同一个 validated Artifact 投影，不能重新查询或相信模型正文。
        _print_evidence_block(artifact, source_summaries, output_fn=output_fn)
    if result.is_successful and source_summaries:
        _print_source_block(source_summaries, output_fn=output_fn, verbose=verbose)
    if result.is_successful and isinstance(artifact, AnswerArtifact):
        limitations = _answer_limitations(artifact)
        if artifact.resolved_time_range:
            # 最终时间事实由 Host 投影，直接显示 UTC 区间，避免正文中的人工换算成为唯一依据。
            start = artifact.resolved_time_range.get("resolved_start_utc") or "-"
            end = artifact.resolved_time_range.get("resolved_end_utc") or "-"
            output_fn(f"Effective time range: [{start}, {end})")
        if limitations:
            output_fn(f"Note: answer limitations — {'; '.join(limitations)}")
        if result.is_degraded:
            # degraded 仍是可交付答案，但必须把 citation/字段丢弃事实明确告诉用户。
            output_fn("Note: answer validation was degraded; inspect the trace diagnostics.")

    # 每一轮 Query 都沿用 Application 产生的 Trace identity，详细查看交给 trace CLI。
    if result.trace_id is not None:
        output_fn(f"[trace: {result.trace_id}]")
    if log_path is not None:
        # Application 返回绝对路径，终端通常可以直接点击定位本地文件。
        output_fn(f"[log: {log_path}]")
    elif log_error is not None:
        # 导出失败必须可见，但不能把已经得到的正式答案改写成失败。
        output_fn(f"[trace log unavailable: {log_error}]")


def _print_source_block(
    source_summaries: tuple[AnswerSourceSummary, ...],
    *,
    output_fn: Callable[[str], None],
    verbose: bool,
) -> None:
    """展示 finalized Artifact 的来源摘要，不把 raw event 或正文转储到终端。"""

    output_fn("Sources:")
    for summary in source_summaries:
        reference = summary.reference
        if isinstance(reference, MessageSource):
            snapshot = reference.snapshot
            if snapshot is None:
                # 缺失 trusted snapshot 是 contract 问题，不能拿 locator 猜展示信息。
                output_fn(f"{summary.index}. message source metadata unavailable")
                continue
            author = snapshot.author_display or "unknown author"
            time_label = "forwarded at " if snapshot.forward is not None else ""
            rendered = (
                f"{summary.index}. message · {snapshot.session_display} · "
                f"{author} · {time_label}{_format_timestamp(snapshot.timestamp_ms, snapshot.timezone)} · "
                f"{_bounded_cli_text(snapshot.excerpt, 240)}"
            )
            if verbose:
                rendered += f" · {reference.internal_message_id}"
            output_fn(rendered)
            if snapshot.forward is not None:
                _print_forward_details(
                    snapshot.forward,
                    source_message_id=snapshot.source_message_id,
                    sender_platform_id=snapshot.sender_platform_id,
                    sender_uin=snapshot.sender_uin,
                    output_fn=output_fn,
                )
            for path in snapshot.unexpanded_forward_paths:
                output_fn(f"   Missing forward content: {path} · exported messages=[]; preview is incomplete")
            for url in snapshot.urls:
                output_fn(f"   URL: {url}")
            continue
        if isinstance(reference, StructuredSource):
            rendered = f"{summary.index}. {reference.locator_kind} source"
            if reference.query_scope_snapshot:
                rendered += " · scoped result"
            if verbose:
                rendered += f" · {reference.locator}"
            output_fn(rendered)
            output_fn(f"   Value: {_bounded_cli_value(reference.value_snapshot, 800)}")
            if reference.source_id:
                output_fn(f"   Source ID: {reference.source_id}")
            for url in extract_urls(reference.value_snapshot):
                output_fn(f"   URL: {url}")


def _print_evidence_block(
    artifact: AnswerArtifact,
    source_summaries: tuple[AnswerSourceSummary, ...],
    *,
    output_fn: Callable[[str], None],
) -> None:
    """把 validated claim→evidence→source 关系直接投影到答案层。"""

    if not artifact.evidence_items:
        return
    output_fn("Evidence:")
    source_indexes = {
        source_reference_key(summary.reference): summary.index for summary in source_summaries
    }
    block_by_id = {block.block_id: block for block in artifact.content_blocks}
    evidence_by_id = {item.evidence_id: item for item in artifact.evidence_items}
    for binding in artifact.citation_bindings:
        block = block_by_id.get(binding.content_block_id)
        if block is None:
            continue
        output_fn(f"Claim {block.block_id} → {', '.join(binding.evidence_ids)}")
        for evidence_id in binding.evidence_ids:
            evidence = evidence_by_id.get(evidence_id)
            if evidence is None:
                continue
            output_fn(f"  Finding: {_bounded_cli_text(evidence.finding, 320)}")
            output_fn(f"  Criterion: {_bounded_cli_text(evidence.criterion, 320)}")
            output_fn(f"  Sufficiency: {evidence.sufficiency}")
            indexes = [
                str(source_indexes[source_reference_key(source.reference)])
                for source in evidence.sources
                if source_reference_key(source.reference) in source_indexes
            ]
            output_fn(f"  Sources: {', '.join(indexes) if indexes else 'none'}")
            if evidence.limitations:
                output_fn(f"  Limitations: {'; '.join(evidence.limitations)}")

    # 没有 binding 的 Evidence 仍然是 Artifact 事实，明确显示而不是静默丢弃。
    bound_ids = {
        evidence_id
        for binding in artifact.citation_bindings
        for evidence_id in binding.evidence_ids
    }
    for evidence in artifact.evidence_items:
        if evidence.evidence_id in bound_ids:
            continue
        output_fn(f"Evidence {evidence.evidence_id} (unbound)")
        output_fn(f"  Finding: {_bounded_cli_text(evidence.finding, 320)}")
        output_fn(f"  Criterion: {_bounded_cli_text(evidence.criterion, 320)}")
        output_fn(f"  Sufficiency: {evidence.sufficiency}")


def _answer_limitations(artifact: AnswerArtifact) -> tuple[str, ...]:
    """将 Artifact 的 partial/limitation 事实投影为简短用户提示。"""

    labels = {
        "tool_result_partial": "a tool returned partial results",
        "retrieval_partial": "retrieval was partial",
        "retrieval_truncated": "retrieval was truncated",
        "unexpanded_forward_content": "some forwarded nodes have no exported messages; previews do not establish their content",
    }
    rendered: list[str] = []
    for limitation in artifact.limitations:
        label = labels.get(limitation, limitation)
        if label not in rendered:
            rendered.append(_bounded_cli_text(label, 240))
    if any(item.sufficiency != "sufficient" for item in artifact.evidence_items):
        rendered.append("some cited evidence is not complete")
    return tuple(rendered[:6])


def _format_timestamp(timestamp_ms: int, timezone_name: str) -> str:
    """按 finalized snapshot 的 timezone 标记输出稳定的人工可读时间。"""

    rendered = datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).isoformat(timespec="seconds")
    return f"{rendered} ({timezone_name})"


def _print_forward_details(
    forward: ForwardProvenance,
    *,
    source_message_id: str | None,
    sender_platform_id: str | None,
    sender_uin: str | None,
    output_fn: Callable[[str], None],
) -> None:
    """来源摘要和 drill-down 共同展示 canonical 的父子链与原始时间。"""

    original_time = (
        "unknown"
        if forward.original_timestamp is None
        else _format_timestamp(forward.original_timestamp, "UTC")
    )
    output_fn(f"   Original sent at: {original_time}")
    output_fn(
        f"   Forward: root={forward.root_message_id} · root source ID={forward.root_source_message_id or 'unknown'} · "
        f"parent={forward.parent_message_id} · {forward.path}"
    )
    output_fn(
        f"   Original message: ID={source_message_id or 'unknown'} · "
        f"sender={sender_platform_id or 'unknown'} · UIN={sender_uin or 'unknown'}"
    )
    if forward.source_file is not None:
        # 只显示文件名，record index 与 JSON 路径可定位到导出文件内的原始记录。
        record = f"messages[{forward.source_record_index}]" if forward.source_record_index is not None else "record unknown"
        output_fn(f"   Export: {Path(forward.source_file).name} · {record}.{forward.path}")


def _print_source_detail(
    summary: AnswerSourceSummary,
    *,
    application: TrivaeApplication,
    scope: ExecutionScope,
    output_fn: Callable[[str], None],
    verbose: bool,
) -> None:
    """执行来源 drill-down；Message Source 必须重新读取 bounded canonical context。"""

    reference = summary.reference
    if isinstance(reference, StructuredSource):
        output_fn(f"Source {summary.index}: {reference.locator_kind} result")
        output_fn(f"Value: {_bounded_cli_value(reference.value_snapshot, 800)}")
        if reference.execution_limitations:
            output_fn(f"Limitations: {', '.join(reference.execution_limitations)}")
        if verbose:
            output_fn(f"Locator: {reference.locator}")
        return
    if isinstance(reference, SourceHandleReference):
        # transient handle 不应越过 finalizer；若出现则显式显示 unavailable，不猜测来源。
        output_fn(f"Source {summary.index} unavailable: source handle was not finalized")
        return

    try:
        messages = application.inspect_message_source(reference, scope)
    except SourceInspectionError as exc:
        output_fn(f"Source {summary.index} unavailable: {exc}")
        return

    output_fn(f"Source {summary.index}: message context")
    for message in messages:
        marker = ">" if message.internal_message_id == reference.internal_message_id else " "
        author = message.sender_name or message.sender_user_id or "unknown author"
        excerpt = _bounded_cli_text(message.normalized_content, 480)
        time_label = "forwarded at " if message.forward is not None else ""
        output_fn(
            f"{marker} {message.session_display} · {author} · "
            f"{time_label}{_format_timestamp(message.timestamp, 'UTC')} · {excerpt}"
        )
        if message.forward is not None:
            _print_forward_details(
                message.forward,
                source_message_id=message.source_message_id,
                sender_platform_id=message.sender_platform_id,
                sender_uin=message.sender_uin,
                output_fn=output_fn,
            )
        for path in message.unexpanded_forward_paths:
            output_fn(f"   Missing forward content: {path} · exported messages=[]; preview is incomplete")
        if verbose and marker == ">":
            output_fn(f"  message_id: {message.internal_message_id}")


def _bounded_cli_text(value: object, max_chars: int) -> str:
    """给来源查看提供单行、有限长度的正文投影。"""

    rendered = str(value).replace("\n", "\\n")
    return rendered if len(rendered) <= max_chars else f"{rendered[:max_chars - 1]}…"


def _bounded_cli_value(value: object, max_chars: int) -> str:
    """把 structured source 显示为 key=value，而不是 JSON 转储。"""

    if isinstance(value, Mapping):
        rendered = ", ".join(
            f"{key}={_bounded_cli_value(item, max(80, max_chars // 4))}"
            for key, item in list(value.items())[:12]
        )
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        rendered = ", ".join(
            _bounded_cli_value(item, max(80, max_chars // 4))
            for item in list(value)[:12]
        )
    else:
        rendered = str(value)
    return _bounded_cli_text(rendered, max_chars)
