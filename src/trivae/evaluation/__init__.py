"""Trivae Evaluation / Regression public contracts and services."""

from .checks import (
    build_evaluation_result,
    operational_measurements,
    query_result_snapshot,
    run_deterministic_checks,
)
from .contracts import (
    CaseProvenance,
    CaseReference,
    DatasetSnapshot,
    DeterministicCheck,
    EvaluationCaseBundle,
    EvaluationContractError,
    EvaluationResult,
    EvaluationReview,
    EvaluationRun,
    EvaluationSnapshotError,
    EvaluationSuite,
    FailureDiagnosis,
    PairedComparison,
    ReferenceEvidence,
    ReferenceFinding,
    ReferenceProvenance,
    ReviewPacket,
    ReviewPolicy,
    scope_identity,
)
from .quality import QUALITY_AXES
from .review import (
    M6_FAILURE_REGRESSION_MAP,
    build_review_packet,
    create_failure_diagnosis,
    create_paired_comparison,
)
from .runner import EvaluationRunner
from .store import EvaluationStore, EvaluationStoreError, SQLiteEvaluationStore
from .variant import ControlledVariant, variant_diff

__all__ = [
    "CaseProvenance",
    "CaseReference",
    "ControlledVariant",
    "DatasetSnapshot",
    "DeterministicCheck",
    "EvaluationCaseBundle",
    "EvaluationContractError",
    "EvaluationResult",
    "EvaluationReview",
    "EvaluationRun",
    "EvaluationRunner",
    "EvaluationSnapshotError",
    "EvaluationStore",
    "EvaluationStoreError",
    "EvaluationSuite",
    "FailureDiagnosis",
    "M6_FAILURE_REGRESSION_MAP",
    "QUALITY_AXES",
    "PairedComparison",
    "ReferenceEvidence",
    "ReferenceFinding",
    "ReferenceProvenance",
    "ReviewPacket",
    "ReviewPolicy",
    "SQLiteEvaluationStore",
    "build_evaluation_result",
    "build_review_packet",
    "create_failure_diagnosis",
    "create_paired_comparison",
    "operational_measurements",
    "query_result_snapshot",
    "run_deterministic_checks",
    "scope_identity",
    "variant_diff",
]
