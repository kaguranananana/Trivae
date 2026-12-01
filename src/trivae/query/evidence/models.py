"""Answer、Evidence、Source 与 Finalization 领域数据结构。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal, Mapping, TypeAlias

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
    AnswerContractError,
    EvidenceSufficiency,
    SourceInspectionError,
    SourceRelation,
    StructuredLocatorKind,
    _check_bounded_value,
    _diagnostic_texts,
    _limitations,
    _normalize_retrieval_coverage,
    _normalize_time_range_snapshot,
    _optional_text,
    _text,
    _validate_content_range,
)
from trivae.retrieval.structured import ForwardProvenance


@dataclass(frozen=True)
class FinalizationErrorInfo:
    """Query 对外暴露的 secret-safe finalization failure。"""

    code: str
    message: str
    path: str | None = None


FinalizationStatus = Literal["valid", "degraded", "failed"]


@dataclass(frozen=True)
class FinalizationDiagnostics:
    """最终化结果的 bounded、secret-safe 诊断，不复制模型原始输出。"""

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
        """校验状态与计数，只允许有限的静态诊断字段进入 Trace/Evaluation。"""

        if self.status not in {"valid", "degraded", "failed"}:
            raise AnswerContractError("finalization status is invalid")
        if not isinstance(self.user_answer_preserved, bool):
            raise AnswerContractError("user_answer_preserved must be a boolean")
        object.__setattr__(self, "error_code", _optional_text("finalization error_code", self.error_code, max_chars=128))
        object.__setattr__(self, "error_path", _optional_text("finalization error_path", self.error_path, max_chars=256))
        object.__setattr__(
            self,
            "degradation_codes",
            _diagnostic_texts(self.degradation_codes, "degradation_codes", max_chars=128),
        )
        object.__setattr__(
            self,
            "dropped_field_paths",
            _diagnostic_texts(self.dropped_field_paths, "dropped_field_paths", max_chars=256),
        )
        for name in (
            "dropped_field_count",
            "dropped_citation_count",
            "normalization_count",
            "validated_citation_count",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise AnswerContractError(f"{name} must be a non-negative integer")

    def to_dict(self) -> dict[str, object]:
        """将诊断转换成可写入 Trace/Evaluation 的普通 bounded 字典。"""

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
    """最终化的 typed outcome：可提交 Artifact 或 secret-safe fatal error。"""

    artifact: AnswerArtifact | None
    diagnostics: FinalizationDiagnostics
    error: FinalizationErrorInfo | None = None

    def __post_init__(self) -> None:
        """保持 status、artifact、error 三者一致，避免调用方自行猜测边界。"""

        if not isinstance(self.diagnostics, FinalizationDiagnostics):
            raise AnswerContractError("finalization diagnostics are invalid")
        if self.diagnostics.status == "failed":
            if self.artifact is not None or self.error is None:
                raise AnswerContractError("failed finalization requires error and no artifact")
        elif self.artifact is None or self.error is not None:
            raise AnswerContractError("valid or degraded finalization requires an artifact and no error")


@dataclass(frozen=True)
class MessageDisplaySnapshot:
    """由可信 Canonical projection hydrate 的人工复核信息。"""

    session_display: str
    author_display: str | None
    timestamp_ms: int
    timezone: str
    excerpt: str
    excerpt_truncated: bool
    source_message_id: str | None
    urls: tuple[str, ...] = ()
    # 合并转发保留 occurrence 位置与原始时间，timestamp_ms 仍是当前群转发时间。
    forward: ForwardProvenance | None = None
    unexpanded_forward_paths: tuple[str, ...] = ()
    # 昵称可重复，内部发送者的导出身份必须随可信快照一起持久化。
    sender_platform_id: str | None = None
    sender_uin: str | None = None
    # 引用卡片仍是短摘录，但必须定位到实际读到的正文段，而不是总回到开头。
    excerpt_offset: int = 0
    content_total_chars: int | None = None

    def __post_init__(self) -> None:
        # session display、timezone 和 excerpt 都来自 trusted projection，仍需限制长度。
        object.__setattr__(self, "session_display", _text("session_display", self.session_display, max_chars=MAX_DISPLAY_CHARS))
        object.__setattr__(self, "author_display", _optional_text("author_display", self.author_display, max_chars=MAX_DISPLAY_CHARS))
        if isinstance(self.timestamp_ms, bool) or not isinstance(self.timestamp_ms, int):
            raise AnswerContractError("timestamp_ms must be an integer")
        object.__setattr__(self, "timezone", _text("timezone", self.timezone, max_chars=64))
        object.__setattr__(self, "excerpt", _text("excerpt", self.excerpt, max_chars=MAX_SAFE_EXCERPT_CHARS))
        if not isinstance(self.excerpt_truncated, bool):
            raise AnswerContractError("excerpt_truncated must be a boolean")
        object.__setattr__(
            self,
            "source_message_id",
            _optional_text("source_message_id", self.source_message_id, max_chars=512),
        )
        if not isinstance(self.urls, tuple):
            raise AnswerContractError("urls must be a tuple")
        if len(self.urls) > MAX_SOURCE_URLS:
            raise AnswerContractError(f"urls exceeds {MAX_SOURCE_URLS} items")
        object.__setattr__(
            self,
            "urls",
            tuple(
                _text(f"urls[{index}]", url, max_chars=MAX_SOURCE_URL_CHARS)
                for index, url in enumerate(self.urls)
            ),
        )
        if self.forward is not None and not isinstance(self.forward, ForwardProvenance):
            raise AnswerContractError("forward must be a ForwardProvenance or None")
        if not isinstance(self.unexpanded_forward_paths, tuple) or any(
            not isinstance(path, str) or not path for path in self.unexpanded_forward_paths
        ):
            raise AnswerContractError("unexpanded_forward_paths must contain non-empty paths")
        for name in ("sender_platform_id", "sender_uin"):
            object.__setattr__(self, name, _optional_text(name, getattr(self, name), max_chars=512))
        _validate_content_range(self.excerpt_offset, self.content_total_chars)


@dataclass(frozen=True)
class MessageSource:
    """Message citation 的模型 locator 与 finalizer 生成的 trusted snapshot。"""

    run_id: str
    tool_call_id: str
    tool_result_id: str
    result_item_id: str
    session_id: str
    internal_message_id: str
    snapshot: MessageDisplaySnapshot | None = None

    def __post_init__(self) -> None:
        # 模型只能提出这些稳定 locator；snapshot 会在 finalizer 中被 trusted projection 覆盖。
        for name in (
            "run_id",
            "tool_call_id",
            "tool_result_id",
            "result_item_id",
            "session_id",
            "internal_message_id",
        ):
            object.__setattr__(self, name, _text(name, getattr(self, name), max_chars=512))
        if self.snapshot is not None and not isinstance(self.snapshot, MessageDisplaySnapshot):
            raise AnswerContractError("snapshot must be a MessageDisplaySnapshot")


@dataclass(frozen=True)
class StructuredSource:
    """Structured Result citation；不允许把统计值伪装成 Message Source。"""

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
        # locator/value 是模型提出的候选，finalizer 会按 tool result 的可信值重新 hydrate。
        for name in ("run_id", "tool_call_id", "tool_result_id", "locator"):
            object.__setattr__(self, name, _text(name, getattr(self, name), max_chars=512))
        if self.locator_kind not in ("scalar", "row", "field", "aggregate"):
            raise AnswerContractError("locator_kind must be scalar, row, field, or aggregate")
        if self.query_scope_snapshot is not None and not isinstance(self.query_scope_snapshot, Mapping):
            raise AnswerContractError("query_scope_snapshot must be a mapping")
        if self.value_snapshot is _MISSING_STRUCTURED_VALUE:
            # identity-only candidate 只允许在 Finalizer 读取 current Tool Result 前暂存。
            if self.source_id is None:
                raise AnswerContractError("structured source requires value_snapshot or source_id")
        else:
            _check_bounded_value("value_snapshot", self.value_snapshot)
        if self.query_scope_snapshot is not None:
            _check_bounded_value("query_scope_snapshot", self.query_scope_snapshot)
        object.__setattr__(
            self,
            "source_id",
            _optional_text("source_id", self.source_id, max_chars=512),
        )
        object.__setattr__(
            self,
            "execution_limitations",
            _limitations("execution_limitations", self.execution_limitations),
        )


@dataclass(frozen=True)
class SourceHandleReference:
    """finalization 临时使用的短 source handle，不允许直接持久化。"""

    source_id: str

    def __post_init__(self) -> None:
        # handle 是模型提出的唯一输入；它不携带任何可伪造的父级 provenance。
        object.__setattr__(self, "source_id", _text("source_id", self.source_id, max_chars=256))


SourceReference: TypeAlias = MessageSource | StructuredSource | SourceHandleReference


@dataclass(frozen=True)
class AnswerSourceSummary:
    """AnswerArtifact 中一条去重后的来源摘要。"""

    index: int
    reference: SourceReference
    evidence_ids: tuple[str, ...]
    relations: tuple[SourceRelation, ...]


def source_reference_key(reference: SourceReference) -> tuple[str, ...]:
    """使用 canonical locator 去重，不把正文或一次执行 provenance 当作 identity。"""

    if isinstance(reference, MessageSource):
        return (
            "message",
            reference.session_id,
            reference.internal_message_id,
        )
    if isinstance(reference, SourceHandleReference):
        return ("handle", reference.source_id)
    return (
        "structured",
        reference.run_id,
        reference.tool_call_id,
        reference.tool_result_id,
        reference.locator_kind,
        reference.locator,
    )


def answer_source_summaries(artifact: AnswerArtifact) -> tuple[AnswerSourceSummary, ...]:
    """按 Evidence/source 原始顺序生成 bounded、去重且可复用的来源列表。"""

    if not isinstance(artifact, AnswerArtifact):
        raise SourceInspectionError("source list requires a finalized AnswerArtifact")

    summaries: list[AnswerSourceSummary] = []
    positions: dict[tuple[str, ...], int] = {}
    evidence_ids: list[list[str]] = []
    relations: list[list[SourceRelation]] = []
    for evidence in artifact.evidence_items:
        for evidence_source in evidence.sources:
            key = source_reference_key(evidence_source.reference)
            position = positions.get(key)
            if position is None:
                position = len(summaries)
                positions[key] = position
                summaries.append(
                    AnswerSourceSummary(
                        index=position + 1,
                        reference=evidence_source.reference,
                        evidence_ids=(evidence.evidence_id,),
                        relations=(evidence_source.relation,),
                    )
                )
                evidence_ids.append([evidence.evidence_id])
                relations.append([evidence_source.relation])
                continue
            if evidence.evidence_id not in evidence_ids[position]:
                evidence_ids[position].append(evidence.evidence_id)
            if evidence_source.relation not in relations[position]:
                relations[position].append(evidence_source.relation)

    return tuple(
        replace(
            summary,
            evidence_ids=tuple(evidence_ids[index]),
            relations=tuple(relations[index]),
        )
        for index, summary in enumerate(summaries)
    )


@dataclass(frozen=True)
class EvidenceSource:
    """一个 source 相对当前 finding 的关系。"""

    relation: SourceRelation
    reference: SourceReference

    def __post_init__(self) -> None:
        # relation 属于 Evidence 语义，不能复用 Retrieval 的 included/excluded 状态。
        if self.relation not in ("supports", "contradicts", "context"):
            raise AnswerContractError("relation must be supports, contradicts, or context")
        if not isinstance(self.reference, (MessageSource, StructuredSource, SourceHandleReference)):
            raise AnswerContractError("reference must be MessageSource, StructuredSource, or SourceHandleReference")


@dataclass(frozen=True)
class EvidenceItem:
    """按 finding/criterion 组织的 Evidence，而不是一条消息一个 Evidence。"""

    evidence_id: str
    finding: str
    criterion: str
    sufficiency: EvidenceSufficiency
    sources: tuple[EvidenceSource, ...] = ()
    limitations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence_id", _text("evidence_id", self.evidence_id, max_chars=256))
        object.__setattr__(self, "finding", _text("finding", self.finding))
        object.__setattr__(self, "criterion", _text("criterion", self.criterion))
        if self.sufficiency not in ("sufficient", "partial", "insufficient"):
            raise AnswerContractError("sufficiency must be sufficient, partial, or insufficient")
        if not isinstance(self.sources, tuple):
            raise AnswerContractError("sources must be a tuple")
        if len(self.sources) > MAX_SOURCES_PER_EVIDENCE:
            raise AnswerContractError(f"sources exceeds {MAX_SOURCES_PER_EVIDENCE} items")
        if any(not isinstance(source, EvidenceSource) for source in self.sources):
            raise AnswerContractError("sources must contain EvidenceSource values")
        object.__setattr__(self, "limitations", _limitations("limitations", self.limitations))


@dataclass(frozen=True)
class AnswerContentBlock:
    """可被 renderer 独立标记的回答内容块。"""

    block_id: str
    text: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "block_id", _text("block_id", self.block_id, max_chars=256))
        object.__setattr__(self, "text", _text("content block text", self.text))


@dataclass(frozen=True)
class CitationBinding:
    """Answer content block 到一个或多个 Evidence Item 的结构化绑定。"""

    content_block_id: str
    evidence_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "content_block_id", _text("content_block_id", self.content_block_id, max_chars=256))
        if not isinstance(self.evidence_ids, tuple) or not self.evidence_ids:
            raise AnswerContractError("evidence_ids must be a non-empty tuple")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise AnswerContractError("evidence_ids must not contain duplicates")
        object.__setattr__(
            self,
            "evidence_ids",
            tuple(_text(f"evidence_ids[{index}]", value, max_chars=256) for index, value in enumerate(self.evidence_ids)),
        )


@dataclass(frozen=True)
class RecentRetrievalWindow:
    """Host 派生的一个独立 recent 窗口及其覆盖事实。"""

    resolved_time_range: Mapping[str, object]
    retrieval_coverage: Mapping[str, object] | None

    def __post_init__(self) -> None:
        # 复用既有时间校验，保留每窗原始半开边界而不扩大或拼接窗口。
        time_range = _normalize_time_range_snapshot("window.resolved_time_range", self.resolved_time_range)
        if time_range is None:
            raise AnswerContractError("recent window requires a resolved time range")
        object.__setattr__(self, "resolved_time_range", time_range)
        # 覆盖状态只属于当前窗口，不能把不同窗口的计数相加。
        object.__setattr__(
            self,
            "retrieval_coverage",
            _normalize_retrieval_coverage(
                "window.retrieval_coverage",
                self.retrieval_coverage,
            ),
        )

    def to_dict(self) -> dict[str, object]:
        """Trace 与持久化共用同一窗口事实投影。"""

        return {
            "resolved_time_range": dict(self.resolved_time_range),
            "retrieval_coverage": None if self.retrieval_coverage is None else dict(self.retrieval_coverage),
        }


@dataclass(frozen=True)
class AnswerArtifact:
    """最终对外暴露的结构化回答事实载体。"""

    content_blocks: tuple[AnswerContentBlock, ...]
    citation_bindings: tuple[CitationBinding, ...] = ()
    evidence_items: tuple[EvidenceItem, ...] = ()
    limitations: tuple[str, ...] = ()
    # 时间范围由 Host 从当前 Tool Result 派生，模型不能伪造或自行换算。
    resolved_time_range: Mapping[str, object] | None = None
    # retrieval coverage 同样由 Host 派生，避免持久化 Artifact 丢失 partial/complete 事实。
    retrieval_coverage: Mapping[str, object] | None = None
    # 多窗查询逐窗保存事实；原有单值字段仅描述唯一窗口。
    retrieval_windows: tuple[RecentRetrievalWindow, ...] = ()

    def __post_init__(self) -> None:
        # 先验证内容块 identity，后续 citation 才能确定性地指向一个内容单元。
        if not isinstance(self.content_blocks, tuple) or not self.content_blocks:
            raise AnswerContractError("content_blocks must be a non-empty tuple")
        if len(self.content_blocks) > MAX_CONTENT_BLOCKS:
            raise AnswerContractError(f"content_blocks exceeds {MAX_CONTENT_BLOCKS} items")
        if any(not isinstance(block, AnswerContentBlock) for block in self.content_blocks):
            raise AnswerContractError("content_blocks must contain AnswerContentBlock values")
        block_ids = tuple(block.block_id for block in self.content_blocks)
        if len(set(block_ids)) != len(block_ids):
            raise AnswerContractError("content block IDs must be unique")

        # Evidence ID 必须在 Artifact 内唯一，避免 renderer 和 validator 对同一 ID 产生歧义。
        if not isinstance(self.evidence_items, tuple):
            raise AnswerContractError("evidence_items must be a tuple")
        if len(self.evidence_items) > MAX_EVIDENCE_ITEMS:
            raise AnswerContractError(f"evidence_items exceeds {MAX_EVIDENCE_ITEMS} items")
        if any(not isinstance(item, EvidenceItem) for item in self.evidence_items):
            raise AnswerContractError("evidence_items must contain EvidenceItem values")
        evidence_ids = tuple(item.evidence_id for item in self.evidence_items)
        if len(set(evidence_ids)) != len(evidence_ids):
            raise AnswerContractError("evidence IDs must be unique")

        # binding 的目标 content block 和 evidence ID 都必须在同一个 artifact 中存在。
        if not isinstance(self.citation_bindings, tuple):
            raise AnswerContractError("citation_bindings must be a tuple")
        if len(self.citation_bindings) > MAX_CITATION_BINDINGS:
            raise AnswerContractError(f"citation_bindings exceeds {MAX_CITATION_BINDINGS} items")
        if any(not isinstance(binding, CitationBinding) for binding in self.citation_bindings):
            raise AnswerContractError("citation_bindings must contain CitationBinding values")
        binding_blocks = [binding.content_block_id for binding in self.citation_bindings]
        if len(set(binding_blocks)) != len(binding_blocks):
            raise AnswerContractError("each content block may have only one citation binding")
        for binding in self.citation_bindings:
            if binding.content_block_id not in block_ids:
                raise AnswerContractError("citation binding references an unknown content block")
            if any(evidence_id not in evidence_ids for evidence_id in binding.evidence_ids):
                raise AnswerContractError("citation binding references an unknown evidence ID")

        object.__setattr__(self, "limitations", _limitations("answer limitations", self.limitations))
        object.__setattr__(
            self,
            "resolved_time_range",
            _normalize_time_range_snapshot("resolved_time_range", self.resolved_time_range),
        )
        object.__setattr__(
            self,
            "retrieval_coverage",
            _normalize_retrieval_coverage("retrieval_coverage", self.retrieval_coverage),
        )
        if not isinstance(self.retrieval_windows, tuple) or any(
            not isinstance(window, RecentRetrievalWindow) for window in self.retrieval_windows
        ):
            raise AnswerContractError("retrieval_windows must contain RecentRetrievalWindow values")
        if len(self.retrieval_windows) > 1 and (
            self.resolved_time_range is not None or self.retrieval_coverage is not None
        ):
            raise AnswerContractError("multiple retrieval windows cannot have single-window facts")
        if len(self.answer_text) > MAX_ANSWER_CHARS:
            raise AnswerContractError(f"answer content exceeds {MAX_ANSWER_CHARS} characters")

    @property
    def answer_text(self) -> str:
        """为 CLI 等纯文本消费者提供内容投影；citation identity 仍保留在结构字段中。"""

        return "\n\n".join(block.text for block in self.content_blocks)


@dataclass(frozen=True)
class ModelAnswerClaim:
    """模型只提交一条语义 claim 及其 source handle，不生成 Artifact bookkeeping。"""

    text: str
    finding: str
    criterion: str
    sufficiency: EvidenceSufficiency
    sources: tuple[tuple[str, SourceRelation], ...] = ()
    limitations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # Host compiler 会按 claim 顺序生成 block/evidence ID，因此模型无需复制这些 ID。
        object.__setattr__(self, "text", _text("claim text", self.text))
        object.__setattr__(self, "finding", _text("claim finding", self.finding))
        object.__setattr__(self, "criterion", _text("claim criterion", self.criterion))
        if self.sufficiency not in ("sufficient", "partial", "insufficient"):
            raise AnswerContractError("claim sufficiency is invalid")
        if not isinstance(self.sources, tuple):
            raise AnswerContractError("claim sources must be a tuple")
        if len(self.sources) > MAX_SOURCES_PER_EVIDENCE:
            raise AnswerContractError(f"claim sources exceeds {MAX_SOURCES_PER_EVIDENCE} items")
        normalized_sources: list[tuple[str, SourceRelation]] = []
        seen: set[str] = set()
        for index, item in enumerate(self.sources):
            if not isinstance(item, tuple) or len(item) != 2:
                raise AnswerContractError(f"claim sources[{index}] must be a handle/relation pair")
            source_id, relation = item
            source_id = _text(f"claim sources[{index}].source_id", source_id, max_chars=256)
            if relation not in ("supports", "contradicts", "context"):
                raise AnswerContractError(f"claim sources[{index}].relation is invalid")
            if source_id in seen:
                raise AnswerContractError("claim sources must not contain duplicate handles")
            seen.add(source_id)
            normalized_sources.append((source_id, relation))
        object.__setattr__(self, "sources", tuple(normalized_sources))
        object.__setattr__(self, "limitations", _limitations("claim limitations", self.limitations))


@dataclass(frozen=True)
class ModelAnswerCandidate:
    """final synthesis 的 semantic candidate；validated AnswerArtifact 由 Host 编译。"""

    claims: tuple[ModelAnswerClaim, ...]
    limitations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # claim 数量受同一 Evidence budget 约束，避免模型用大量空壳 claim 挤压 finalizer。
        if not isinstance(self.claims, tuple) or not self.claims:
            raise AnswerContractError("model answer candidate requires claims")
        if len(self.claims) > MAX_CONTENT_BLOCKS:
            raise AnswerContractError(f"model answer candidate exceeds {MAX_CONTENT_BLOCKS} claims")
        if any(not isinstance(claim, ModelAnswerClaim) for claim in self.claims):
            raise AnswerContractError("model answer candidate claims are invalid")
        object.__setattr__(self, "limitations", _limitations("candidate limitations", self.limitations))


NO_RESULT_KIND = "no_result"
INSUFFICIENT_EVIDENCE_KIND = "insufficient_evidence"


@dataclass(frozen=True)
class ModelAnswerNoResult:
    """zero-result final candidate：成功查询得到空集合时的合法 final 形态。

    只有 Host 能从当前 Tool Result Records 验证“确无可引用数据”时才被接受，
    防止它演变为无 evidence factual claim 的 citation bypass。
    """

    summary: str
    limitations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "summary", _text("no_result summary", self.summary, max_chars=MAX_ANSWER_CHARS))
        object.__setattr__(self, "limitations", _limitations("no_result limitations", self.limitations))
