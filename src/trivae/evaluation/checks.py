"""Evaluation 的确定性检查与 operational projection。"""

from __future__ import annotations

import re
from typing import Mapping, TypeGuard

from trivae.observability.contracts import TraceProjection
from trivae.query.contracts import QueryRequest, QueryResult
from trivae.query.evidence import AnswerArtifact, MessageSource, StructuredSource

from .contracts import (
    MAX_EVALUATION_ITEMS,
    MAX_EVALUATION_TEXT_CHARS,
    DatasetSnapshot,
    DeterministicCheck,
    EvaluationCaseBundle,
    EvaluationContractError,
    EvaluationResult,
    scope_identity,
)
from .quality import QUALITY_AXES
from .variant import ControlledVariant

_INDEX_SUBSCRIPT = re.compile(r"\[\d+\]")
_RETRIEVAL_STRATEGY_BY_TOOL = {
    "lexical_search": "lexical",
    "search_messages": "lexical",
    "semantic_search": "semantic",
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


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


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
    """分层落盘每次 retrieval call 的 direct hits 与 context expansion IDs。"""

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


def query_result_snapshot(result: QueryResult | None) -> dict[str, object] | None:
    """只保存 QueryResult 的 bounded identity/状态，不把完整 Answer/Trace 复制进 Evaluation DB。"""

    if result is None:
        return None
    plan, rt, err, artifact = result.plan, result.runtime_result, result.runtime_result.error, _artifact_of(result)
    rd = result.route_decision
    return {
        "termination": result.termination,
        "execution_status": result.execution_status,
        "is_successful": result.is_successful,
        "finalization_status": result.finalization_status if rt.termination == "completed" else "skipped",
        "route": rd.route,
        "route_source": rd.source,
        "route_confidence": rd.confidence,
        "route_provider": rd.provider,
        "route_model": rd.model,
        "route_provider_error_type": rd.provider_error_type,
        "router_primary_latency_ms": rd.primary_latency_ms,
        "route_degraded": rd.degraded,
        "route_degradation_code": rd.degradation_code,
        "plan": None if plan is None else {
            "version": plan.version, "title": plan.title, "intent": plan.intent,
            "step_count": len(plan.steps), "criterion_count": len(plan.success_criteria),
        },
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
        "evidence_sources": _evidence_sources_projection(artifact),
        "content_blocks": [] if artifact is None else [
            {"block_id": b.block_id, "text": b.text[:_MAX_BLOCK_TEXT_CHARS]} for b in artifact.content_blocks[:_MAX_RECORDED_BLOCKS]
        ],
        "citation_bindings": [] if artifact is None else [
            {"content_block_id": b.content_block_id, "evidence_ids": list(b.evidence_ids)} for b in artifact.citation_bindings[:_MAX_RECORDED_BLOCKS]
        ],
    }


def agent_tool_behavior_projection(result: QueryResult | None) -> dict[str, object]:
    """保存 Agent Tool Selection 的公开行为事实，不替模型行为下质量结论。"""

    calls = () if result is None else result.runtime_result.tool_calls
    names = [call.name for call in calls]
    return {
        "first_selected_tool": None if not names else names[0],
        "tool_sequence": names,
        "retrieval_tool_sequence": [n for n in names if n in {"lexical_search", "semantic_search", "search_messages"}],
        "context_tool_sequence": [n for n in names if n == "get_message_context"],
        "member_tool_sequence": [n for n in names if n == "find_members"],
        "schema_tool_sequence": [n for n in names if n == "get_schema"],
        "sql_tool_sequence": [n for n in names if n == "execute_sql"],
        "tool_call_count": len(calls),
        "tool_rounds": 0 if result is None else result.runtime_result.tool_rounds,
        "tool_errors": [
            {"name": call.name, "status": call.status, "error_code": call.error_code}
            for call in calls
            if call.status in {"error", "failed"} or call.error_code is not None
        ],
    }


def operational_measurements(result: QueryResult | None, trace: TraceProjection | None) -> dict[str, object]:
    """从 Runtime/Trace 派生运行事实，保持与回答质量分轴。"""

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
        "tool_result_facts": tool_result_facts,
        "tool_result_budget": _tool_result_budget_measurements(result, trace),
        "agent_tool_behavior": agent_tool_behavior_projection(result),
        "planner": _planner_measurements(trace),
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


def _planner_measurements(trace: TraceProjection | None) -> dict[str, object]:
    if trace is None:
        return {"called": None, "status": "trace_unavailable"}
    if not any(item.operation == "planner.started" for item in trace.timeline):
        return {"called": False, "status": "not_called"}
    terminal = next((item for item in trace.timeline if item.operation in {"planner.completed", "planner.failed"}), None)
    if terminal is None:
        return {"called": True, "status": "missing_terminal"}
    payload = terminal.payload
    steps = payload.get("steps")
    suggested_tools: list[str] = []
    if isinstance(steps, (tuple, list)):
        for step in steps[:MAX_EVALUATION_ITEMS]:
            if isinstance(step, Mapping) and isinstance(step.get("suggested_tools"), (tuple, list)):
                for tool in step["suggested_tools"]:
                    if isinstance(tool, str) and tool not in suggested_tools:
                        suggested_tools.append(tool)
    usage = payload.get("usage")
    completed = terminal.operation == "planner.completed"
    return {
        "called": True,
        "status": "completed" if completed else "failed",
        "latency_ms": terminal.duration_ms,
        "provider": payload.get("provider"),
        "model": payload.get("model"),
        "usage": dict(usage) if isinstance(usage, Mapping) else None,
        "step_count": payload.get("step_count") if completed else None,
        "suggested_tools": suggested_tools[:MAX_EVALUATION_ITEMS],
        "failure_category": payload.get("failure_category"),
        "failure_detail_code": payload.get("failure_detail_code"),
    }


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
        if category is None:
            continue
        raw_name = item.payload.get("tool_name")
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


def _check(name: str, status: str, severity: str, message: str, *references: str) -> DeterministicCheck:
    return DeterministicCheck(
        name=name,
        status=status,  # type: ignore[arg-type]
        severity=severity,  # type: ignore[arg-type]
        message=message,
        evidence_references=tuple(references),
    )


def run_deterministic_checks(
    *,
    case: EvaluationCaseBundle,
    snapshot: DatasetSnapshot | None,
    variant: ControlledVariant,
    request: QueryRequest,
    result: QueryResult | None,
    trace: TraceProjection | None,
) -> tuple[DeterministicCheck, ...]:
    """对单次 Run 做 contract checks；不做自然语言质量判断。"""

    checks: list[DeterministicCheck] = []

    def add(name: str, status: str, severity: str, message: str, *refs: str) -> None:
        checks.append(_check(name, status, severity, message, *refs))

    add("case_identity", "passed", "hard", f"resolved Case {case.identity}")
    if snapshot is None:
        add("snapshot_identity", "failed", "hard", "Dataset Snapshot could not be resolved")
    elif snapshot.status != "available":
        add("snapshot_identity", "failed", "hard", f"Snapshot status is {snapshot.status}")
    elif snapshot.snapshot_id != case.dataset_snapshot.snapshot_id:
        add("snapshot_identity", "failed", "hard", "resolved Snapshot does not match Case Snapshot", case.dataset_snapshot.snapshot_id, snapshot.snapshot_id)
    else:
        add("snapshot_identity", "passed", "hard", "Case and resolved Snapshot identities match")

    try:
        add("variant_identity", "passed", "hard", f"resolved Variant {variant.identity}")
    except EvaluationContractError as exc:
        add("variant_identity", "failed", "hard", str(exc))

    scope_ok = scope_identity(case.data_access_scope) == scope_identity(request.scope)
    add("data_access_scope", "passed" if scope_ok else "failed", "hard", "QueryRequest preserves Case Data Access Scope" if scope_ok else "QueryRequest scope differs from Case scope")

    if result is None:
        add("query_terminal_state", "failed", "hard", "Query raised before a QueryResult was returned")
    else:
        add("query_terminal_state", "passed", "hard", f"Query returned terminal state {result.termination}")

    if result is not None and result.finalization_error is not None:
        code = result.finalization_error.code
        add("answer_artifact_contract", "failed", "hard", "Answer Artifact was rejected by production Finalizer")
        add("finalization_state", "failed", "hard", f"Production Finalizer failed with {code}")
        add("citation_provenance", "failed", "hard", f"Citation/provenance validation failed with {code}")
    elif result is None or not result.is_successful:
        add("answer_artifact_contract", "not_applicable", "hard", "Query did not produce a successful Answer Artifact")
        add("finalization_state", "not_applicable", "hard", "Finalization was not successful")
        add("citation_provenance", "not_applicable", "hard", "No successful citation finalization to validate")
    else:
        has_artifact = isinstance(result.answer_artifact, AnswerArtifact)
        add("answer_artifact_contract", "passed" if has_artifact else "failed", "hard", "Answer Artifact passed the production contract" if has_artifact else "Successful QueryResult has no Answer Artifact")
        if result.finalization_status == "degraded":
            add("finalization_state", "degraded", "diagnostic", "Production Finalizer delivered a degraded Artifact")
            add("citation_provenance", "degraded", "diagnostic", "Citation provenance was partially dropped or normalized")
        else:
            add("finalization_state", "passed", "hard", "Production Finalizer completed")
            add("citation_provenance", "passed", "hard", "Production citation/provenance validation completed")

    if trace is None:
        add("trace_exists", "failed", "hard", "Trace reference could not be read")
    else:
        add("trace_exists", "passed", "hard", f"Trace {trace.trace_id} is readable")
        complete = trace.completeness == "complete"
        add("trace_completeness", "passed" if complete else "failed", "diagnostic", "Trace projection is complete" if complete else f"Trace completeness is {trace.completeness}; quality is not inferred from this fact")

    if trace is None or result is None:
        add("trace_terminal_consistency", "unknown", "hard", "Trace/result terminal consistency cannot be checked")
    else:
        expected = "completed" if result.is_successful else "aborted" if result.termination == "aborted" else "failed"
        matched = trace.terminal_status == expected
        add("trace_terminal_consistency", "passed" if matched else "failed", "hard", f"Trace terminal matches {expected}" if matched else f"Trace terminal {trace.terminal_status} does not match QueryResult {expected}")

    forced_route = request.execution_override.forced_route
    if trace is None:
        add("execution_override", "unknown", "hard", "Trace is unavailable for override validation")
    elif forced_route is None:
        ops = {item.operation for item in trace.timeline}
        ok = "router.started" in ops and "router.bypassed" not in ops
        add("execution_override", "passed" if ok else "failed", "hard", "Normal execution retained Router decision" if ok else "Normal execution did not retain Router evidence")
    else:
        override_decision = any(
            item.operation == "router.decision"
            and item.payload.get("source") == "evaluation_override"
            and isinstance(ov := item.payload.get("execution_override"), Mapping)
            and ov.get("forced_route") == forced_route
            for item in trace.timeline
        )
        bypassed = any(item.operation == "router.bypassed" and item.payload.get("route") == forced_route for item in trace.timeline)
        ok = override_decision and bypassed
        add("execution_override", "passed" if ok else "failed", "hard", f"Forced route {forced_route} is explicit in Trace" if ok else f"Forced route {forced_route} is not explicit in Trace")

    ctx_limit = request.execution_override.context_window_limit
    if ctx_limit is None:
        add("context_expansion_override", "not_applicable", "hard", "No context window override requested")
    elif trace is None:
        add("context_expansion_override", "unknown", "hard", "Trace is unavailable for context window override validation")
    else:
        checked_calls, violations = 0, []
        for item in trace.timeline:
            if item.operation != "retrieval.search.completed" or not isinstance(qp := item.payload.get("query"), Mapping):
                continue
            checked_calls += 1
            before, after = qp.get("context_before"), qp.get("context_after")
            if not _is_int(before) or not _is_int(after) or before > ctx_limit or after > ctx_limit:
                violations.append(f"{item.operation_id}:context={before!r}/{after!r}")
        if violations:
            add("context_expansion_override", "failed", "hard", f"Executed retrieval context window exceeds override limit {ctx_limit}: {violations[:3]!r}")
        else:
            add("context_expansion_override", "passed", "hard", f"All {checked_calls} executed retrieval calls respect context window limit {ctx_limit}")

    if result is None:
        add("limitation_preservation", "unknown", "diagnostic", "No RuntimeResult is available")
    else:
        runtime_limitations = {lim for rec in result.runtime_result.tool_results for lim in rec.limitations}
        if not runtime_limitations:
            add("limitation_preservation", "not_applicable", "diagnostic", "Run has no Tool limitations")
        elif trace is None:
            add("limitation_preservation", "failed", "diagnostic", "Tool limitations exist but Trace is unavailable")
        else:
            trace_limitations = {lim for item in trace.timeline for lim in item.limitations}
            for item in trace.timeline:
                if item.payload.get("partial") is True:
                    trace_limitations.update(("retrieval_partial", "tool_result_partial"))
                if item.payload.get("truncated") is True:
                    trace_limitations.add("retrieval_truncated")
            missing = sorted(runtime_limitations - trace_limitations)
            add("limitation_preservation", "failed" if missing else "passed", "diagnostic", f"Trace lost limitations: {missing!r}" if missing else "Tool limitations remain visible in Trace")

    replay_ok = bool(request.request_id and (result is None or result.trace_id))
    add("replay_identity", "passed" if replay_ok else "failed", "hard", "Query request and Trace identity are available" if replay_ok else "Required replay identity is missing")
    return tuple(checks)


def build_evaluation_result(
    *,
    run_id: str,
    checks: tuple[DeterministicCheck, ...],
    result: QueryResult | None,
    trace: TraceProjection | None,
) -> EvaluationResult:
    """把单次 Run 转成不含总分的 Result 投影。"""

    hard_failed = any(item.severity == "hard" and item.status == "failed" for item in checks)
    status = "failed" if result is None or not result.is_successful or hard_failed else "not_reviewed"
    return EvaluationResult(
        result_id=f"result:{run_id}",
        run_id=run_id,
        status=status,  # type: ignore[arg-type]
        quality_axes={axis: {"label": "not_reviewed"} for axis in QUALITY_AXES},
        diagnosability={
            "trace_available": trace is not None,
            "trace_completeness": None if trace is None else trace.completeness,
            "trace_completeness_check_failed": any(item.name == "trace_completeness" and item.status == "failed" for item in checks),
        },
        operational_measurements=operational_measurements(result, trace),
    )
