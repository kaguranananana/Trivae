"""模型回答严格解析、来源回填与确定性 finalization。"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, Literal, Mapping

from trivae.capabilities.contracts import ExecutionScope
from trivae.query.evidence.models import (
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
from trivae.query.evidence.zero_result import (
    has_incomplete_empty_result_evidence,
    has_verified_zero_result_evidence,
)
from trivae.retrieval.structured import MessageProjection


def _parse_empty_outcome(output: str, kind: str) -> ModelAnswerNoResult:
    """解析两种无消息来源的调查摘要；是否允许提交由各自的 Host 事实判定。"""

    if not isinstance(output, str) or not output.strip():
        raise _model_error("INVALID_FINAL_OUTPUT", "final answer must be non-empty text")
    try:
        decoded = json.loads(output.strip())
    except json.JSONDecodeError as exc:
        raise _model_error("INVALID_MODEL_CANDIDATE", "no-result answer is not valid JSON") from exc
    if not isinstance(decoded, Mapping):
        raise _model_error("INVALID_MODEL_CANDIDATE", "no-result answer must be an object")
    if decoded.get("kind") != kind:
        raise _model_error("INVALID_MODEL_CANDIDATE", f"answer kind must be {kind}", "kind")
    if "claims" in decoded:
        # 不允许 no-result 与 claims 形态混合（即使空数组）：有数据时必须走正常 citation contract。
        raise _model_error(
            "INVALID_MODEL_CANDIDATE",
            f"{kind} answer must not carry a claims field",
            "claims",
        )
    summary_value = decoded.get("summary")
    if not isinstance(summary_value, str):
        raise _model_error("INVALID_MODEL_CANDIDATE", "no-result answer requires a summary", "summary")
    try:
        return ModelAnswerNoResult(
            summary=summary_value,
            limitations=tuple(decoded.get("limitations") or ()),
        )
    except (AnswerContractError, TypeError) as exc:
        raise _model_error("INVALID_MODEL_CANDIDATE", str(exc)) from exc


def parse_model_no_result_candidate(output: str) -> ModelAnswerNoResult:
    """保留原完整空结果的公开解析入口与候选格式。"""

    return _parse_empty_outcome(output, NO_RESULT_KIND)


def compile_model_no_result_answer(candidate: ModelAnswerNoResult) -> AnswerArtifact:
    """把 zero-result candidate 编译为单一可读 block；无 evidence/citation 是契约语义。"""

    return AnswerArtifact(
        content_blocks=(AnswerContentBlock("answer", candidate.summary),),
        limitations=candidate.limitations,
    )


def _payload_list(payload: Mapping[str, Any], name: str) -> list[Any]:
    """读取 structured output 数组并拒绝隐式字符串/映射转换。"""

    value = payload.get(name, [])
    if not isinstance(value, list):
        raise _model_error("INVALID_ANSWER_ARTIFACT", f"{name} must be an array", name)
    return value


def _parse_source(raw: object, path: str) -> SourceReference:
    """只解析模型提出的 locator/value；display metadata 不从模型输入构造。"""

    if not isinstance(raw, Mapping):
        raise _model_error("INVALID_SOURCE", "source must be an object", path)
    source_type = raw.get("type")
    try:
        if source_type == "handle":
            return SourceHandleReference(source_id=raw["source_id"])
        if source_type == "message":
            return MessageSource(
                run_id=raw["run_id"],
                tool_call_id=raw["tool_call_id"],
                tool_result_id=raw["tool_result_id"],
                result_item_id=raw["result_item_id"],
                session_id=raw["session_id"],
                internal_message_id=raw["internal_message_id"],
            )
        if source_type == "structured":
            value_snapshot = raw.get("value_snapshot", _MISSING_STRUCTURED_VALUE)
            return StructuredSource(
                run_id=raw["run_id"],
                tool_call_id=raw["tool_call_id"],
                tool_result_id=raw["tool_result_id"],
                locator_kind=raw["locator_kind"],
                locator=raw["locator"],
                value_snapshot=value_snapshot,
                source_id=raw.get("source_id"),
            )
    except KeyError as exc:
        raise _model_error("INVALID_SOURCE", "source is missing a required locator field", f"{path}.{exc.args[0]}") from exc
    except AnswerContractError as exc:
        raise _model_error("INVALID_SOURCE", str(exc), path) from exc
    raise _model_error("INVALID_SOURCE", "source type must be message or structured", f"{path}.type")


def _parse_candidate(payload: Mapping[str, Any]) -> AnswerArtifact:
    """将 JSON final synthesis 转成候选 Artifact，之后仍需 trusted finalization。"""

    content_blocks_raw = payload.get("content_blocks")
    if content_blocks_raw is None:
        # 允许一个简短 answer 字段作为结构化 contract 的单 block 形式。
        if "answer" not in payload:
            raise _model_error("INVALID_ANSWER_ARTIFACT", "answer artifact requires content_blocks or answer", "answer")
        content_blocks_raw = [{"block_id": "answer", "text": payload["answer"]}]
    if not isinstance(content_blocks_raw, list):
        raise _model_error("INVALID_ANSWER_ARTIFACT", "content_blocks must be an array", "content_blocks")
    blocks: list[AnswerContentBlock] = []
    for index, raw_block in enumerate(content_blocks_raw):
        if not isinstance(raw_block, Mapping):
            raise _model_error("INVALID_ANSWER_ARTIFACT", "content block must be an object", f"content_blocks[{index}]")
        try:
            blocks.append(AnswerContentBlock(raw_block["block_id"], raw_block["text"]))
        except KeyError as exc:
            raise _model_error("INVALID_ANSWER_ARTIFACT", "content block is missing a required field", f"content_blocks[{index}]") from exc
        except AnswerContractError as exc:
            raise _model_error("INVALID_ANSWER_ARTIFACT", str(exc), f"content_blocks[{index}]") from exc

    evidence: list[EvidenceItem] = []
    for index, raw_item in enumerate(_payload_list(payload, "evidence_items")):
        path = f"evidence_items[{index}]"
        if not isinstance(raw_item, Mapping):
            raise _model_error("INVALID_EVIDENCE", "evidence item must be an object", path)
        raw_sources = raw_item.get("sources", [])
        if not isinstance(raw_sources, list):
            raise _model_error("INVALID_EVIDENCE", "sources must be an array", f"{path}.sources")
        sources: list[EvidenceSource] = []
        for source_index, raw_evidence_source in enumerate(raw_sources):
            source_path = f"{path}.sources[{source_index}]"
            if not isinstance(raw_evidence_source, Mapping):
                raise _model_error("INVALID_SOURCE", "evidence source must be an object", source_path)
            try:
                relation = raw_evidence_source["relation"]
                reference = _parse_source(raw_evidence_source["source"], f"{source_path}.source")
                sources.append(EvidenceSource(relation, reference))
            except KeyError as exc:
                raise _model_error("INVALID_SOURCE", "evidence source is missing a required field", source_path) from exc
            except AnswerContractError as exc:
                raise _model_error("INVALID_SOURCE", str(exc), source_path) from exc
        try:
            raw_limitations = raw_item.get("limitations", [])
            if not isinstance(raw_limitations, list):
                raise _model_error("INVALID_EVIDENCE", "limitations must be an array", f"{path}.limitations")
            evidence.append(
                EvidenceItem(
                    evidence_id=raw_item["evidence_id"],
                    finding=raw_item["finding"],
                    criterion=raw_item["criterion"],
                    sufficiency=raw_item["sufficiency"],
                    sources=tuple(sources),
                    limitations=tuple(raw_limitations),
                )
            )
        except KeyError as exc:
            raise _model_error("INVALID_EVIDENCE", "evidence item is missing a required field", path) from exc
        except (AnswerContractError, TypeError) as exc:
            raise _model_error("INVALID_EVIDENCE", str(exc), path) from exc

    bindings: list[CitationBinding] = []
    for index, raw_binding in enumerate(_payload_list(payload, "citation_bindings")):
        path = f"citation_bindings[{index}]"
        if not isinstance(raw_binding, Mapping):
            raise _model_error("INVALID_CITATION_BINDING", "citation binding must be an object", path)
        try:
            raw_evidence_ids = raw_binding["evidence_ids"]
            if not isinstance(raw_evidence_ids, list):
                raise _model_error("INVALID_CITATION_BINDING", "evidence_ids must be an array", f"{path}.evidence_ids")
            bindings.append(
                CitationBinding(
                    content_block_id=raw_binding["content_block_id"],
                    evidence_ids=tuple(raw_evidence_ids),
                )
            )
        except KeyError as exc:
            raise _model_error("INVALID_CITATION_BINDING", "citation binding is missing a required field", path) from exc
        except (AnswerContractError, TypeError) as exc:
            raise _model_error("INVALID_CITATION_BINDING", str(exc), path) from exc

    raw_answer_limitations = payload.get("limitations", [])
    if not isinstance(raw_answer_limitations, list):
        raise _model_error("INVALID_ANSWER_ARTIFACT", "limitations must be an array", "limitations")
    try:
        return AnswerArtifact(
            content_blocks=tuple(blocks),
            citation_bindings=tuple(bindings),
            evidence_items=tuple(evidence),
            limitations=tuple(raw_answer_limitations),
        )
    except (AnswerContractError, TypeError) as exc:
        raise _model_error("INVALID_ANSWER_ARTIFACT", str(exc)) from exc


def _parse_model_source(raw: object, path: str) -> tuple[str, SourceRelation]:
    """解析 semantic candidate 的短 handle；relation 只表达语义，不复制 provenance。"""

    source_id: object
    if isinstance(raw, str):
        source_id = raw
        relation: object = "supports"
    elif isinstance(raw, Mapping):
        source_id = raw.get("source_id")
        relation = raw.get("relation", "supports")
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

    if not isinstance(output, str) or not output.strip():
        raise _model_error("INVALID_FINAL_OUTPUT", "final answer must be non-empty text")
    try:
        decoded = json.loads(output.strip())
    except json.JSONDecodeError as exc:
        raise _model_error("INVALID_MODEL_CANDIDATE", "model answer candidate is not valid JSON") from exc
    if not isinstance(decoded, Mapping):
        raise _model_error("INVALID_MODEL_CANDIDATE", "model answer candidate must be an object")
    claims: list[ModelAnswerClaim] = []
    for index, raw_claim in enumerate(_payload_list(decoded, "claims")):
        path = f"claims[{index}]"
        if not isinstance(raw_claim, Mapping):
            raise _model_error("INVALID_MODEL_CANDIDATE", "claim must be an object", path)
        raw_sources = raw_claim.get("sources", [])
        if not isinstance(raw_sources, list):
            raise _model_error("INVALID_MODEL_CANDIDATE", "sources must be an array", f"{path}.sources")
        sources = tuple(
            _parse_model_source(raw_source, f"{path}.sources[{source_index}]")
            for source_index, raw_source in enumerate(raw_sources)
        )
        raw_limitations = raw_claim.get("limitations", [])
        if not isinstance(raw_limitations, list):
            raise _model_error("INVALID_MODEL_CANDIDATE", "limitations must be an array", f"{path}.limitations")
        try:
            claims.append(
                ModelAnswerClaim(
                    text=raw_claim["text"],
                    finding=raw_claim["finding"],
                    criterion=raw_claim["criterion"],
                    sufficiency=raw_claim["sufficiency"],
                    sources=sources,
                    limitations=tuple(raw_limitations),
                )
            )
        except KeyError as exc:
            raise _model_error("INVALID_MODEL_CANDIDATE", "claim is missing a required field", f"{path}.{exc.args[0]}") from exc
        except (AnswerContractError, TypeError) as exc:
            raise _model_error("INVALID_MODEL_CANDIDATE", str(exc), path) from exc

    raw_limitations = decoded.get("limitations", [])
    if not isinstance(raw_limitations, list):
        raise _model_error("INVALID_MODEL_CANDIDATE", "limitations must be an array", "limitations")
    try:
        return ModelAnswerCandidate(tuple(claims), tuple(raw_limitations))
    except (AnswerContractError, TypeError) as exc:
        raise _model_error("INVALID_MODEL_CANDIDATE", str(exc)) from exc


def compile_model_answer_candidate(
    candidate: ModelAnswerCandidate,
    *,
    has_tool_results: bool,
) -> AnswerArtifact:
    """由 Host 确定性生成 block/evidence/binding identity，再交给同一 strict finalizer。"""

    blocks = tuple(
        AnswerContentBlock(f"claim-{index + 1}", claim.text)
        for index, claim in enumerate(candidate.claims)
    )
    if not has_tool_results:
        claim_limitations = tuple(limit for claim in candidate.claims for limit in claim.limitations)
        return AnswerArtifact(
            content_blocks=blocks,
            limitations=tuple((*candidate.limitations, *claim_limitations)),
        )

    evidence_items: list[EvidenceItem] = []
    bindings: list[CitationBinding] = []
    for index, claim in enumerate(candidate.claims):
        evidence_id = f"e{index + 1}"
        sources = tuple(
            EvidenceSource(relation, SourceHandleReference(source_id))
            for source_id, relation in claim.sources
        )
        evidence_items.append(
            EvidenceItem(
                evidence_id=evidence_id,
                finding=claim.finding,
                criterion=claim.criterion,
                sufficiency=claim.sufficiency,
                sources=sources,
                limitations=claim.limitations,
            )
        )
        bindings.append(CitationBinding(f"claim-{index + 1}", (evidence_id,)))
    return AnswerArtifact(
        content_blocks=blocks,
        citation_bindings=tuple(bindings),
        evidence_items=tuple(evidence_items),
        limitations=candidate.limitations,
    )


def parse_answer_output(output: str) -> AnswerArtifact:
    """解析模型 final synthesis；plain text 只能形成无 citation 的内容块。"""

    if not isinstance(output, str) or not output.strip():
        raise _model_error("INVALID_FINAL_OUTPUT", "final answer must be non-empty text")
    normalized = output.strip()
    try:
        decoded = json.loads(normalized)
    except json.JSONDecodeError as exc:
        # 结构化输出若以对象/数组/代码围栏开头却无法解析，必须失败，不能悄悄丢掉 citation。
        if normalized.startswith(("{", "[", "```")):
            raise _model_error("INVALID_ANSWER_ARTIFACT", "structured final answer is not valid JSON") from exc
        return AnswerArtifact(content_blocks=(AnswerContentBlock("answer", normalized),))
    if not isinstance(decoded, Mapping):
        raise _model_error("INVALID_ANSWER_ARTIFACT", "structured final answer must be an object")
    return _parse_candidate(decoded)


def _record_index(
    records: tuple[ToolResultRecord, ...],
    run_id: str,
    accepted_run_ids: tuple[str, ...] = (),
) -> dict[tuple[str, str], ToolResultRecord]:
    """只索引当前 run；accepted alias 仅兼容 M5 已持久化的旧 locator 前缀。"""

    indexed: dict[tuple[str, str], ToolResultRecord] = {}
    aliases = tuple(alias for alias in accepted_run_ids if alias and alias != run_id)
    for record in records:
        if record.run_id != run_id:
            continue
        keys = [(record.tool_call_id, record.tool_result_id)]
        for alias in aliases:
            alias_key = (
                _replace_identity_prefix(record.tool_call_id, run_id, alias),
                _replace_identity_prefix(record.tool_result_id, run_id, alias),
            )
            if alias_key not in keys:
                keys.append(alias_key)
        for key in keys:
            if key in indexed:
                raise _model_error("INVALID_PROVENANCE", "duplicate current-run tool result identity")
            indexed[key] = record
    return indexed


def _replace_identity_prefix(identity: str, actual: str, alias: str) -> str:
    """只替换 Trivae-owned identity 的完整前缀，避免模糊字符串替换。"""

    prefix = actual + "/"
    return alias + identity[len(actual) :] if identity.startswith(prefix) else identity


def _scope_allows_message(message: MessageProjection, scope: ExecutionScope) -> bool:
    """在 finalizer 再做一次 scope 检查，防止 context expansion 越过 trusted 时间范围。"""

    if scope.allowed_session_ids is not None and message.session_id not in scope.allowed_session_ids:
        return False
    if scope.start_timestamp is not None and message.timestamp < scope.start_timestamp:
        return False
    if scope.end_timestamp is not None and message.timestamp >= scope.end_timestamp:
        return False
    return True


def _hydrate_snapshot(
    message: MessageProjection,
    *,
    content_truncated: bool = False,
    source_urls: tuple[str, ...] = (),
    content_offset: int = 0,
    content_total_chars: int | None = None,
) -> MessageDisplaySnapshot:
    """从 canonical projection 生成 bounded snapshot；不使用模型提供的 author/time/session。"""

    if not message.session_display:
        raise _model_error("TRUSTED_METADATA_UNAVAILABLE", "canonical session display is unavailable")
    content = message.normalized_content
    truncated = content_truncated or len(content) > MAX_SAFE_EXCERPT_CHARS
    excerpt = content[: MAX_SAFE_EXCERPT_CHARS - 1] + "…" if truncated else content
    if not excerpt:
        raise _model_error("TRUSTED_METADATA_UNAVAILABLE", "canonical message excerpt is empty")
    author = message.sender_name or message.sender_user_id
    return MessageDisplaySnapshot(
        session_display=message.session_display,
        author_display=author,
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
    source_id: str,
    records: Mapping[tuple[str, str], ToolResultRecord],
    source_path: str,
) -> tuple[ToolResultRecord, Literal["message", "structured"], ToolMessageItem | ToolStructuredItem]:
    """在当前 run 的 unique Tool Result 集合内解析短 handle，拒绝缺失或歧义。"""

    matches: list[tuple[ToolResultRecord, Literal["message", "structured"], ToolMessageItem | ToolStructuredItem]] = []
    seen_records: set[int] = set()
    for record in records.values():
        if id(record) in seen_records:
            continue
        seen_records.add(id(record))
        resolved = record.resolve_source_handle(source_id)
        if resolved is not None:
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
    """验证一个 source 的 provenance/locator/scope，并从可信 record hydrate metadata。"""

    reference = source.reference
    if isinstance(reference, SourceHandleReference):
        # 先把短 handle 映射回 full host locator，再复用原有 strict source 主链路。
        record, source_type, item = _resolve_source_handle(reference.source_id, records, source_path)
        if source_type == "message":
            if not isinstance(item, ToolMessageItem):
                raise _model_error("INVALID_PROVENANCE", "resolved message source item is invalid", source_path)
            concrete_reference: SourceReference = MessageSource(
                run_id=record.run_id,
                tool_call_id=record.tool_call_id,
                tool_result_id=record.tool_result_id,
                result_item_id=item.result_item_id,
                session_id=item.message.session_id,
                internal_message_id=item.message.internal_message_id,
            )
        else:
            if not isinstance(item, ToolStructuredItem):
                raise _model_error("INVALID_PROVENANCE", "resolved structured source item is invalid", source_path)
            concrete_reference = StructuredSource(
                run_id=record.run_id,
                tool_call_id=record.tool_call_id,
                tool_result_id=record.tool_result_id,
                locator_kind=item.locator_kind,
                locator=item.locator,
                source_id=item.source_id,
            )
        return _finalize_source(
            EvidenceSource(source.relation, concrete_reference),
            run_id=run_id,
            accepted_run_ids=accepted_run_ids,
            records=records,
            scope=scope,
            source_path=source_path,
        )
    source_run_id = reference.run_id
    if source_run_id != run_id and source_run_id not in accepted_run_ids:
        raise _model_error("INVALID_PROVENANCE", "source does not belong to the current run", f"{source_path}.run_id")
    matched_record = records.get((reference.tool_call_id, reference.tool_result_id))
    if matched_record is None:
        raise _model_error("INVALID_PROVENANCE", "source tool result was not obtained in the current run", source_path)
    if matched_record.scope_snapshot != scope_snapshot(scope):
        raise _model_error("SCOPE_VIOLATION", "source result scope does not match the current trusted scope", source_path)

    if isinstance(reference, MessageSource):
        matched_message_item: ToolMessageItem | None = next(
            (item for item in matched_record.message_items if item.result_item_id == reference.result_item_id),
            None,
        )
        if matched_message_item is None:
            raise _model_error("UNRESOLVED_MESSAGE_SOURCE", "message result item does not exist", f"{source_path}.result_item_id")
        message = matched_message_item.message
        if message.session_id != reference.session_id or message.internal_message_id != reference.internal_message_id:
            raise _model_error("MESSAGE_SOURCE_MISMATCH", "message locator does not match the tool result", source_path)
        if not _scope_allows_message(message, scope):
            raise _model_error("SCOPE_VIOLATION", "message source is outside the trusted execution scope", source_path)
        _assert_message_matches_recent_window(matched_record, message, source_path)
        return EvidenceSource(
            source.relation,
            replace(
                reference,
                snapshot=_hydrate_snapshot(
                    message,
                    content_truncated=matched_message_item.content_truncated,
                    source_urls=matched_message_item.urls,
                    content_offset=matched_message_item.content_offset,
                    content_total_chars=matched_message_item.content_total_chars,
                ),
            ),
        )

    structured_item = next(
        (
            item
            for item in matched_record.structured_items
            if item.locator_kind == reference.locator_kind and item.locator == reference.locator
        ),
        None,
    )
    if structured_item is None:
        raise _model_error("UNRESOLVED_STRUCTURED_SOURCE", "structured locator does not exist", f"{source_path}.locator")
    if reference.source_id is not None and reference.source_id != structured_item.source_id:
        raise _model_error(
            "STRUCTURED_SOURCE_ID_MISMATCH",
            "structured source identity does not match the tool result",
            f"{source_path}.source_id",
        )
    if reference.value_snapshot is not _MISSING_STRUCTURED_VALUE and reference.value_snapshot != structured_item.value_snapshot:
        raise _model_error(
            "STRUCTURED_VALUE_MISMATCH",
            "structured source value does not match the tool result",
            f"{source_path}.value_snapshot",
        )
    return EvidenceSource(
        source.relation,
        replace(
            reference,
            value_snapshot=structured_item.value_snapshot,
            query_scope_snapshot=matched_record.query_scope_snapshot,
            execution_limitations=matched_record.limitations,
            source_id=structured_item.source_id,
        ),
    )


def validate_answer_artifact(
    artifact: AnswerArtifact,
    *,
    run_id: str | None,
    tool_results: tuple[ToolResultRecord, ...],
    scope: ExecutionScope,
    accepted_run_ids: tuple[str, ...] = (),
) -> AnswerArtifact:
    """执行确定性 validation/hydration；不判断自然语言 claim 的语义蕴含。"""

    if tool_results and not artifact.evidence_items:
        # 本轮已经调用 Tool 时，空 Evidence 会把检索事实降级成无法复核的裸总结。
        raise _model_error(
            "MISSING_EVIDENCE",
            "tool-backed answer must include evidence items",
            "evidence_items",
        )
    if tool_results and not artifact.citation_bindings:
        # 至少需要一条 claim→evidence 绑定，CLI 才能展示答案依据而不是只展示孤立来源。
        raise _model_error(
            "MISSING_EVIDENCE",
            "tool-backed answer must bind content blocks to evidence",
            "citation_bindings",
        )
    if tool_results:
        for item_index, item in enumerate(artifact.evidence_items):
            if not item.sources:
                # Evidence 不能只保留语义摘要而省略真实 source，避免不可审计的静默降级。
                raise _model_error(
                    "MISSING_EVIDENCE",
                    "tool-backed evidence must include at least one source",
                    f"evidence_items[{item_index}].sources",
                )
    if not artifact.evidence_items:
        # 没有 Tool 事实的普通回答不需要 current-run provenance，但仍已经是结构化 Artifact。
        return _attach_execution_facts(artifact, tool_results)
    if run_id is None or not run_id:
        raise _model_error("INVALID_PROVENANCE", "current run identity is unavailable")
    records = _record_index(tool_results, run_id, accepted_run_ids)
    finalized_items: list[EvidenceItem] = []
    for item_index, item in enumerate(artifact.evidence_items):
        finalized_sources = tuple(
            _finalize_source(
                source,
                run_id=run_id,
                accepted_run_ids=accepted_run_ids,
                records=records,
                scope=scope,
                source_path=f"evidence_items[{item_index}].sources[{source_index}].source",
            )
            for source_index, source in enumerate(item.sources)
        )
        finalized_items.append(replace(item, sources=finalized_sources))
    try:
        hydrated = replace(artifact, evidence_items=tuple(finalized_items))
        return _attach_execution_facts(hydrated, tool_results)
    except AnswerFinalizationError:
        # trusted time/provenance 边界错误必须保留稳定错误码，不能被普通 schema 包装覆盖。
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

    normalized_output = output.strip() if isinstance(output, str) else output
    if isinstance(normalized_output, str) and normalized_output.startswith("{"):
        try:
            decoded_output = json.loads(normalized_output)
        except json.JSONDecodeError:
            decoded_output = None
        if isinstance(decoded_output, Mapping) and decoded_output.get("kind") == INSUFFICIENT_EVIDENCE_KIND:
            # 当前可恢复文本未命中与全范围为空分开表达，禁止依靠丢引用的 graceful 路径。
            candidate_outcome = _parse_empty_outcome(normalized_output, INSUFFICIENT_EVIDENCE_KIND)
            if not has_incomplete_empty_result_evidence(tool_results):
                raise _model_error("INVALID_FINAL_OUTPUT", "insufficient-evidence answer lacks incomplete empty retrieval")
            return _attach_execution_facts(AnswerArtifact(
                content_blocks=(AnswerContentBlock("insufficient-evidence", candidate_outcome.summary),),
                limitations=(*candidate_outcome.limitations, INSUFFICIENT_EVIDENCE_KIND),
            ), tool_results)
        if isinstance(decoded_output, Mapping) and decoded_output.get("kind") == NO_RESULT_KIND:
            # 显式 zero-result 契约：positive proof——必须存在成功且完整确定为空的
            # retrieval 记录，且全程无可引用数据；error/partial/incomplete 走原 failure。
            no_result = parse_model_no_result_candidate(normalized_output)
            if not has_verified_zero_result_evidence(tool_results):
                raise _model_error(
                    "INVALID_FINAL_OUTPUT",
                    "zero-result final answer lacks verified complete-and-empty retrieval evidence",
                )
            return _attach_execution_facts(
                compile_model_no_result_answer(no_result),
                tool_results,
            )
        if isinstance(decoded_output, Mapping) and "claims" in decoded_output:
            # 新 contract 只解析语义字段；Host compiler 负责 Artifact identity bookkeeping。
            candidate = compile_model_answer_candidate(
                parse_model_answer_candidate(normalized_output),
                has_tool_results=bool(tool_results),
            )
        else:
            # 旧 full Artifact JSON 继续走原 parser，保留历史 artifact/codec 兼容性。
            candidate = parse_answer_output(output)
    else:
        candidate = parse_answer_output(output)
    if tool_results and not output.strip().startswith("{"):
        # 只要本轮实际调用过工具，最终合成必须走结构化 contract；不能把 citation 丢成裸文本。
        raise _model_error(
            "INVALID_ANSWER_ARTIFACT",
            "final answer after tool execution must be a JSON object",
        )
    return validate_answer_artifact(
        candidate,
        run_id=run_id,
        tool_results=tool_results,
        scope=scope,
        accepted_run_ids=accepted_run_ids,
    )
