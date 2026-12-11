"""回答 finalization 优雅降级、结构化恢复与 JSON 引号修复回放。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from typing import Any, Mapping

from trivae.capabilities.contracts import ExecutionScope
from trivae.query.evidence.finalization import (
    _finalize_source,
    _parse_model_source,
    _parse_source,
    _record_index,
    compile_model_no_result_answer,
    finalize_answer,
    finalize_artifact_surface,
    parse_model_no_result_candidate,
)
from trivae.query.evidence.inline_citations import merge_inline_claim_sources
from trivae.query.evidence.markdown_answer import (
    build_recovered_markdown_artifact,
    is_structured_answer_envelope,
)
from trivae.query.evidence.models import (
    NO_RESULT_KIND,
    AnswerArtifact,
    AnswerContentBlock,
    CitationBinding,
    EvidenceItem,
    EvidenceSource,
    FinalizationDiagnostics,
    FinalizationErrorInfo,
    FinalizationResult,
    SourceHandleReference,
)
from trivae.query.evidence.tool_records import ToolResultRecord
from trivae.query.evidence.types import (
    MAX_CITATION_BINDINGS,
    MAX_CONTENT_BLOCKS,
    MAX_EVIDENCE_ITEMS,
    MAX_FINALIZATION_DIAGNOSTIC_ITEMS,
    MAX_LIMITATIONS,
    MAX_SOURCES_PER_EVIDENCE,
    AnswerContractError,
    AnswerFinalizationError,
    EvidenceSufficiency,
    SourceRelation,
    _model_error,
    _text,
)
from trivae.query.evidence.zero_result import has_verified_zero_result_evidence

_FATAL_GRACEFUL_CODES = frozenset({
    "INVALID_PROVENANCE", "SCOPE_VIOLATION", "MESSAGE_SOURCE_MISMATCH",
    "TRUSTED_METADATA_UNAVAILABLE", "TIME_RANGE_MISMATCH", "COVERAGE_MISMATCH",
})


@dataclass
class _FinalizationRecoveryState:
    """graceful recovery 过程中的 bounded 计数器，不会离开 Evidence 层。"""

    dropped_field_count: int = 0
    dropped_field_paths: list[str] = field(default_factory=list)
    dropped_citation_count: int = 0
    normalization_count: int = 0
    validated_citation_count: int = 0
    degradation_codes: list[str] = field(default_factory=list)
    dropped_source_evidence_ids: set[str] = field(default_factory=set, repr=False)

    def drop_field(self, path: str) -> None:
        self.dropped_field_count += 1
        if len(self.dropped_field_paths) < MAX_FINALIZATION_DIAGNOSTIC_ITEMS and path not in self.dropped_field_paths:
            self.dropped_field_paths.append(path)
        self.add_code("field_dropped")

    def drop_citation(self) -> None:
        self.dropped_citation_count += 1
        self.add_code("citation_dropped")

    def drop_citation_for_evidence(self, evidence_id: str) -> None:
        if evidence_id not in self.dropped_source_evidence_ids:
            self.dropped_source_evidence_ids.add(evidence_id)
            self.drop_citation()

    def add_code(self, code: str) -> None:
        if code not in self.degradation_codes and len(self.degradation_codes) < MAX_FINALIZATION_DIAGNOSTIC_ITEMS:
            self.degradation_codes.append(code)


def _recovery_text(value: object, path: str, state: _FinalizationRecoveryState) -> str | None:
    try:
        return _text(path, value)
    except AnswerContractError:
        state.drop_field(path)
        return None


def _recovery_list(value: object, path: str, maximum: int, state: _FinalizationRecoveryState, *, truncate: bool = True) -> list[Any] | None:
    if not isinstance(value, list):
        state.drop_field(path)
        return None
    if len(value) > maximum:
        state.drop_field(path)
        return value[:maximum] if truncate else None
    return value


def _recovery_limitations(value: object, path: str, state: _FinalizationRecoveryState) -> tuple[str, ...]:
    if isinstance(value, str):
        normalized = _recovery_text(value, path, state)
        if normalized is None:
            return ()
        state.normalization_count += 1
        state.add_code("limitations_normalized")
        return (normalized,)
    items = _recovery_list(value, path, MAX_LIMITATIONS, state, truncate=False)
    if items is None:
        return ()
    return tuple(t for idx, item in enumerate(items) if (t := _recovery_text(item, f"{path}[{idx}]", state)) is not None)


def _recovery_model_sources(value: object, path: str, state: _FinalizationRecoveryState) -> tuple[tuple[tuple[str, SourceRelation], ...], bool]:
    items = _recovery_list(value, path, MAX_SOURCES_PER_EVIDENCE, state, truncate=False)
    if items is None:
        return (), True
    sources: list[tuple[str, SourceRelation]] = []
    had_invalid = False
    for idx, raw_src in enumerate(items):
        spath = f"{path}[{idx}]"
        try:
            sources.append(_parse_model_source(raw_src, spath))
        except AnswerFinalizationError:
            had_invalid = True
            state.drop_field(spath)
    return tuple(sources), had_invalid


def _recovery_full_sources(value: object, path: str, state: _FinalizationRecoveryState) -> tuple[tuple[EvidenceSource, ...], bool]:
    items = _recovery_list(value, path, MAX_SOURCES_PER_EVIDENCE, state, truncate=False)
    if items is None:
        return (), True
    sources: list[EvidenceSource] = []
    had_invalid = False
    for idx, raw_src in enumerate(items):
        spath = f"{path}[{idx}]"
        if not isinstance(raw_src, Mapping):
            had_invalid = True
            state.drop_field(spath)
            continue
        try:
            sources.append(EvidenceSource(raw_src["relation"], _parse_source(raw_src["source"], f"{spath}.source")))
        except (KeyError, AnswerFinalizationError, AnswerContractError):
            had_invalid = True
            state.drop_field(spath)
    return tuple(sources), had_invalid


def _recovery_sufficiency(value: object, path: str, state: _FinalizationRecoveryState) -> EvidenceSufficiency | None:
    if isinstance(value, str) and value in {"sufficient", "partial", "insufficient"}:
        return value  # type: ignore[return-value]
    state.drop_field(path)
    return None


def _recovery_blocks(payload: Mapping[str, Any], state: _FinalizationRecoveryState) -> tuple[AnswerContentBlock, ...]:
    raw_blocks: object = payload.get("content_blocks")
    if raw_blocks is None and "answer" in payload:
        raw_blocks = [{"block_id": "answer", "text": payload.get("answer")}]
    items = _recovery_list(raw_blocks, "content_blocks", MAX_CONTENT_BLOCKS, state)
    if items is None:
        raw_answer = _recovery_text(payload.get("answer"), "answer", state)
        return () if raw_answer is None else (AnswerContentBlock("answer", raw_answer),)
    blocks: list[AnswerContentBlock] = []
    for idx, raw_block in enumerate(items):
        path = f"content_blocks[{idx}]"
        if not isinstance(raw_block, Mapping):
            state.drop_field(path)
            continue
        block_id = _recovery_text(raw_block.get("block_id"), f"{path}.block_id", state)
        text = _recovery_text(raw_block.get("text"), f"{path}.text", state)
        if block_id is None or text is None:
            continue
        try:
            blocks.append(AnswerContentBlock(block_id, text))
        except AnswerContractError:
            state.drop_field(path)
    return tuple(blocks)


def _recovery_candidate_artifact(
    payload: Mapping[str, Any], *, has_tool_results: bool, state: _FinalizationRecoveryState
) -> tuple[AnswerArtifact, tuple[tuple[str, str], ...]]:
    raw_claims = _recovery_list(payload.get("claims"), "claims", MAX_CONTENT_BLOCKS, state)
    if raw_claims is None:
        fallback = _recovery_text(payload.get("answer"), "answer", state)
        if fallback is None:
            raise _model_error("INVALID_MODEL_CANDIDATE", "model answer contains no readable claim")
        return AnswerArtifact((AnswerContentBlock("answer", fallback),), limitations=_recovery_limitations(payload.get("limitations", []), "limitations", state)), ()

    blocks: list[AnswerContentBlock] = []
    evidence: list[EvidenceItem] = []
    binding_targets: list[tuple[str, str]] = []
    answer_limitations = _recovery_limitations(payload.get("limitations", []), "limitations", state)
    for idx, raw_claim in enumerate(raw_claims):
        path = f"claims[{idx}]"
        if not isinstance(raw_claim, Mapping):
            state.drop_field(path)
            continue
        if (text := _recovery_text(raw_claim.get("text"), f"{path}.text", state)) is None:
            continue
        block_id = f"claim-{len(blocks) + 1}"
        blocks.append(AnswerContentBlock(block_id, text))
        claim_lims = _recovery_limitations(raw_claim.get("limitations", []), f"{path}.limitations", state)
        model_sources, had_invalid = _recovery_model_sources(raw_claim.get("sources", []), f"{path}.sources", state)
        if has_tool_results:
            merged_sources = merge_inline_claim_sources(model_sources, text)
            if len(merged_sources) > MAX_SOURCES_PER_EVIDENCE:
                had_invalid = True
                state.drop_field(f"{path}.sources")
                model_sources = merged_sources[:MAX_SOURCES_PER_EVIDENCE]
            else:
                model_sources = merged_sources
        finding = (
            _recovery_text(raw_claim.get("finding"), f"{path}.finding", state)
            if "finding" in raw_claim
            else text[:120]
        )
        criterion = (
            _recovery_text(raw_claim.get("criterion"), f"{path}.criterion", state)
            if "criterion" in raw_claim
            else "cited_sources"
        )
        sufficiency: EvidenceSufficiency | None = (
            _recovery_sufficiency(raw_claim.get("sufficiency"), f"{path}.sufficiency", state)
            if "sufficiency" in raw_claim
            else "partial"
        )
        if not has_tool_results:
            answer_limitations = tuple((*answer_limitations, *claim_lims))[:MAX_LIMITATIONS]
            continue
        if finding is None or criterion is None or sufficiency is None:
            if model_sources or had_invalid:
                state.drop_citation()
            continue
        evidence_id = f"e{len(evidence) + 1}"
        evidence.append(EvidenceItem(
            evidence_id=evidence_id, finding=finding, criterion=criterion, sufficiency=sufficiency,
            sources=tuple(EvidenceSource(rel, SourceHandleReference(sid)) for sid, rel in model_sources),
            limitations=claim_lims,
        ))
        if had_invalid:
            state.drop_citation_for_evidence(evidence_id)
        binding_targets.append((block_id, evidence_id))

    if not blocks:
        raise _model_error("INVALID_MODEL_CANDIDATE", "model answer contains no readable claim", "claims")
    return AnswerArtifact(tuple(blocks), evidence_items=tuple(evidence), limitations=answer_limitations), tuple(binding_targets)


def _recovery_full_artifact(
    payload: Mapping[str, Any], *, has_tool_results: bool, state: _FinalizationRecoveryState
) -> tuple[AnswerArtifact, tuple[tuple[str, str], ...]]:
    del has_tool_results
    blocks = _recovery_blocks(payload, state)
    if not blocks:
        raise _model_error("INVALID_ANSWER_ARTIFACT", "final answer contains no readable content")
    raw_items = _recovery_list(payload.get("evidence_items", []), "evidence_items", MAX_EVIDENCE_ITEMS, state) or []
    evidence: list[EvidenceItem] = []
    for idx, raw_item in enumerate(raw_items):
        path = f"evidence_items[{idx}]"
        if not isinstance(raw_item, Mapping):
            state.drop_field(path)
            continue
        evidence_id = _recovery_text(raw_item.get("evidence_id"), f"{path}.evidence_id", state)
        finding = _recovery_text(raw_item.get("finding"), f"{path}.finding", state)
        criterion = _recovery_text(raw_item.get("criterion"), f"{path}.criterion", state)
        sufficiency = _recovery_sufficiency(raw_item.get("sufficiency"), f"{path}.sufficiency", state)
        if evidence_id is None or finding is None or criterion is None or sufficiency is None:
            continue
        sources, had_invalid = _recovery_full_sources(raw_item.get("sources", []), f"{path}.sources", state)
        limitations = _recovery_limitations(raw_item.get("limitations", []), f"{path}.limitations", state)
        try:
            evidence.append(EvidenceItem(evidence_id, finding, criterion, sufficiency, sources, limitations))
            if had_invalid:
                state.drop_citation_for_evidence(evidence_id)
        except AnswerContractError:
            state.drop_field(path)

    raw_bindings = _recovery_list(payload.get("citation_bindings", []), "citation_bindings", MAX_CITATION_BINDINGS, state) or []
    binding_targets: list[tuple[str, str]] = []
    binding_blocks: set[str] = set()
    for idx, raw_binding in enumerate(raw_bindings):
        path = f"citation_bindings[{idx}]"
        if not isinstance(raw_binding, Mapping):
            state.drop_citation()
            state.drop_field(path)
            continue
        block_id = _recovery_text(raw_binding.get("content_block_id"), f"{path}.content_block_id", state)
        raw_ids = raw_binding.get("evidence_ids")
        if block_id is None or not isinstance(raw_ids, list) or not raw_ids or block_id in binding_blocks or len(raw_ids) > MAX_EVIDENCE_ITEMS:
            state.drop_citation()
            state.drop_field(path)
            continue
        for raw_id in raw_ids:
            if (eid := _recovery_text(raw_id, f"{path}.evidence_ids", state)) is not None:
                binding_targets.append((block_id, eid))
        binding_blocks.add(block_id)
    return AnswerArtifact(blocks, evidence_items=tuple(evidence), limitations=_recovery_limitations(payload.get("limitations", []), "limitations", state)), tuple(binding_targets)


def _recovery_markdown_artifact(
    normalized: str, *, has_tool_results: bool, state: _FinalizationRecoveryState
) -> tuple[AnswerArtifact, tuple[tuple[str, str], ...]]:
    artifact, binding_targets, dropped_fields, overflow_eids = build_recovered_markdown_artifact(
        normalized, has_tool_results=has_tool_results
    )
    for path in dropped_fields:
        state.drop_field(path)
    for eid in overflow_eids:
        state.drop_citation_for_evidence(eid)
    return artifact, binding_targets


def _hydrate_recovered_evidence(
    evidence: tuple[EvidenceItem, ...],
    *,
    run_id: str | None,
    tool_results: tuple[ToolResultRecord, ...],
    scope: ExecutionScope,
    accepted_run_ids: tuple[str, ...],
    state: _FinalizationRecoveryState,
) -> tuple[EvidenceItem, ...]:
    if not tool_results:
        return evidence
    if not run_id:
        raise _model_error("INVALID_PROVENANCE", "current run identity is unavailable")
    records = _record_index(tool_results, run_id, accepted_run_ids)
    finalized: list[EvidenceItem] = []
    for i, item in enumerate(evidence):
        sources: list[EvidenceSource] = []
        for si, src in enumerate(item.sources):
            spath = f"evidence_items[{i}].sources[{si}].source"
            try:
                sources.append(_finalize_source(src, run_id=run_id, accepted_run_ids=accepted_run_ids, records=records, scope=scope, source_path=spath))
            except AnswerFinalizationError as exc:
                if exc.code in _FATAL_GRACEFUL_CODES:
                    raise
                state.drop_citation_for_evidence(item.evidence_id)
                state.drop_field(spath)
        state.validated_citation_count += len(sources)
        finalized.append(replace(item, sources=tuple(sources)))
    return tuple(finalized)


def _recovery_error_result(exc: AnswerFinalizationError) -> FinalizationResult:
    return FinalizationResult(
        artifact=None,
        diagnostics=FinalizationDiagnostics("failed", False, exc.code, exc.path, ("finalization_failed",)),
        error=FinalizationErrorInfo(exc.code, exc.message, exc.path),
    )


def finalize_answer_gracefully(
    output: str,
    *,
    run_id: str | None,
    tool_results: tuple[ToolResultRecord, ...],
    scope: ExecutionScope,
    accepted_run_ids: tuple[str, ...] = (),
) -> FinalizationResult:
    """先走 strict finalizer，局部错误才进入有界 deterministic recovery。"""

    repaired_quotes_count = 0
    effective_output = output
    try:
        artifact = finalize_answer(effective_output, run_id=run_id, tool_results=tool_results, scope=scope, accepted_run_ids=accepted_run_ids)
    except AnswerFinalizationError as initial_error:
        strict_error = initial_error
        if strict_error.code == "INVALID_ANSWER_ARTIFACT" and isinstance(output, str) and is_structured_answer_envelope(output.strip()):
            import trivae.query.evidence as evidence_pkg

            if (repaired := evidence_pkg.repair_unescaped_json_quotes(output)) is not None:
                effective_output, repaired_quotes_count = repaired
                try:
                    artifact = finalize_answer(effective_output, run_id=run_id, tool_results=tool_results, scope=scope, accepted_run_ids=accepted_run_ids)
                except AnswerFinalizationError as repaired_err:
                    strict_error = repaired_err
                else:
                    return FinalizationResult(
                        artifact=artifact,
                        diagnostics=FinalizationDiagnostics(
                            status="valid", user_answer_preserved=True, degradation_codes=("repaired_unescaped_json_quotes",),
                            normalization_count=repaired_quotes_count,
                            validated_citation_count=sum(len(i.sources) for i in artifact.evidence_items),
                        ),
                    )
        if strict_error.code in _FATAL_GRACEFUL_CODES or strict_error.code == "INVALID_FINAL_OUTPUT":
            return _recovery_error_result(strict_error)
        state = _FinalizationRecoveryState()
        state.add_code("strict_validation_failed")
        if repaired_quotes_count:
            state.add_code("repaired_unescaped_json_quotes")
            state.normalization_count += repaired_quotes_count
        try:
            normalized = effective_output.strip() if isinstance(effective_output, str) else ""
            if not normalized:
                return _recovery_error_result(strict_error)
            binding_targets: tuple[tuple[str, str], ...]
            if is_structured_answer_envelope(normalized):
                try:
                    decoded = json.loads(normalized)
                except json.JSONDecodeError:
                    return _recovery_error_result(strict_error)
                if not isinstance(decoded, Mapping):
                    return _recovery_error_result(strict_error)
                if decoded.get("kind") == NO_RESULT_KIND:
                    no_result = parse_model_no_result_candidate(normalized)
                    if not has_verified_zero_result_evidence(tool_results):
                        return _recovery_error_result(_model_error("INVALID_FINAL_OUTPUT", "zero-result final answer lacks verified complete-and-empty retrieval evidence"))
                    recovered, binding_targets = compile_model_no_result_answer(no_result), ()
                elif "claims" in decoded:
                    recovered, binding_targets = _recovery_candidate_artifact(decoded, has_tool_results=bool(tool_results), state=state)
                else:
                    recovered, binding_targets = _recovery_full_artifact(decoded, has_tool_results=bool(tool_results), state=state)
            else:
                recovered, binding_targets = _recovery_markdown_artifact(
                    normalized, has_tool_results=bool(tool_results), state=state
                )
            hydrated = _hydrate_recovered_evidence(
                recovered.evidence_items, run_id=run_id, tool_results=tool_results,
                scope=scope, accepted_run_ids=accepted_run_ids, state=state,
            )
            usable_evidence = tuple(i for i in hydrated if i.sources) if tool_results else hydrated
            valid_eids = {i.evidence_id for i in usable_evidence if i.sources}
            block_ids = {b.block_id for b in recovered.content_blocks}
            binding_map: dict[str, list[str]] = {}
            for block_id, eid in binding_targets:
                if block_id not in block_ids:
                    state.drop_citation()
                elif eid not in valid_eids:
                    if eid not in state.dropped_source_evidence_ids:
                        state.drop_citation()
                elif eid not in binding_map.setdefault(block_id, []):
                    binding_map[block_id].append(eid)
            bindings: list[CitationBinding] = []
            for block_id, eids in binding_map.items():
                try:
                    bindings.append(CitationBinding(block_id, tuple(eids)))
                except AnswerContractError:
                    state.drop_citation()
            recovered = finalize_artifact_surface(replace(recovered, evidence_items=usable_evidence, citation_bindings=tuple(bindings)), tool_results)
        except AnswerFinalizationError as recovery_error:
            return _recovery_error_result(recovery_error)
        except AnswerContractError:
            return _recovery_error_result(_model_error("INVALID_ANSWER_ARTIFACT", "finalization recovery produced no valid artifact"))
        return FinalizationResult(
            artifact=recovered,
            diagnostics=FinalizationDiagnostics(
                status="degraded", user_answer_preserved=True, error_code=strict_error.code, error_path=strict_error.path,
                degradation_codes=tuple(state.degradation_codes), dropped_field_count=state.dropped_field_count,
                dropped_field_paths=tuple(state.dropped_field_paths), dropped_citation_count=state.dropped_citation_count,
                normalization_count=state.normalization_count, validated_citation_count=state.validated_citation_count,
            ),
        )
    return FinalizationResult(
        artifact=artifact,
        diagnostics=FinalizationDiagnostics("valid", True, validated_citation_count=sum(len(i.sources) for i in artifact.evidence_items)),
    )
