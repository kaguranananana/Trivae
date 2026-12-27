from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Mapping

from .contracts import (
    ADJUDICATION_PRIORITIES,
    CheckSeverity,
    CheckStatus,
    ComparisonStatus,
    ReviewType,
)
from .schema_utils import (
    _ContractBase,
    _mapping,
    _optional_text,
    _pick,
    _require,
    _require_array,
    _require_positive_int,
    _serialize_dataclass,
    _set_mappings,
    _set_optional_texts,
    _set_texts,
    _text,
    _texts,
)


@dataclass(frozen=True)
class DeterministicCheck(_ContractBase):
    name: str
    status: CheckStatus
    severity: CheckSeverity
    message: str
    evidence_references: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _set_texts(self, ("name", "message"), prefix="check ")
        _require(self.status in ("passed", "failed", "degraded", "not_applicable", "unknown"), "check status is invalid")
        _require(self.severity in ("hard", "diagnostic"), "check severity is invalid")
        object.__setattr__(self, "evidence_references", _texts(self.evidence_references, "check evidence_references"))

    @classmethod
    def from_dict(cls, value: object) -> DeterministicCheck:
        payload = _mapping(value, "deterministic_check")
        return cls(
            **_pick(
                payload,
                ("name", "status", "severity", "message", "evidence_references"),
                {"evidence_references": ()},
                tuples=("evidence_references",),
            )
        )


@dataclass(frozen=True)
class EvaluationRun(_ContractBase):
    run_id: str
    case_id: str
    case_version: int
    suite_id: str
    suite_version: int
    snapshot_id: str
    scope_identity: str
    variant_id: str
    query_request_id: str
    query_request: Mapping[str, object]
    terminal_status: str
    query_result: Mapping[str, object] | None
    answer_artifact_reference: str | None
    trace_id: str | None
    deterministic_checks: tuple[DeterministicCheck, ...]
    operational_measurements: Mapping[str, object]
    started_at: str
    completed_at: str
    execution_override: Mapping[str, object]
    exception_type: str | None = None
    exception_message: str | None = None

    def __post_init__(self) -> None:
        _set_texts(
            self,
            ("run_id", "case_id", "suite_id", "snapshot_id", "scope_identity", "variant_id", "query_request_id", "terminal_status", "started_at", "completed_at"),
        )
        for name in ("case_version", "suite_version"):
            _require_positive_int(getattr(self, name), f"{name} must be a positive integer")
        _set_mappings(self, ("query_request", "operational_measurements", "execution_override"))
        if self.query_result is not None:
            object.__setattr__(self, "query_result", _mapping(self.query_result, "query_result"))
        _set_optional_texts(self, ("answer_artifact_reference", "trace_id", "exception_type", "exception_message"))
        _require(
            isinstance(self.deterministic_checks, tuple) and all(isinstance(item, DeterministicCheck) for item in self.deterministic_checks),
            "deterministic_checks contains an invalid item",
        )

    @classmethod
    def from_dict(cls, value: object) -> EvaluationRun:
        payload = _mapping(value, "evaluation_run")
        checks = _require_array(payload.get("deterministic_checks", ()), "evaluation_run.deterministic_checks must be an array")
        return cls(
            **_pick(
                payload,
                (
                    "run_id", "case_id", "case_version", "suite_id", "suite_version", "snapshot_id",
                    "scope_identity", "variant_id", "query_request_id", "query_request", "terminal_status",
                    "query_result", "answer_artifact_reference", "trace_id", "operational_measurements",
                    "started_at", "completed_at", "execution_override", "exception_type", "exception_message",
                ),
                {"operational_measurements": {}, "execution_override": {}},
            ),
            deterministic_checks=tuple(DeterministicCheck.from_dict(item) for item in checks),
        )


@dataclass(frozen=True)
class EvaluationResult(_ContractBase):
    result_id: str
    run_id: str
    status: Literal["passed", "failed", "blocked", "not_reviewed"]
    quality_axes: Mapping[str, object]
    diagnosability: Mapping[str, object]
    operational_measurements: Mapping[str, object]
    review_ids: tuple[str, ...] = ()
    notes: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "result_id", _text(self.result_id, "result_id"))
        object.__setattr__(self, "run_id", _text(self.run_id, "result run_id"))
        _require(self.status in ("passed", "failed", "blocked", "not_reviewed"), "evaluation result status is invalid")
        _set_mappings(self, ("quality_axes", "diagnosability"))
        object.__setattr__(self, "operational_measurements", _mapping(self.operational_measurements, "result operational_measurements"))
        object.__setattr__(self, "review_ids", _texts(self.review_ids, "result review_ids"))
        object.__setattr__(self, "notes", _optional_text(self.notes, "result notes"))

    @classmethod
    def from_dict(cls, value: object) -> EvaluationResult:
        payload = _mapping(value, "evaluation_result")
        return cls(
            **_pick(
                payload,
                ("result_id", "run_id", "status", "quality_axes", "diagnosability", "operational_measurements", "review_ids", "notes"),
                {"quality_axes": {}, "diagnosability": {}, "operational_measurements": {}, "review_ids": ()},
                tuples=("review_ids",),
            )
        )


