from __future__ import annotations

from collections import Counter
from typing import Any

from .contracts import EvaluationContractError
from .diagnosis import summarize_diagnosis_runs

_VERDICT_RANK: dict[str, int] = {"错误": 0, "遗漏": 1, "部分": 2, "完整": 3}
_GAP_BUCKETS = ("not_returned", "not_projected", "preview_only", "answer", "mixed", "undelivered", "review")


def _validate_report(report: Any, label: str) -> dict[str, Any]:
    if not isinstance(report, dict) or report.get("version") != "evidence-v1":
        raise EvaluationContractError(f"{label} report must be an evidence-v1 diagnosis JSON")
    runs = report.get("runs")
    if not isinstance(runs, list) or not runs:
        raise EvaluationContractError(f"{label} report must contain non-empty runs")
    return report


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator > 0 else None


def _delta_num(base: float | int | None, cand: float | int | None) -> float | int | None:
    if base is None or cand is None:
        return None
    if isinstance(base, int) and isinstance(cand, int):
        return cand - base
    return round(float(cand) - float(base), 4)


def _pct_change(base: float | int | None, cand: float | int | None) -> float | None:
    if base is None or cand is None or float(base) == 0.0:
        return None
    return round((float(cand) - float(base)) / float(base), 4)


def _index_runs(runs: list[dict[str, Any]]) -> dict[tuple[str, int], dict[str, Any]]:
    seen_per_case: Counter[str] = Counter()
    indexed: dict[tuple[str, int], dict[str, Any]] = {}
    for row in runs:
        case_id = str(row.get("case", ""))
        if not case_id:
            raise EvaluationContractError("Diagnosis run is missing case identity")
        raw_rep = row.get("repetition")
        if raw_rep is None:
            rep = seen_per_case[case_id]
        elif isinstance(raw_rep, int) and not isinstance(raw_rep, bool) and raw_rep >= 0:
            rep = raw_rep
        else:
            raise EvaluationContractError(f"Invalid repetition value for {case_id}: {raw_rep!r}")
        seen_per_case[case_id] += 1
        key = (case_id, rep)
        if key in indexed:
            raise EvaluationContractError(f"Duplicate (case, repetition) entry: {case_id}#{rep}")
        indexed[key] = row
    return indexed


def _verify_comparability_binding(
    base_runs: list[dict[str, Any]],
    cand_runs: list[dict[str, Any]],
    comparability: dict[str, Any],
) -> None:
    def _identities(rows: list[dict[str, Any]]) -> set[tuple[str, str, str]]:
        return {
            (str(r.get("run_id", "")), str(r.get("case", "")), str(r.get("trace_id", "")))
            for r in rows
        }

    expected_base = comparability.get("baseline_runs")
    expected_cand = comparability.get("candidate_runs")
    if isinstance(expected_base, list) and _identities(base_runs) != _identities(expected_base):
        raise EvaluationContractError("Baseline diagnosis report runs do not match baseline experiment manifest")
    if isinstance(expected_cand, list) and _identities(cand_runs) != _identities(expected_cand):
        raise EvaluationContractError("Candidate diagnosis report runs do not match candidate experiment manifest")


def _verdict_state(finding: dict[str, Any]) -> str | None:
    verdict = finding.get("verdict")
    if isinstance(verdict, dict) and isinstance(verdict.get("state"), str):
        return str(verdict["state"])
    return None


def _finding_direction(base_state: str | None, cand_state: str | None) -> str:
    if base_state == cand_state:
        return "unchanged"
    b_rank = _VERDICT_RANK.get(base_state) if base_state is not None else None
    c_rank = _VERDICT_RANK.get(cand_state) if cand_state is not None else None
    if b_rank is not None and c_rank is not None:
        return "improved" if c_rank > b_rank else "regressed"
    if base_state in ("完整", "部分") and cand_state in ("无法判断", None):
        return "regressed"
    if base_state in ("无法判断", None) and cand_state == "完整":
        return "improved"
    return "changed"


def _funnel_rate(groups: dict[str, int]) -> tuple[int, int, float | None]:
    total = sum(groups.values())
    full = groups.get("full", 0)
    return full, total, _rate(full, total)


