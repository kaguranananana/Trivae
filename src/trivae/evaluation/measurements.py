from __future__ import annotations

import re
from itertools import batched
from typing import Mapping

from trivae.observability.contracts import TraceProjection
from trivae.query.contracts import QueryResult
from trivae.query.evidence import AnswerArtifact, MessageSource, StructuredSource

from .contracts import MAX_EVALUATION_ITEMS, MAX_EVALUATION_TEXT_CHARS, _is_int

_INDEX_SUBSCRIPT = re.compile(r"\[\d+\]")
_RETRIEVAL_STRATEGY_BY_TOOL = {
    "lexical_search": "lexical",
    "search_messages": "lexical",
    "semantic_search": "semantic",
    "hybrid_search": "hybrid",
    "get_recent_messages": "recent",
    "get_message_context": "context",
}
_TOOL_RESULT_OPERATION_CATEGORIES = (
    ("retrieval.search.", "retrieval"),
    ("context.expansion.", "context"),
    ("member.lookup.", "member"),
    ("schema.inspect.", "schema"),
    ("sql.execute.", "sql"),
)
_TOOL_FACT_FIELDS = (
    "returned_messages", "returned_rows", "returned_candidates", "returned_tables",
    "candidate_count", "partial", "truncated", "coverage", "scope_enforcement",
    "result_bound", "sql_rewritten", "error_code",
)
_MAX_RECORDED_DIRECT_HITS = 50
_MAX_RECORDED_EXPANDED_IDS = 50
_MAX_RECORDED_RETRIEVAL_CALLS = 8
_MAX_RECORDED_EVIDENCE_SOURCES = 50
_MAX_RECORDED_EVIDENCE_MESSAGE_IDS = 20
_NO_RESULT_BLOCK_ID = "answer"
_MAX_RECORDED_BLOCKS = 20
_MAX_BLOCK_TEXT_CHARS = 2000


def _normalize_limitation_name(name: str) -> str:
    return _INDEX_SUBSCRIPT.sub("[]", name)[:MAX_EVALUATION_TEXT_CHARS]


def _artifact_of(result: QueryResult | None) -> AnswerArtifact | None:
    return result.answer_artifact if result is not None and isinstance(result.answer_artifact, AnswerArtifact) else None


def _answer_form(artifact: AnswerArtifact | None) -> str | None:
    if artifact is None:
        return None
    if len(artifact.content_blocks) == 1 and artifact.content_blocks[0].block_id == "insufficient-evidence":
        return "insufficient_evidence"
    if (
        len(artifact.content_blocks) == 1
        and artifact.content_blocks[0].block_id == _NO_RESULT_BLOCK_ID
        and not artifact.evidence_items
        and not artifact.citation_bindings
    ):
        return "no_result_signature"
    return "claims"


def _retrieval_calls_projection(result: QueryResult | None) -> dict[str, object]:
    if result is None:
        return {"calls": [], "total": 0, "omitted": 0}
    calls: list[dict[str, object]] = []
    omitted_calls = 0
    for record in result.runtime_result.tool_results:
        strategy = _RETRIEVAL_STRATEGY_BY_TOOL.get(record.tool_name)
        if strategy is None:
            continue
        if len(calls) >= _MAX_RECORDED_RETRIEVAL_CALLS:
            omitted_calls += 1
            continue
        direct_hits: list[dict[str, object]] = []
        expanded_ids: list[str] = []
        direct_count = expanded_count = 0
        for item in record.message_items:
            if item.is_hit:
                direct_count += 1
                if direct_count <= _MAX_RECORDED_DIRECT_HITS:
                    direct_hits.append({"rank": direct_count, "internal_message_id": item.message.internal_message_id})
            else:
                expanded_count += 1
                if len(expanded_ids) < _MAX_RECORDED_EXPANDED_IDS:
                    expanded_ids.append(item.message.internal_message_id)
        calls.append({
            "tool_call_id": record.tool_call_id,
            "tool_name": record.tool_name,
            "strategy": strategy,
            "status": record.status,
            "coverage_status": next((lim.removeprefix("coverage:") for lim in record.limitations if lim.startswith("coverage:")), None),
            "partial": any(lim in ("retrieval_partial", "tool_result_partial") for lim in record.limitations),
            "truncated": "retrieval_truncated" in record.limitations,
            "direct_hit_count": direct_count,
            "direct_hits": direct_hits,
            "omitted_direct_ids": max(0, direct_count - _MAX_RECORDED_DIRECT_HITS),
            "expanded_count": expanded_count,
            "expanded_ids": expanded_ids,
            "omitted_expanded_ids": max(0, expanded_count - _MAX_RECORDED_EXPANDED_IDS),
        })
    return {"calls": calls, "total": len(calls) + omitted_calls, "omitted": omitted_calls}


