"""从 canonical StoredTrace 派生人工可读的 Agent execution transcript。"""

from __future__ import annotations

import ast
import json
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Literal

from trivae.observability.contracts import NormalizedQueryEvent, StoredTrace, _is_int

TranscriptContextMode = Literal["delta", "full"]

_TOOL_METADATA_KEYS = (
    "returned_messages", "returned_count", "returned_candidates", "total_candidates",
    "total_hits", "returned_tables", "returned_rows", "columns",
    "sql_rewritten", "partial", "truncated", "coverage",
)
_TOOL_META_FALLBACK_KEYS = (
    "returned_messages", "returned_candidates", "total_candidates", "total_hits",
    "returned_tables", "returned_rows", "columns", "sql_rewritten", "truncated",
)
_CAPABILITY_SECTION_SPECS: tuple[tuple[str, str, tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]], ...] = (
    ("context.expansion.", "[CONTEXT EXPANSION]", (("mode", "explicit_deepening"),), (("message_id", "message_id"), ("returned messages", "returned_messages"), ("partial", "partial"), ("truncated", "truncated"))),
    ("member.lookup.", "[MEMBER LOOKUP]", (), (("returned candidates", "returned_candidates"), ("total candidates", "total_candidates"), ("ambiguous", "ambiguous"), ("truncated", "truncated"))),
    ("schema.inspect.", "[SCHEMA INSPECTION]", (), (("returned tables", "returned_tables"), ("table names", "table_names"), ("partial", "partial"), ("truncated", "truncated"))),
    ("sql.execute.", "[SQL EXECUTION]", (), (("returned rows", "returned_rows"), ("columns", "columns"), ("partial", "partial"), ("truncated", "truncated"), ("sql rewritten", "sql_rewritten"), ("coverage", "coverage"))),
)


def format_trace_summary(trace: StoredTrace) -> str:
    """从 canonical events 生成顶部摘要，不对执行质量做未经证实的归因。"""

    events = trace.events
    retrieval_events = tuple(e for e in events if e.operation.startswith("retrieval.search.") and e.phase in {"completed", "failed", "skipped"})
    completed = lambda op: sum(1 for e in events if e.operation == op and e.phase == "completed")  # noqa: E731
    final_answer_available = any(
        (e.operation == "answer.finalization.completed" and isinstance(e.payload.get("answer_text"), str))
        or (e.operation == "runtime.run" and e.phase in {"completed", "failed", "aborted"} and _answer_from_runtime_payload(e.payload) is not None)
        for e in events
    )
    return "\n".join((
        "Trace Summary",
        "-------------",
        f"terminal_outcome: {trace.terminal_outcome or '-'}",
        f"duration_ms: {_trace_duration_ms(trace)}",
        f"event_count: {len(events)}",
        f"model_turns: {sum(1 for e in events if e.operation == 'model.turn' and e.phase == 'started')}",
        f"tool_calls: {sum(_model_action_count(e.payload.get('observable_output')) for e in events if e.operation == 'model.output')}",
        f"planner_failures: {sum(1 for e in events if e.operation == 'planner.failed')}",
        f"retrieval_partial_events: {sum(1 for e in retrieval_events if e.outcome == 'partial' or e.payload.get('partial') is True)}",
        f"retrieval_truncated_events: {sum(1 for e in retrieval_events if e.payload.get('truncated') is True)}",
        f"explicit_context_calls: {completed('context.expansion.completed')}",
        f"member_lookups: {completed('member.lookup.completed')}",
        f"schema_inspections: {completed('schema.inspect.completed')}",
        f"sql_executions: {completed('sql.execute.completed')}",
        f"final_answer: {'available' if final_answer_available else 'not available'}",
        "",
    ))


