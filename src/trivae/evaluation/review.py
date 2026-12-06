"""Blind paired comparison 与 M6 failure regression 映射。"""

from __future__ import annotations

import random
import uuid
from typing import Mapping

from .contracts import (
    EvaluationCaseBundle,
    EvaluationContractError,
    EvaluationRun,
    PairedComparison,
)
from .variant import ControlledVariant, variant_diff


def create_paired_comparison(
    *,
    case: EvaluationCaseBundle,
    baseline_variant: ControlledVariant,
    candidate_variant: ControlledVariant,
    baseline_runs: tuple[EvaluationRun, ...],
    candidate_runs: tuple[EvaluationRun, ...],
    randomization_seed: str | None = None,
) -> PairedComparison:
    """验证配对条件后生成 blind A/B identity；质量判断前不暴露 Variant 标签。"""

    if not baseline_runs or not candidate_runs:
        raise EvaluationContractError("paired comparison requires baseline and candidate Runs")
    if len(baseline_runs) != len(candidate_runs):
        raise EvaluationContractError("paired comparison requires equal repetition counts")
    all_runs = (*baseline_runs, *candidate_runs)
    for run in all_runs:
        if run.case_id != case.case_id or run.case_version != case.version:
            raise EvaluationContractError("paired comparison requires the same Case version")
        if run.snapshot_id != case.dataset_snapshot.snapshot_id:
            raise EvaluationContractError("paired comparison requires the same Dataset Snapshot")
        if run.scope_identity != baseline_runs[0].scope_identity:
            raise EvaluationContractError("paired comparison requires the same Data Access Scope")
    if baseline_runs[0].scope_identity != candidate_runs[0].scope_identity:
        raise EvaluationContractError("baseline and candidate Scope identities differ")
    if any(run.variant_id != baseline_variant.variant_id for run in baseline_runs):
        raise EvaluationContractError("baseline Run variant identity does not match Baseline Variant")
    if any(run.variant_id != candidate_variant.variant_id for run in candidate_runs):
        raise EvaluationContractError("candidate Run variant identity does not match Candidate Variant")
    seed = randomization_seed or f"randomization:{uuid.uuid4().hex}"
    rng = random.Random(seed)
    baseline_first = rng.choice((True, False))
    assignment = (
        {"A": baseline_variant.variant_id, "B": candidate_variant.variant_id}
        if baseline_first
        else {"A": candidate_variant.variant_id, "B": baseline_variant.variant_id}
    )
    return PairedComparison(
        comparison_id=f"comparison:{case.case_id}:v{case.version}:{uuid.uuid4().hex}",
        case_id=case.case_id,
        case_version=case.version,
        snapshot_id=case.dataset_snapshot.snapshot_id,
        scope_identity=baseline_runs[0].scope_identity,
        baseline_variant_id=baseline_variant.variant_id,
        candidate_variant_id=candidate_variant.variant_id,
        baseline_run_ids=tuple(run.run_id for run in baseline_runs),
        candidate_run_ids=tuple(run.run_id for run in candidate_runs),
        variant_diff=variant_diff(baseline_variant, candidate_variant),
        randomization_seed=seed,
        blind_order=("A", "B") if baseline_first else ("B", "A"),
        blind_assignment=assignment,
    )


# 这些是 M6 已记录 Failure 的回归映射，不自动代表每一项都是昂贵 E2E Case。
M6_FAILURE_REGRESSION_MAP: Mapping[str, Mapping[str, object]] = {
    "failure_a_deepseek_trusted_limit": {
        "layer": "contract_regression",
        "owner": "tool_contract",
        "failure": "INVALID_ARGUMENT",
        "requirement": "provider schema exposes trusted maximum; legal input succeeds and illegal input remains rejected",
    },
    "failure_b_mixed_provenance": {
        "layer": "contract_regression",
        "owner": "citation",
        "failure": "UNRESOLVED_MESSAGE_SOURCE",
        "requirement": "self-contained provenance succeeds; mixed locator remains rejected",
    },
    "failure_c_router_degraded": {"layer": "integration_regression", "owner": "router"},
    "failure_c_planner_failed_continue": {"layer": "integration_regression", "owner": "planner"},
    "failure_c_tool_contract_error": {"layer": "contract_regression", "owner": "tool_contract"},
    "failure_c_retrieval_partial_unavailable": {"layer": "integration_regression", "owner": "retrieval"},
    "failure_c_citation_failure": {"layer": "integration_regression", "owner": "citation"},
    "failure_c_conversation_commit_failure": {"layer": "integration_regression", "owner": "conversation_commit"},
    "failure_c_missing_trace_terminal": {"layer": "contract_regression", "owner": "evaluation_infrastructure"},
    "failure_c_trace_store_failure": {"layer": "integration_regression", "owner": "evaluation_infrastructure"},
    "failure_c_privacy_redaction": {"layer": "contract_regression", "owner": "evaluation_infrastructure"},
}
