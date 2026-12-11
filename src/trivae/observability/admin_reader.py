"""后台 Trace 检索、思考/工具调用详情投影与用量统计（只读读取伴生 Trace 库）。"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from trivae.data.storage.sqlite_pragmas import configure_sqlite_connection
from trivae.digest.contracts import TIMEZONE
from trivae.observability.contracts import NormalizedQueryEvent, StoredTrace
from trivae.observability.projection import project_trace
from trivae.observability.sqlite import default_trace_database_path

_SUMMARY_OPS = (
    "'query.received', 'runtime.configuration', 'runtime.run', "
    "'tool.call.completed', 'tool.call.failed', 'runtime.tool.completed', "
    "'query.failed', 'query.aborted', 'model.usage'"
)


def parse_trace_source(request_id: str) -> dict[str, str | None]:
    """从 request_id 约定前缀派生提问来源渠道与群/用户标识。"""

    if request_id.startswith("onebot-group:"):
        parts = request_id.split(":")
        return {
            "channel": "qq_group",
            "group_id": parts[1] if len(parts) > 1 and parts[1] else None,
            "user_id": parts[2] if len(parts) > 2 and parts[2] and parts[2] != "0" else None,
        }
    if request_id.startswith("onebot-private:"):
        parts = request_id.split(":")
        return {
            "channel": "qq_private",
            "group_id": None,
            "user_id": parts[1] if len(parts) > 1 and parts[1] else None,
        }
    return {"channel": "web", "group_id": None, "user_id": None}


def _open_readonly_trace_db(canonical_database_path: Path) -> sqlite3.Connection | None:
    for candidate in (default_trace_database_path(canonical_database_path), canonical_database_path):
        if not candidate.is_file():
            continue
        uri = f"file:{quote(str(candidate.resolve()), safe='/')}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        configure_sqlite_connection(conn, readonly=True, cache_kb=4_096, mmap_bytes=0)
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'traces'"
        ).fetchone()
        if has_table is not None:
            return conn
        conn.close()
    return None


def _safe_json(raw: object) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _duration_ms(started_at: str | None, terminal_at: str | None) -> float | None:
    if not started_at or not terminal_at:
        return None
    try:
        ms = (datetime.fromisoformat(terminal_at) - datetime.fromisoformat(started_at)).total_seconds() * 1000
        return round(ms, 1) if ms >= 0 else None
    except ValueError:
        return None


def _extract_usage_numbers(usage: Mapping[str, Any]) -> dict[str, int | float | None]:
    inp = int(usage.get("input_tokens") or usage.get("known_input_tokens") or 0)
    out = int(usage.get("output_tokens") or usage.get("known_output_tokens") or 0)
    cached = int(usage.get("cached_tokens") or usage.get("cached_input_tokens") or usage.get("known_cached_tokens") or 0)
    return {
        "input_tokens": inp, "output_tokens": out, "cached_tokens": cached,
        "total_tokens": int(usage.get("total_tokens") or (inp + out)),
        "cache_hit_rate": round(cached / inp, 4) if inp > 0 else None,
    }


def _summarize_trace_rows(conn: sqlite3.Connection, trace_rows: list[sqlite3.Row]) -> list[dict[str, object]]:
    if not trace_rows:
        return []
    trace_ids = [str(row["trace_id"]) for row in trace_rows]
    placeholders = ",".join("?" for _ in trace_ids)
    event_rows = conn.execute(
        f"SELECT trace_id, operation, phase, outcome, payload_json, failure_json "
        f"FROM trace_events WHERE trace_id IN ({placeholders}) AND operation IN ({_SUMMARY_OPS}) "
        "ORDER BY trace_id ASC, sequence ASC",
        trace_ids,
    ).fetchall()
    events_by_trace: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for ev in event_rows:
        events_by_trace[str(ev["trace_id"])].append(ev)

    items: list[dict[str, object]] = []
    for row in trace_rows:
        trace_id = str(row["trace_id"])
        request_id = str(row["request_id"])
        source = parse_trace_source(request_id)
        query_text = ""
        scope_sessions: list[str] | None = None
        provider: str | None = None
        model: str | None = None
        tool_count = 0
        error_code: str | None = None
        runtime_usage: dict[str, Any] = {}
        fallback_usage: dict[str, int] = defaultdict(int)
        has_runtime_usage = False

        for ev in events_by_trace.get(trace_id, ()):
            op, phase, payload = str(ev["operation"]), str(ev["phase"]), _safe_json(ev["payload_json"])
            if op == "query.received":
                query_text = str(payload.get("query") or "")
                scope_obj = payload.get("scope")
                if isinstance(scope_obj, Mapping) and isinstance(scope_obj.get("allowed_session_ids"), list):
                    scope_sessions = [str(s) for s in scope_obj["allowed_session_ids"]]
            elif op == "runtime.configuration":
                provider = str(payload.get("provider") or "") or provider
                model = str(payload.get("model_name") or payload.get("model") or "") or model
            elif op in {"tool.call.completed", "tool.call.failed"}:
                tool_count += 1
            elif op == "runtime.run" and phase in {"completed", "failed", "aborted"}:
                provider = str(payload.get("provider") or "") or provider
                model = str(payload.get("model") or "") or model
                if isinstance(payload.get("usage"), Mapping):
                    runtime_usage = dict(payload["usage"])
                    has_runtime_usage = True
            elif op == "model.usage" and isinstance(payload.get("usage"), Mapping):
                for k, v in payload["usage"].items():
                    if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool):
                        fallback_usage[k] += int(v)
            elif op in {"query.failed", "query.aborted"} and isinstance(payload.get("error_code"), str):
                error_code = str(payload["error_code"]) or error_code
            if error_code is None and ev["failure_json"]:
                fail = _safe_json(ev["failure_json"])
                if isinstance(fail.get("error_code"), str):
                    error_code = str(fail["error_code"])

        started_at = str(row["started_at"])
        terminal_at = None if row["terminal_at"] is None else str(row["terminal_at"])
        items.append({
            "trace_id": trace_id,
            "request_id": request_id,
            **source,
            "query": query_text,
            "scope_session_ids": scope_sessions,
            "started_at": started_at,
            "terminal_at": terminal_at,
            "terminal_outcome": row["terminal_outcome"] or "incomplete",
            "duration_ms": _duration_ms(started_at, terminal_at),
            "provider": provider,
            "model": model,
            "tool_count": tool_count,
            "error_code": error_code,
            **_extract_usage_numbers(runtime_usage if has_runtime_usage else fallback_usage),
        })
    return items


def list_traces_summary(
    canonical_database_path: Path,
    *,
    limit: int = 50,
    offset: int = 0,
    channel: str | None = None,
    status: str | None = None,
    group_id: str | None = None,
    query_text: str | None = None,
) -> dict[str, object]:
    """分页筛选全局 Trace 列表（覆盖 Web、QQ 群聊与 QQ 私聊）。"""

    bounded_limit = max(1, min(limit, 100))
    bounded_offset = max(0, offset)
    conn = _open_readonly_trace_db(canonical_database_path)
    if conn is None:
        return {"items": [], "total": 0}
    try:
        clauses: list[str] = []
        params: list[object] = []
        if channel == "qq_group":
            clauses.append("request_id LIKE 'onebot-group:%'")
        elif channel == "qq_private":
            clauses.append("request_id LIKE 'onebot-private:%'")
        elif channel == "web":
            clauses.append("request_id NOT LIKE 'onebot-group:%' AND request_id NOT LIKE 'onebot-private:%'")
        if group_id:
            clauses.append("request_id LIKE ?")
            params.append(f"onebot-group:{group_id.strip()}:%")
        if status == "ok":
            clauses.append("terminal_outcome IN ('ok', 'partial', 'completed')")
        elif status == "error":
            clauses.append("terminal_outcome IN ('error', 'failed', 'aborted')")
        elif status == "incomplete":
            clauses.append("terminal_outcome IS NULL")

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        if query_text and query_text.strip():
            needle = query_text.strip().casefold()
            rows = conn.execute(
                f"SELECT trace_id, request_id, started_at, terminal_at, terminal_outcome FROM traces {where} "
                "ORDER BY started_at DESC LIMIT 500",
                params,
            ).fetchall()
            filtered = [
                item for item in _summarize_trace_rows(conn, rows)
                if any(needle in str(item.get(k) or "").casefold() for k in ("query", "trace_id", "group_id", "user_id"))
            ]
            return {"items": filtered[bounded_offset : bounded_offset + bounded_limit], "total": len(filtered)}

        total_row = conn.execute(f"SELECT COUNT(*) AS c FROM traces {where}", params).fetchone()
        total = 0 if total_row is None else int(total_row["c"])
        rows = conn.execute(
            f"SELECT trace_id, request_id, started_at, terminal_at, terminal_outcome FROM traces {where} "
            "ORDER BY started_at DESC LIMIT ? OFFSET ?",
            [*params, bounded_limit, bounded_offset],
        ).fetchall()
        return {"items": _summarize_trace_rows(conn, rows), "total": total}
    finally:
        conn.close()


def _extract_model_steps(events: tuple[NormalizedQueryEvent, ...]) -> list[dict[str, object]]:
    """从规范化 Trace 事件提取人可读的思考、工具调用与校准时间线。"""

    tool_results: dict[str, dict[str, object]] = {}
    for ev in events:
        if ev.operation in {"runtime.tool.completed", "tool.call.completed", "tool.call.failed"}:
            call_id = str(ev.payload.get("tool_call_id") or ev.operation_id)
            raw_res: dict[str, object] = {
                "tool_name": ev.payload.get("tool_name"),
                "status": ev.payload.get("tool_status") or ev.payload.get("status") or ev.outcome,
                "duration_ms": ev.duration_ms,
                "error_code": ev.payload.get("tool_error_code") or ev.payload.get("error_code"),
                "result_summary": ev.payload.get("result_summary") or ev.payload.get("summary"),
                "returned_messages": ev.payload.get("returned_messages") or ev.payload.get("returned_count"),
                "returned_rows": ev.payload.get("returned_rows"),
                "partial": ev.payload.get("partial"),
                "truncated": ev.payload.get("truncated"),
            }
            tool_results[call_id] = {k: v for k, v in raw_res.items() if v is not None}

    steps: list[dict[str, object]] = []
    seen_calls: set[str] = set()
    for ev in events:
        op, payload = ev.operation, ev.payload
        if op == "router.decision":
            steps.append({
                "sequence": ev.sequence, "kind": "route", "title": f"路由决策：{payload.get('route') or 'standard'}",
                "detail": {k: payload.get(k) for k in ("route", "confidence", "reason", "source") if k in payload},
                "duration_ms": ev.duration_ms, "outcome": ev.outcome,
            })
        elif op in {"planner.completed", "planner.failed"}:
            steps.append({
                "sequence": ev.sequence, "kind": "plan", "title": "查询规划" if op == "planner.completed" else "查询规划失败",
                "detail": {k: payload.get(k) for k in ("goal", "steps", "sub_questions", "guidance", "plan_guidance") if k in payload},
                "duration_ms": ev.duration_ms, "outcome": ev.outcome,
            })
        elif op == "model.output" and isinstance(raw_observable := payload.get("observable_output"), list):
            for item in raw_observable:
                if not isinstance(item, Mapping):
                    continue
                item_type = str(item.get("type") or "")
                if item_type in {"reasoning", "thinking"}:
                    text = item.get("summary") or item.get("text") or item.get("content")
                    if isinstance(text, list):
                        text = "\n".join(str(x) for x in text if x)
                    if text:
                        steps.append({
                            "sequence": ev.sequence, "kind": "thinking", "title": "模型思考",
                            "text": str(text), "duration_ms": ev.duration_ms, "outcome": ev.outcome,
                        })
                elif item_type in {"tool_call", "function_call"}:
                    call_id = str(item.get("call_id") or item.get("id") or f"seq-{ev.sequence}")
                    seen_calls.add(call_id)
                    tool_name = str(item.get("name") or item.get("tool_name") or "tool")
                    res = tool_results.get(call_id, {})
                    steps.append({
                        "sequence": ev.sequence, "kind": "tool", "title": f"调用工具：{tool_name}",
                        "tool_name": tool_name, "arguments": item.get("arguments") or item.get("input"),
                        "result": res or None, "duration_ms": res.get("duration_ms") or ev.duration_ms,
                        "outcome": res.get("status") or ev.outcome,
                    })
        elif op in {"tool.call.completed", "tool.call.failed"}:
            call_id = str(payload.get("tool_call_id") or ev.operation_id)
            if call_id not in seen_calls:
                seen_calls.add(call_id)
                tool_name = str(payload.get("tool_name") or "tool")
                steps.append({
                    "sequence": ev.sequence, "kind": "tool", "title": f"调用工具：{tool_name}",
                    "tool_name": tool_name, "arguments": payload.get("arguments") or payload.get("input"),
                    "result": tool_results.get(call_id), "duration_ms": ev.duration_ms, "outcome": ev.outcome,
                })
        elif op.startswith("retrieval.search.") and ev.phase in {"completed", "failed"}:
            steps.append({
                "sequence": ev.sequence, "kind": "retrieval", "title": f"检索执行：{op.removeprefix('retrieval.search.')}",
                "detail": {k: payload.get(k) for k in ("query", "returned_messages", "returned_count", "total_hits", "partial", "truncated") if k in payload},
                "duration_ms": ev.duration_ms, "outcome": ev.outcome,
            })
        elif op.startswith("answer.calibration.") and ev.phase in {"completed", "failed", "skipped"}:
            steps.append({
                "sequence": ev.sequence, "kind": "calibration", "title": f"证据核验校准：{ev.phase}",
                "detail": {k: payload.get(k) for k in ("changed", "reason", "status", "error_code") if k in payload},
                "duration_ms": ev.duration_ms, "outcome": ev.outcome,
            })
        elif ev.failure is not None:
            steps.append({
                "sequence": ev.sequence, "kind": "error", "title": f"异常：{ev.failure.error_code}",
                "detail": {"operation": ev.operation, "stage": ev.failure.origin_stage, "category": ev.failure.category, "message": payload.get("error_message")},
                "duration_ms": ev.duration_ms, "outcome": "error",
            })
    return steps


def _read_conversation_thinking_steps(
    canonical_database_path: Path | None,
    trace_id: str,
) -> list[dict[str, object]]:
    """读取 conversation_messages 中由 TurnProcessCollector 落盘的公开思考摘要。"""

    if canonical_database_path is None or not canonical_database_path.is_file():
        return []
    uri = f"file:{quote(str(canonical_database_path.resolve()), safe='/')}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        configure_sqlite_connection(conn, readonly=True, cache_kb=2_048, mmap_bytes=0)
        row = conn.execute(
            "SELECT process_projection_json FROM conversation_messages WHERE trace_id = ? LIMIT 1",
            (trace_id,),
        ).fetchone()
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            conn.close()
    raw_steps = _safe_json(row["process_projection_json"]).get("steps") if row and row["process_projection_json"] else None
    if not isinstance(raw_steps, list):
        return []
    return [
        {
            "sequence": idx + 1, "kind": "thinking",
            "title": "模型思考摘要" + ("（已截断）" if (step.get("text_truncated") or step.get("truncated")) else ""),
            "text": text, "duration_ms": step.get("duration_ms"), "outcome": "ok",
        }
        for idx, step in enumerate(raw_steps)
        if isinstance(step, Mapping) and step.get("kind") == "thinking" and (text := str(step.get("text") or "").strip())
    ]


def project_trace_admin_detail(
    stored: StoredTrace,
    *,
    canonical_database_path: Path | None = None,
) -> dict[str, object]:
    """将 StoredTrace 投影为后台可透视的完整思考、工具与消耗详情。"""

    projection = project_trace(stored)
    source = parse_trace_source(stored.request_id)
    query_text = ""
    scope_obj: object = None
    configuration: dict[str, object] = {}
    validated_final_answer: str | None = None
    runtime_candidate_answer: str | None = None
    has_finalization_failure = any(
        f.failure.origin_stage == "citation" or f.operation.startswith("answer.finalization.")
        for f in projection.failures
    )
    model_turns = 0

    for ev in stored.events:
        if ev.operation == "query.received":
            query_text = str(ev.payload.get("query") or "")
            scope_obj = ev.payload.get("scope")
        elif ev.operation == "runtime.configuration":
            configuration = dict(ev.payload)
        elif ev.operation == "model.turn" and ev.phase == "started":
            model_turns += 1
        elif ev.operation == "answer.finalization.completed" and isinstance(ev.payload.get("answer_text"), str):
            validated_final_answer = str(ev.payload["answer_text"])
        elif ev.operation == "runtime.run" and ev.phase == "completed" and runtime_candidate_answer is None:
            raw_ans = ev.payload.get("final_answer") or ev.payload.get("answer_text")
            if isinstance(raw_ans, str) and raw_ans.strip():
                runtime_candidate_answer = raw_ans

    # 绝不将引用/来源核验失败的候选文本标成已交付的最终回复。
    final_answer = validated_final_answer
    if final_answer is None and projection.terminal_status == "completed" and not has_finalization_failure:
        final_answer = runtime_candidate_answer

    steps = _extract_model_steps(stored.events)
    if not any(s.get("kind") == "thinking" for s in steps):
        persisted_thinking = _read_conversation_thinking_steps(canonical_database_path, stored.trace_id)
        if persisted_thinking:
            steps = [*persisted_thinking, *steps]

    return {
        "trace_id": stored.trace_id, "request_id": stored.request_id, **source,
        "query": query_text, "scope": scope_obj, "started_at": stored.started_at,
        "terminal_at": stored.terminal_at, "terminal_status": projection.terminal_status,
        "terminal_outcome": stored.terminal_outcome or "incomplete", "completeness": projection.completeness,
        "duration_ms": projection.metrics.total_duration_ms,
        "providers": list(projection.metrics.providers), "models": list(projection.metrics.models),
        "configuration": configuration, "model_turns": model_turns,
        "tool_count": projection.metrics.tool_count, "retrieval_count": projection.metrics.retrieval_count,
        "usage": _extract_usage_numbers(projection.metrics.usage),
        "stage_durations_ms": dict(projection.metrics.stage_durations_ms),
        "steps": steps, "final_answer": final_answer,
        "failures": [
            {"sequence": f.sequence, "operation": f.operation, "error_code": f.failure.error_code, "origin_stage": f.failure.origin_stage, "category": f.failure.category}
            for f in projection.failures
        ],
        "event_count": len(stored.events),
    }


def summarize_trace_usage(canonical_database_path: Path, *, days: int = 7) -> dict[str, object]:
    """按天、渠道、模型与群聊汇总近期查询次数、Token 消耗与 Prompt Cache 命中率。"""

    bounded_days = max(1, min(days, 30))
    cutoff_iso = (datetime.now(TIMEZONE) - timedelta(days=bounded_days - 1)).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    conn = _open_readonly_trace_db(canonical_database_path)
    if conn is None:
        return {"days": bounded_days, "totals": {}, "by_day": [], "by_channel": [], "by_model": [], "by_group": []}
    try:
        rows = conn.execute(
            "SELECT trace_id, request_id, started_at, terminal_at, terminal_outcome "
            "FROM traces WHERE started_at >= ? ORDER BY started_at DESC LIMIT 2000",
            (cutoff_iso,),
        ).fetchall()
        items = _summarize_trace_rows(conn, rows)
    finally:
        conn.close()

    def _bucket() -> dict[str, int]:
        return {"queries": 0, "errors": 0, "input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}

    by_day: dict[str, dict[str, int]] = defaultdict(_bucket)
    by_channel: dict[str, dict[str, int]] = defaultdict(_bucket)
    by_model: dict[str, dict[str, int]] = defaultdict(_bucket)
    by_group: dict[str, dict[str, int]] = defaultdict(_bucket)
    totals = _bucket()
    durations: list[float] = []

    for item in items:
        is_err = item["terminal_outcome"] not in {"ok", "partial", "completed"}
        inp = int(item.get("input_tokens") or 0)  # type: ignore[call-overload]
        out = int(item.get("output_tokens") or 0)  # type: ignore[call-overload]
        cached = int(item.get("cached_tokens") or 0)  # type: ignore[call-overload]
        if isinstance(item.get("duration_ms"), (int, float)):
            durations.append(float(item["duration_ms"]))  # type: ignore[arg-type]
        targets = [totals, by_day[str(item["started_at"])[:10]], by_channel[str(item["channel"] or "web")], by_model[str(item.get("model") or "unknown")]]
        if item.get("group_id"):
            targets.append(by_group[str(item["group_id"])])
        for b in targets:
            b["queries"] += 1
            b["errors"] += 1 if is_err else 0
            b["input_tokens"] += inp
            b["output_tokens"] += out
            b["cached_tokens"] += cached

    return {
        "days": bounded_days,
        "totals": {
            **totals,
            "cache_hit_rate": round(totals["cached_tokens"] / totals["input_tokens"], 4) if totals["input_tokens"] > 0 else None,
            "avg_duration_ms": round(sum(durations) / len(durations), 1) if durations else None,
        },
        "by_day": [{"date": k, **v} for k, v in sorted(by_day.items(), reverse=True)],
        "by_channel": [{"channel": k, **v} for k, v in sorted(by_channel.items())],
        "by_model": [{"model": k, **v} for k, v in sorted(by_model.items(), key=lambda pair: -pair[1]["queries"])],
        "by_group": [{"group_id": k, **v} for k, v in sorted(by_group.items(), key=lambda pair: -pair[1]["queries"])],
    }


__all__ = [
    "list_traces_summary",
    "parse_trace_source",
    "project_trace_admin_detail",
    "summarize_trace_usage",
]
