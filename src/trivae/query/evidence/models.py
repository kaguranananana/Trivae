from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal, Mapping, TypeAlias

from trivae.query.evidence.types import (
    _MISSING_STRUCTURED_VALUE,
    MAX_ANSWER_CHARS,
    MAX_CITATION_BINDINGS,
    MAX_CONTENT_BLOCKS,
    MAX_DISPLAY_CHARS,
    MAX_EVIDENCE_ITEMS,
    MAX_SAFE_EXCERPT_CHARS,
    MAX_SOURCE_URL_CHARS,
    MAX_SOURCE_URLS,
    MAX_SOURCES_PER_EVIDENCE,
    EvidenceSufficiency,
    SourceInspectionError,
    SourceRelation,
    StructuredLocatorKind,
    _check_bounded_value,
    _check_tuple_of,
    _diagnostic_texts,
    _is_int,
    _limitations,
    _model_error,
    _normalize_retrieval_coverage,
    _normalize_time_range_snapshot,
    _optional_text,
    _require,
    _set_texts,
    _text,
    _text_tuple,
    _validate_content_range,
    extract_urls,
)
from trivae.retrieval.structured import ForwardProvenance, MessageProjection


@dataclass(frozen=True)
class FinalizationErrorInfo:
    code: str
    message: str
    path: str | None = None


FinalizationStatus = Literal["valid", "degraded", "failed"]


@dataclass(frozen=True)
class FinalizationDiagnostics:
    status: FinalizationStatus
    user_answer_preserved: bool
    error_code: str | None = None
    error_path: str | None = None
    degradation_codes: tuple[str, ...] = ()
    dropped_field_count: int = 0
    dropped_field_paths: tuple[str, ...] = ()
    dropped_citation_count: int = 0
    normalization_count: int = 0
    validated_citation_count: int = 0

    def __post_init__(self) -> None:
        _require(self.status in {"valid", "degraded", "failed"}, "finalization status is invalid")
        _require(isinstance(self.user_answer_preserved, bool), "user_answer_preserved must be a boolean")
        object.__setattr__(self, "error_code", _optional_text("finalization error_code", self.error_code, max_chars=128))
        object.__setattr__(self, "error_path", _optional_text("finalization error_path", self.error_path, max_chars=256))
        object.__setattr__(self, "degradation_codes", _diagnostic_texts(self.degradation_codes, "degradation_codes", max_chars=128))
        object.__setattr__(self, "dropped_field_paths", _diagnostic_texts(self.dropped_field_paths, "dropped_field_paths", max_chars=256))
        for name in ("dropped_field_count", "dropped_citation_count", "normalization_count", "validated_citation_count"):
            val = getattr(self, name)
            _require(_is_int(val) and val >= 0, f"{name} must be a non-negative integer")

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "user_answer_preserved": self.user_answer_preserved,
            "error_code": self.error_code,
            "error_path": self.error_path,
            "degradation_codes": list(self.degradation_codes),
            "dropped_field_count": self.dropped_field_count,
            "dropped_field_paths": list(self.dropped_field_paths),
            "dropped_citation_count": self.dropped_citation_count,
            "normalization_count": self.normalization_count,
            "validated_citation_count": self.validated_citation_count,
        }


@dataclass(frozen=True)
class FinalizationResult:
    artifact: AnswerArtifact | None
    diagnostics: FinalizationDiagnostics
    error: FinalizationErrorInfo | None = None

    def __post_init__(self) -> None:
        _require(isinstance(self.diagnostics, FinalizationDiagnostics), "finalization diagnostics are invalid")
        if self.diagnostics.status == "failed":
            _require(self.artifact is None and self.error is not None, "failed finalization requires error and no artifact")
        else:
            _require(self.artifact is not None and self.error is None, "valid or degraded finalization requires an artifact and no error")