def _evidence_sources_projection(artifact: AnswerArtifact | None) -> dict[str, object]:
    if artifact is None:
        return {"sources": [], "total": 0, "omitted": 0}
    sources: list[dict[str, object]] = []
    omitted_sources = 0
    for evidence in artifact.evidence_items:
        if len(sources) >= _MAX_RECORDED_EVIDENCE_SOURCES:
            omitted_sources += 1
            continue
        message_ids: list[str] = []
        locator_kinds: list[str] = []
        for evidence_source in evidence.sources:
            ref = evidence_source.reference
            if isinstance(ref, MessageSource) and len(message_ids) < _MAX_RECORDED_EVIDENCE_MESSAGE_IDS:
                message_ids.append(ref.internal_message_id)
            elif isinstance(ref, StructuredSource) and len(locator_kinds) < _MAX_RECORDED_EVIDENCE_MESSAGE_IDS:
                locator_kinds.append(ref.locator_kind)
        sources.append({
            "evidence_id": evidence.evidence_id,
            "sufficiency": evidence.sufficiency,
            "message_ids": message_ids,
            "structured_locator_kinds": locator_kinds,
        })
    return {"sources": sources, "total": len(sources) + omitted_sources, "omitted": omitted_sources}


def _message_inventory(result: QueryResult, artifact: AnswerArtifact | None) -> dict[str, object]:
    returned: set[str] = set()
    direct: set[str] = set()
    visible: set[str] = set()
    full: set[str] = set()
    unknown: set[str] = set()
    cited: set[str] = set()
    for record in result.runtime_result.tool_results:
        for item in record.message_items:
            mid = item.message.internal_message_id
            returned.add(mid)
            if item.is_hit:
                direct.add(mid)
            if record.projected_message_handles is None:
                unknown.add(mid)
        if record.projected_message_handles is not None:
            for handle, item in record.model_messages():
                visible.add(item.message.internal_message_id)
                if handle in record.full_message_handles:
                    full.add(item.message.internal_message_id)
    if artifact is not None:
        bound = {eid for binding in artifact.citation_bindings for eid in binding.evidence_ids}
        cited = {
            source.reference.internal_message_id
            for evidence in artifact.evidence_items if evidence.evidence_id in bound
            for source in evidence.sources if isinstance(source.reference, MessageSource)
        }
    stages = {
        "direct": direct, "returned": returned, "visible": visible, "full": full,
        "unknown_visibility": unknown - visible, "cited": cited,
    }
    return {
        key: [list(page) for page in batched(sorted(ids), MAX_EVALUATION_ITEMS)]
        if len(ids) <= MAX_EVALUATION_ITEMS ** 2 else None
        for key, ids in stages.items()
    }


