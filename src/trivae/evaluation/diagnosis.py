"""Compare message provenance with grouped case references, independently of answer judging."""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any

from trivae.data.storage.sqlite_read import SQLiteCanonicalReadRepository
from trivae.retrieval.structured import CanonicalReadRepository

from .contracts import (
    EvaluationCaseBundle,
    EvaluationContractError,
    EvaluationRun,
    ReferenceEvidence,
    ReferenceFinding,
    scope_identity,
)
from .workspace import EvaluationWorkspace

STAGES = ("direct", "returned", "visible", "full", "cited")
Inventory = dict[str, set[str] | None]


def _inventory(result: dict[str, Any]) -> Inventory:
    raw = result.get("message_inventory", {})
    if not isinstance(raw, dict):
        raise EvaluationContractError("Invalid message inventory")
    stages: Inventory = {}
    for key in (*STAGES, "unknown_visibility"):
        pages = raw.get(key)
        if pages is None:
            stages[key] = None
            continue
        if not isinstance(pages, list) or not all(
            isinstance(page, list) and all(isinstance(mid, str) and mid for mid in page) for page in pages
        ):
            raise EvaluationContractError("Invalid message inventory")
        stages[key] = {mid for page in pages for mid in page}
    for child, parent in (("direct", "returned"), ("visible", "returned"), ("full", "visible"),
                          ("unknown_visibility", "returned")):
        part, whole = stages[child], stages[parent]
        if part is not None and whole is not None and not part <= whole:
            raise EvaluationContractError(f"{child} inventory exceeds {parent}")
    visible, unknown, cited = stages["visible"], stages["unknown_visibility"], stages["cited"]
    if visible is not None and unknown is not None:
        if visible & unknown or (cited is not None and not cited <= visible | unknown):
            raise EvaluationContractError("Inconsistent projected and cited IDs")
    return stages


def _source(db: CanonicalReadRepository, case: EvaluationCaseBundle, ref: ReferenceEvidence, inv: Inventory) -> dict[str, Any]:
    mid = ref.locator.get("message_id")
    item: dict[str, Any] = {"evidence_id": ref.evidence_id, "message_id": mid, "available": False}
    if ref.source_type != "message" or not isinstance(mid, str) or not mid:
        return item
    message = db.read_message_by_id(mid)
    if message is None:
        return item
    session, timestamp, body = message.session_id, message.timestamp, message.normalized_content
    scope = case.data_access_scope
    if ((scope.allowed_session_ids is not None and session not in scope.allowed_session_ids)
            or (scope.start_timestamp is not None and timestamp < scope.start_timestamp)
            or (scope.end_timestamp is not None and timestamp >= scope.end_timestamp)):
        raise EvaluationContractError(f"{case.identity}: reference outside query scope")
    digest = ref.locator.get("content_sha256")
    if digest is not None and digest != hashlib.sha256(body.encode()).hexdigest():
        raise EvaluationContractError(f"{case.identity}: reference content changed")
    item["available"] = True
    for key in STAGES:
        ids = inv[key]
        item[key] = None if ids is None else mid in ids
    unknown = inv["unknown_visibility"]
    if item["returned"] and (unknown is None or mid in unknown):
        for key in ("visible", "full"):
            if not item[key]:
                item[key] = None
    return item


def _group_status(items: list[dict[str, Any]]) -> str:
    if any(i.get("full") for i in items):
        return "full"
    if not all(i["available"] for i in items):
        return "unavailable"
    for key, missing in (("returned", "not_returned"), ("visible", "not_projected"), ("full", "preview_only")):
        if any(i.get(key) for i in items):
            continue
        return "unknown" if any(i.get(key) is None for i in items) else missing
    raise EvaluationContractError("Unexpected evidence state")


def finding_record(db: CanonicalReadRepository, case: EvaluationCaseBundle, finding: ReferenceFinding,
                   inventory: Inventory) -> dict[str, Any]:
    groups: dict[tuple[bool, str], list[dict[str, Any]]] = defaultdict(list)
    for ref in finding.reference_evidence:
        group = ref.locator.get("group", ref.evidence_id)
        if not isinstance(group, str) or not group.strip():
            raise EvaluationContractError("Evidence group must be a non-empty string")
        groups[("group" in ref.locator, group)].append(_source(db, case, ref, inventory))
    paths = [{"group": group, "status": _group_status(items), "sources": items} for (_, group), items in groups.items()]
    return {"id": finding.finding_id, "fact": finding.expected_semantics, "critical": finding.critical, "groups": paths}


