"""模型回答严格解析、来源回填与确定性 finalization。"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, Literal, Mapping

from trivae.capabilities.contracts import ExecutionScope
from trivae.query.evidence.inline_citations import (
    compile_artifact_inline_citations,
    extract_inline_citation_handles,
    merge_inline_claim_sources,
    strip_injected_inline_citations,
)
from trivae.query.evidence.markdown_answer import (
    compile_markdown_answer,
    decode_answer_output,
)
from trivae.query.evidence.models import (
    EMPTY_ANSWER_KINDS,
    INSUFFICIENT_EVIDENCE_KIND,
    NO_RESULT_KIND,
    AnswerArtifact,
    AnswerContentBlock,
    CitationBinding,
    EvidenceItem,
    EvidenceSource,
    MessageDisplaySnapshot,
    MessageSource,
    ModelAnswerCandidate,
    ModelAnswerClaim,
    ModelAnswerNoResult,
    SourceHandleReference,
    SourceReference,
    StructuredSource,
)
from trivae.query.evidence.tool_records import (
    ToolMessageItem,
    ToolResultRecord,
    ToolStructuredItem,
    _assert_message_matches_recent_window,
    _attach_execution_facts,
)
from trivae.query.evidence.types import (
    _MISSING_STRUCTURED_VALUE,
    MAX_SAFE_EXCERPT_CHARS,
    AnswerContractError,
    AnswerFinalizationError,
    SourceRelation,
    _model_error,
    _text,
    extract_urls,
    scope_snapshot,
)
from trivae.query.evidence.web_evidence import has_web_tool_results, validate_answer_web_urls
from trivae.query.evidence.zero_result import classify_empty_result
from trivae.retrieval.structured import MessageProjection


def _decode_json_object(output: str, label: str) -> Mapping[str, Any]:
    if not isinstance(output, str) or not output.strip():
        raise _model_error("INVALID_FINAL_OUTPUT", "final answer must be non-empty text")
    try:
        decoded = json.loads(output.strip())
    except json.JSONDecodeError as exc:
        raise _model_error("INVALID_MODEL_CANDIDATE", f"{label} is not valid JSON") from exc
    if not isinstance(decoded, Mapping):
        raise _model_error("INVALID_MODEL_CANDIDATE", f"{label} must be an object")
    return decoded


def _parse_empty_outcome(decoded: Mapping[str, Any], kind: str) -> ModelAnswerNoResult:
    if decoded.get("kind") != kind:
        raise _model_error("INVALID_MODEL_CANDIDATE", f"answer kind must be {kind}", "kind")
    if "claims" in decoded:
        raise _model_error("INVALID_MODEL_CANDIDATE", f"{kind} answer must not carry a claims field", "claims")
    summary_value = decoded.get("summary")
    if not isinstance(summary_value, str):
        raise _model_error("INVALID_MODEL_CANDIDATE", "no-result answer requires a summary", "summary")
    try:
        return ModelAnswerNoResult(summary=summary_value, limitations=tuple(decoded.get("limitations") or ()))
    except (AnswerContractError, TypeError) as exc:
        raise _model_error("INVALID_MODEL_CANDIDATE", str(exc)) from exc


def parse_model_no_result_candidate(output: str) -> ModelAnswerNoResult:
    return _parse_empty_outcome(_decode_json_object(output, "no-result answer"), NO_RESULT_KIND)


def compile_model_no_result_answer(candidate: ModelAnswerNoResult) -> AnswerArtifact:
    return AnswerArtifact(content_blocks=(AnswerContentBlock("answer", candidate.summary),), limitations=candidate.limitations)


def _payload_list(payload: Mapping[str, Any], name: str, *, code: str = "INVALID_ANSWER_ARTIFACT", path: str | None = None) -> list[Any]:
    value = payload.get(name, [])
    if not isinstance(value, list):
        raise _model_error(code, f"{name} must be an array", path or name)
    return value


def _parse_source(raw: object, path: str) -> SourceReference:
    if not isinstance(raw, Mapping):
        raise _model_error("INVALID_SOURCE", "source must be an object", path)
    source_type = raw.get("type")
    try:
        if source_type == "handle":
            return SourceHandleReference(source_id=raw["source_id"])
        if source_type == "message":
            return MessageSource(
                run_id=raw["run_id"], tool_call_id=raw["tool_call_id"], tool_result_id=raw["tool_result_id"],
                result_item_id=raw["result_item_id"], session_id=raw["session_id"], internal_message_id=raw["internal_message_id"],
            )
        if source_type == "structured":
            return StructuredSource(
                run_id=raw["run_id"], tool_call_id=raw["tool_call_id"], tool_result_id=raw["tool_result_id"],
                locator_kind=raw["locator_kind"], locator=raw["locator"],
                value_snapshot=raw.get("value_snapshot", _MISSING_STRUCTURED_VALUE), source_id=raw.get("source_id"),
            )
    except KeyError as exc:
        raise _model_error("INVALID_SOURCE", "source is missing a required locator field", f"{path}.{exc.args[0]}") from exc
    except AnswerContractError as exc:
        raise _model_error("INVALID_SOURCE", str(exc), path) from exc
    raise _model_error("INVALID_SOURCE", "source type must be message or structured", f"{path}.type")


def _parse_evidence_source(raw_src: object, spath: str) -> EvidenceSource:
    if not isinstance(raw_src, Mapping):
        raise _model_error("INVALID_SOURCE", "evidence source must be an object", spath)
    try:
        return EvidenceSource(raw_src["relation"], _parse_source(raw_src["source"], f"{spath}.source"))
    except KeyError as exc:
        raise _model_error("INVALID_SOURCE", "evidence source is missing a required field", spath) from exc
    except AnswerContractError as exc:
        raise _model_error("INVALID_SOURCE", str(exc), spath) from exc


def _parse_candidate(payload: Mapping[str, Any]) -> AnswerArtifact:
    raw_blocks = payload.get("content_blocks")
    if raw_blocks is None:
        if "answer" not in payload:
            raise _model_error("INVALID_ANSWER_ARTIFACT", "answer artifact requires content_blocks or answer", "answer")
        raw_blocks = [{"block_id": "answer", "text": payload["answer"]}]
    if not isinstance(raw_blocks, list):
        raise _model_error("INVALID_ANSWER_ARTIFACT", "content_blocks must be an array", "content_blocks")
    blocks: list[AnswerContentBlock] = []
    for idx, raw_block in enumerate(raw_blocks):
        path = f"content_blocks[{idx}]"
        if not isinstance(raw_block, Mapping):
            raise _model_error("INVALID_ANSWER_ARTIFACT", "content block must be an object", path)
        try:
            blocks.append(AnswerContentBlock(raw_block["block_id"], raw_block["text"]))
        except KeyError as exc:
            raise _model_error("INVALID_ANSWER_ARTIFACT", "content block is missing a required field", path) from exc
        except AnswerContractError as exc:
            raise _model_error("INVALID_ANSWER_ARTIFACT", str(exc), path) from exc

    evidence: list[EvidenceItem] = []
    for idx, raw_item in enumerate(_payload_list(payload, "evidence_items")):
        path = f"evidence_items[{idx}]"
        if not isinstance(raw_item, Mapping):
            raise _model_error("INVALID_EVIDENCE", "evidence item must be an object", path)
        sources: list[EvidenceSource] = []
        for s_idx, raw_src in enumerate(_payload_list(raw_item, "sources", code="INVALID_EVIDENCE", path=f"{path}.sources")):
            spath = f"{path}.sources[{s_idx}]"
            sources.append(_parse_evidence_source(raw_src, spath))
        raw_lims = _payload_list(raw_item, "limitations", code="INVALID_EVIDENCE", path=path)
        try:
            evidence.append(EvidenceItem(
                evidence_id=raw_item["evidence_id"], finding=raw_item["finding"],
                criterion=raw_item["criterion"], sufficiency=raw_item["sufficiency"],
                sources=tuple(sources), limitations=tuple(raw_lims),
            ))
        except KeyError as exc:
            raise _model_error("INVALID_EVIDENCE", "evidence item is missing a required field", path) from exc
        except (AnswerContractError, TypeError) as exc:
            raise _model_error("INVALID_EVIDENCE", str(exc), path) from exc

    bindings: list[CitationBinding] = []
    for idx, raw_binding in enumerate(_payload_list(payload, "citation_bindings")):
        path = f"citation_bindings[{idx}]"
        if not isinstance(raw_binding, Mapping):
            raise _model_error("INVALID_CITATION_BINDING", "citation binding must be an object", path)
        try:
            raw_eids = raw_binding["evidence_ids"]
            if not isinstance(raw_eids, list):
                raise _model_error("INVALID_CITATION_BINDING", "evidence_ids must be an array", f"{path}.evidence_ids")
            bindings.append(CitationBinding(content_block_id=raw_binding["content_block_id"], evidence_ids=tuple(raw_eids)))
        except KeyError as exc:
            raise _model_error("INVALID_CITATION_BINDING", "citation binding is missing a required field", path) from exc
        except (AnswerContractError, TypeError) as exc:
            raise _model_error("INVALID_CITATION_BINDING", str(exc), path) from exc

    raw_lims = _payload_list(payload, "limitations")
    try:
        return AnswerArtifact(tuple(blocks), tuple(bindings), tuple(evidence), tuple(raw_lims))
    except (AnswerContractError, TypeError) as exc:
        raise _model_error("INVALID_ANSWER_ARTIFACT", str(exc)) from exc


def _parse_model_source(raw: object, path: str) -> tuple[str, SourceRelation]:
    if isinstance(raw, str):
        source_id: object = raw
        relation: object = "supports"
    elif isinstance(raw, Mapping):
        source_id, relation = raw.get("source_id"), raw.get("relation", "supports")
    else:
        raise _model_error("INVALID_SOURCE", "model source must be a handle string or object", path)
    try:
        normalized_source_id = _text(f"{path}.source_id", source_id, max_chars=256)
    except AnswerContractError as exc:
        raise _model_error("INVALID_SOURCE", str(exc), path) from exc
    if relation not in ("supports", "contradicts", "context"):
        raise _model_error("INVALID_SOURCE", "source relation is invalid", f"{path}.relation")
    return normalized_source_id, relation


def parse_model_answer_candidate(output: str) -> ModelAnswerCandidate:
    """解析新的 semantic-only final contract，不接受 host-owned Artifact bookkeeping。"""

    return _parse_claims(_decode_json_object(output, "model answer candidate"))


def _parse_claims(decoded: Mapping[str, Any]) -> ModelAnswerCandidate:
    claims: list[ModelAnswerClaim] = []
    for idx, raw_claim in enumerate(_payload_list(decoded, "claims")):
        path = f"claims[{idx}]"
        if not isinstance(raw_claim, Mapping):
            raise _model_error("INVALID_MODEL_CANDIDATE", "claim must be an object", path)
        raw_sources = _payload_list(raw_claim, "sources", code="INVALID_MODEL_CANDIDATE", path=f"{path}.sources")
        sources = tuple(_parse_model_source(s, f"{path}.sources[{si}]") for si, s in enumerate(raw_sources))
        raw_lims = _payload_list(raw_claim, "limitations", code="INVALID_MODEL_CANDIDATE", path=f"{path}.limitations")
        try:
            text_val = raw_claim["text"]
            merged_sources = merge_inline_claim_sources(sources, text_val) if isinstance(text_val, str) else sources
            kwargs: dict[str, Any] = {"text": text_val, "sources": merged_sources, "limitations": tuple(raw_lims)}
            if "finding" in raw_claim:
                if raw_claim["finding"] is None:
                    raise AnswerContractError("claim finding must be a non-empty string")
                kwargs["finding"] = raw_claim["finding"]
            if "criterion" in raw_claim:
                if raw_claim["criterion"] is None:
                    raise AnswerContractError("claim criterion must be a non-empty string")
                kwargs["criterion"] = raw_claim["criterion"]
            if "sufficiency" in raw_claim:
                kwargs["sufficiency"] = raw_claim["sufficiency"]
            claims.append(ModelAnswerClaim(**kwargs))
        except KeyError as exc:
            raise _model_error("INVALID_MODEL_CANDIDATE", "claim is missing a required field", f"{path}.{exc.args[0]}") from exc
        except (AnswerContractError, TypeError) as exc:
            raise _model_error("INVALID_MODEL_CANDIDATE", str(exc), path) from exc

    raw_lims = _payload_list(decoded, "limitations", code="INVALID_MODEL_CANDIDATE")
    try:
        return ModelAnswerCandidate(tuple(claims), tuple(raw_lims))
    except (AnswerContractError, TypeError) as exc:
        raise _model_error("INVALID_MODEL_CANDIDATE", str(exc)) from exc


def compile_model_answer_candidate(
    candidate: ModelAnswerCandidate, *, has_tool_results: bool, allow_uncited_sections: bool = False
) -> AnswerArtifact:
    """由 Host 确定性生成 block/evidence/binding identity，再交给同一 strict finalizer。"""

    blocks = tuple(AnswerContentBlock(f"claim-{i + 1}", c.text) for i, c in enumerate(candidate.claims))
    try:
        if not has_tool_results:
            claim_lims = tuple(lim for c in candidate.claims for lim in c.limitations)
            return AnswerArtifact(content_blocks=blocks, limitations=(*candidate.limitations, *claim_lims))
        evidence_items: list[EvidenceItem] = []
        bindings: list[CitationBinding] = []
        uncited_lims: list[str] = []
        for i, c in enumerate(candidate.claims):
            if allow_uncited_sections and not c.sources:
                uncited_lims.extend(c.limitations)
                continue
            eid = f"e{len(evidence_items) + 1}"
            evidence_items.append(EvidenceItem(
                evidence_id=eid, finding=c.finding if c.finding is not None else c.text[:120],
                criterion=c.criterion if c.criterion is not None else "cited_sources",
                sufficiency=c.sufficiency, limitations=c.limitations,
                sources=tuple(EvidenceSource(rel, SourceHandleReference(sid)) for sid, rel in c.sources),
            ))
            bindings.append(CitationBinding(f"claim-{i + 1}", (eid,)))
        return AnswerArtifact(blocks, tuple(bindings), tuple(evidence_items), (*candidate.limitations, *uncited_lims))
    except AnswerContractError as exc:
        raise _model_error("INVALID_ANSWER_ARTIFACT", str(exc)) from exc


def parse_answer_output(output: str) -> AnswerArtifact:
    """解析模型 final synthesis；plain text 只能形成无 citation 的内容块。"""

    if not isinstance(output, str) or not output.strip():
        raise _model_error("INVALID_FINAL_OUTPUT", "final answer must be non-empty text")
    normalized = output.strip()
    try:
        decoded = json.loads(normalized)
    except json.JSONDecodeError as exc:
        if normalized.startswith(("{", "[", "```")):
            raise _model_error("INVALID_ANSWER_ARTIFACT", "structured final answer is not valid JSON") from exc
        return AnswerArtifact(content_blocks=(AnswerContentBlock("answer", normalized),))
    if not isinstance(decoded, Mapping):
        raise _model_error("INVALID_ANSWER_ARTIFACT", "structured final answer must be an object")
    return _parse_candidate(decoded)


def _replace_identity_prefix(identity: str, actual: str, alias: str) -> str:
    return alias + identity[len(actual) :] if identity.startswith(actual + "/") else identity


def _record_index(
    records: tuple[ToolResultRecord, ...], run_id: str, accepted_run_ids: tuple[str, ...] = ()
) -> dict[tuple[str, str], ToolResultRecord]:
    indexed: dict[tuple[str, str], ToolResultRecord] = {}
    aliases = tuple(a for a in accepted_run_ids if a and a != run_id)
    for record in records:
        if record.run_id != run_id:
            continue
        keys = [(record.tool_call_id, record.tool_result_id)]
        for alias in aliases:
            alias_key = (_replace_identity_prefix(record.tool_call_id, run_id, alias), _replace_identity_prefix(record.tool_result_id, run_id, alias))
            if alias_key not in keys:
                keys.append(alias_key)
        for key in keys:
            if key in indexed:
                raise _model_error("INVALID_PROVENANCE", "duplicate current-run tool result identity")
            indexed[key] = record
    return indexed


def _scope_allows_message(message: MessageProjection, scope: ExecutionScope) -> bool:
    if scope.allowed_session_ids is not None and message.session_id not in scope.allowed_session_ids:
        return False
    if scope.start_timestamp is not None and message.timestamp < scope.start_timestamp:
        return False
    return scope.end_timestamp is None or message.timestamp < scope.end_timestamp


def _fallback_empty_excerpt(message: MessageProjection) -> str:
    """为无文本正文的合法 Canonical 消息生成确定性只读摘要，避免单条空/未展开消息炸毁整篇回答。"""

    if message.unexpanded_forward_paths:
        return "[未展开合并转发]"
    if message.recalled:
        return "[已撤回消息]"
    if message.message_type and message.message_type != "text":
        return f"[{message.message_type}]"
    return "[空消息]"


def _hydrate_snapshot(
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
        excerpt = _fallback_empty_excerpt(message)
        truncated = False
    return MessageDisplaySnapshot(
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


def _resolve_source_handle(
    source_id: str, records: Mapping[tuple[str, str], ToolResultRecord], source_path: str
) -> tuple[ToolResultRecord, Literal["message", "structured"], ToolMessageItem | ToolStructuredItem]:
    matches: list[tuple[ToolResultRecord, Literal["message", "structured"], ToolMessageItem | ToolStructuredItem]] = []
    seen_records: set[int] = set()
    for record in records.values():
        if id(record) in seen_records:
            continue
        seen_records.add(id(record))
        if (resolved := record.resolve_source_handle(source_id)) is not None:
            matches.append((record, resolved[0], resolved[1]))
    if not matches:
        raise _model_error("UNRESOLVED_SOURCE_HANDLE", "source handle does not exist in the current run", source_path)
    if len(matches) > 1:
        raise _model_error("AMBIGUOUS_SOURCE_HANDLE", "source handle resolves to multiple tool results", source_path)
    return matches[0]


def _finalize_source(
    source: EvidenceSource,
    *,
    run_id: str,
    accepted_run_ids: tuple[str, ...],
    records: dict[tuple[str, str], ToolResultRecord],
    scope: ExecutionScope,
    source_path: str,
) -> EvidenceSource:
    reference = source.reference
    msg_item: ToolMessageItem | None = None
    if isinstance(reference, SourceHandleReference):
        record, source_type, item = _resolve_source_handle(reference.source_id, records, source_path)
        if source_type == "message":
            if not isinstance(item, ToolMessageItem):
                raise _model_error("INVALID_PROVENANCE", "resolved message source item is invalid", source_path)
            msg_item = item
            reference = MessageSource(
                record.run_id, record.tool_call_id, record.tool_result_id,
                item.result_item_id, item.message.session_id, item.message.internal_message_id,
            )
        else:
            if not isinstance(item, ToolStructuredItem):
                raise _model_error("INVALID_PROVENANCE", "resolved structured source item is invalid", source_path)
            reference = StructuredSource(
                record.run_id, record.tool_call_id, record.tool_result_id,
                item.locator_kind, item.locator, source_id=item.source_id,
            )
    if reference.run_id != run_id and reference.run_id not in accepted_run_ids:
        raise _model_error("INVALID_PROVENANCE", "source does not belong to the current run", f"{source_path}.run_id")
    matched = records.get((reference.tool_call_id, reference.tool_result_id))
    if matched is None:
        raise _model_error("INVALID_PROVENANCE", "source tool result was not obtained in the current run", source_path)
    if matched.scope_snapshot != scope_snapshot(scope):
        raise _model_error("SCOPE_VIOLATION", "source result scope does not match the current trusted scope", source_path)

    if isinstance(reference, MessageSource):
        if msg_item is None:
            msg_item = next((i for _, i in matched.model_messages() if i.result_item_id == reference.result_item_id), None)
        if msg_item is None:
            raise _model_error("UNRESOLVED_MESSAGE_SOURCE", "message result item does not exist", f"{source_path}.result_item_id")
        message = msg_item.message
        if message.session_id != reference.session_id or message.internal_message_id != reference.internal_message_id:
            raise _model_error("MESSAGE_SOURCE_MISMATCH", "message locator does not match the tool result", source_path)
        if not _scope_allows_message(message, scope):
            raise _model_error("SCOPE_VIOLATION", "message source is outside the trusted execution scope", source_path)
        _assert_message_matches_recent_window(matched, message, source_path)
        snapshot = _hydrate_snapshot(
            message, content_truncated=msg_item.content_truncated, source_urls=msg_item.urls,
            content_offset=msg_item.content_offset, content_total_chars=msg_item.content_total_chars,
        )
        return EvidenceSource(source.relation, replace(reference, snapshot=snapshot))

    struct_item = next((i for i in matched.structured_items if i.locator_kind == reference.locator_kind and i.locator == reference.locator), None)
    if struct_item is None:
        raise _model_error("UNRESOLVED_STRUCTURED_SOURCE", "structured locator does not exist", f"{source_path}.locator")
    if reference.source_id is not None and reference.source_id != struct_item.source_id:
        raise _model_error("STRUCTURED_SOURCE_ID_MISMATCH", "structured source identity does not match the tool result", f"{source_path}.source_id")
    if reference.value_snapshot is not _MISSING_STRUCTURED_VALUE and reference.value_snapshot != struct_item.value_snapshot:
        raise _model_error("STRUCTURED_VALUE_MISMATCH", "structured source value does not match the tool result", f"{source_path}.value_snapshot")
    return EvidenceSource(
        source.relation,
        replace(
            reference,
            value_snapshot=struct_item.value_snapshot,
            query_scope_snapshot=matched.query_scope_snapshot,
            execution_limitations=matched.limitations,
            source_id=struct_item.source_id,
        ),
    )


def finalize_artifact_surface(
    artifact: AnswerArtifact,
    tool_results: tuple[ToolResultRecord, ...],
) -> AnswerArtifact:
    """strict 与 recovery 共用的唯一产物收尾出口：挂载执行事实，剥离预写 `[[cite:N]]` 并编译/清理 handle。"""

    try:
        attached = _attach_execution_facts(artifact, tool_results)
        if tool_results:
            return compile_artifact_inline_citations(attached, tool_results=tool_results)
        new_blocks: list[AnswerContentBlock] = []
        changed = False
        for block in attached.content_blocks:
            cleaned = strip_injected_inline_citations(block.text)
            if cleaned != block.text:
                changed = True
                new_blocks.append(AnswerContentBlock(block.block_id, cleaned))
            else:
                new_blocks.append(block)
        return replace(attached, content_blocks=tuple(new_blocks)) if changed else attached
    except AnswerFinalizationError:
        raise
    except AnswerContractError as exc:
        raise _model_error("INVALID_ANSWER_ARTIFACT", str(exc)) from exc


def validate_answer_artifact(
    artifact: AnswerArtifact,
    *,
    run_id: str | None,
    tool_results: tuple[ToolResultRecord, ...],
    scope: ExecutionScope,
    accepted_run_ids: tuple[str, ...] = (),
) -> AnswerArtifact:
    """执行确定性 validation/hydration；不判断自然语言 claim 的语义蕴含。"""

    if tool_results:
        if not artifact.evidence_items:
            raise _model_error("MISSING_EVIDENCE", "tool-backed answer must include evidence items", "evidence_items")
        if not artifact.citation_bindings:
            raise _model_error("MISSING_EVIDENCE", "tool-backed answer must bind content blocks to evidence", "citation_bindings")
        for idx, item in enumerate(artifact.evidence_items):
            if not item.sources:
                raise _model_error("MISSING_EVIDENCE", "tool-backed evidence must include at least one source", f"evidence_items[{idx}].sources")
    if not artifact.evidence_items:
        return finalize_artifact_surface(artifact, tool_results)
    if not run_id:
        raise _model_error("INVALID_PROVENANCE", "current run identity is unavailable")
    records = _record_index(tool_results, run_id, accepted_run_ids)
    finalized_items = tuple(
        replace(
            item,
            sources=tuple(
                _finalize_source(
                    src, run_id=run_id, accepted_run_ids=accepted_run_ids, records=records,
                    scope=scope, source_path=f"evidence_items[{i}].sources[{si}].source",
                )
                for si, src in enumerate(item.sources)
            ),
        )
        for i, item in enumerate(artifact.evidence_items)
    )
    try:
        validate_answer_web_urls(artifact, tool_results)
        return finalize_artifact_surface(replace(artifact, evidence_items=finalized_items), tool_results)
    except AnswerFinalizationError:
        raise
    except AnswerContractError as exc:
        raise _model_error("INVALID_ANSWER_ARTIFACT", str(exc)) from exc


def finalize_answer(
    output: str,
    *,
    run_id: str | None,
    tool_results: tuple[ToolResultRecord, ...],
    scope: ExecutionScope,
    accepted_run_ids: tuple[str, ...] = (),
) -> AnswerArtifact:
    """完成“解析 → 结构校验 → provenance 校验 → trusted hydrate”的提交前流程。"""

    return _finalize_decoded_answer(
        decode_answer_output(output), run_id=run_id, tool_results=tool_results, scope=scope, accepted_run_ids=accepted_run_ids
    )


def _finalize_decoded_answer(
    decoded: str | Mapping[str, Any],
    *,
    run_id: str | None,
    tool_results: tuple[ToolResultRecord, ...],
    scope: ExecutionScope,
    accepted_run_ids: tuple[str, ...],
) -> AnswerArtifact:
    if isinstance(decoded, str):
        if tool_results and not extract_inline_citation_handles(decoded):
            outcome = classify_empty_result(tool_results)
            if outcome is not None:
                return _finalize_empty_answer(outcome, ModelAnswerNoResult(decoded), tool_results)
        candidate = compile_markdown_answer(
            decoded, has_tool_results=bool(tool_results), allow_uncited_sections=has_web_tool_results(tool_results)
        )
    elif decoded.get("kind") in EMPTY_ANSWER_KINDS:
        kind = decoded["kind"]
        empty = _parse_empty_outcome(decoded, kind)
        if classify_empty_result(tool_results) != kind:
            if kind == NO_RESULT_KIND:
                raise _model_error("INVALID_FINAL_OUTPUT", "zero-result final answer lacks verified complete-and-empty retrieval evidence")
            raise _model_error("INVALID_FINAL_OUTPUT", "insufficient-evidence answer lacks incomplete empty retrieval")
        return _finalize_empty_answer(kind, empty, tool_results)
    elif "claims" in decoded:
        candidate = compile_model_answer_candidate(
            _parse_claims(decoded), has_tool_results=bool(tool_results), allow_uncited_sections=has_web_tool_results(tool_results)
        )
    else:
        candidate = _parse_candidate(decoded)
    return validate_answer_artifact(candidate, run_id=run_id, tool_results=tool_results, scope=scope, accepted_run_ids=accepted_run_ids)


def _finalize_empty_answer(kind: str, empty: ModelAnswerNoResult, tool_results: tuple[ToolResultRecord, ...]) -> AnswerArtifact:
    artifact = (
        compile_model_no_result_answer(empty) if kind == NO_RESULT_KIND
        else AnswerArtifact((AnswerContentBlock("insufficient-evidence", empty.summary),), limitations=(*empty.limitations, INSUFFICIENT_EVIDENCE_KIND))
    )
    validate_answer_web_urls(artifact, tool_results)
    return finalize_artifact_surface(artifact, tool_results)
