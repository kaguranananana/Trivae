from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence, cast

from trivae.capabilities.contracts import ExecutionScope

from .schema_utils import (
    MAX_EVALUATION_ITEMS,
    MAX_EVALUATION_TEXT_CHARS,
    EvaluationContractError,
    EvaluationSnapshotError,
    _ContractBase,
    _is_int,
    _json_safe,
    _JSONMapping,
    _mapping,
    _optional_text,
    _pick,
    _read_json_file,
    _require,
    _require_array,
    _require_positive_int,
    _serialize_dataclass,
    _set_texts,
    _text,
    _texts,
    _write_json_file,
    scope_from_dict,
    scope_identity,
    utc_now,
)

QUALITY_AXES = (
    "retrieval_recall",
    "evidence_coverage",
    "citation_validity",
    "claim_evidence_entailment",
    "enumeration_completeness",
    "overclaim_unsupported_inference",
    "user_facing_readability",
)

AnnotationCompleteness = Literal["exhaustive", "partial", "unknown"]
SnapshotStatus = Literal["available", "invalid", "restricted", "unavailable"]
ReferenceRelation = Literal["supports", "contradicts", "context"]
ReferenceSourceType = Literal["message", "structured"]
SuiteKind = Literal["design_seed", "core", "failure_regression", "calibration_slice"]
CheckStatus = Literal["passed", "failed", "degraded", "not_applicable", "unknown"]
CheckSeverity = Literal["hard", "diagnostic"]
ReviewType = Literal["human", "model_assisted"]
ComparisonStatus = Literal["pending_review", "reviewed", "inconclusive", "invalid"]

ADJUDICATION_PRIORITIES = ("high", "medium", "low", "none")


@dataclass(frozen=True)
class ReferenceProvenance(_ContractBase):
    source: str
    created_at: str
    method: str
    snapshot_id: str
    scope_identity: str
    adjudicated: bool = False
    limitations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _set_texts(self, ("source", "created_at", "method", "snapshot_id", "scope_identity"), prefix="reference provenance ")
        _require(isinstance(self.adjudicated, bool), "reference provenance adjudicated must be boolean")
        object.__setattr__(self, "limitations", _texts(self.limitations, "reference provenance limitations"))

    @classmethod
    def from_dict(cls, value: object) -> ReferenceProvenance:
        payload = _mapping(value, "reference_provenance")
        return cls(
            **_pick(
                payload,
                ("source", "created_at", "method", "snapshot_id", "scope_identity", "adjudicated", "limitations"),
                {"adjudicated": False, "limitations": ()},
                tuples=("limitations",),
            )
        )


@dataclass(frozen=True)
class ReferenceEvidence(_ContractBase):
    evidence_id: str
    relation: ReferenceRelation
    source_type: ReferenceSourceType
    locator: Mapping[str, object]
    why_relevant: str
    provenance: ReferenceProvenance

    def __post_init__(self) -> None:
        _set_texts(self, ("evidence_id", "why_relevant"), prefix="reference evidence ")
        _require(self.relation in ("supports", "contradicts", "context"), "reference evidence relation is invalid")
        _require(self.source_type in ("message", "structured"), "reference evidence source_type is invalid")
        locator = _mapping(self.locator, "reference evidence locator")
        _require(bool(locator), "reference evidence locator must not be empty")
        object.__setattr__(self, "locator", locator)
        _require(isinstance(self.provenance, ReferenceProvenance), "reference evidence provenance is invalid")

    @classmethod
    def from_dict(cls, value: object) -> ReferenceEvidence:
        payload = _mapping(value, "reference_evidence")
        return cls(
            **_pick(payload, ("evidence_id", "relation", "source_type", "locator", "why_relevant")),
            provenance=ReferenceProvenance.from_dict(payload.get("provenance")),
        )


