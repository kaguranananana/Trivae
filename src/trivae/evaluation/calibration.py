from __future__ import annotations

import random
from collections import Counter, defaultdict
from typing import Any

from .contracts import EvaluationContractError, utc_now
from .finding_judge import answer_lines

VALID_STATES = ("完整", "部分", "遗漏", "错误", "无法判断")
_ORDINAL_RANK: dict[str, int] = {"错误": 0, "遗漏": 1, "部分": 2, "完整": 3}


def _extract_judged_items(report: dict[str, Any], *, only_critical: bool = False) -> list[dict[str, Any]]:
    if not isinstance(report, dict) or report.get("version") != "evidence-v1":
        raise EvaluationContractError("Calibration requires an evidence-v1 diagnosis report")
    runs = report.get("runs")
    if not isinstance(runs, list):
        raise EvaluationContractError("Diagnosis report is missing runs")
    items: list[dict[str, Any]] = []
    for row in runs:
        if not row.get("delivered") or not isinstance(row.get("answer"), str):
            continue
        lines = answer_lines(row["answer"])
        numbered_lines = {str(i): text for i, text in enumerate(lines, 1)}
        for finding in row.get("findings") or []:
            verdict = finding.get("verdict")
            if not isinstance(verdict, dict) or verdict.get("state") not in VALID_STATES:
                continue
            if only_critical and not finding.get("critical"):
                continue
            items.append({
                "case": str(row["case"]),
                "run_id": str(row["run_id"]),
                "finding_id": str(finding["id"]),
                "critical": bool(finding.get("critical")),
                "question": str(row.get("question", "")),
                "time_context": row.get("time_context"),
                "fact": str(finding.get("fact", "")),
                "answer_lines": numbered_lines,
                "_judge_state": str(verdict["state"]),
                "_judge_reason": str(verdict.get("reason", "")),
            })
    return items


def _stratified_sample(items: list[dict[str, Any]], sample: int, seed: int) -> list[dict[str, Any]]:
    if sample <= 0:
        raise EvaluationContractError("sample must be a positive integer")
    if sample >= len(items):
        return list(items)
    rng = random.Random(seed)
    by_state: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        by_state[item["_judge_state"]].append(item)
    for bucket in by_state.values():
        rng.shuffle(bucket)
    selected: list[dict[str, Any]] = []
    state_order = sorted(by_state)
    while len(selected) < sample:
        progressed = False
        for state in state_order:
            bucket = by_state[state]
            if bucket and len(selected) < sample:
                selected.append(bucket.pop())
                progressed = True
        if not progressed:
            break
    rng.shuffle(selected)
    return selected


def export_calibration_sheet(
    report: dict[str, Any],
    *,
    sample: int | None = None,
    seed: int = 42,
    only_critical: bool = False,
) -> dict[str, Any]:
    candidates = _extract_judged_items(report, only_critical=only_critical)
    if not candidates:
        raise EvaluationContractError("No judged findings found in diagnosis report to calibrate")
    chosen = _stratified_sample(candidates, sample, seed) if sample is not None else candidates
    blind_items = []
    for idx, item in enumerate(chosen, 1):
        blind_items.append({
            "item_id": f"cal-{idx:03d}",
            "case": item["case"],
            "run_id": item["run_id"],
            "finding_id": item["finding_id"],
            "critical": item["critical"],
            "question": item["question"],
            "time_context": item["time_context"],
            "fact": item["fact"],
            "answer_lines": item["answer_lines"],
            "human_state": None,
            "human_notes": "",
        })
    return {
        "version": "judge-calibration-sheet-v1",
        "created_at": utc_now(),
        "blind": True,
        "valid_states": list(VALID_STATES),
        "instructions": (
            "对每条 item 只看 question、fact 与 answer_lines，在 human_state 填入 "
            "完整 / 部分 / 遗漏 / 错误 / 无法判断 之一，可选在 human_notes 写备注；"
            "Judge 的原始判定已彻底隐藏以避免锚定偏差。"
        ),
        "total_items": len(blind_items),
        "items": blind_items,
    }


def _cohens_kappa(pairs: list[tuple[str, str]], labels: tuple[str, ...]) -> float | None:
    n = len(pairs)
    if n == 0:
        return None
    observed = sum(1 for h, j in pairs if h == j) / n
    h_counts = Counter(h for h, _ in pairs)
    j_counts = Counter(j for _, j in pairs)
    expected = sum((h_counts[lbl] / n) * (j_counts[lbl] / n) for lbl in labels)
    if abs(1.0 - expected) < 1e-12:
        return 1.0 if abs(1.0 - observed) < 1e-12 else 0.0
    return round((observed - expected) / (1.0 - expected), 4)