def format_execution_transcript(trace: StoredTrace, *, context_mode: TranscriptContextMode = "delta") -> str:
    """按 Trace sequence 渲染 execution facts，不访问其他数据源。"""

    if context_mode not in {"delta", "full"}:
        raise ValueError(f"unsupported transcript context mode: {context_mode!r}")
    events = trace.events
    model_groups = _model_event_groups(events)
    call_names = _tool_call_names(events)
    rendered_turns: set[str] = set()
    lines = ["====================", "EXECUTION TRANSCRIPT", "====================", ""]
    final_answer: str | None = None
    final_answer_limitations: tuple[str, ...] = ()
    turn_number = 0
    previous_context: tuple[Mapping[str, object], ...] | None = None
    terminal_phases = {"completed", "failed", "skipped"}

    for event in events:
        op, payload = event.operation, event.payload
        if op == "query.received":
            _render_query(lines, event)
        elif op == "context.prepared":
            _kv_section(lines, "[CONTEXT PREPARATION]", (
                ("conversation_id", _display_identity(payload.get("conversation_id"))),
                ("prior_context_count", _pretty_value(payload.get("prior_context_count"))),
            ))
        elif op == "router.decision":
            _payload_section(lines, "[ROUTER]", payload, ("route", "confidence", "source", "reason", "degraded", "degradation_code"))
        elif op == "router.degraded":
            _kv_section(lines, "[ROUTER DEGRADATION]", (
                ("code", _pretty_value(payload.get("degradation_code"))),
                ("handling", _failure_field(event, "handling", "static_route_retained")),
            ))
        elif op == "planner.started":
            _render_planner_started(lines, event)
        elif op in {"planner.completed", "planner.failed", "planner.skipped"}:
            _render_planner(lines, event)
        elif op == "model.turn" and event.phase == "started" and event.operation_id not in rendered_turns:
            turn_number += 1
            previous_context = _render_model_turn_with_context(
                lines, turn_number, event, model_groups.get(event.operation_id, ()), call_names,
                context_mode=context_mode, previous_context=previous_context,
            )
            rendered_turns.add(event.operation_id)
        elif op == "runtime.tool.completed":
            _kv_section(lines, "[TOOL EXECUTION]", (
                ("tool", _pretty_value(payload.get("tool_name"))),
                ("status", _pretty_value(payload.get("tool_status") or payload.get("status") or event.outcome)),
                ("error_code", _pretty_value(payload.get("tool_error_code") or payload.get("error_code"))),
            ))
        elif op.startswith("retrieval.search.") and event.phase in terminal_phases:
            _render_retrieval(lines, event)
        elif event.phase in terminal_phases and _render_capability_section(lines, event):
            pass
        elif op == "evidence.prepare.completed":
            _payload_section(lines, "[EVIDENCE]", payload, (("selected sources", "selected_source_count"), ("evidence items", "evidence_count"), ("limitations", "limitations")))
        elif op == "citation.validation.completed":
            _payload_section(lines, "[CITATION]", payload, (("citation bindings", "binding_count"), ("unresolved", "unresolved_count")))

        if op == "answer.finalization.completed" and isinstance(ans := payload.get("answer_text"), str):
            final_answer, final_answer_limitations = ans, event.limitations
        elif op == "runtime.run" and event.phase in {"completed", "failed", "aborted"} and final_answer is None:
            final_answer, final_answer_limitations = _answer_from_runtime_payload(payload), event.limitations

    if final_answer is not None:
        _render_final_answer(lines, final_answer, final_answer_limitations)
    else:
        _section(lines, "[FINAL ANSWER]", ("not available",))
    return "\n".join(lines).rstrip() + "\n"


def _model_event_groups(events: tuple[NormalizedQueryEvent, ...]) -> dict[str, tuple[NormalizedQueryEvent, ...]]:
    groups: dict[str, list[NormalizedQueryEvent]] = {}
    for event in events:
        if event.stage == "model" and event.operation in {"model.turn", "model.output", "model.usage"}:
            groups.setdefault(event.operation_id, []).append(event)
    return {op_id: tuple(group) for op_id, group in groups.items()}