@dataclass(frozen=True)
class MessageDisplaySnapshot:
    session_display: str
    author_display: str | None
    timestamp_ms: int
    timezone: str
    excerpt: str
    excerpt_truncated: bool
    source_message_id: str | None
    urls: tuple[str, ...] = ()
    forward: ForwardProvenance | None = None
    unexpanded_forward_paths: tuple[str, ...] = ()
    sender_platform_id: str | None = None
    sender_uin: str | None = None
    excerpt_offset: int = 0
    content_total_chars: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "session_display", _text("session_display", self.session_display, max_chars=MAX_DISPLAY_CHARS))
        object.__setattr__(self, "author_display", _optional_text("author_display", self.author_display, max_chars=MAX_DISPLAY_CHARS))
        _require(_is_int(self.timestamp_ms), "timestamp_ms must be an integer")
        object.__setattr__(self, "timezone", _text("timezone", self.timezone, max_chars=64))
        object.__setattr__(self, "excerpt", _text("excerpt", self.excerpt, max_chars=MAX_SAFE_EXCERPT_CHARS))
        _require(isinstance(self.excerpt_truncated, bool), "excerpt_truncated must be a boolean")
        object.__setattr__(self, "source_message_id", _optional_text("source_message_id", self.source_message_id, max_chars=512))
        object.__setattr__(self, "urls", _text_tuple(self.urls, "urls", maximum=MAX_SOURCE_URLS, max_chars=MAX_SOURCE_URL_CHARS))
        _require(self.forward is None or isinstance(self.forward, ForwardProvenance), "forward must be a ForwardProvenance or None")
        _require(
            isinstance(self.unexpanded_forward_paths, tuple)
            and all(isinstance(path, str) and bool(path) for path in self.unexpanded_forward_paths),
            "unexpanded_forward_paths must contain non-empty paths",
        )
        for name in ("sender_platform_id", "sender_uin"):
            object.__setattr__(self, name, _optional_text(name, getattr(self, name), max_chars=512))
        _validate_content_range(self.excerpt_offset, self.content_total_chars)

    @classmethod
    def from_projection(
        cls,
        message: MessageProjection,
        *,
        content_truncated: bool = False,
        source_urls: tuple[str, ...] = (),
        content_offset: int = 0,
        content_total_chars: int | None = None,
    ) -> MessageDisplaySnapshot:
        if not message.session_display:
            raise _model_error("TRUSTED_METADATA_UNAVAILABLE", "canonical session display is unavailable")
        content = message.normalized_content
        truncated = content_truncated or len(content) > MAX_SAFE_EXCERPT_CHARS
        excerpt = content[: MAX_SAFE_EXCERPT_CHARS - 1] + "…" if truncated else content
        if not excerpt.strip():
            excerpt = (
                "[未展开合并转发]" if message.unexpanded_forward_paths
                else "[已撤回消息]" if message.recalled
                else f"[{message.message_type}]" if message.message_type and message.message_type != "text"
                else "[空消息]"
            )
            truncated = False
        return cls(
            session_display=message.session_display,
            author_display=message.sender_name or message.sender_user_id,
            timestamp_ms=message.timestamp,
            timezone="UTC",
            excerpt=excerpt,
            excerpt_truncated=truncated or content_offset > 0,
            excerpt_offset=content_offset,
            content_total_chars=content_total_chars,
            source_message_id=message.source_message_id,
            urls=source_urls or extract_urls(content),
            forward=message.forward,
            unexpanded_forward_paths=message.unexpanded_forward_paths,
            sender_platform_id=message.sender_platform_id if message.forward is not None else None,
            sender_uin=message.sender_uin if message.forward is not None else None,
        )

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "session_display": self.session_display,
            "author_display": self.author_display,
            "timestamp_ms": self.timestamp_ms,
            "timezone": self.timezone,
            "excerpt": self.excerpt,
            "excerpt_truncated": self.excerpt_truncated,
            "excerpt_offset": self.excerpt_offset,
            "content_total_chars": self.content_total_chars,
            "source_message_id": self.source_message_id,
            "urls": list(self.urls),
        }
        if self.forward is not None:
            payload["forward"] = self.forward.to_dict()
        if self.sender_platform_id is not None or self.sender_uin is not None:
            payload["sender_platform_id"] = self.sender_platform_id
            payload["sender_uin"] = self.sender_uin
        if self.unexpanded_forward_paths:
            payload["unexpanded_forward_paths"] = list(self.unexpanded_forward_paths)
        return payload