def _bucket_delta(base: dict[str, Any], cand: dict[str, Any]) -> dict[str, Any]:
    b_f, c_f = base.get("findings_total", 0), cand.get("findings_total", 0)
    b_cf, c_cf = base.get("critical_findings_total", 0), cand.get("critical_findings_total", 0)
    b_full = (base.get("verdicts") or {}).get("完整", 0)
    c_full = (cand.get("verdicts") or {}).get("完整", 0)
    b_cfull = (base.get("critical_verdicts") or {}).get("完整", 0)
    c_cfull = (cand.get("critical_verdicts") or {}).get("完整", 0)
    b_fg_full, b_fg_total, b_fg_rate = _funnel_rate(base.get("funnel_groups") or {})
    c_fg_full, c_fg_total, c_fg_rate = _funnel_rate(cand.get("funnel_groups") or {})
    return {
        "runs": {"baseline": base.get("runs", 0), "candidate": cand.get("runs", 0)},
        "delivered": {
            "baseline": base.get("delivered", 0),
            "candidate": cand.get("delivered", 0),
            "delta": cand.get("delivered", 0) - base.get("delivered", 0),
        },
        "valid": {
            "baseline": base.get("valid", 0),
            "candidate": cand.get("valid", 0),
            "delta": cand.get("valid", 0) - base.get("valid", 0),
        },
        "hard_checks_passed": {
            "baseline": base.get("hard_checks_passed", 0),
            "candidate": cand.get("hard_checks_passed", 0),
            "delta": cand.get("hard_checks_passed", 0) - base.get("hard_checks_passed", 0),
        },
        "finding_complete_rate": {
            "baseline": _rate(b_full, b_f),
            "candidate": _rate(c_full, c_f),
            "delta": _delta_num(_rate(b_full, b_f), _rate(c_full, c_f)),
            "baseline_counts": f"{b_full}/{b_f}",
            "candidate_counts": f"{c_full}/{c_f}",
        },
        "critical_complete_rate": {
            "baseline": _rate(b_cfull, b_cf),
            "candidate": _rate(c_cfull, c_cf),
            "delta": _delta_num(_rate(b_cfull, b_cf), _rate(c_cfull, c_cf)),
            "baseline_counts": f"{b_cfull}/{b_cf}",
            "candidate_counts": f"{c_cfull}/{c_cf}",
        },
        "funnel_full_rate": {
            "baseline": b_fg_rate,
            "candidate": c_fg_rate,
            "delta": _delta_num(b_fg_rate, c_fg_rate),
            "baseline_counts": f"{b_fg_full}/{b_fg_total}",
            "candidate_counts": f"{c_fg_full}/{c_fg_total}",
        },
    }


def _tokens_of(row: dict[str, Any]) -> int:
    usage = row.get("usage")
    if not isinstance(usage, dict):
        return 0
    inp = usage.get("input_tokens", usage.get("prompt_tokens", 0))
    out = usage.get("output_tokens", usage.get("completion_tokens", 0))
    return (inp if isinstance(inp, int) else 0) + (out if isinstance(out, int) else 0)