@dataclass(frozen=True)
class EvaluationReview:
    review_id: str
    run_id: str
    reviewer_type: ReviewType
    rubric_version: str
    quality_axes: Mapping[str, Mapping[str, object]]
    confidence: float | None
    notes: str | None
    disagreement: str | None
    needs_adjudication: bool
    created_at: str
    comparison_id: str | None = None
    diagnostics: tuple[Mapping[str, object], ...] = ()
    adjudication_priority: str | None = None

    def __post_init__(self) -> None:
        _set_texts(self, ("review_id", "run_id", "rubric_version", "created_at"))
        _require(self.reviewer_type in ("human", "model_assisted"), "reviewer_type is invalid")
        _require(isinstance(self.quality_axes, Mapping) and bool(self.quality_axes), "review quality_axes must not be empty")
        for axis, assessment in self.quality_axes.items():
            _text(axis, "quality axis")
            _mapping(assessment, f"quality_axes.{axis}")
        _require(
            self.confidence is None or (not isinstance(self.confidence, bool) and isinstance(self.confidence, (int, float)) and 0 <= self.confidence <= 1),
            "review confidence must be between 0 and 1",
        )
        _require(isinstance(self.needs_adjudication, bool), "needs_adjudication must be boolean")
        _require(self.adjudication_priority is None or self.adjudication_priority in ADJUDICATION_PRIORITIES, "adjudication_priority is invalid")
        _require(isinstance(self.diagnostics, tuple), "review diagnostics must be a tuple")
        object.__setattr__(self, "diagnostics", tuple(_mapping(item, "review diagnostic") for item in self.diagnostics))
        _set_optional_texts(self, ("notes", "disagreement", "comparison_id"), prefix="review ")

    def to_dict(self) -> dict[str, object]:
        return _serialize_dataclass(self, omit_none=("adjudication_priority",))

    @classmethod
    def from_dict(cls, value: object) -> EvaluationReview:
        payload = _mapping(value, "evaluation_review")
        axes = payload.get("quality_axes", {})
        _require(isinstance(axes, Mapping), "review quality_axes must be an object")
        return cls(
            **_pick(
                payload,
                ("review_id", "run_id", "reviewer_type", "rubric_version", "confidence", "notes", "disagreement", "needs_adjudication", "created_at", "comparison_id", "adjudication_priority"),
                {"needs_adjudication": False},
            ),
            quality_axes={str(key): _mapping(item, f"quality_axes.{key}") for key, item in axes.items()},
            diagnostics=tuple(_mapping(item, "review diagnostic") for item in payload.get("diagnostics", ())),
        )


@dataclass(frozen=True)
class PairedComparison(_ContractBase):
    comparison_id: str
    case_id: str
    case_version: int
    snapshot_id: str
    scope_identity: str
    baseline_variant_id: str
    candidate_variant_id: str
    baseline_run_ids: tuple[str, ...]
    candidate_run_ids: tuple[str, ...]
    variant_diff: Mapping[str, object]
    randomization_seed: str
    blind_order: tuple[Literal["A", "B"], ...]
    blind_assignment: Mapping[str, str] = field(default_factory=dict)
    status: ComparisonStatus = "pending_review"
    operational_diff: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _set_texts(
            self,
            ("comparison_id", "case_id", "snapshot_id", "scope_identity", "baseline_variant_id", "candidate_variant_id", "randomization_seed"),
        )
        _require(self.baseline_variant_id != self.candidate_variant_id, "baseline and candidate variants must differ")
        _require_positive_int(self.case_version, "comparison case_version must be a positive integer")
        for name in ("baseline_run_ids", "candidate_run_ids"):
            values = getattr(self, name)
            _require(isinstance(values, tuple) and bool(values) and all(isinstance(item, str) and bool(item) for item in values), f"comparison {name} must contain run IDs")
        _set_mappings(self, ("variant_diff", "operational_diff"), prefix="comparison ")
        _require(len(self.blind_order) == 2 and set(self.blind_order) == {"A", "B"}, "blind_order must contain A and B exactly once")
        assignment = _mapping(self.blind_assignment, "comparison blind_assignment")
        valid_assignments = (
            {"A": self.baseline_variant_id, "B": self.candidate_variant_id},
            {"A": self.candidate_variant_id, "B": self.baseline_variant_id},
        )
        _require(not assignment or assignment in valid_assignments, "blind_assignment must map A/B to baseline and candidate variants")
        object.__setattr__(self, "blind_assignment", assignment)
        _require(self.status in ("pending_review", "reviewed", "inconclusive", "invalid"), "comparison status is invalid")

    @classmethod
    def from_dict(cls, value: object) -> PairedComparison:
        payload = _mapping(value, "paired_comparison")
        order = _require_array(payload.get("blind_order", ()), "paired_comparison.blind_order must be an array")
        return cls(
            **_pick(
                payload,
                (
                    "comparison_id", "case_id", "case_version", "snapshot_id", "scope_identity",
                    "baseline_variant_id", "candidate_variant_id", "baseline_run_ids", "candidate_run_ids",
                    "variant_diff", "randomization_seed", "blind_assignment", "status", "operational_diff",
                ),
                {"baseline_run_ids": (), "candidate_run_ids": (), "variant_diff": {}, "blind_assignment": {}, "status": "pending_review", "operational_diff": {}},
                tuples=("baseline_run_ids", "candidate_run_ids"),
            ),
            blind_order=tuple(order),
        )