def _tool_call_names(events: tuple[NormalizedQueryEvent, ...]) -> dict[str, str]:
    names: dict[str, str] = {}
    for event in events:
        for key in ("model_visible_context", "observable_output"):
            for item in _items(event.payload.get(key)):
                if item.get("type") in {"function_call", "custom_tool_call"}:
                    call_id, name = item.get("call_id"), item.get("name")
                    if isinstance(call_id, str) and isinstance(name, str) and name:
                        names[call_id] = name
    return names


def _render_query(lines: list[str], event: NormalizedQueryEvent) -> None:
    payload = event.payload
    lines.extend(("[USER]", str(payload.get("query", "-")), ""))
    if isinstance(scope := payload.get("scope"), Mapping):
        _kv_section(lines, "[CONTEXT]", (
            ("conversation_id", _display_identity(payload.get("conversation_id"))),
            ("allowed_session_ids", _pretty_value(scope.get("allowed_session_ids"))),
            ("start_timestamp", _pretty_value(scope.get("start_timestamp"))),
            ("end_timestamp", _pretty_value(scope.get("end_timestamp"))),
            ("max_results", _pretty_value(scope.get("max_results"))),
        ))


def _render_planner(lines: list[str], event: NormalizedQueryEvent) -> None:
    payload = event.payload
    if event.operation == "planner.completed":
        steps = payload.get("steps")
        criteria = payload.get("success_criteria")
        body = [
            "status: completed",
            *_planner_observation_lines(payload),
            f"title: {_pretty_value(payload.get('title'))}",
            f"intent: {_pretty_value(payload.get('intent'))}",
            "steps:",
            *([f"  {i}. {_pretty_value(s)}" for i, s in enumerate(steps, 1)] if isinstance(steps, (list, tuple)) and steps else ["  -"]),
            "success criteria:",
            *([f"  - {_pretty_value(c)}" for c in criteria] if isinstance(criteria, (list, tuple)) and criteria else [f"  {_pretty_value(payload.get('criterion_count', '-'))}"]),
        ]
        _section(lines, "[PLANNER]", tuple(body))
        return
    failure = event.failure
    _section(lines, "[PLANNER]", (
        "status: failed" if event.operation == "planner.failed" else "status: skipped",
        *_planner_observation_lines(payload),
        f"error_code: {_pretty_value(payload.get('error_code') or _failure_value(failure, 'error_code'))}",
        f"failure category: {_pretty_value(payload.get('failure_category') or _failure_value(failure, 'category'))}",
        f"failure detail: {_pretty_value(payload.get('failure_detail_code'))}",
        f"parse stage: {_pretty_value(payload.get('parse_stage'))}",
        f"diagnostic: {_pretty_value(payload.get('diagnostic'))}",
        f"handling: {_failure_value(failure, 'handling') or '-'}",
        f"fallback: {'executed_without_plan' if 'executed_without_plan' in event.limitations else '-'}",
    ))


def _render_planner_started(lines: list[str], event: NormalizedQueryEvent) -> None:
    payload = event.payload
    req = payload.get("completion_request") if isinstance(payload.get("completion_request"), Mapping) else {}
    assert isinstance(req, Mapping)
    _section(lines, "[PLANNER]", (
        "status: started",
        f"route: {_pretty_value(payload.get('route'))}",
        f"provider: {_pretty_value(req.get('provider'))}",
        f"model: {_pretty_value(req.get('model'))}",
        f"completion timeout_seconds: {_pretty_value(payload.get('completion_timeout_seconds'))}",
        f"request max_tokens: {_pretty_value(req.get('max_tokens'))}",
        f"json mode: {_pretty_value(req.get('json_mode'))}",
    ))


def _planner_observation_lines(payload: Mapping[str, object]) -> tuple[str, ...]:
    req = payload.get("completion_request") if isinstance(payload.get("completion_request"), Mapping) else {}
    assert isinstance(req, Mapping)
    lines = [
        f"provider: {_pretty_value(payload.get('provider') or req.get('provider'))}",
        f"model: {_pretty_value(payload.get('model') or req.get('model'))}",
        f"planner latency_ms: {_pretty_value(payload.get('planner_latency_ms'))}",
        f"provider latency_ms: {_pretty_value(payload.get('provider_latency_ms'))}",
        f"request max_tokens: {_pretty_value(req.get('max_tokens'))}",
        f"json mode: {_pretty_value(req.get('json_mode'))}",
        f"finish_reason: {_pretty_value(payload.get('finish_reason'))}",
        f"usage: {_pretty_value(payload.get('usage'))}",
        f"output_tokens: {_pretty_value(payload.get('output_tokens'))}",
        f"response length: {_pretty_value(payload.get('response_length'))}",
    ]
    if isinstance(content := payload.get("response_content"), str):
        lines.extend(("output:", content))
    return tuple(lines)