@dataclass(frozen=True)
class MessageSource:
    run_id: str
    tool_call_id: str
    tool_result_id: str
    result_item_id: str
    session_id: str
    internal_message_id: str
    snapshot: MessageDisplaySnapshot | None = None

    def __post_init__(self) -> None:
        _set_texts(self, ("run_id", "tool_call_id", "tool_result_id", "result_item_id", "session_id", "internal_message_id"), max_chars=512)
        _require(self.snapshot is None or isinstance(self.snapshot, MessageDisplaySnapshot), "snapshot must be a MessageDisplaySnapshot")


@dataclass(frozen=True)
class StructuredSource:
    run_id: str
    tool_call_id: str
    tool_result_id: str
    locator_kind: StructuredLocatorKind
    locator: str
    value_snapshot: object = _MISSING_STRUCTURED_VALUE
    query_scope_snapshot: Mapping[str, object] | None = None
    execution_limitations: tuple[str, ...] = ()
    source_id: str | None = None

    def __post_init__(self) -> None:
        _set_texts(self, ("run_id", "tool_call_id", "tool_result_id", "locator"), max_chars=512)
        _require(self.locator_kind in ("scalar", "row", "field", "aggregate"), "locator_kind must be scalar, row, field, or aggregate")
        _require(self.query_scope_snapshot is None or isinstance(self.query_scope_snapshot, Mapping), "query_scope_snapshot must be a mapping")
        if self.value_snapshot is _MISSING_STRUCTURED_VALUE:
            _require(self.source_id is not None, "structured source requires value_snapshot or source_id")
        else:
            _check_bounded_value("value_snapshot", self.value_snapshot)
        if self.query_scope_snapshot is not None:
            _check_bounded_value("query_scope_snapshot", self.query_scope_snapshot)
        object.__setattr__(self, "source_id", _optional_text("source_id", self.source_id, max_chars=512))
        object.__setattr__(self, "execution_limitations", _limitations("execution_limitations", self.execution_limitations))


@dataclass(frozen=True)
class SourceHandleReference:
    source_id: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_id", _text("source_id", self.source_id, max_chars=256))


SourceReference: TypeAlias = MessageSource | StructuredSource | SourceHandleReference


@dataclass(frozen=True)
class AnswerSourceSummary:
    index: int
    reference: SourceReference
    evidence_ids: tuple[str, ...]
    relations: tuple[SourceRelation, ...]


def source_reference_key(reference: SourceReference) -> tuple[str, ...]:
    if isinstance(reference, MessageSource):
        return ("message", reference.session_id, reference.internal_message_id)
    if isinstance(reference, SourceHandleReference):
        return ("handle", reference.source_id)
    return ("structured", reference.run_id, reference.tool_call_id, reference.tool_result_id, reference.locator_kind, reference.locator)


def answer_source_summaries(artifact: AnswerArtifact) -> tuple[AnswerSourceSummary, ...]:
    if not isinstance(artifact, AnswerArtifact):
        raise SourceInspectionError("source list requires a finalized AnswerArtifact")
    grouped: dict[tuple[str, ...], tuple[SourceReference, list[str], list[SourceRelation]]] = {}
    for evidence in artifact.evidence_items:
        for evidence_source in evidence.sources:
            key = source_reference_key(evidence_source.reference)
            if key not in grouped:
                grouped[key] = (evidence_source.reference, [evidence.evidence_id], [evidence_source.relation])
            else:
                _, eids, rels = grouped[key]
                if evidence.evidence_id not in eids:
                    eids.append(evidence.evidence_id)
                if evidence_source.relation not in rels:
                    rels.append(evidence_source.relation)
    return tuple(
        AnswerSourceSummary(index=idx, reference=ref, evidence_ids=tuple(eids), relations=tuple(rels))
        for idx, (ref, eids, rels) in enumerate(grouped.values(), start=1)
    )


@dataclass(frozen=True)
class EvidenceSource:
    relation: SourceRelation
    reference: SourceReference

    def __post_init__(self) -> None:
        _require(self.relation in ("supports", "contradicts", "context"), "relation must be supports, contradicts, or context")
        _require(
            isinstance(self.reference, (MessageSource, StructuredSource, SourceHandleReference)),
            "reference must be MessageSource, StructuredSource, or SourceHandleReference",
        )


