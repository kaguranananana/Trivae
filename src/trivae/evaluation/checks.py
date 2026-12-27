from __future__ import annotations

from typing import Mapping

from trivae.observability.contracts import TraceProjection
from trivae.query.contracts import QueryRequest, QueryResult
from trivae.query.evidence import AnswerArtifact

from .contracts import (
    QUALITY_AXES,
    DatasetSnapshot,
    DeterministicCheck,
    EvaluationCaseBundle,
    EvaluationContractError,
    EvaluationResult,
    _is_int,
    scope_identity,
)
from .measurements import (
    agent_tool_behavior_projection,
    operational_measurements,
    query_result_snapshot,
)
from .variant import ControlledVariant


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


__all__ = [
    "agent_tool_behavior_projection",
    "build_evaluation_result",
    "operational_measurements",
    "query_result_snapshot",
    "run_deterministic_checks",
]