def _render_model_turn_with_context(
    lines: list[str],
    turn_number: int,
    started: NormalizedQueryEvent,
    related: tuple[NormalizedQueryEvent, ...],
    call_names: Mapping[str, str],
    *,
    context_mode: TranscriptContextMode,
    previous_context: tuple[Mapping[str, object], ...] | None,
) -> tuple[Mapping[str, object], ...]:
    lines.extend((f"[MODEL TURN {turn_number}]", ""))
    context_items = tuple(_items(started.payload.get("model_visible_context")))
    context_note: str | None = None
    if context_mode == "full":
        lines.extend(("Full model-visible context", "----------------------------"))
        items_to_render = context_items
    elif previous_context is None:
        lines.extend(("Input", "-----"))
        items_to_render = context_items
    else:
        lines.extend(("New input since previous turn", "----------------------------"))
        items_to_render, context_note = _context_delta(context_items, previous_context)

    if context_note is not None:
        lines.append(f"[context note] {context_note}")
    if not items_to_render:
        lines.append("[no new model-visible input]" if context_items else "[model-visible input not captured]")
    else:
        for item in items_to_render:
            _render_model_item(lines, item, call_names)
    if context_mode == "delta" and previous_context is not None and context_items:
        lines.append("[full model-visible context available with context=full]")

    lines.extend(("", "Output / Actions", "----------------"))
    output_items = [item for e in related if e.operation == "model.output" for item in _items(e.payload.get("observable_output"))]
    if output_items:
        for item in output_items:
            _render_model_item(lines, item, call_names)
    else:
        lines.append("[no assistant-visible output captured]")

    if limitations := tuple(dict.fromkeys(lim for e in (started, *related) for lim in e.limitations)):
        lines.append(f"capture limitations: {', '.join(limitations)}")
    if usage_events := [e for e in related if e.operation == "model.usage"]:
        lines.append(f"usage: {_pretty_value(usage_events[-1].payload.get('usage'))}")
    lines.extend((f"tool_round: {_pretty_value(started.payload.get('tool_round'))}", ""))
    return context_items


def _context_delta(
    current: tuple[Mapping[str, object], ...], previous: tuple[Mapping[str, object], ...]
) -> tuple[tuple[Mapping[str, object], ...], str | None]:
    common = 0
    while common < len(current) and common < len(previous):
        ck, pk = _model_item_key(current[common]), _model_item_key(previous[common])
        if ck is None or pk is None or ck != pk:
            return current, "previous context is not a stable prefix; showing full captured input"
        common += 1
    return current[common:], None


