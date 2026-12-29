from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from typing import TypeVar

from trivae.capabilities.contracts import BEIJING_TIMEZONE, format_timestamp_beijing
from trivae.query.completion import (
    CompletionProviderError,
    CompletionResult,
    abort_is_set,
)
from trivae.query.evidence import (
    NO_RESULT_KIND,
    ToolMessageItem,
    ToolResultProjectionError,
    ToolResultRecord,
    ToolStructuredItem,
)
from trivae.query.evidence.tool_records import ReplyKey, reply_key
from trivae.query.evidence.transcript import project_resolved_time_range_for_model
from trivae.query.evidence.web_evidence import structured_handle_prefix
from trivae.query.evidence.zero_result import classify_empty_result
from trivae.query.runtime.budget import ToolResultBudgetError, ToolResultBudgetExhausted
from trivae.query.runtime.prompt import query_clock
from trivae.query.runtime.usage import aggregate_usage
from trivae.retrieval.structured import message_sort_key

_DEFAULT_RECOVERY_TIMEOUT_SECONDS = 25.0
_MAX_EVIDENCE_PACK_BYTES = 28_000
_MAX_SNIPPET_CHARS = 160
_MAX_MESSAGE_CHARS = 900
_T = TypeVar("_T")
_EntryKey = tuple[str, str]


class CompletionAborted(Exception):
    pass