@dataclass(frozen=True)
class ReferenceFinding(_ContractBase):
    finding_id: str
    criterion: str
    expected_semantics: str
    reference_evidence: tuple[ReferenceEvidence, ...]
    annotation_completeness: AnnotationCompleteness
    provenance: ReferenceProvenance
    known_limitations: tuple[str, ...] = ()
    critical: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "finding_id", _text(self.finding_id, "finding_id"))
        object.__setattr__(self, "criterion", _text(self.criterion, "finding criterion"))
        object.__setattr__(self, "expected_semantics", _text(self.expected_semantics, "expected_semantics"))
        _require(self.annotation_completeness in ("exhaustive", "partial", "unknown"), "annotation_completeness must be exhaustive, partial, or unknown")
        _require(isinstance(self.reference_evidence, tuple), "reference_evidence must be a tuple")
        _require(all(isinstance(item, ReferenceEvidence) for item in self.reference_evidence), "reference_evidence contains an invalid item")
        _require(len({item.evidence_id for item in self.reference_evidence}) == len(self.reference_evidence), "reference evidence IDs must be unique within a finding")
        _require(isinstance(self.provenance, ReferenceProvenance), "finding provenance is invalid")
        for evidence in self.reference_evidence:
            _require(evidence.provenance.snapshot_id == self.provenance.snapshot_id, "reference evidence Snapshot differs from its Finding provenance")
            _require(evidence.provenance.scope_identity == self.provenance.scope_identity, "reference evidence Scope differs from its Finding provenance")
        _require(isinstance(self.critical, bool), "finding critical must be boolean")
        object.__setattr__(self, "known_limitations", _texts(self.known_limitations, "known_limitations"))

    @classmethod
    def from_dict(cls, value: object) -> ReferenceFinding:
        payload = _mapping(value, "reference_finding")
        evidence = _require_array(payload.get("reference_evidence", ()), "reference_finding.reference_evidence must be an array")
        return cls(
            **_pick(
                payload,
                ("finding_id", "criterion", "expected_semantics", "annotation_completeness", "known_limitations", "critical"),
                {"known_limitations": (), "critical": False},
                tuples=("known_limitations",),
            ),
            reference_evidence=tuple(ReferenceEvidence.from_dict(item) for item in evidence),
            provenance=ReferenceProvenance.from_dict(payload.get("provenance")),
        )


@dataclass(frozen=True)
class DatasetSnapshot(_ContractBase):
    snapshot_id: str
    canonical_database_identity: str
    schema_version: str
    source_identity: str
    message_count: int
    relevant_time_range: tuple[int | None, int | None]
    deterministic_fingerprint: str
    created_at: str
    status: SnapshotStatus = "available"
    manifest: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        unbounded = {"canonical_database_identity", "source_identity", "deterministic_fingerprint"}
        for name in ("snapshot_id", "canonical_database_identity", "schema_version", "source_identity", "deterministic_fingerprint", "created_at"):
            object.__setattr__(self, name, _text(getattr(self, name), name, max_chars=None if name in unbounded else MAX_EVALUATION_TEXT_CHARS))
        _require(_is_int(self.message_count) and self.message_count >= 0, "snapshot message_count must be a non-negative integer")
        _require(
            isinstance(self.relevant_time_range, tuple)
            and len(self.relevant_time_range) == 2
            and all(item is None or _is_int(item) for item in self.relevant_time_range),
            "snapshot relevant_time_range must contain two integer values or nulls",
        )
        start, end = self.relevant_time_range
        _require(start is None or end is None or start <= end, "snapshot relevant_time_range is reversed")
        _require(self.status in ("available", "invalid", "restricted", "unavailable"), "snapshot status is invalid")
        _require(isinstance(self.manifest, Mapping), "snapshot manifest must be an object")
        manifest = dict(self.manifest)
        sources = manifest.pop("sources", None)
        _json_safe(manifest, "snapshot manifest")
        if sources is not None:
            checked_sources = _require_array(sources, "snapshot manifest.sources must be an array")
            manifest["sources"] = [dict(_mapping(source, "snapshot manifest source")) for source in checked_sources]
        object.__setattr__(self, "manifest", _JSONMapping(manifest))

    @classmethod
    def from_database(
        cls, database_path: Path, *, status: SnapshotStatus = "available", created_at: str | None = None
    ) -> DatasetSnapshot:
        from .frozen_data import inspect_database_snapshot

        return cls(**inspect_database_snapshot(database_path, status=status, created_at=created_at))

    @classmethod
    def from_dict(cls, value: object) -> DatasetSnapshot:
        _require(isinstance(value, Mapping), "dataset_snapshot must be an object")
        payload = _JSONMapping(cast(Mapping[str, Any], value))
        time_range = _require_array(payload.get("relevant_time_range"), "dataset_snapshot.relevant_time_range must be an array")
        return cls(
            **_pick(
                payload,
                (
                    "snapshot_id", "canonical_database_identity", "schema_version", "source_identity",
                    "message_count", "deterministic_fingerprint", "created_at", "status", "manifest",
                ),
                {"status": "available", "manifest": {}},
            ),
            relevant_time_range=tuple(time_range),
        )


