"""Audit private reference packets and summarize reviews without promoting provisional truth."""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from .contracts import (
    DatasetSnapshot,
    EvaluationCaseBundle,
    EvaluationContractError,
    EvaluationReview,
    EvaluationRun,
    EvaluationSuite,
)
from .frozen_data import _metadata
from .reporting import run_report

CAPABILITY_AXES = (
    "task_completion", "factual_correctness", "evidence_recall",
    "citation_faithfulness", "unsupported_claims",
)


def reference_confirmed(case: EvaluationCaseBundle) -> bool:
    """Only confirmed critical findings and their sources are needed for formal review."""
    required = [finding for finding in case.reference_findings if finding.critical]
    return bool(
        "review:confirmed" in case.suite_tags
        and required
        and all(
            finding.provenance.adjudicated and finding.reference_evidence
            and all(evidence.provenance.adjudicated for evidence in finding.reference_evidence)
            for finding in required
        )
    )


def audit_evidence(
    *, suite: EvaluationSuite, cases: Mapping[str, EvaluationCaseBundle], packet: Mapping[str, Any],
    freeze: Mapping[str, Any], database: Path,
) -> dict[str, Any]:
    """Check source identity, time, scope and exact text; do not judge semantic entailment."""
    snapshot = DatasetSnapshot.from_database(database)
    if (not isinstance(freeze.get("freeze_id"), str) or packet.get("snapshot_id") != snapshot.snapshot_id
            or packet.get("freeze_id") != freeze.get("freeze_id")
            or not isinstance(freeze.get("snapshot"), Mapping)):
        raise EvaluationContractError("evidence packet snapshot differs from database")
    frozen = DatasetSnapshot.from_dict(freeze["snapshot"])
    if (frozen.snapshot_id != snapshot.snapshot_id or
            frozen.deterministic_fingerprint != snapshot.deterministic_fingerprint):
        raise EvaluationContractError("freeze snapshot differs from database")
    semantic_name = freeze.get("semantic_file")
    semantic = database.parent / semantic_name if isinstance(semantic_name, str) else None
    if _metadata(database, semantic) != freeze.get("index_state"):
        raise EvaluationContractError("frozen data or index revision differs from database")
    entries = packet.get("cases")
    if not isinstance(entries, list):
        raise EvaluationContractError("evidence packet requires cases")
    indexed: dict[str, Mapping[str, Any]] = {}
    for entry in entries:
        identity = entry.get("case_id")
        if not isinstance(identity, str) or identity in indexed:
            raise EvaluationContractError("evidence packet has invalid or duplicate case")
        indexed[identity] = entry
    details = []
    con = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        for ref in suite.case_references:
            case = cases.get(ref.identity)
            if case is None or case.identity != ref.identity:
                raise EvaluationContractError("suite case is missing")
            if (case.dataset_snapshot.snapshot_id != snapshot.snapshot_id or
                    case.dataset_snapshot.deterministic_fingerprint != snapshot.deterministic_fingerprint):
                raise EvaluationContractError(f"case {case.case_id} snapshot differs from database")
            entry = indexed.get(case.case_id)
            if entry is None or entry.get("case_version") != case.version or not isinstance(entry.get("evidence"), list):
                raise EvaluationContractError(f"case {case.case_id} evidence packet is missing")
            records = entry["evidence"]
            by_id = {record["internal_message_id"]: record for record in records}
            if len(by_id) != len(records):
                raise EvaluationContractError(f"case {case.case_id} has duplicate packet evidence")
            referenced: set[str] = set()
            for finding in case.reference_findings:
                for evidence in finding.reference_evidence:
                    message_id = evidence.locator.get("internal_message_id")
                    if evidence.source_type != "message" or not isinstance(message_id, str):
                        raise EvaluationContractError(f"case {case.case_id} requires message evidence")
                    referenced.add(message_id)
            if referenced != set(by_id):
                raise EvaluationContractError(f"case {case.case_id} packet and reference IDs differ")
            for message_id, record in by_id.items():
                row = con.execute(
                    "SELECT session_id,timestamp,sender_user_id,content_text FROM messages WHERE internal_message_id=?",
                    (message_id,),
                ).fetchone()
                if row is None:
                    forwarded = con.execute(
                        "SELECT session_id,timestamp,sender_user_id,content_text,root_message_id,parent_message_id,path,original_timestamp "
                        "FROM forwarded_messages WHERE internal_message_id=?",
                        (message_id,),
                    ).fetchone()
                    if forwarded is not None:
                        if forwarded[4:] != (record.get("root_message_id"), record.get("parent_message_id"),
                                             record.get("path"), record.get("original_timestamp")):
                            raise EvaluationContractError(f"case {case.case_id} forwarded source metadata differs")
                        row = forwarded[:4]
                if row is None:
                    raise EvaluationContractError(f"case {case.case_id} source message is missing")
                expected = (record.get("session_id"), record.get("timestamp"), record.get("sender_user_id"), record.get("content_text"))
                if row != expected:
                    raise EvaluationContractError(f"case {case.case_id} source metadata or text differs")
                quotes = record.get("quotes", [])
                if not isinstance(quotes, list) or any(not isinstance(q, str) or not q or q not in row[3] for q in quotes):
                    raise EvaluationContractError(f"case {case.case_id} quote does not match source")
                scope = case.data_access_scope
                if (scope.allowed_session_ids is not None and row[0] not in scope.allowed_session_ids or
                    scope.start_timestamp is not None and row[1] < scope.start_timestamp or
                    scope.end_timestamp is not None and row[1] >= scope.end_timestamp):
                    raise EvaluationContractError(f"case {case.case_id} source is outside scope")
            status = ("human_confirmed" if reference_confirmed(case) else
                      "auto_review_declared_not_human_confirmed" if "gt:automatic-review" in case.suite_tags else
                      "human_pending")
            details.append({"case": case.identity, "source_messages": len(by_id), "reference_status": status})
    finally:
        con.close()
    return {"cases": details, "cases_checked": len(details),
            "sources_checked": sum(row["source_messages"] for row in details),
            "human_pending": sum(row["reference_status"] == "human_pending" for row in details),
            "auto_review_declared_not_human_confirmed": sum(
                row["reference_status"] == "auto_review_declared_not_human_confirmed" for row in details),
            "note": "Identity, scope and exact source text checked; this check does not judge semantic support or completeness."}