def query_result_snapshot(result: QueryResult | None) -> dict[str, object] | None:
    if result is None:
        return None
    rt, err, artifact = result.runtime_result, result.runtime_result.error, _artifact_of(result)
    return {
        "termination": result.termination,
        "execution_status": result.execution_status,
        "is_successful": result.is_successful,
        "finalization_status": result.finalization_status if rt.termination == "completed" else "skipped",
        "runtime": {
            "provider": rt.provider,
            "model": rt.model,
            "termination": rt.termination,
            "tool_count": rt.tool_count,
            "tool_rounds": rt.tool_rounds,
            "tool_behavior": agent_tool_behavior_projection(result),
            "usage": None if rt.usage is None else dict(rt.usage),
            "run_id": rt.run_id,
            "error": None if err is None else {
                "code": err.code, "stage": err.stage, "category": err.category,
                "diagnostic_type": err.diagnostic_type, "exception_type": err.exception_type, "message": err.message,
            },
        },
        "finalization_error": None if result.finalization_error is None else {
            "code": result.finalization_error.code, "path": result.finalization_error.path,
        },
        "answer_form": _answer_form(artifact),
        "answer_text": None if result.answer_artifact is None else result.answer_artifact.answer_text[:MAX_EVALUATION_TEXT_CHARS],
        "retrieval_coverage": None if artifact is None else artifact.retrieval_coverage,
        "finalization_diagnostics": None if result.finalization_diagnostics is None else result.finalization_diagnostics.to_dict(),
        "answer_artifact_present": artifact is not None,
        "conversation_id": result.conversation_id,
        "trace_id": result.trace_id,
        "diagnostic_codes": [diagnostic.code for diagnostic in result.diagnostics],
        "retrieval_calls": _retrieval_calls_projection(result),
        "message_inventory": _message_inventory(result, artifact),
        "answer_continuation": [] if artifact is None else [
            artifact.answer_text[i:i + MAX_EVALUATION_TEXT_CHARS]
            for i in range(MAX_EVALUATION_TEXT_CHARS, len(artifact.answer_text), MAX_EVALUATION_TEXT_CHARS)
        ],
        "evidence_sources": _evidence_sources_projection(artifact),
        "content_blocks": [] if artifact is None else [
            {"block_id": b.block_id, "text": b.text[:_MAX_BLOCK_TEXT_CHARS]} for b in artifact.content_blocks[:_MAX_RECORDED_BLOCKS]
        ],
        "citation_bindings": [] if artifact is None else [
            {"content_block_id": b.content_block_id, "evidence_ids": list(b.evidence_ids)} for b in artifact.citation_bindings[:_MAX_RECORDED_BLOCKS]
        ],
    }


def agent_tool_behavior_projection(result: QueryResult | None) -> dict[str, object]:
    calls = () if result is None else result.runtime_result.tool_calls
    names = [call.name for call in calls]
    return {
        "first_selected_tool": None if not names else names[0],
        "tool_sequence": names,
        "retrieval_tool_sequence": [n for n in names if n in {"lexical_search", "semantic_search", "hybrid_search", "search_messages"}],
        "context_tool_sequence": [n for n in names if n == "get_message_context"],
        "member_tool_sequence": [n for n in names if n == "find_members"],
        "schema_tool_sequence": [n for n in names if n == "get_schema"],
        "sql_tool_sequence": [n for n in names if n == "execute_sql"],
        "sandbox_tool_sequence": [n for n in names if n == "run_python_analysis"],
        "web_tool_sequence": [n for n in names if n in {"web_search", "web_fetch"}],
        "tool_call_count": len(calls),
        "tool_rounds": 0 if result is None else result.runtime_result.tool_rounds,
        "tool_errors": [
            {"name": call.name, "status": call.status, "error_code": call.error_code}
            for call in calls
            if call.status in {"error", "failed"} or call.error_code is not None
        ],
    }