@dataclass(frozen=True)
class ReviewPolicy(_ContractBase):
    rubric_version: str = "m7-v1"
    reviewer_types: tuple[ReviewType, ...] = ("human",)
    quality_axes: tuple[str, ...] = QUALITY_AXES
    blind_pairwise: bool = True
    human_adjudication_on_disagreement: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "rubric_version", _text(self.rubric_version, "review rubric_version"))
        reviewers = _texts(self.reviewer_types, "review reviewer_types")
        _require(all(item in ("human", "model_assisted") for item in reviewers), "review reviewer_types contains an unsupported type")
        _require("human" in reviewers, "review policy must support human review")
        object.__setattr__(self, "reviewer_types", reviewers)
        object.__setattr__(self, "quality_axes", _texts(self.quality_axes, "review quality_axes"))
        _require(bool(self.quality_axes), "review quality_axes must not be empty")
        _require(
            isinstance(self.blind_pairwise, bool) and isinstance(self.human_adjudication_on_disagreement, bool),
            "review policy boolean fields must be boolean",
        )

    @classmethod
    def from_dict(cls, value: object) -> ReviewPolicy:
        payload = _mapping(value, "review_policy")
        return cls(
            **_pick(
                payload,
                ("rubric_version", "reviewer_types", "quality_axes", "blind_pairwise", "human_adjudication_on_disagreement"),
                {
                    "rubric_version": "m7-v1",
                    "reviewer_types": ("human",),
                    "quality_axes": QUALITY_AXES,
                    "blind_pairwise": True,
                    "human_adjudication_on_disagreement": True,
                },
                tuples=("reviewer_types", "quality_axes"),
            )
        )


@dataclass(frozen=True)
class CaseProvenance(_ContractBase):
    source: str
    method: str
    created_at: str
    notes: str | None = None

    def __post_init__(self) -> None:
        _set_texts(self, ("source", "method", "created_at"), prefix="case provenance ")
        object.__setattr__(self, "notes", _optional_text(self.notes, "case provenance notes"))

    @classmethod
    def from_dict(cls, value: object) -> CaseProvenance:
        payload = _mapping(value, "case provenance")
        return cls(**_pick(payload, ("source", "method", "created_at", "notes")))