@dataclass(frozen=True)
class EvidenceItem:
    evidence_id: str
    finding: str
    criterion: str
    sufficiency: EvidenceSufficiency
    sources: tuple[EvidenceSource, ...] = ()
    limitations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence_id", _text("evidence_id", self.evidence_id, max_chars=256))
        _set_texts(self, ("finding", "criterion"))
        _require(self.sufficiency in ("sufficient", "partial", "insufficient"), "sufficiency must be sufficient, partial, or insufficient")
        _check_tuple_of(self.sources, "sources", EvidenceSource, maximum=MAX_SOURCES_PER_EVIDENCE)
        object.__setattr__(self, "limitations", _limitations("limitations", self.limitations))


@dataclass(frozen=True)
class AnswerContentBlock:
    block_id: str
    text: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "block_id", _text("block_id", self.block_id, max_chars=256))
        object.__setattr__(self, "text", _text("content block text", self.text))


@dataclass(frozen=True)
class CitationBinding:
    content_block_id: str
    evidence_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "content_block_id", _text("content_block_id", self.content_block_id, max_chars=256))
        _require(isinstance(self.evidence_ids, tuple) and bool(self.evidence_ids), "evidence_ids must be a non-empty tuple")
        _require(len(set(self.evidence_ids)) == len(self.evidence_ids), "evidence_ids must not contain duplicates")
        object.__setattr__(
            self, "evidence_ids", tuple(_text(f"evidence_ids[{i}]", v, max_chars=256) for i, v in enumerate(self.evidence_ids))
        )


@dataclass(frozen=True)
class RecentRetrievalWindow:
    resolved_time_range: Mapping[str, object]
    retrieval_coverage: Mapping[str, object] | None

    def __post_init__(self) -> None:
        time_range = _normalize_time_range_snapshot("window.resolved_time_range", self.resolved_time_range)
        _require(time_range is not None, "recent window requires a resolved time range")
        object.__setattr__(self, "resolved_time_range", time_range)
        object.__setattr__(self, "retrieval_coverage", _normalize_retrieval_coverage("window.retrieval_coverage", self.retrieval_coverage))

    def to_dict(self) -> dict[str, object]:
        return {
            "resolved_time_range": dict(self.resolved_time_range),
            "retrieval_coverage": None if self.retrieval_coverage is None else dict(self.retrieval_coverage),
        }


@dataclass(frozen=True)
class AnswerArtifact:
    content_blocks: tuple[AnswerContentBlock, ...]
    citation_bindings: tuple[CitationBinding, ...] = ()
    evidence_items: tuple[EvidenceItem, ...] = ()
    limitations: tuple[str, ...] = ()
    resolved_time_range: Mapping[str, object] | None = None
    retrieval_coverage: Mapping[str, object] | None = None
    retrieval_windows: tuple[RecentRetrievalWindow, ...] = ()

    def __post_init__(self) -> None:
        _check_tuple_of(self.content_blocks, "content_blocks", AnswerContentBlock, maximum=MAX_CONTENT_BLOCKS, non_empty=True)
        block_ids = tuple(b.block_id for b in self.content_blocks)
        _require(len(set(block_ids)) == len(block_ids), "content block IDs must be unique")

        _check_tuple_of(self.evidence_items, "evidence_items", EvidenceItem, maximum=MAX_EVIDENCE_ITEMS)
        evidence_ids = tuple(item.evidence_id for item in self.evidence_items)
        _require(len(set(evidence_ids)) == len(evidence_ids), "evidence IDs must be unique")

        _check_tuple_of(self.citation_bindings, "citation_bindings", CitationBinding, maximum=MAX_CITATION_BINDINGS)
        binding_blocks = [b.content_block_id for b in self.citation_bindings]
        _require(len(set(binding_blocks)) == len(binding_blocks), "each content block may have only one citation binding")
        for binding in self.citation_bindings:
            _require(binding.content_block_id in block_ids, "citation binding references an unknown content block")
            _require(all(eid in evidence_ids for eid in binding.evidence_ids), "citation binding references an unknown evidence ID")

        object.__setattr__(self, "limitations", _limitations("answer limitations", self.limitations))
        object.__setattr__(self, "resolved_time_range", _normalize_time_range_snapshot("resolved_time_range", self.resolved_time_range))
        object.__setattr__(self, "retrieval_coverage", _normalize_retrieval_coverage("retrieval_coverage", self.retrieval_coverage))
        _require(
            isinstance(self.retrieval_windows, tuple)
            and all(isinstance(w, RecentRetrievalWindow) for w in self.retrieval_windows),
            "retrieval_windows must contain RecentRetrievalWindow values",
        )
        _require(
            len(self.retrieval_windows) <= 1 or (self.resolved_time_range is None and self.retrieval_coverage is None),
            "multiple retrieval windows cannot have single-window facts",
        )
        _require(len(self.answer_text) <= MAX_ANSWER_CHARS, f"answer content exceeds {MAX_ANSWER_CHARS} characters")

    @property
    def answer_text(self) -> str:
        return "\n\n".join(block.text for block in self.content_blocks)


