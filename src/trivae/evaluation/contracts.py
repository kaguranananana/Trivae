"""Evaluation 的稳定事实契约。

本模块只定义 Case、Snapshot、Variant 关联的可序列化事实，不执行 Query。
运行逻辑由 ``runner.py`` 调用生产 Application，避免 Evaluation 形成第二套 Agent。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence, cast

from trivae.capabilities.contracts import ExecutionScope
from trivae.query.evidence import scope_snapshot

from .quality import QUALITY_AXES


class EvaluationContractError(ValueError):
    """Evaluation 输入或持久化对象违反公开契约。"""


class EvaluationSnapshotError(EvaluationContractError):
    """Canonical Dataset Snapshot 无法被可靠解析。"""


AnnotationCompleteness = Literal["exhaustive", "partial", "unknown"]
SnapshotStatus = Literal["available", "invalid", "restricted", "unavailable"]
ReferenceRelation = Literal["supports", "contradicts", "context"]
ReferenceSourceType = Literal["message", "structured"]
SuiteKind = Literal["design_seed", "core", "failure_regression", "calibration_slice"]
CheckStatus = Literal["passed", "failed", "degraded", "not_applicable", "unknown"]
CheckSeverity = Literal["hard", "diagnostic"]
ReviewType = Literal["human", "model_assisted"]
ComparisonStatus = Literal["pending_review", "reviewed", "inconclusive", "invalid"]

MAX_EVALUATION_TEXT_CHARS = 4_000
MAX_EVALUATION_ITEMS = 200
ADJUDICATION_PRIORITIES = ("high", "medium", "low", "none")


class _JSONMapping(dict[str, Any]):
    """JSON 解析边界的有界映射；具体字段仍由每个 contract 做运行时校验。"""

    def get(self, key: str, default: Any = None) -> Any:
        return super().get(key, default)


def utc_now() -> str:
    """生成带时区的稳定文本时间；Evaluation 不依赖本地时区。"""

    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _text(value: object, field_name: str, *, max_chars: int | None = MAX_EVALUATION_TEXT_CHARS) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EvaluationContractError(f"{field_name} must be a non-empty string")
    normalized = value.strip()
    if max_chars is not None and len(normalized) > max_chars:
        raise EvaluationContractError(f"{field_name} exceeds {max_chars} characters")
    return normalized


def _optional_text(value: object, field_name: str, *, max_chars: int | None = MAX_EVALUATION_TEXT_CHARS) -> str | None:
    return None if value is None else _text(value, field_name, max_chars=max_chars)


def _texts(values: Sequence[str], field_name: str) -> tuple[str, ...]:
    if isinstance(values, str) or not isinstance(values, (tuple, list)):
        raise EvaluationContractError(f"{field_name} must be an array of strings")
    return tuple(dict.fromkeys(_text(value, field_name) for value in values))


def _json_safe(value: object, field_name: str = "value", depth: int = 0) -> None:
    """验证 Evaluation metadata 是 bounded JSON 值，不存 SDK/DB 对象。"""

    if depth > 8:
        raise EvaluationContractError(f"{field_name} exceeds JSON nesting bound")
    if value is None or isinstance(value, (str, bool, int, float)):
        if isinstance(value, str) and len(value) > MAX_EVALUATION_TEXT_CHARS:
            raise EvaluationContractError(f"{field_name} exceeds {MAX_EVALUATION_TEXT_CHARS} characters")
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            raise EvaluationContractError(f"{field_name} must contain finite numbers")
        return
    if isinstance(value, Mapping):
        if len(value) > MAX_EVALUATION_ITEMS:
            raise EvaluationContractError(f"{field_name} contains too many object fields")
        for key, nested in value.items():
            if not isinstance(key, str) or not key:
                raise EvaluationContractError(f"{field_name} contains an invalid object key")
            _json_safe(nested, f"{field_name}.{key}", depth + 1)
        return
    if isinstance(value, (tuple, list)):
        if len(value) > MAX_EVALUATION_ITEMS:
            raise EvaluationContractError(f"{field_name} contains too many array items")
        for index, nested in enumerate(value):
            _json_safe(nested, f"{field_name}[{index}]", depth + 1)
        return
    raise EvaluationContractError(f"{field_name} contains unsupported value type {type(value).__name__}")


def _mapping(value: object, field_name: str) -> _JSONMapping:
    if not isinstance(value, Mapping):
        raise EvaluationContractError(f"{field_name} must be an object")
    _json_safe(value, field_name)
    return _JSONMapping(value)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise EvaluationContractError(message)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_positive_int(value: object, message: str) -> None:
    _require(_is_int(value) and cast(int, value) > 0, message)


def _require_array(value: object, message: str) -> Sequence[Any]:
    if not isinstance(value, (list, tuple)):
        raise EvaluationContractError(message)
    return value


def _set_texts(obj: object, names: Sequence[str], *, prefix: str = "") -> None:
    for name in names:
        object.__setattr__(obj, name, _text(getattr(obj, name), f"{prefix}{name}"))


def _set_optional_texts(obj: object, names: Sequence[str], *, prefix: str = "") -> None:
    for name in names:
        object.__setattr__(obj, name, _optional_text(getattr(obj, name), f"{prefix}{name}"))


def _set_mappings(obj: object, names: Sequence[str], *, prefix: str = "") -> None:
    for name in names:
        object.__setattr__(obj, name, _mapping(getattr(obj, name), f"{prefix}{name}"))


def _pick(
    payload: _JSONMapping,
    keys: Sequence[str],
    defaults: Mapping[str, Any] = {},
    *,
    tuples: Sequence[str] = (),
) -> dict[str, Any]:
    out = {k: payload.get(k, defaults[k]) if k in defaults else payload.get(k) for k in keys}
    for k in tuples:
        raw = out[k]
        out[k] = tuple(raw) if isinstance(raw, list) else raw
    return out


def _read_json_file(path: Path, label: str) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise EvaluationContractError(f"{label} cannot be read: {path}") from exc
    except json.JSONDecodeError as exc:
        raise EvaluationContractError(f"{label} is not valid JSON: {path}") from exc


def _write_json_file(path: Path, payload: Mapping[str, object], *, sort_keys: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=sort_keys, indent=2) + "\n", encoding="utf-8")


def _serialize_value(value: object) -> object:
    if isinstance(value, ExecutionScope):
        return scope_snapshot(value)
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return value.to_dict()
    if isinstance(value, Mapping):
        return {k: _serialize_value(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_serialize_value(item) for item in value]
    return value


def _serialize_dataclass(
    obj: Any, *, renames: Mapping[str, str] = {}, omit_none: Sequence[str] = ()
) -> dict[str, object]:
    return {
        renames.get(item.name, item.name): _serialize_value(val)
        for item in fields(obj)
        for val in (getattr(obj, item.name),)
        if not (val is None and item.name in omit_none)
    }


class _ContractBase:
    def to_dict(self) -> dict[str, object]:
        return _serialize_dataclass(self)


def scope_identity(scope: ExecutionScope) -> str:
    """为可信 Scope 生成稳定、可比较但不依赖对象地址的 identity。"""

    _require(isinstance(scope, ExecutionScope), "scope must be an ExecutionScope")
    return json.dumps(scope_snapshot(scope), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def scope_from_dict(value: object) -> ExecutionScope:
    """从 Case JSON 恢复生产使用的 ExecutionScope。"""

    payload = _mapping(value, "data_access_scope")
    sessions = payload.get("allowed_session_ids")
    _require(sessions is None or isinstance(sessions, (list, tuple)), "data_access_scope.allowed_session_ids must be an array or null")
    return ExecutionScope(
        allowed_session_ids=None if sessions is None else tuple(sessions),
        start_timestamp=payload.get("start_timestamp"),
        end_timestamp=payload.get("end_timestamp"),
        max_results=payload.get("max_results", 20),
    )


@dataclass(frozen=True)
class ReferenceProvenance(_ContractBase):
    """说明 Reference 如何在指定 Snapshot/Scope 内建立。"""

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
    """Finding 的一条语义化参考 Evidence，不只保存裸 message ID。"""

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
    """一个 Case 内可独立评审的 finding 及其完整度边界。"""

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
    """描述一次 Evaluation 所依据的数据条件，不复制 Canonical 正文。"""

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
        """从 Canonical SQLite 建立不含正文的 deterministic manifest。"""

        if status != "available":
            raise EvaluationSnapshotError("database snapshot inspection requires status=available")
        resolved = database_path.resolve()
        if not resolved.exists():
            raise EvaluationSnapshotError(f"canonical database is unavailable: {database_path}")
        try:
            connection = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True)
            connection.row_factory = sqlite3.Row
        except sqlite3.Error as exc:
            raise EvaluationSnapshotError("canonical database cannot be opened read-only") from exc
        try:
            tables = {str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
            missing = sorted({"sources", "messages", "import_batches"} - tables)
            if missing:
                raise EvaluationSnapshotError(f"canonical schema is incomplete: missing {missing!r}")
            cols = ("source_id", "file_name", "adapter", "format_version", "platform", "external_chat_id")
            source_rows = connection.execute(f"SELECT {', '.join(cols)} FROM sources ORDER BY source_id").fetchall()
            sources = [{col: row[col] for col in cols} for row in source_rows]
            count_row = connection.execute(
                "SELECT COUNT(*) AS message_count, MIN(timestamp) AS first_timestamp, MAX(timestamp) AS last_timestamp FROM messages"
            ).fetchone()
            if count_row is None:
                raise EvaluationSnapshotError("canonical message aggregate returned no row")
            lexical_present = "messages_fts" in tables
            lexical_count = None
            if lexical_present:
                lexical_row = connection.execute("SELECT COUNT(*) AS count FROM messages_fts").fetchone()
                if lexical_row is None:
                    raise EvaluationSnapshotError("lexical index count returned no row")
                lexical_count = int(lexical_row["count"])
            manifest: dict[str, object] = {
                "schema_version": "canonical-m1-v1",
                "sources": sources,
                "message_count": int(count_row["message_count"]),
                "first_timestamp": count_row["first_timestamp"],
                "last_timestamp": count_row["last_timestamp"],
                "lexical_index": {"present": lexical_present, "message_count": lexical_count},
            }
        except sqlite3.Error as exc:
            raise EvaluationSnapshotError("canonical snapshot query failed") from exc
        finally:
            connection.close()

        source_identity = json.dumps(sources, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        deterministic_fingerprint = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        first_ts = cast(int | None, manifest["first_timestamp"])
        last_ts = cast(int | None, manifest["last_timestamp"])
        return cls(
            snapshot_id=(
                f"snapshot-v1:messages={manifest['message_count']}:first={first_ts}:last={last_ts}:"
                f"sources={len(sources)}:lexical={manifest['lexical_index']}"
            ),
            canonical_database_identity=f"sqlite-canonical-v1:sources={source_identity}",
            schema_version="canonical-m1-v1",
            source_identity=source_identity,
            message_count=cast(int, manifest["message_count"]),
            relevant_time_range=(None if first_ts is None else int(first_ts), None if last_ts is None else int(last_ts)),
            deterministic_fingerprint=deterministic_fingerprint,
            created_at=created_at or utc_now(),
            status="available",
            manifest=manifest,
        )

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
    """规定质量轴和人工复核边界，不给出总分。"""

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
    """记录 Case 由何种可靠流程建立。"""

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
    """Evaluation 的 canonical truth；不以唯一 expected answer 作为 Ground Truth。"""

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
    """Suite 对 Case 的 versioned reference，不复制 Case truth。"""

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
    """版本化 Case 清单；Suite 不承载独立的 Truth。"""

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
    """Select exact Case versions without changing the versioned Suite identity."""

    if identities is None:
        return suite.case_references
    _require(not isinstance(identities, str) and isinstance(identities, (list, tuple)) and bool(identities), "selected cases must be a non-empty array of Case identities")
    available = {reference.identity for reference in suite.case_references}
    _require(all(isinstance(item, str) and item in available for item in identities), "selected Case identity is not in the Suite")
    _require(len(set(identities)) == len(identities), "selected Case identities must be unique")
    chosen = set(identities)
    return tuple(reference for reference in suite.case_references if reference.identity in chosen)


@dataclass(frozen=True)
class DeterministicCheck(_ContractBase):
    """一条自动检查事实；质量判断不混入这里。"""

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
    """一次不可合并的真实执行记录；Trace 只保存 reference。"""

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

    @property
    def has_hard_failure(self) -> bool:
        return any(item.severity == "hard" and item.status == "failed" for item in self.deterministic_checks)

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
    """Run 的结果投影；质量轴和 diagnosability 分开保存。"""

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
    """人工或辅助 Judge 的结构化质量轴评审。"""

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
    """同 Case/Snapshot/Scope 下 Baseline 与 Candidate 的配对事实。"""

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