def operational_measurements(result: QueryResult | None, trace: TraceProjection | None) -> dict[str, object]:
    tool_result_facts = () if trace is None else _tool_result_facts(trace)
    measurements: dict[str, object] = {
        "termination": None if result is None else result.termination,
        "tool_calls": None if result is None else result.runtime_result.tool_count,
        "tool_rounds": None if result is None else result.runtime_result.tool_rounds,
        "provider": None if result is None else result.runtime_result.provider,
        "model": None if result is None else result.runtime_result.model,
        "usage": None if result is None or result.runtime_result.usage is None else dict(result.runtime_result.usage),
        "trace_completeness": None if trace is None else trace.completeness,
        "retrieval_count": None if trace is None else trace.metrics.retrieval_count,
        "latency_ms": None if trace is None else trace.metrics.total_duration_ms,
        "trace_limitations": (),
        "coverage_statuses": (),
        "scope_enforcement": (),
        "structured_sql": None if trace is None else _structured_sql_measurements(trace),
        "sandbox": None if trace is None else _sandbox_measurements(trace),
        "tool_result_facts": tool_result_facts,
        "tool_result_budget": _tool_result_budget_measurements(result, trace),
        "agent_tool_behavior": agent_tool_behavior_projection(result),
    }
    if trace is not None:
        limitations: list[str] = []
        coverage_statuses: list[str] = []
        for item in trace.timeline:
            if item.operation == "runtime.configuration" and item.phase == "completed":
                measurements["model_configuration"] = dict(item.payload)
            if result is None and item.operation == "query.failed" and item.phase == "failed":
                for name in ("provider", "model", "error_code", "error_message"):
                    if isinstance(item.payload.get(name), str):
                        measurements[name] = item.payload[name]
                for name in ("completion_request", "provider_observation"):
                    if isinstance(obs := item.payload.get(name), Mapping):
                        measurements[name] = dict(obs)
            limitations.extend(item.limitations)
            coverage = item.payload.get("coverage")
            if isinstance(coverage, Mapping) and isinstance(coverage.get("status"), str):
                coverage_statuses.append(str(coverage["status"]))
            for flag in ("truncated", "partial"):
                if item.payload.get(flag) is True:
                    limitations.append(flag)
        ordered = tuple(sorted({_normalize_limitation_name(name) for name in limitations}))
        measurements["trace_limitations"] = ordered[:MAX_EVALUATION_ITEMS]
        measurements["trace_limitations_omitted"] = max(0, len(ordered) - MAX_EVALUATION_ITEMS)
        measurements["coverage_statuses"] = tuple(sorted(set(coverage_statuses)))
        measurements["scope_enforcement"] = tuple(
            sorted({val for fact in tool_result_facts for val in (fact.get("scope_enforcement"),) if isinstance(val, str)})
        )
    measurements.update(_finalization_measurements(result, trace))
    return measurements


def _tool_result_facts(trace: TraceProjection) -> tuple[dict[str, object], ...]:
    tool_names = {
        item.operation_id: name
        for item in trace.timeline
        if item.operation in {"tool.call.started", "tool.call.completed", "tool.call.failed"}
        for name in (item.payload.get("tool_name"),)
        if isinstance(name, str) and name
    }
    facts: list[dict[str, object]] = []
    for item in trace.timeline:
        if item.phase not in {"completed", "failed", "skipped"}:
            continue
        category = next((cat for prefix, cat in _TOOL_RESULT_OPERATION_CATEGORIES if item.operation.startswith(prefix)), None)
        raw_name = item.payload.get("tool_name")
        if category is None and item.operation in {"tool.call.completed", "tool.call.failed"} and raw_name == "run_python_analysis":
            category = "sandbox"
        if category is None:
            continue
        tool_name = raw_name if isinstance(raw_name, str) and raw_name else tool_names.get(item.parent_operation_id or "")
        if tool_name is None:
            continue
        fact: dict[str, object] = {
            "tool_name": tool_name,
            "category": category,
            "operation": item.operation,
            "status": item.outcome if item.outcome is not None else ("error" if item.phase != "completed" else "ok"),
        }
        for name in _TOOL_FACT_FIELDS:
            if (val := item.payload.get(name)) is not None:
                fact[name] = val
        if category == "sandbox":
            for name in ("execution_mode", "slice_cache_hit", "slice_truncated", "exported_messages", "total_matching_messages"):
                if (val := item.payload.get(name)) is not None:
                    fact[name] = val
        facts.append(fact)
    return tuple(facts)


def _tool_result_budget_measurements(
    result: QueryResult | None, trace: TraceProjection | None
) -> tuple[dict[str, object], ...]:
    if result is not None:
        from_result = tuple(call.tool_result_budget.to_dict() for call in result.runtime_result.tool_calls if call.tool_result_budget is not None)
        if from_result:
            return from_result
    if trace is None:
        return ()
    return tuple(
        dict(snap)
        for item in trace.timeline
        if item.operation == "runtime.tool.completed"
        for snap in (item.payload.get("tool_result_budget"),)
        if isinstance(snap, Mapping)
    )


