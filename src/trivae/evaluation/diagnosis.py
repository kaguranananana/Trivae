from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from trivae.data.storage.sqlite_read import SQLiteCanonicalReadRepository
from trivae.retrieval.structured import CanonicalReadRepository, MessageProjection

from .contracts import (
    EvaluationCaseBundle,
    EvaluationContractError,
    EvaluationRun,
    ReferenceEvidence,
    ReferenceFinding,
    scope_identity,
)
from .faithfulness import extract_cited_claims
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


_BJ_TZ = timezone(timedelta(hours=8))


def _read_message(db: CanonicalReadRepository, case: EvaluationCaseBundle, mid: str) -> MessageProjection | None:
    message = db.read_message_by_id(mid)
    if message is None:
        return None
    session, timestamp = message.session_id, message.timestamp
    scope = case.data_access_scope
    if ((scope.allowed_session_ids is not None and session not in scope.allowed_session_ids)
            or (scope.start_timestamp is not None and timestamp < scope.start_timestamp)
            or (scope.end_timestamp is not None and timestamp >= scope.end_timestamp)):
        raise EvaluationContractError(f"{case.identity}: reference outside query scope")
    return message


def _read_body(db: CanonicalReadRepository, case: EvaluationCaseBundle, mid: str) -> str | None:
    message = _read_message(db, case, mid)
    return None if message is None else message.normalized_content


def _read_source_context(
    db: CanonicalReadRepository, case: EvaluationCaseBundle, mid: str
) -> dict[str, str] | None:
    message = _read_message(db, case, mid)
    if message is None:
        return None
    ts_bj = datetime.fromtimestamp(message.timestamp / 1000.0, tz=_BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    return {
        "session": message.session_display or message.session_id,
        "sender": message.sender_name or message.sender_uin or "unknown",
        "beijing_time": ts_bj,
        "text": message.normalized_content,
    }


_QUANTITY = re.compile(
    r"(?<![第.至到~–—～%\-\d零一二两三四五六七八九十百千万])"
    r"(?P<number>\d+(?:\.\d+)?|[零一二两三四五六七八九])\s*"
    r"(?P<unit>分钟|小时|秒|年|月|天|周|次|倍|%|元|人|条|份|页)"
)
_DIGITS = str.maketrans("零一二两三四五六七八九", "01223456789")
_CITES = re.compile(r"(?:\[\[cite:\d+\]\])+")


def _quantities(text: str) -> list[re.Match[str]]:
    compact = re.sub(r"(第|(?<=[\d零一二两三四五六七八九十])[ \t]*[至到~–—～-])[ \t]+", r"\1", text)
    return list(_QUANTITY.finditer(compact))


def _quantity_review(db: CanonicalReadRepository, case: EvaluationCaseBundle, answer: str,
                     evidence: dict[str, Any], cited: set[str] | None) -> list[dict[str, Any]] | None:
    sources = evidence.get("sources")
    if (not sources or evidence.get("omitted") != 0 or evidence.get("total") != len(sources)
            or any(s.get("structured_locator_kinds") != [] for s in sources)):
        return None
    ids = list(dict.fromkeys(mid for source in sources for mid in source["message_ids"]))
    if not cited or set(ids) != cited or not _CITES.search(answer):
        return None
    reviews = []
    offset = 0
    for group in _CITES.finditer(answer):
        fragment = answer[offset:group.start()].rsplit("\n", 1)[-1]
        claim = re.split(r"[。！？；](?=[^。！？；]*\w)", fragment)[-1].strip()
        offset = group.end()
        indices = [int(i) for i in re.findall(r"\d+", group[0])]
        if not all(1 <= i <= len(ids) for i in indices):
            return None
        quantities = _quantities(claim)
        if not quantities:
            continue
        matches: list[re.Match[str]] = []
        for i in indices:
            body = _read_body(db, case, ids[i - 1])
            if body is None:
                return None
            matches.extend(_quantities(body))
        for q in quantities:
            same = [m for m in matches if m["unit"] == q["unit"]]
            value = Decimal(q["number"].translate(_DIGITS))
            if same and all(Decimal(m["number"].translate(_DIGITS)) != value for m in same):
                reviews.append({"claim": claim, "quantity": q[0], "source_quantities": sorted({m[0] for m in same}),
                                "citation_indices": indices})
    return reviews


def _source(db: CanonicalReadRepository, case: EvaluationCaseBundle, ref: ReferenceEvidence, inv: Inventory) -> dict[str, Any]:
    mid = ref.locator.get("message_id")
    item: dict[str, Any] = {"evidence_id": ref.evidence_id, "message_id": mid, "available": False}
    if ref.source_type != "message" or not isinstance(mid, str) or not mid:
        return item
    body = _read_body(db, case, mid)
    if body is None:
        return item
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


def evidence_records(
    record_dir: Path,
    freeze_manifest: Path,
    *,
    include_cited_claims: bool = False,
) -> list[dict[str, Any]]:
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
                    answer = None
                raw_rep = snapshot.get("repetition", 0)
                repetition = raw_rep if isinstance(raw_rep, int) and not isinstance(raw_rep, bool) else 0
                failed_hard = [
                    c.name for c in run.deterministic_checks if c.severity == "hard" and c.status == "failed"
                ]
                evidence_sources = result.get("evidence_sources", {})
                row: dict[str, Any] = {
                    "case": identity, "run_id": run.run_id, "trace_id": run.trace_id, "question": case.query,
                    "suite_tags": list(case.suite_tags), "repetition": repetition,
                    "time_context": case.time_context, "terminal_status": run.terminal_status,
                    "finalization_status": result.get("finalization_status"),
                    "answer_form": result.get("answer_form"),
                    "finalization": result.get("finalization_diagnostics"),
                    "hard_checks_passed": not failed_hard,
                    "failed_hard_checks": failed_hard,
                    "latency_ms": run.operational_measurements.get("latency_ms"),
                    "quantity_review": _quantity_review(
                        db, case, answer, evidence_sources, inv["cited"]
                    ) if answer and delivered else None,
                    "provider": run.operational_measurements.get("provider"),
                    "model": run.operational_measurements.get("model"),
                    "delivered": delivered, "answer": answer, "usage": run.operational_measurements.get("usage"),
                    "tool_behavior": result.get("runtime", {}).get("tool_behavior", {}),
                    "findings": [finding_record(db, case, f, inv) for f in case.reference_findings],
                }
                if include_cited_claims and answer and delivered:
                    row["_cited_claims"] = extract_cited_claims(
                        db, case, answer, evidence_sources, inv["cited"], read_source=_read_source_context
                    )
                rows.append(row)
        workspace.mark_results_persisted()
    return rows


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(len(ordered) * pct) - 1))
    return round(ordered[idx], 2)