def capability_report(database: Path, suite: EvaluationSuite, cases: Mapping[str, EvaluationCaseBundle]) -> dict[str, Any]:
    """Reuse run_report; keep human-confirmed and model-assisted quality denominators separate."""
    base = run_report(database, suite_id=suite.suite_id)
    metrics: dict[str, dict[str, Counter[str]]] = {
        axis: {"human_confirmed": Counter(), "model_assisted_provisional": Counter()}
        for axis in CAPABILITY_AXES
    }
    usage = Counter[str]()
    latency_ms = 0.0
    latency_samples = tool_samples = 0
    tool_calls = 0
    mismatched_reviews = 0
    variants: set[str] = set()
    con = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT payload_json FROM evaluation_runs WHERE suite_id=? AND suite_version=? ORDER BY started_at,run_id",
                           (suite.suite_id, suite.version)).fetchall()
        if len(base["runs"]) != len(rows):
            raise EvaluationContractError("evaluation database contains another version of this suite")
        suite_refs = {ref.identity for ref in suite.case_references}
        for (payload,) in rows:
            run = EvaluationRun.from_dict(json.loads(payload))
            variants.add(run.variant_id)
            identity = f"{run.case_id}@v{run.case_version}"
            case = cases.get(identity)
            if identity not in suite_refs or case is None or run.snapshot_id != case.dataset_snapshot.snapshot_id:
                raise EvaluationContractError("run does not match the selected suite case or snapshot")
            m = run.operational_measurements
            latency = m.get("latency_ms")
            if isinstance(latency, (int, float)):
                latency_ms += latency
                latency_samples += 1
            calls = m.get("tool_calls")
            if isinstance(calls, int):
                tool_calls += calls
                tool_samples += 1
            run_usage = m.get("usage")
            if isinstance(run_usage, Mapping):
                usage["runs_with_usage"] += 1
                for name in ("input_tokens", "output_tokens", "requests"):
                    value = run_usage.get(f"known_{name}", run_usage.get(name))
                    if isinstance(value, int):
                        usage[f"known_{name}"] += value
                if isinstance(run_usage.get("responses_without_usage"), int):
                    usage["responses_without_usage"] += run_usage["responses_without_usage"]
            else:
                usage["runs_without_usage"] += 1
            if run.terminal_status != "completed":
                continue
            review_rows = con.execute("SELECT payload_json FROM evaluation_reviews WHERE run_id=? ORDER BY created_at,review_id",
                                      (run.run_id,)).fetchall()
            latest: dict[tuple[str, str], tuple[str, bool]] = {}
            for (review_payload,) in review_rows:
                review = EvaluationReview.from_dict(json.loads(review_payload))
                if review.rubric_version != case.review_policy.rubric_version:
                    mismatched_reviews += 1
                    continue
                for axis in CAPABILITY_AXES:
                    assessment = review.quality_axes.get(axis, {})
                    label = assessment.get("label")
                    if label in ("pass", "fail", "mixed", "unknown", "not_reviewed"):
                        latest[(review.reviewer_type, axis)] = (label, review.needs_adjudication)
            for (reviewer_type, axis), (label, needs_adjudication) in latest.items():
                if reviewer_type == "model_assisted":
                    metrics[axis]["model_assisted_provisional"][label] += 1
                elif not needs_adjudication and reference_confirmed(case):
                    metrics[axis]["human_confirmed"][label] += 1
    finally:
        con.close()
    if len(variants) > 1:
        raise EvaluationContractError("capability report requires a single variant")
    diagnoses: Counter[str] = Counter()
    undiagnosed_failed_runs = 0
    for item in base["runs"]:
        if item["runtime_failed"] and not item["diagnoses"]:
            undiagnosed_failed_runs += 1
        for diagnosis in item["diagnoses"]:
            diagnoses[f"{diagnosis['status']}:{diagnosis['primary_cause']}"] += 1
    result_metrics: dict[str, dict[str, dict[str, int]]] = {}
    for axis, groups in metrics.items():
        result_metrics[axis] = {}
        for group, values in groups.items():
            result_metrics[axis][group] = {"numerator": values["pass"], "denominator": values["pass"] + values["fail"],
                                           "mixed": values["mixed"], "unknown": values["unknown"] + values["not_reviewed"]}
    return {"run_report": base, "quality": result_metrics, "usage": dict(usage),
            "latency_ms_sum": latency_ms, "latency_samples": latency_samples,
            "tool_calls_sum": tool_calls, "tool_calls_samples": tool_samples,
            "variant_id": next(iter(variants)) if variants else None, "mismatched_reviews": mismatched_reviews,
            "diagnoses": dict(diagnoses), "undiagnosed_failed_runs": undiagnosed_failed_runs,
            "note": "Quality excludes failed runs; provisional reviews are not formal accuracy. Cost is unavailable unless observed."}