def _linear_weighted_kappa(pairs: list[tuple[str, str]]) -> float | None:
    ordinal = [(h, j) for h, j in pairs if h in _ORDINAL_RANK and j in _ORDINAL_RANK]
    n = len(ordinal)
    if n == 0:
        return None
    max_dist = 3.0
    h_counts = Counter(h for h, _ in ordinal)
    j_counts = Counter(j for _, j in ordinal)
    obs_disagreement = sum(abs(_ORDINAL_RANK[h] - _ORDINAL_RANK[j]) / max_dist for h, j in ordinal) / n
    exp_disagreement = sum(
        (h_counts[h] / n) * (j_counts[j] / n) * (abs(_ORDINAL_RANK[h] - _ORDINAL_RANK[j]) / max_dist)
        for h in _ORDINAL_RANK
        for j in _ORDINAL_RANK
    )
    if abs(exp_disagreement) < 1e-12:
        return 1.0 if abs(obs_disagreement) < 1e-12 else 0.0
    return round(1.0 - (obs_disagreement / exp_disagreement), 4)


def _binary_metrics(pairs: list[tuple[str, str]], positive: str = "完整") -> dict[str, Any]:
    n = len(pairs)
    tp = sum(1 for h, j in pairs if h == positive and j == positive)
    fp = sum(1 for h, j in pairs if h != positive and j == positive)
    fn = sum(1 for h, j in pairs if h == positive and j != positive)
    tn = sum(1 for h, j in pairs if h != positive and j != positive)
    accuracy = round((tp + tn) / n, 4) if n else None
    precision = round(tp / (tp + fp), 4) if (tp + fp) else None
    recall = round(tp / (tp + fn), 4) if (tp + fn) else None
    f1 = (
        round(2 * precision * recall / (precision + recall), 4)
        if precision is not None and recall is not None and (precision + recall) > 0
        else None
    )
    bin_pairs = [("pos" if h == positive else "neg", "pos" if j == positive else "neg") for h, j in pairs]
    return {
        "n": n,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "accuracy": accuracy,
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "cohens_kappa": _cohens_kappa(bin_pairs, ("pos", "neg")),
    }


def score_calibration(report: dict[str, Any], sheet: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(sheet, dict) or sheet.get("version") != "judge-calibration-sheet-v1":
        raise EvaluationContractError("Annotations file must be a judge-calibration-sheet-v1 JSON")
    raw_items = sheet.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise EvaluationContractError("Annotations sheet contains no items")

    judged = _extract_judged_items(report, only_critical=False)
    lookup = {(item["case"], item["run_id"], item["finding_id"]): item for item in judged}

    pairs: list[tuple[str, str]] = []
    critical_pairs: list[tuple[str, str]] = []
    confusion: dict[str, dict[str, int]] = {h: {j: 0 for j in VALID_STATES} for h in VALID_STATES}
    bias: Counter[str] = Counter()
    disagreements: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()

    for idx, entry in enumerate(raw_items, 1):
        if not isinstance(entry, dict):
            raise EvaluationContractError(f"Annotation item #{idx} must be an object")
        key = (str(entry.get("case", "")), str(entry.get("run_id", "")), str(entry.get("finding_id", "")))
        if key in seen_keys:
            raise EvaluationContractError(f"Duplicate annotation item for {key}")
        seen_keys.add(key)
        ref = lookup.get(key)
        if ref is None:
            raise EvaluationContractError(f"Annotation item not found in diagnosis report: {key}")
        human_state = entry.get("human_state")
        if human_state not in VALID_STATES:
            raise EvaluationContractError(
                f"Annotation item {entry.get('item_id', idx)} has invalid or empty human_state: {human_state!r}"
            )
        judge_state = ref["_judge_state"]
        pairs.append((human_state, judge_state))
        if ref["critical"]:
            critical_pairs.append((human_state, judge_state))
        confusion[human_state][judge_state] += 1
        if human_state == judge_state:
            bias["exact_match"] += 1
        else:
            h_rank = _ORDINAL_RANK.get(human_state)
            j_rank = _ORDINAL_RANK.get(judge_state)
            if h_rank is not None and j_rank is not None:
                bias["judge_lenient" if j_rank > h_rank else "judge_strict"] += 1
            else:
                bias["unjudged_disagreement"] += 1
            disagreements.append({
                "item_id": entry.get("item_id", f"item-{idx}"),
                "case": ref["case"],
                "run_id": ref["run_id"],
                "finding_id": ref["finding_id"],
                "critical": ref["critical"],
                "human_state": human_state,
                "judge_state": judge_state,
                "judge_reason": ref["_judge_reason"],
                "human_notes": str(entry.get("human_notes", "")),
            })

    exact_agreement = round(bias["exact_match"] / len(pairs), 4)
    return {
        "version": "judge-calibration-v1",
        "scored_at": utc_now(),
        "total_items": len(pairs),
        "critical_items": len(critical_pairs),
        "five_class": {
            "exact_agreement": exact_agreement,
            "cohens_kappa": _cohens_kappa(pairs, VALID_STATES),
            "linear_weighted_kappa": _linear_weighted_kappa(pairs),
            "confusion_matrix": confusion,
        },
        "binary_covered": _binary_metrics(pairs, positive="完整"),
        "critical_binary_covered": _binary_metrics(critical_pairs, positive="完整") if critical_pairs else None,
        "bias_breakdown": {
            "exact_match": bias["exact_match"],
            "judge_lenient": bias["judge_lenient"],
            "judge_strict": bias["judge_strict"],
            "unjudged_disagreement": bias["unjudged_disagreement"],
        },
        "disagreements": disagreements,
    }