def _usage_int(usage: dict[str, Any] | None, *keys: str) -> int:
    if not isinstance(usage, dict):
        return 0
    for key in keys:
        val = usage.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    return 0


def _cached_tokens(usage: dict[str, Any] | None) -> int:
    if not isinstance(usage, dict):
        return 0
    direct = _usage_int(usage, "cached_input_tokens", "prompt_cache_hit_tokens")
    if direct:
        return direct
    details = usage.get("prompt_tokens_details")
    return _usage_int(details if isinstance(details, dict) else None, "cached_tokens")


def _run_is_valid(row: dict[str, Any]) -> bool:
    if not row.get("delivered"):
        return False
    status = row.get("finalization_status")
    if isinstance(status, str):
        return status == "valid"
    finalization = row.get("finalization")
    return isinstance(finalization, dict) and finalization.get("status") == "valid"


def _run_passed_case(row: dict[str, Any]) -> bool:
    if not row.get("delivered") or row.get("hard_checks_passed") is False:
        return False
    findings = row.get("findings") or []
    critical = [f for f in findings if f.get("critical")]
    target = critical if critical else findings
    if not target:
        return True
    return all((f.get("verdict") or {}).get("state") == "完整" for f in target)


def _summarize_bucket(rows: list[dict[str, Any]]) -> dict[str, Any]:
    verdicts: Counter[str] = Counter()
    critical_verdicts: Counter[str] = Counter()
    funnel_groups: Counter[str] = Counter()
    diag_counts: Counter[str] = Counter()
    findings_total = 0
    critical_total = 0
    for row in rows:
        for finding in row.get("findings") or []:
            findings_total += 1
            if finding.get("critical"):
                critical_total += 1
            if diag := finding.get("diagnosis"):
                diag_counts[diag] += 1
            state = (finding.get("verdict") or {}).get("state")
            if state is not None:
                verdicts[state] += 1
                if finding.get("critical"):
                    critical_verdicts[state] += 1
            for group in finding.get("groups") or []:
                funnel_groups[group["status"]] += 1
    return {
        "runs": len(rows),
        "delivered": sum(1 for r in rows if r.get("delivered")),
        "valid": sum(1 for r in rows if _run_is_valid(r)),
        "degraded": sum(
            1 for r in rows
            if r.get("delivered") and not _run_is_valid(r)
        ),
        "hard_checks_passed": sum(1 for r in rows if r.get("hard_checks_passed", True)),
        "findings_total": findings_total,
        "critical_findings_total": critical_total,
        "verdicts": dict(verdicts),
        "critical_verdicts": dict(critical_verdicts),
        "diagnosis_counts": dict(diag_counts),
        "funnel_groups": dict(funnel_groups),
    }