def _model_item_key(item: Mapping[str, object]) -> str | None:
    try:
        return json.dumps(dict(item), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return None


def _model_action_count(value: object) -> int:
    return sum(1 for item in _items(value) if item.get("type") in {"function_call", "custom_tool_call"})


def _trace_duration_ms(trace: StoredTrace) -> str:
    if trace.terminal_at is None:
        return "-"
    try:
        return f"{(datetime.fromisoformat(trace.terminal_at) - datetime.fromisoformat(trace.started_at)).total_seconds() * 1000:.3f}"
    except ValueError:
        return "-"


def _render_model_item(lines: list[str], item: Mapping[str, object], call_names: Mapping[str, str]) -> None:
    item_type = item.get("type")
    if item_type in {"function_call", "custom_tool_call"}:
        lines.append(f"[TOOL CALL] {item.get('name') or 'unknown_tool'}")
        if isinstance(call_id := item.get("call_id"), str):
            lines.append(f"tool_call_id: {_display_identity(call_id)}")
        lines.extend(("Arguments:", _pretty_value(item.get("arguments")), ""))
        return
    if item_type in {"function_call_output", "custom_tool_call_output"}:
        call_id = item.get("call_id")
        tool_name = call_names.get(call_id, "unknown_tool") if isinstance(call_id, str) else "unknown_tool"
        lines.append(f"[TOOL RESULT: {tool_name}]")
        if isinstance(call_id, str):
            lines.append(f"tool_call_id: {_display_identity(call_id)}")
        proj = item.get("output_projection")
        lines.extend(_tool_result_lines(proj if isinstance(proj, (Mapping, list, tuple)) else item.get("output")))
        lines.append("")
        return
    if item_type == "unsupported_visible_item":
        lines.extend((f"[MODEL ITEM OMITTED] type: {_pretty_value(item.get('item_type'))}", "capture: visible item has no safe Trivae projection", ""))
        return
    if isinstance(role := item.get("role"), str):
        lines.extend((f"[{role.upper()}]", *_content_lines(item.get("content")), ""))
        return
    lines.extend((f"[MODEL ITEM] {_pretty_value(item_type)}", ""))


def _tool_result_lines(output: object) -> list[str]:
    parsed = _parse_structured_output(output)
    if not isinstance(parsed, Mapping):
        return _content_lines(output)
    data = parsed.get("data")
    body_lines: list[str] = []
    if isinstance(data, Mapping):
        entries = _message_entries(data)
        for entry in entries:
            body_lines.extend(_message_entry_lines(entry))
        if not entries:
            body_lines.append(_pretty_value(data))
    else:
        visible = {k: parsed[k] for k in ("status", "error") if k in parsed}
        body_lines.append(_pretty_value(visible or {"output": output}))
    if metadata := _tool_result_metadata(parsed, data):
        body_lines.extend(("", "Tool Result Metadata:", *(f"{k}: {_pretty_value(v)}" for k, v in metadata.items())))
    return body_lines


def _message_entries(data: Mapping[str, object]) -> list[Mapping[str, object]]:
    entries: list[Mapping[str, object]] = []
    for key in ("messages", "hits", "expanded_messages"):
        if not isinstance(raw_entries := data.get(key), (list, tuple)):
            continue
        for raw in raw_entries:
            if isinstance(raw, Mapping) and isinstance(msg := raw.get("message", raw), Mapping):
                entries.append(msg)
    return entries


def _message_entry_lines(message: Mapping[str, object]) -> list[str]:
    prefix = f"{_timestamp_text(message.get('timestamp'))} {message.get('sender_name') or message.get('sender_user_id') or 'unknown'}"
    if isinstance(session := message.get("session_display"), str) and session:
        prefix += f" [{session}]"
    return [prefix, *_content_lines(message.get("normalized_content") or message.get("content") or ""), ""]


def _tool_result_metadata(parsed: Mapping[str, object], data: object) -> dict[str, object]:
    metadata: dict[str, object] = {}
    if (status := parsed.get("status")) is not None:
        metadata["status"] = status
    if isinstance(data, Mapping):
        for k in _TOOL_METADATA_KEYS:
            if k in data:
                metadata[k] = data[k]
    if isinstance(meta := parsed.get("meta"), Mapping):
        for k in _TOOL_META_FALLBACK_KEYS:
            if k not in metadata and k in meta:
                metadata[k] = meta[k]
    return metadata


def _render_retrieval(lines: list[str], event: NormalizedQueryEvent) -> None:
    payload = event.payload
    query = payload.get("query")
    returned = payload.get("returned_messages", payload.get("returned_count"))
    total = payload.get("total_hits")
    _kv_section(lines, "[RETRIEVAL]", (
        ("status", event.phase),
        ("strategy", _pretty_value(payload.get("strategy"))),
        ("query", _pretty_value(query.get("keyword") if isinstance(query, Mapping) else query)),
        ("returned / total", f"{_pretty_value(returned)} / {_pretty_value(total)}" if total is not None else _pretty_value(returned)),
        ("partial", _pretty_value(payload.get("partial"))),
        ("truncated", _pretty_value(payload.get("truncated"))),
        ("coverage", _pretty_value(payload.get("coverage"))),
    ))


def _render_capability_section(lines: list[str], event: NormalizedQueryEvent) -> bool:
    for prefix, title, static_rows, field_rows in _CAPABILITY_SECTION_SPECS:
        if event.operation.startswith(prefix):
            payload = event.payload
            rows: list[tuple[str, object]] = [
                ("status", event.phase),
                *static_rows,
                *((label, _pretty_value(payload.get(key))) for label, key in field_rows),
                ("error_code", _pretty_value(payload.get("error_code") or _failure_value(event.failure, "error_code"))),
            ]
            _kv_section(lines, title, tuple(rows))
            return True
    return False


def _render_final_answer(lines: list[str], answer: str, limitations: tuple[str, ...]) -> None:
    lines.append("[FINAL ANSWER]")
    lines.extend(answer.splitlines() or [""])
    if limitations:
        lines.append(f"capture limitations: {', '.join(limitations)}")
    lines.append("")


def _answer_from_runtime_payload(payload: Mapping[str, object]) -> str | None:
    if not isinstance(raw := payload.get("final_answer"), str):
        return None
    if isinstance(parsed := _parse_structured_output(raw), Mapping) and isinstance(blocks := parsed.get("content_blocks"), (list, tuple)):
        if texts := [b["text"] for b in blocks if isinstance(b, Mapping) and isinstance(b.get("text"), str)]:
            return "\n\n".join(texts)
    return raw


def _failure_value(failure: object, key: str) -> object | None:
    to_dict = getattr(failure, "to_dict", None)
    return to_dict().get(key) if callable(to_dict) else None


def _failure_field(event: NormalizedQueryEvent, key: str, default: object) -> object:
    return default if (val := _failure_value(event.failure, key)) is None else val


def _items(value: object) -> list[Mapping[str, object]]:
    return [i for i in value if isinstance(i, Mapping)] if isinstance(value, (list, tuple)) else []


def _content_lines(value: object) -> list[str]:
    if isinstance(value, str):
        return value.splitlines() or [""]
    if isinstance(value, (list, tuple)):
        lines: list[str] = []
        for block in value:
            if isinstance(block, str):
                lines.extend(block.splitlines())
            elif isinstance(block, Mapping):
                if isinstance(text := block.get("text"), str):
                    lines.extend(text.splitlines())
                elif isinstance(block.get("type"), str):
                    lines.append(f"[{block['type']}]")
        return lines or [""]
    return [_pretty_value(value)]


def _parse_structured_output(value: object) -> object:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        pass
    try:
        return ast.literal_eval(value)
    except (SyntaxError, ValueError):
        return value


def _timestamp_text(value: object) -> str:
    if _is_int(value):
        try:
            return datetime.fromtimestamp(value / 1000, tz=timezone.utc).isoformat(timespec="seconds")
        except (OverflowError, OSError, ValueError):
            pass
    return _pretty_value(value)


def _display_identity(value: object) -> str:
    return value.rsplit("/", 1)[-1][:24] if isinstance(value, str) and value else "-"


def _pretty_value(value: object) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)
    except (TypeError, ValueError):
        return str(value)


def _section(lines: list[str], title: str, body: tuple[str, ...]) -> None:
    lines.extend((title, *body, ""))


def _kv_section(lines: list[str], title: str, rows: tuple[tuple[str, object], ...]) -> None:
    _section(lines, title, tuple(f"{label}: {value}" for label, value in rows))


def _payload_section(
    lines: list[str], title: str, payload: Mapping[str, object], fields: tuple[str | tuple[str, str], ...]
) -> None:
    _section(
        lines, title,
        tuple(
            f"{item[0] if isinstance(item, tuple) else item}: {_pretty_value(payload.get(item[1] if isinstance(item, tuple) else item))}"
            for item in fields
        ),
    )