def _finalization_measurements(result: QueryResult | None, trace: TraceProjection | None) -> dict[str, object]:
    evidence_count: int | None = None
    citation_count: int | None = None
    citation_state = finalization_state = finalization_status = "not_available"
    user_answer_preserved: bool | None = None
    counts = {"dropped_field_count": 0, "dropped_citation_count": 0, "normalization_count": 0, "validated_citation_count": 0}
    if trace is not None:
        for item in trace.timeline:
            op, payload = item.operation, item.payload
            if op == "evidence.prepare.completed":
                if _is_int(v := payload.get("evidence_count")):
                    evidence_count = v
                if isinstance(s := payload.get("finalization_status"), str):
                    finalization_status = s
            elif op == "citation.validation.completed":
                if _is_int(v := payload.get("binding_count")):
                    citation_count = v
                if isinstance(s := payload.get("finalization_status"), str):
                    finalization_status = s
                if _is_int(v := payload.get("validated_citation_count")):
                    counts["validated_citation_count"] = v
                citation_state = "degraded" if payload.get("finalization_status") == "degraded" or payload.get("unresolved_count") not in (0, None) else "passed"
            elif op == "citation.validation.failed":
                citation_state = "failed"
            elif op == "answer.finalization.completed":
                raw_status = payload.get("finalization_status", "valid")
                finalization_status = raw_status if isinstance(raw_status, str) else "valid"
                finalization_state = "completed"
                if isinstance(p := payload.get("user_answer_preserved"), bool):
                    user_answer_preserved = p
                for name in counts:
                    if _is_int(v := payload.get(name)):
                        counts[name] = v
            elif op in ("answer.finalization.failed", "answer.finalization.skipped"):
                finalization_state = finalization_status = op.rsplit(".", 1)[1]

    if (artifact := _artifact_of(result)) is not None:
        evidence_count = len(artifact.evidence_items) if evidence_count is None else evidence_count
        citation_count = len(artifact.citation_bindings) if citation_count is None else citation_count
    if result is not None:
        if result.finalization_error is not None:
            citation_state = finalization_state = finalization_status = "failed"
        elif result.is_successful:
            finalization_status = result.finalization_status
            finalization_state = "completed"
            citation_state = "degraded" if result.is_degraded else "passed"
            if (diag := result.finalization_diagnostics) is not None:
                user_answer_preserved = diag.user_answer_preserved
                for name in counts:
                    counts[name] = getattr(diag, name)
    return {
        "evidence_count": evidence_count,
        "citation_count": citation_count,
        "citation_state": citation_state,
        "finalization_state": finalization_state,
        "finalization_status": finalization_status,
        "user_answer_preserved": user_answer_preserved,
        **counts,
    }


def _structured_sql_measurements(trace: TraceProjection) -> dict[str, object]:
    schema_events = tuple(i for i in trace.timeline if i.operation == "schema.inspect.completed" and i.phase == "completed")
    sql_events = tuple(i for i in trace.timeline if i.operation == "sql.execute.completed" and i.phase == "completed")
    sql_failures = tuple(i for i in trace.timeline if i.operation == "sql.execute.failed" and i.phase == "failed")
    return {
        "schema_calls": len(schema_events),
        "schema_returned_tables": tuple(v for i in schema_events if _is_int(v := i.payload.get("returned_tables"))),
        "sql_calls": len(sql_events),
        "sql_returned_rows": tuple(v for i in sql_events if _is_int(v := i.payload.get("returned_rows"))),
        "sql_truncated": tuple(i.payload.get("truncated") is True for i in sql_events),
        "sql_scope_enforcement": tuple(v for i in sql_events if isinstance(v := i.payload.get("scope_enforcement"), str)),
        "sql_errors": tuple(v for i in sql_failures if isinstance(v := i.payload.get("error_code"), str)),
    }


def _sandbox_measurements(trace: TraceProjection) -> dict[str, object] | None:
    completed = tuple(
        i for i in trace.timeline
        if i.operation == "tool.call.completed" and i.payload.get("tool_name") == "run_python_analysis"
    )
    failed = tuple(
        i for i in trace.timeline
        if i.operation == "tool.call.failed" and i.payload.get("tool_name") == "run_python_analysis"
    )
    if not completed and not failed:
        return None
    return {
        "calls": len(completed) + len(failed),
        "completed": len(completed),
        "failed": len(failed),
        "execution_modes": tuple(
            v for i in completed if isinstance(v := i.payload.get("execution_mode"), str)
        ),
        "slice_cache_hits": sum(1 for i in completed if i.payload.get("slice_cache_hit") is True),
        "slice_truncated_calls": sum(1 for i in completed if i.payload.get("slice_truncated") is True),
        "errors": tuple(v for i in failed if isinstance(v := i.payload.get("error_code"), str)),
    }