def summarize_diagnosis_runs(rows: list[dict[str, Any]]) -> dict[str, Any]:
    base = _summarize_bucket(rows)
    latencies = [
        float(v) for r in rows
        if isinstance(v := r.get("latency_ms"), (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
    ]
    input_tokens = sum(_usage_int(r.get("usage"), "input_tokens", "prompt_tokens") for r in rows)
    output_tokens = sum(_usage_int(r.get("usage"), "output_tokens", "completion_tokens") for r in rows)
    cached_tokens = sum(_cached_tokens(r.get("usage")) for r in rows)
    tool_calls = sum(int((r.get("tool_behavior") or {}).get("tool_call_count") or 0) for r in rows)
    sandbox_runs = sum(1 for r in rows if (r.get("tool_behavior") or {}).get("sandbox_tool_sequence"))
    sql_runs = sum(1 for r in rows if (r.get("tool_behavior") or {}).get("sql_tool_sequence"))

    by_tag_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_case_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_case_rows[row.get("case", "unknown")].append(row)
        for tag in row.get("suite_tags") or []:
            by_tag_rows[tag].append(row)

    summary: dict[str, Any] = {
        **base,
        "unique_cases": len(by_case_rows),
        "latency_ms": {
            "mean": round(sum(latencies) / len(latencies), 2) if latencies else None,
            "p50": _percentile(latencies, 0.50),
            "p95": _percentile(latencies, 0.95),
        },
        "tokens": {
            "input": input_tokens,
            "output": output_tokens,
            "total": input_tokens + output_tokens,
            "cached_input": cached_tokens,
            "cache_hit_rate": round(cached_tokens / input_tokens, 4) if input_tokens > 0 else None,
        },
        "tool_usage": {
            "total_calls": tool_calls,
            "sql_runs": sql_runs,
            "sandbox_runs": sandbox_runs,
        },
        "by_tag": {tag: _summarize_bucket(tag_rows) for tag, tag_rows in sorted(by_tag_rows.items())},
    }

    max_repeats = max((len(group) for group in by_case_rows.values()), default=0)
    if max_repeats > 1:
        repeated_cases = {cid: group for cid, group in sorted(by_case_rows.items()) if len(group) > 1}
        per_case = []
        det_pass_at_k = 0
        det_pass_all_k = 0
        verdict_pass_at_k = 0
        verdict_pass_all_k = 0
        all_findings_judged = all(
            (f.get("verdict") or {}).get("state") is not None
            for group in repeated_cases.values()
            for r in group
            if r.get("delivered")
            for f in (r.get("findings") or [])
        )
        for cid, group in repeated_cases.items():
            det_passed = sum(1 for r in group if r.get("delivered") and r.get("hard_checks_passed", True))
            if det_passed >= 1:
                det_pass_at_k += 1
            if det_passed == len(group):
                det_pass_all_k += 1
            entry: dict[str, Any] = {
                "case": cid,
                "runs": len(group),
                "deterministic_passed": det_passed,
                "deterministic_pass_rate": round(det_passed / len(group), 4),
            }
            if all_findings_judged:
                passed = sum(1 for r in group if _run_passed_case(r))
                if passed >= 1:
                    verdict_pass_at_k += 1
                if passed == len(group):
                    verdict_pass_all_k += 1
                entry["passed"] = passed
                entry["pass_rate"] = round(passed / len(group), 4)
            per_case.append(entry)
        summary["repeat_stability"] = {
            "max_repeats": max_repeats,
            "cases_with_repeats": len(repeated_cases),
            "judged_complete": all_findings_judged,
            "deterministic_pass_at_k": round(det_pass_at_k / len(repeated_cases), 4),
            "deterministic_pass_all_k": round(det_pass_all_k / len(repeated_cases), 4),
            "pass_at_k": round(verdict_pass_at_k / len(repeated_cases), 4) if all_findings_judged else None,
            "pass_all_k": round(verdict_pass_all_k / len(repeated_cases), 4) if all_findings_judged else None,
            "per_case": per_case,
        }

    faith_counts: Counter[str] = Counter()
    faith_runs = 0
    for row in rows:
        faith = row.get("faithfulness")
        if isinstance(faith, dict) and faith.get("status") == "completed":
            faith_runs += 1
            faith_counts.update(faith.get("counts") or {})
    if faith_runs > 0:
        total_claims = sum(faith_counts.values())
        summary["faithfulness"] = {
            "checked_runs": faith_runs,
            "total_claims": total_claims,
            "counts": dict(faith_counts),
            "support_rate": round(faith_counts.get("supported", 0) / total_claims, 4) if total_claims > 0 else None,
        }

    return summary