def diff_diagnoses(
    baseline_report: dict[str, Any],
    candidate_report: dict[str, Any],
    *,
    baseline_label: str = "baseline",
    candidate_label: str = "candidate",
    comparability: dict[str, Any] | None = None,
) -> dict[str, Any]:
    base = _validate_report(baseline_report, "baseline")
    cand = _validate_report(candidate_report, "candidate")
    base_runs: list[dict[str, Any]] = base["runs"]
    cand_runs: list[dict[str, Any]] = cand["runs"]
    base_run_ids = {str(r["run_id"]) for r in base_runs if r.get("run_id")}
    cand_run_ids = {str(r["run_id"]) for r in cand_runs if r.get("run_id")}
    if base_run_ids & cand_run_ids:
        raise EvaluationContractError("Baseline and candidate reports share run IDs")
    if isinstance(comparability, dict):
        _verify_comparability_binding(base_runs, cand_runs, comparability)
    base_indexed = _index_runs(base_runs)
    cand_indexed = _index_runs(cand_runs)
    if set(base_indexed) != set(cand_indexed):
        only_b = sorted(f"{c}#{r}" for c, r in set(base_indexed) - set(cand_indexed))
        only_c = sorted(f"{c}#{r}" for c, r in set(cand_indexed) - set(base_indexed))
        raise EvaluationContractError(
            f"Baseline and candidate runs do not match (only_baseline={only_b[:5]}, only_candidate={only_c[:5]})"
        )

    base_summary = summarize_diagnosis_runs(base_runs)
    cand_summary = summarize_diagnosis_runs(cand_runs)

    b_counts = base.get("counts") or base_summary.get("diagnosis_counts") or {}
    c_counts = cand.get("counts") or cand_summary.get("diagnosis_counts") or {}
    gap_buckets = {
        bucket: {
            "baseline": int(b_counts.get(bucket, 0)),
            "candidate": int(c_counts.get(bucket, 0)),
            "delta": int(c_counts.get(bucket, 0)) - int(b_counts.get(bucket, 0)),
        }
        for bucket in _GAP_BUCKETS
        if b_counts.get(bucket, 0) or c_counts.get(bucket, 0)
    }

    b_lat = base_summary["latency_ms"]
    c_lat = cand_summary["latency_ms"]
    b_tok = base_summary["tokens"]
    c_tok = cand_summary["tokens"]

    overview: dict[str, Any] = {
        **_bucket_delta(base_summary, cand_summary),
        "unique_cases": base_summary["unique_cases"],
        "verdicts": {
            state: {
                "baseline": (base_summary["verdicts"]).get(state, 0),
                "candidate": (cand_summary["verdicts"]).get(state, 0),
                "delta": (cand_summary["verdicts"]).get(state, 0) - (base_summary["verdicts"]).get(state, 0),
            }
            for state in ("完整", "部分", "遗漏", "错误", "无法判断")
        },
        "critical_verdicts": {
            state: {
                "baseline": (base_summary["critical_verdicts"]).get(state, 0),
                "candidate": (cand_summary["critical_verdicts"]).get(state, 0),
                "delta": (cand_summary["critical_verdicts"]).get(state, 0) - (base_summary["critical_verdicts"]).get(state, 0),
            }
            for state in ("完整", "部分", "遗漏", "错误", "无法判断")
        },
        "diagnosis_gaps": gap_buckets,
        "latency_ms": {
            metric: {
                "baseline": b_lat[metric],
                "candidate": c_lat[metric],
                "delta": _delta_num(b_lat[metric], c_lat[metric]),
                "pct_change": _pct_change(b_lat[metric], c_lat[metric]),
            }
            for metric in ("mean", "p50", "p95")
        },
        "tokens": {
            "total": {
                "baseline": b_tok["total"],
                "candidate": c_tok["total"],
                "delta": c_tok["total"] - b_tok["total"],
                "pct_change": _pct_change(b_tok["total"], c_tok["total"]),
            },
            "cache_hit_rate": {
                "baseline": b_tok["cache_hit_rate"],
                "candidate": c_tok["cache_hit_rate"],
                "delta": _delta_num(b_tok["cache_hit_rate"], c_tok["cache_hit_rate"]),
            },
        },
        "tool_usage": {
            "baseline": base_summary["tool_usage"],
            "candidate": cand_summary["tool_usage"],
        },
    }

    if "estimated_run_cny" in base or "estimated_run_cny" in cand:
        b_cost = base.get("estimated_run_cny")
        c_cost = cand.get("estimated_run_cny")
        overview["estimated_run_cny"] = {
            "baseline": b_cost,
            "candidate": c_cost,
            "delta": _delta_num(b_cost, c_cost),
            "pct_change": _pct_change(b_cost, c_cost),
        }

    if "faithfulness" in base_summary or "faithfulness" in cand_summary:
        bf = base_summary.get("faithfulness") or {}
        cf = cand_summary.get("faithfulness") or {}
        overview["faithfulness"] = {
            "baseline": bf,
            "candidate": cf,
            "support_rate_delta": _delta_num(bf.get("support_rate"), cf.get("support_rate")),
        }

    if "repeat_stability" in base_summary or "repeat_stability" in cand_summary:
        br = base_summary.get("repeat_stability") or {}
        cr = cand_summary.get("repeat_stability") or {}
        overview["repeat_stability"] = {
            "baseline": br,
            "candidate": cr,
            "pass_at_k_delta": _delta_num(br.get("pass_at_k"), cr.get("pass_at_k")),
            "pass_all_k_delta": _delta_num(br.get("pass_all_k"), cr.get("pass_all_k")),
        }

    all_tags = sorted(set(base_summary["by_tag"]) | set(cand_summary["by_tag"]))
    by_tag = {
        tag: _bucket_delta(
            base_summary["by_tag"].get(tag, {}),
            cand_summary["by_tag"].get(tag, {}),
        )
        for tag in all_tags
    }

    regressed_findings: list[dict[str, Any]] = []
    improved_findings: list[dict[str, Any]] = []
    other_changes: list[dict[str, Any]] = []
    unchanged_findings = 0
    case_rows: list[dict[str, Any]] = []
    hard_regressions = 0
    delivery_regressions = 0

    for key in sorted(base_indexed):
        case_id, rep = key
        b_row, c_row = base_indexed[key], cand_indexed[key]
        if b_row.get("delivered") and not c_row.get("delivered"):
            delivery_regressions += 1
        if b_row.get("hard_checks_passed", True) and not c_row.get("hard_checks_passed", True):
            hard_regressions += 1

        b_fmap = {f["id"]: f for f in b_row.get("findings") or []}
        c_fmap = {f["id"]: f for f in c_row.get("findings") or []}
        case_imp = 0
        case_reg = 0
        for fid in list(b_fmap) + [k for k in c_fmap if k not in b_fmap]:
            bf_item, cf_item = b_fmap.get(fid), c_fmap.get(fid)
            if bf_item is None or cf_item is None:
                continue
            b_state, c_state = _verdict_state(bf_item), _verdict_state(cf_item)
            direction = _finding_direction(b_state, c_state)
            item = {
                "case": case_id,
                "repetition": rep,
                "finding_id": fid,
                "critical": bool(cf_item.get("critical", bf_item.get("critical"))),
                "baseline_state": b_state,
                "candidate_state": c_state,
                "baseline_diagnosis": bf_item.get("diagnosis"),
                "candidate_diagnosis": cf_item.get("diagnosis"),
                "baseline_groups": [g["status"] for g in bf_item.get("groups") or []],
                "candidate_groups": [g["status"] for g in cf_item.get("groups") or []],
            }
            if direction == "regressed":
                regressed_findings.append(item)
                case_reg += 1
            elif direction == "improved":
                improved_findings.append(item)
                case_imp += 1
            elif direction == "changed":
                other_changes.append(item)
            else:
                unchanged_findings += 1

        b_delivered, c_delivered = bool(b_row.get("delivered")), bool(c_row.get("delivered"))
        b_hard, c_hard = bool(b_row.get("hard_checks_passed", True)), bool(c_row.get("hard_checks_passed", True))
        regressed_flag = case_reg > 0 or (b_delivered and not c_delivered) or (b_hard and not c_hard)
        improved_flag = case_imp > 0 or (not b_delivered and c_delivered) or (not b_hard and c_hard)
        case_status = (
            "mixed" if improved_flag and regressed_flag else
            "regressed" if regressed_flag else
            "improved" if improved_flag else
            "unchanged"
        )
        b_tokens, c_tokens = _tokens_of(b_row), _tokens_of(c_row)
        case_rows.append({
            "case": case_id,
            "repetition": rep,
            "suite_tags": list(c_row.get("suite_tags") or b_row.get("suite_tags") or []),
            "status": case_status,
            "baseline_delivered": bool(b_row.get("delivered")),
            "candidate_delivered": bool(c_row.get("delivered")),
            "baseline_finalization": b_row.get("finalization_status") or (b_row.get("finalization") or {}).get("status"),
            "candidate_finalization": c_row.get("finalization_status") or (c_row.get("finalization") or {}).get("status"),
            "findings_improved": case_imp,
            "findings_regressed": case_reg,
            "baseline_latency_ms": b_row.get("latency_ms"),
            "candidate_latency_ms": c_row.get("latency_ms"),
            "baseline_tokens": b_tokens,
            "candidate_tokens": c_tokens,
            "token_delta": c_tokens - b_tokens,
        })

    regressed_findings.sort(key=lambda x: (not x["critical"], x["case"], x["finding_id"]))
    improved_findings.sort(key=lambda x: (not x["critical"], x["case"], x["finding_id"]))
    crit_reg = sum(1 for item in regressed_findings if item["critical"])
    crit_imp = sum(1 for item in improved_findings if item["critical"])

    return {
        "version": "evidence-diff-v1",
        "baseline_label": baseline_label,
        "candidate_label": candidate_label,
        "comparability": comparability,
        "overview": overview,
        "regression_gate": {
            "has_critical_regression": crit_reg > 0,
            "has_hard_check_regression": hard_regressions > 0,
            "has_delivery_regression": delivery_regressions > 0,
            "critical_regressions": crit_reg,
            "critical_improvements": crit_imp,
            "total_regressions": len(regressed_findings),
            "total_improvements": len(improved_findings),
            "passed": crit_reg == 0 and hard_regressions == 0 and delivery_regressions == 0,
        },
        "by_tag": by_tag,
        "cases": case_rows,
        "finding_changes": {
            "regressed": regressed_findings,
            "improved": improved_findings,
            "other": other_changes,
            "unchanged_count": unchanged_findings,
        },
    }