async def await_with_abort_and_timeout(
    coro: Awaitable[_T],
    *,
    timeout: float,
    abort_event: object | None = None,
) -> _T:
    if abort_is_set(abort_event):
        close = getattr(coro, "close", None)
        if callable(close):
            close()
        raise CompletionAborted("cancelled before execution")
    if abort_event is None:
        return await asyncio.wait_for(coro, timeout=timeout)
    wait_fn = getattr(abort_event, "wait", None)
    if not callable(wait_fn):
        raise TypeError("abort_event must provide is_set() and wait()")
    work_task: asyncio.Task[_T] = asyncio.ensure_future(coro)
    abort_task: asyncio.Task[object] = asyncio.ensure_future(wait_fn())
    try:
        done, _ = await asyncio.wait({work_task, abort_task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if abort_task in done or abort_is_set(abort_event):
            raise CompletionAborted("cancelled during execution")
        if work_task in done:
            return work_task.result()
        raise asyncio.TimeoutError()
    finally:
        pending = [task for task in (work_task, abort_task) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.shield(asyncio.gather(*pending, return_exceptions=True))


def extract_provider_error_details(exc: BaseException) -> tuple[str | None, Mapping[str, object] | None]:
    code = getattr(exc, "code", None)
    obs = getattr(exc, "completion_observation", None)
    transport = None if obs is None else getattr(obs, "transport", None)
    safe_transport = dict(transport) if isinstance(transport, Mapping) else None
    if not isinstance(code, str) or not code:
        if safe_transport is not None:
            raw_code = safe_transport.get("error_code") or safe_transport.get("error_type")
            status_code = safe_transport.get("status_code")
            if isinstance(raw_code, str) and raw_code:
                code = raw_code.upper()
            elif isinstance(status_code, int) and not isinstance(status_code, bool):
                code = f"PROVIDER_HTTP_{status_code}"
    return (code if isinstance(code, str) and code else None), safe_transport


def classify_stream_exception(exc: Exception) -> tuple[str, str, str, str]:
    safe_provider_error = exc if isinstance(exc, CompletionProviderError) else None
    provider_error_code = extract_provider_error_details(safe_provider_error)[0] if safe_provider_error is not None else None
    budget_cause: BaseException | None = exc
    while budget_cause is not None and not isinstance(budget_cause, (ToolResultBudgetError, ToolResultProjectionError)):
        budget_cause = budget_cause.__cause__ or budget_cause.__context__
    budget_code = (
        "TOOL_RESULT_BUDGET_EXHAUSTED" if isinstance(budget_cause, ToolResultBudgetExhausted)
        else "TOOL_RESULT_PROJECTION_ERROR" if isinstance(budget_cause, ToolResultProjectionError)
        else "TOOL_RESULT_BUDGET_ERROR" if budget_cause is not None else None
    )
    if isinstance(exc, ToolResultBudgetExhausted):
        message = "dynamic Tool Result run budget exhausted"
    elif isinstance(exc, ToolResultBudgetError):
        message = "Tool Result budget contract failed"
    else:
        message = str(exc) if safe_provider_error is not None else "agent runtime execution failed"
    code = budget_code or provider_error_code or "RUNTIME_ERROR"
    category = "budget" if budget_cause is not None else "terminal"
    diagnostic_type = type(budget_cause).__name__ if budget_cause is not None else type(exc).__name__
    return code, message, category, diagnostic_type


def _truncate_text(text: str, limit: int) -> str:
    cleaned = text.replace("\r\n", "\n").strip()
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


def _format_message_time(timestamp_ms: int) -> str:
    local_dt = datetime.fromtimestamp(timestamp_ms / 1000, tz=BEIJING_TIMEZONE)
    return f"{local_dt.strftime('%Y-%m-%d %H:%M')}+08:00"


def _project_query_scope_for_model(scope_snapshot: Mapping[str, object]) -> dict[str, object]:
    projected: dict[str, object] = {}
    for key, value in scope_snapshot.items():
        if key == "resolved_time_range" and isinstance(value, Mapping):
            projected[key] = project_resolved_time_range_for_model(value)
        elif key in {"next_cursor", "anchor_utc", "resolved_start_utc", "resolved_end_utc", "resolved_interval_utc"}:
            continue
        else:
            projected[key] = value
    if not isinstance(projected.get("resolved_time_range"), Mapping):
        start_ts = scope_snapshot.get("start_timestamp")
        end_ts = scope_snapshot.get("end_timestamp")
        if isinstance(start_ts, int) and not isinstance(start_ts, bool):
            projected["start_time_beijing"] = format_timestamp_beijing(start_ts, include_ms=True)
        if isinstance(end_ts, int) and not isinstance(end_ts, bool):
            projected["end_time_beijing"] = format_timestamp_beijing(end_ts, include_ms=True)
    return projected


def _prior_context_text(prior_context: tuple[object, ...]) -> str:
    lines = [
        f"{getattr(msg, 'role', 'user')}: {getattr(msg, 'content', '')}"
        for msg in prior_context
        if isinstance(getattr(msg, "content", None), str) and getattr(msg, "content").strip()
    ]
    return "\n".join(lines[-4:]) if lines else "(none)"


def _render_recovery_evidence(tool_results: tuple[ToolResultRecord, ...], *, max_bytes: int) -> str:
    by_entry_key: dict[_EntryKey, tuple[str, ToolMessageItem]] = {}
    reply_key_to_entry_key: dict[ReplyKey, _EntryKey] = {}
    structured_entries: list[tuple[str, ToolResultRecord, ToolStructuredItem]] = []

    for record in tool_results:
        for handle, item in record.model_messages():
            entry_key = (record.tool_result_id, item.result_item_id)
            by_entry_key[entry_key] = (handle, item)
            if item.message.source_message_id is not None:
                reply_key_to_entry_key.setdefault(reply_key(item.message, item.message.source_message_id), entry_key)
        struct_prefix = structured_handle_prefix(record.tool_name)
        for idx, s_item in enumerate(record.structured_items, start=1):
            if s_item.locator_kind == "field":
                continue
            structured_entries.append((f"{struct_prefix}{record.model_scope_id}-{idx}", record, s_item))

    def format_line(entry_key: _EntryKey) -> str:
        handle, item = by_entry_key[entry_key]
        msg = item.message
        author = msg.sender_name or msg.sender_user_id or "unknown"
        session = msg.session_display or msg.session_id
        tags = ["HIT" if item.is_hit else "CTX"]
        if item.content_offset > 0:
            tags.append(f"PAGE_OFFSET={item.content_offset}")
        if msg.forward is not None:
            orig_time = (
                format_timestamp_beijing(msg.forward.original_timestamp)
                if msg.forward.original_timestamp is not None
                else "unknown"
            )
            tags.append(f"FORWARDED orig={orig_time}")
        raw_content = msg.normalized_content.replace("\r\n", "\n").strip()
        shortened = len(raw_content) > _MAX_MESSAGE_CHARS
        display_content = raw_content[: _MAX_MESSAGE_CHARS - 1] + "…" if shortened else raw_content
        if item.content_truncated or shortened:
            tags.append("TRUNCATED")
        reply_info = ""
        if msg.reply_to_source_message_id is not None:
            parent_key = reply_key_to_entry_key.get(reply_key(msg, msg.reply_to_source_message_id))
            if parent_key is not None and parent_key in by_entry_key:
                p_handle, p_item = by_entry_key[parent_key]
                p_author = p_item.message.sender_name or p_item.message.sender_user_id or "unknown"
                p_snippet = _truncate_text(p_item.message.normalized_content, _MAX_SNIPPET_CHARS).replace("\n", " ")
                reply_info = f' | reply_to={p_handle} ({p_author}: "{p_snippet}")'
            else:
                reply_info = f" | reply_to_unfetched={msg.reply_to_source_message_id}"
        header = (
            f"[{handle}] {_format_message_time(msg.timestamp)} | session={session} | "
            f"author={author} | {' '.join(tags)}{reply_info}"
        )
        return f"{header}\n{display_content}"

    hit_keys = [ek for ek, (_, item) in by_entry_key.items() if item.is_hit]
    ctx_keys = [ek for ek, (_, item) in by_entry_key.items() if not item.is_hit]
    selected: list[_EntryKey] = []
    seen_slices: set[tuple[str, int]] = set()
    used_bytes = 0

    for group in (hit_keys, ctx_keys):
        for entry_key in group:
            item = by_entry_key[entry_key][1]
            slice_id = (item.message.internal_message_id, item.content_offset)
            if slice_id in seen_slices:
                continue
            rendered = format_line(entry_key)
            size = len(rendered.encode("utf-8")) + 2
            if used_bytes + size > max_bytes:
                continue
            selected.append(entry_key)
            seen_slices.add(slice_id)
            used_bytes += size

    struct_lines: list[str] = []
    for s_handle, record, s_item in structured_entries:
        line = (
            f"[{s_handle}] tool={record.tool_name} {s_item.locator_kind}:{s_item.locator} = "
            f"{json.dumps(s_item.value_snapshot, ensure_ascii=False)}"
        )
        size = len(line.encode("utf-8")) + 1
        if used_bytes + size > max_bytes:
            break
        struct_lines.append(line)
        used_bytes += size

    selected.sort(
        key=lambda ek: (
            by_entry_key[ek][1].message.session_id,
            message_sort_key(by_entry_key[ek][1].message),
            by_entry_key[ek][1].content_offset,
        )
    )
    sections: list[str] = []
    if selected:
        sections.append(
            "### Retrieved Chat Messages (Chronological by Session)\n"
            + "\n\n".join(format_line(ek) for ek in selected)
        )
    if struct_lines:
        sections.append("### Retrieved Structured Results\n" + "\n".join(struct_lines))
    return "\n\n".join(sections)


def build_empty_output_recovery_prompt(
    query: str,
    prior_context: tuple[object, ...],
    tool_results: tuple[ToolResultRecord, ...],
    *,
    max_bytes: int = _MAX_EVIDENCE_PACK_BYTES,
) -> str:
    outcome = classify_empty_result(tool_results)
    if outcome is not None:
        scope_facts = [
            {
                "tool": r.tool_name,
                "status": r.status,
                "query_scope": _project_query_scope_for_model(r.query_scope_snapshot),
                "limitations": list(r.limitations),
            }
            for r in tool_results
        ]
        if outcome == NO_RESULT_KIND:
            rule = (
                "Host-verified no_result eligibility: allowed. Report strictly what Tool Execution Facts actually executed: "
                "only cite a Beijing Time (UTC+8) range if query_scope explicitly contains concrete start/end bounds (never output UTC timestamps; never invent timestamps for an empty archive or null bounds); "
                "if any keyword, sender, or message_type filter was applied, preserve those exact filters and do NOT claim the entire time window had no messages; "
                "if an unfiltered time window had zero messages (even with an auxiliary SQL count), do NOT invent non-existent keywords or filters. "
                "Reply directly in concise Markdown with no positive topic claims and no fabricated handles."
            )
        else:
            rule = (
                "Host-verified insufficient_evidence eligibility: allowed. Reply directly in concise Markdown reporting "
                "no matches in recoverable material and explaining incomplete coverage, without claiming full scope is empty or inventing handles."
            )
        return (
            "Write a direct, concise Markdown answer (no JSON wrapper, no outer code fences).\n"
            f"{rule}\n\n## User Question\n{query}\n\n## Reference / Prior Context\n{_prior_context_text(prior_context)}\n\n"
            f"## Tool Execution Facts\n{json.dumps(scope_facts, ensure_ascii=False, indent=2)}\n"
        )

    evidence_text = _render_recovery_evidence(tool_results, max_bytes=max_bytes)
    return (
        "Synthesize a well-grounded final answer directly in clean Markdown (no JSON wrapper, no outer code fences) "
        "for the user's question using ONLY the retrieved Trivae evidence below.\n"
        "Rules: lead with a clear takeaway; express all dates and times in Beijing Time (UTC+8) and never output UTC timestamps; "
        "attribute personal opinions accurately without overgeneralizing into consensus; "
        "separate bot/forwarded posts from human firsthand experience; never cite messages replying to an unrelated topic; "
        "cite 1..20 verbatim handles per `###` section inline as `[mN-K]`/`[sN-K]`.\n\n"
        f"## User Question\n{query}\n\n## Reference / Prior Context\n{_prior_context_text(prior_context)}\n\n## Retrieved Evidence\n{evidence_text}\n"
    )


async def recover_empty_final_output(
    *,
    query: str,
    prior_context: tuple[object, ...],
    tool_results: tuple[ToolResultRecord, ...],
    complete_fn: Callable[[str], Awaitable[CompletionResult]],
    usage: dict[str, int | float] | None,
    abort_event: object | None,
    query_time: datetime | None = None,
    timeout: float = _DEFAULT_RECOVERY_TIMEOUT_SECONDS,
    transport_observer: Callable[[Mapping[str, object]], None] | None = None,
) -> tuple[str | None, dict[str, int | float] | None]:
    prompt = build_empty_output_recovery_prompt(query, prior_context, tool_results)
    if query_time is not None:
        prompt = f"{query_clock(query_time)}\n{prompt}"
    try:
        recovered = await await_with_abort_and_timeout(complete_fn(prompt), timeout=timeout, abort_event=abort_event)
    except CompletionAborted:
        raise
    except CompletionProviderError as exc:
        _, transport = extract_provider_error_details(exc)
        if transport is not None and transport_observer is not None:
            transport_observer(transport)
        raise
    except Exception as exc:
        logging.getLogger(__name__).warning("empty output recovery failed: %s", exc)
        return None, usage
    if recovered.observation is not None:
        if recovered.observation.transport is not None and transport_observer is not None:
            transport_observer(recovered.observation.transport)
        if recovered.observation.usage is not None:
            usage = aggregate_usage([usage, recovered.observation.usage] if usage is not None else [recovered.observation.usage])
    if isinstance(recovered.content, str) and recovered.content.strip():
        return recovered.content, usage
    return None, usage