def verify_capability_bundle(bundle: Path, suite_path: Path, freeze_path: Path, database: Path) -> dict[str, Any]:
    """Recheck private capability references, search records, and saved message context."""

    def _read(path: Path) -> Any:
        return json.loads(path.read_text(encoding="utf-8"))

    questions = _read(bundle / "questions-frozen.json")
    gt = _read(bundle / "ground-truth-v1.json")
    packet = _read(bundle / "evidence.json")
    initial = _read(bundle / "search-initial.json")
    review = _read(bundle / "search-review.json")
    revisions = _read(bundle / "revision-log.json")
    suite = EvaluationSuite.from_json(suite_path)
    cases = {}
    for path in (bundle / "cases").glob("*.json"):
        case = EvaluationCaseBundle.from_json(path)
        cases[case.identity] = case
    source_audit = audit_evidence(
        suite=suite, cases=cases, packet=packet, freeze=_read(freeze_path), database=database
    )
    if (gt["suite_id"], gt["suite_version"], gt["gt_version"], gt["as_of"]) != (
        suite.suite_id, suite.version, packet["gt_version"], questions["as_of"]
    ):
        raise EvaluationContractError("suite, GT, packet or as-of identity differs")
    times = [datetime.fromisoformat(x) for x in (
        questions["frozen_at"], initial["searched_at"], review["review_search_completed_at"], gt["created_at"]
    )]
    if not (times[0] <= times[1] <= times[2] <= times[3]):
        raise EvaluationContractError("question freeze, searches and GT chronology differs")
    expected = [ref.case_id for ref in suite.case_references]
    collections = [
        questions["cases"], gt["cases"], packet["cases"], initial["cases"], review["cases"], revisions["revisions"]
    ]
    for values in collections:
        if [item["case_id"] for item in values] != expected:
            raise EvaluationContractError("bundle case order or identity differs from suite")
    context_rows = source_rows = 0
    unique_sources: set[str] = set()
    sessions: set[str] = set()
    details = []
    con = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        for q, truth, evidence, first, second in zip(*collections[:5], strict=True):
            case = cases[f"{q['case_id']}@v{q['version']}"]
            if case.query != q["query"] or truth["query"] != q["query"]:
                raise EvaluationContractError("frozen question differs from case or GT")
            if case.time_context is None or case.time_context.get("as_of") != questions["as_of"]:
                raise EvaluationContractError("case as-of differs from frozen question set")
            if f"gt:{gt['gt_version']}" not in case.suite_tags:
                raise EvaluationContractError("case ground truth identity differs")
            if not truth["user_need"] or not truth["must_answer"] or not truth["evidence_limitations"]:
                raise EvaluationContractError("GT need, requirements or uncertainty is missing")
            if not truth["reasonable_other_answers"] or not truth["review"]["revision_reason"]:
                raise EvaluationContractError("GT alternatives or review record is missing")
            if truth["evidence_status"] not in ("充分", "部分充分", "未检得相关证据"):
                raise EvaluationContractError("GT evidence status is invalid")
            first_terms = {item["fts_expression"] for item in first["searches"]}
            second_terms = {item["fts_expression"] for item in second["searches"]}
            if not first_terms or not second_terms - first_terms:
                raise EvaluationContractError("independent review search expressions missing")
            facts = truth["candidate_facts"]
            case_facts = [
                finding.expected_semantics for finding in case.reference_findings
                if finding.criterion == "capability.reference-example"
            ]
            if (case_facts != [fact["claim"] for fact in facts]
                    or case.critical_requirements != (truth["must_answer"],)
                    or truth["evidence_limitations"] not in case.uncertainty_constraints):
                raise EvaluationContractError("case and GT scoring semantics differ")
            fact_ids: set[str] = set()
            for fact in facts:
                if not fact["claim"] or not fact["epistemic_type"] or not fact["message_ids"]:
                    raise EvaluationContractError("GT fact is missing its source or information type")
                fact_ids.update(fact["message_ids"])
            records = evidence["evidence"]
            if fact_ids != {item["internal_message_id"] for item in records}:
                raise EvaluationContractError("GT facts and evidence packet differ")
            if truth["evidence_status"] == "未检得相关证据" and records:
                raise EvaluationContractError("no-evidence status contains reference sources")
            for record in records:
                table = "forwarded_messages" if record["kind"] == "forwarded" else "messages"
                row = con.execute(
                    f"SELECT reply_to_source_message_id FROM {table} WHERE internal_message_id=?",
                    (record["internal_message_id"],),
                ).fetchone()
                if row is None or row[0] != record["reply_to_source_message_id"]:
                    raise EvaluationContractError("source reply relationship differs")
                session = con.execute(
                    "SELECT name FROM chat_sessions WHERE session_id=?", (record["session_id"],)
                ).fetchone()
                if session is None or session[0] != record["session_name"]:
                    raise EvaluationContractError("source session name differs")
                if record["kind"] == "forwarded":
                    parent = record["parent_message_id"]
                    exists = con.execute(
                        "SELECT 1 FROM messages WHERE internal_message_id=? UNION ALL "
                        "SELECT 1 FROM forwarded_messages WHERE internal_message_id=?",
                        (parent, parent),
                    ).fetchone()
                    if exists is None:
                        raise EvaluationContractError("forwarded parent is missing")
                for context in record["context"]:
                    row = con.execute(
                        "SELECT session_id,timestamp,sender_user_id,content_text,reply_to_source_message_id "
                        "FROM messages WHERE internal_message_id=?",
                        (context["internal_message_id"],),
                    ).fetchone()
                    expected_row = tuple(
                        context[k] for k in ("session_id", "timestamp", "sender_user_id", "content_text", "reply_to_source_message_id")
                    )
                    if row != expected_row:
                        raise EvaluationContractError("saved context differs from frozen database")
                    context_rows += 1
                source_rows += 1
                unique_sources.add(record["internal_message_id"])
                sessions.add(record["session_id"])
            details.append({
                "case": case.identity, "sources": len(records), "facts": len(facts),
                "initial_queries": len(first["searches"]), "review_queries": len(second["searches"]),
                "distinct_review_queries": len(second_terms - first_terms),
                "evidence_status": truth["evidence_status"],
                "scoring_eligibility": truth["scoring_eligibility"],
            })
    finally:
        con.close()
    return {
        "status": "passed", "cases_checked": len(details), "source_occurrences": source_rows,
        "distinct_sources": len(unique_sources), "sessions": len(sessions), "context_rows_checked": context_rows,
        "source_audit": source_audit, "cases": details,
        "limitations": "Deterministic checks do not establish semantic support, search completeness, or current external validity.",
    }