def diagnosis(finding: dict[str, Any], *, delivered: bool, structured: bool) -> str:
    """Only name observable gaps. An incomplete reference list cannot prove root cause."""
    if not delivered:
        return "undelivered"
    state = finding.get("verdict", {}).get("state")
    if state == "完整":
        return "covered"
    if state is None:
        return "not_judged"
    if state not in ("部分", "遗漏"):
        return "review"
    statuses = {g["status"] for g in finding["groups"]}
    if not statuses or "unknown" in statuses:
        return "unknown"
    if "unavailable" in statuses:
        return "unavailable"
    gaps = statuses - {"full"}
    if not gaps:
        return "answer"
    if structured:
        return "review"
    return next(iter(gaps)) if len(gaps) == 1 else "mixed"


def evidence_records(record_dir: Path, freeze_manifest: Path) -> list[dict[str, Any]]:
    """Read only a validated clone. Reject swapped cases/runs before any paid request."""
    manifest = json.loads((record_dir / "experiment.json").read_text(encoding="utf-8"))
    runs = [EvaluationRun.from_dict(row) for row in json.loads((record_dir / "runs.json").read_text(encoding="utf-8"))]
    cases = {case.identity: case for case in map(EvaluationCaseBundle.from_dict, manifest["cases"])}
    expected = {r["run_id"]: (r["case"], r["trace_id"]) for r in manifest["runs"]}
    if (not runs or len(expected) != len(manifest["runs"]) or len(expected) != len(runs)
            or len({r.run_id for r in runs}) != len(runs) or len(cases) != len(manifest["cases"])):
        raise EvaluationContractError("Missing or duplicated experiment runs")
    rows = []
    with EvaluationWorkspace.create(freeze_manifest) as workspace:
        frozen = json.loads(workspace.freeze_path.read_text(encoding="utf-8"))
        if frozen["freeze_id"] != manifest["freeze_id"] or frozen["snapshot"] != manifest["snapshot"]:
            raise EvaluationContractError("Experiment snapshot differs from frozen data")
        with closing(SQLiteCanonicalReadRepository(workspace.database_path)) as db:
            for run in runs:
                identity = f"{run.case_id}@v{run.case_version}"
                case = cases.get(identity)
                request: dict[str, Any] = dict(run.query_request)
                result: dict[str, Any] = dict(run.query_result or {})
                snapshot = request["data_snapshot"]
                if (case is None or expected.get(run.run_id) != (identity, run.trace_id)
                        or case.dataset_snapshot.deterministic_fingerprint != frozen["snapshot"]["deterministic_fingerprint"]
                        or case.dataset_snapshot.snapshot_id != run.snapshot_id or run.snapshot_id != frozen["snapshot"]["snapshot_id"]
                        or scope_identity(case.data_access_scope) != run.scope_identity
                        or request["scope"] != json.loads(run.scope_identity)
                        or request["request_id"] != run.query_request_id
                        or snapshot["snapshot_id"] != run.snapshot_id or snapshot["evaluation_case"] != identity
                        or (run.query_result is not None and result["trace_id"] != run.trace_id)
                        or case.query != request["query"]
                        or (case.time_context or {}).get("as_of") != snapshot.get("time_context", {}).get("as_of")):
                    raise EvaluationContractError("Run does not match experiment case")
                inv = _inventory(result)
                answer = result.get("answer_text")
                delivered = bool(result.get("is_successful") and answer)
                if delivered and isinstance(answer, str) and "answer_continuation" in result:
                    answer += "".join(result["answer_continuation"])
                elif delivered:
                    # Historical answer snapshots may have been truncated.
                    answer = None
                rows.append({
                    "case": identity, "run_id": run.run_id, "trace_id": run.trace_id, "question": case.query,
                    "time_context": case.time_context, "terminal_status": run.terminal_status,
                    "finalization": result.get("finalization_diagnostics"),
                    "provider": run.operational_measurements.get("provider"),
                    "model": run.operational_measurements.get("model"),
                    "delivered": delivered, "answer": answer, "usage": run.operational_measurements.get("usage"),
                    "tool_behavior": result.get("runtime", {}).get("tool_behavior", {}),
                    "findings": [finding_record(db, case, f, inv) for f in case.reference_findings],
                })
        workspace.mark_results_persisted()
    return rows