@dataclass(frozen=True)
class ModelAnswerClaim:
    text: str
    finding: str | None = None
    criterion: str | None = None
    sufficiency: EvidenceSufficiency = "partial"
    sources: tuple[tuple[str, SourceRelation], ...] = ()
    limitations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        normalized_text = _text("claim text", self.text)
        object.__setattr__(self, "text", normalized_text)
        finding_value = normalized_text[:120] if self.finding is None else self.finding
        criterion_value = "cited_sources" if self.criterion is None else self.criterion
        object.__setattr__(self, "finding", _text("claim finding", finding_value))
        object.__setattr__(self, "criterion", _text("claim criterion", criterion_value))
        _require(self.sufficiency in ("sufficient", "partial", "insufficient"), "claim sufficiency is invalid")
        _require(isinstance(self.sources, tuple), "claim sources must be a tuple")
        _require(len(self.sources) <= MAX_SOURCES_PER_EVIDENCE, f"claim sources exceeds {MAX_SOURCES_PER_EVIDENCE} items")
        normalized_sources: list[tuple[str, SourceRelation]] = []
        seen: set[str] = set()
        for index, item in enumerate(self.sources):
            _require(isinstance(item, tuple) and len(item) == 2, f"claim sources[{index}] must be a handle/relation pair")
            source_id = _text(f"claim sources[{index}].source_id", item[0], max_chars=256)
            relation = item[1]
            _require(relation in ("supports", "contradicts", "context"), f"claim sources[{index}].relation is invalid")
            _require(source_id not in seen, "claim sources must not contain duplicate handles")
            seen.add(source_id)
            normalized_sources.append((source_id, relation))
        object.__setattr__(self, "sources", tuple(normalized_sources))
        object.__setattr__(self, "limitations", _limitations("claim limitations", self.limitations))


@dataclass(frozen=True)
class ModelAnswerCandidate:
    claims: tuple[ModelAnswerClaim, ...]
    limitations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require(isinstance(self.claims, tuple) and bool(self.claims), "model answer candidate requires claims")
        _require(len(self.claims) <= MAX_CONTENT_BLOCKS, f"model answer candidate exceeds {MAX_CONTENT_BLOCKS} claims")
        _require(all(isinstance(c, ModelAnswerClaim) for c in self.claims), "model answer candidate claims are invalid")
        object.__setattr__(self, "limitations", _limitations("candidate limitations", self.limitations))


NO_RESULT_KIND: Final = "no_result"
INSUFFICIENT_EVIDENCE_KIND: Final = "insufficient_evidence"
EMPTY_ANSWER_KINDS: Final = (NO_RESULT_KIND, INSUFFICIENT_EVIDENCE_KIND)


@dataclass(frozen=True)
class ModelAnswerNoResult:
    summary: str
    limitations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "summary", _text("no_result summary", self.summary, max_chars=MAX_ANSWER_CHARS))
        object.__setattr__(self, "limitations", _limitations("no_result limitations", self.limitations))