@dataclass(frozen=True)
class EvaluationCaseBundle(_ContractBase):
    case_id: str
    version: int
    suite_tags: tuple[str, ...]
    dataset_snapshot: DatasetSnapshot
    data_access_scope: ExecutionScope
    query: str
    locale: str = "zh-CN"
    time_context: Mapping[str, object] | None = None
    reference_findings: tuple[ReferenceFinding, ...] = ()
    uncertainty_constraints: tuple[str, ...] = ()
    negative_constraints: tuple[str, ...] = ()
    critical_requirements: tuple[str, ...] = ()
    diagnostic_expectations: Mapping[str, object] | None = None
    review_policy: ReviewPolicy = field(default_factory=ReviewPolicy)
    provenance: CaseProvenance = field(default_factory=lambda: CaseProvenance("unknown", "unknown", utc_now()))
    schema_version: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "case_id", _text(self.case_id, "case_id"))
        _require_positive_int(self.version, "case version must be a positive integer")
        _require(_is_int(self.schema_version) and self.schema_version == 1, "unsupported evaluation case schema_version")
        object.__setattr__(self, "suite_tags", _texts(self.suite_tags, "suite_tags"))
        _require(isinstance(self.dataset_snapshot, DatasetSnapshot), "dataset_snapshot is invalid")
        _require(isinstance(self.data_access_scope, ExecutionScope), "data_access_scope is invalid")
        _set_texts(self, ("query", "locale"), prefix="case ")
        for attr in ("time_context", "diagnostic_expectations"):
            if getattr(self, attr) is not None:
                object.__setattr__(self, attr, _mapping(getattr(self, attr), attr))
        _require(isinstance(self.reference_findings, tuple), "reference_findings must be a tuple")
        _require(all(isinstance(item, ReferenceFinding) for item in self.reference_findings), "reference_findings contains an invalid item")
        _require(len({item.finding_id for item in self.reference_findings}) == len(self.reference_findings), "finding IDs must be unique within a Case version")
        expected_scope = scope_identity(self.data_access_scope)
        for finding in self.reference_findings:
            _require(finding.provenance.snapshot_id == self.dataset_snapshot.snapshot_id, "Finding provenance Snapshot does not match the Case Snapshot")
            _require(finding.provenance.scope_identity == expected_scope, "Finding provenance Scope does not match the Case Scope")
        for attr in ("uncertainty_constraints", "negative_constraints", "critical_requirements"):
            object.__setattr__(self, attr, _texts(getattr(self, attr), attr))
        _require(isinstance(self.review_policy, ReviewPolicy), "review_policy is invalid")
        _require(isinstance(self.provenance, CaseProvenance), "case provenance is invalid")

    @property
    def identity(self) -> str:
        return f"{self.case_id}@v{self.version}"

    @classmethod
    def from_dict(cls, value: object) -> EvaluationCaseBundle:
        _require(isinstance(value, Mapping), "evaluation_case must be an object")
        payload = _JSONMapping(cast(Mapping[str, Any], value))
        findings = _require_array(payload.get("reference_findings", ()), "reference_findings must be an array")
        return cls(
            **_pick(
                payload,
                (
                    "schema_version", "case_id", "version", "suite_tags", "query", "locale",
                    "time_context", "uncertainty_constraints", "negative_constraints",
                    "critical_requirements", "diagnostic_expectations",
                ),
                {
                    "schema_version": 1,
                    "suite_tags": (),
                    "locale": "zh-CN",
                    "uncertainty_constraints": (),
                    "negative_constraints": (),
                    "critical_requirements": (),
                },
                tuples=("suite_tags", "uncertainty_constraints", "negative_constraints", "critical_requirements"),
            ),
            dataset_snapshot=DatasetSnapshot.from_dict(payload.get("dataset_snapshot")),
            data_access_scope=scope_from_dict(payload.get("data_access_scope")),
            reference_findings=tuple(ReferenceFinding.from_dict(item) for item in findings),
            review_policy=ReviewPolicy.from_dict(payload.get("review_policy", {})),
            provenance=CaseProvenance.from_dict(payload.get("provenance")),
        )

    @classmethod
    def from_json(cls, path: Path) -> EvaluationCaseBundle:
        return cls.from_dict(_read_json_file(path, "case JSON"))

    def to_json(self, path: Path) -> None:
        _write_json_file(path, self.to_dict())


@dataclass(frozen=True)
class CaseReference:
    case_id: str
    case_version: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "case_id", _text(self.case_id, "suite case_id"))
        _require_positive_int(self.case_version, "suite case_version must be a positive integer")

    @property
    def identity(self) -> str:
        return f"{self.case_id}@v{self.case_version}"

    def to_dict(self) -> dict[str, object]:
        return {"case_id": self.case_id, "version": self.case_version}

    @classmethod
    def from_dict(cls, value: object) -> CaseReference:
        payload = _mapping(value, "suite case reference")
        return cls(payload.get("case_id"), payload.get("version"))


@dataclass(frozen=True)
class EvaluationSuite:
    suite_id: str
    version: int
    kind: SuiteKind
    case_references: tuple[CaseReference, ...]
    description: str
    created_at: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "suite_id", _text(self.suite_id, "suite_id"))
        _require_positive_int(self.version, "suite version must be a positive integer")
        _require(self.kind in ("design_seed", "core", "failure_regression", "calibration_slice"), "suite kind is invalid")
        _require(isinstance(self.case_references, tuple) and bool(self.case_references), "suite must contain at least one Case reference")
        _require(all(isinstance(item, CaseReference) for item in self.case_references), "suite case_references contains an invalid item")
        _require(len({item.identity for item in self.case_references}) == len(self.case_references), "suite Case references must be unique")
        _set_texts(self, ("description", "created_at"), prefix="suite ")

    @property
    def identity(self) -> str:
        return f"{self.suite_id}@v{self.version}"

    def to_dict(self) -> dict[str, object]:
        return _serialize_dataclass(self, renames={"case_references": "cases"})

    @classmethod
    def from_dict(cls, value: object) -> EvaluationSuite:
        payload = _mapping(value, "evaluation_suite")
        cases = _require_array(payload.get("cases", ()), "suite cases must be an array")
        return cls(
            **_pick(payload, ("suite_id", "version", "kind", "description", "created_at")),
            case_references=tuple(CaseReference.from_dict(item) for item in cases),
        )

    @classmethod
    def from_json(cls, path: Path) -> EvaluationSuite:
        return cls.from_dict(_read_json_file(path, "suite JSON"))


def select_suite_references(suite: EvaluationSuite, identities: Sequence[str] | None) -> tuple[CaseReference, ...]:
    if identities is None:
        return suite.case_references
    _require(not isinstance(identities, str) and isinstance(identities, (list, tuple)) and bool(identities), "selected cases must be a non-empty array of Case identities")
    available = {reference.identity for reference in suite.case_references}
    _require(all(isinstance(item, str) and item in available for item in identities), "selected Case identity is not in the Suite")
    _require(len(set(identities)) == len(identities), "selected Case identities must be unique")
    chosen = set(identities)
    return tuple(reference for reference in suite.case_references if reference.identity in chosen)


from .run_contracts import (  # noqa: E402
    DeterministicCheck,
    EvaluationResult,
    EvaluationReview,
    EvaluationRun,
    PairedComparison,
)

__all__ = [
    "ADJUDICATION_PRIORITIES",
    "AnnotationCompleteness",
    "CaseProvenance",
    "CaseReference",
    "CheckSeverity",
    "CheckStatus",
    "ComparisonStatus",
    "DatasetSnapshot",
    "DeterministicCheck",
    "EvaluationCaseBundle",
    "EvaluationContractError",
    "EvaluationResult",
    "EvaluationReview",
    "EvaluationRun",
    "EvaluationSnapshotError",
    "EvaluationSuite",
    "MAX_EVALUATION_ITEMS",
    "MAX_EVALUATION_TEXT_CHARS",
    "PairedComparison",
    "QUALITY_AXES",
    "ReferenceEvidence",
    "ReferenceFinding",
    "ReferenceProvenance",
    "ReferenceRelation",
    "ReferenceSourceType",
    "ReviewPolicy",
    "ReviewType",
    "SnapshotStatus",
    "SuiteKind",
    "scope_from_dict",
    "scope_identity",
    "select_suite_references",
    "utc_now",
]
