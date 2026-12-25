"""原生 Markdown 最终回答的确定性切块、旧 JSON 信封识别与行内引用编译。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from trivae.query.evidence.inline_citations import extract_inline_citation_handles
from trivae.query.evidence.models import (
    INSUFFICIENT_EVIDENCE_KIND,
    NO_RESULT_KIND,
    AnswerArtifact,
    AnswerContentBlock,
    CitationBinding,
    EvidenceItem,
    EvidenceSource,
    SourceHandleReference,
)
from trivae.query.evidence.types import (
    MAX_CONTENT_BLOCKS,
    MAX_FIELD_CHARS,
    MAX_SOURCES_PER_EVIDENCE,
    AnswerContractError,
    _model_error,
)

_SECTION_HEADING_RE = re.compile(r"^[ ]{0,3}#{1,3}[ \t]+\S")
_BOLD_SUBHEADING_RE = re.compile(r"^\*\*[^*\n]+\*\*[:：]?$")
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
_STRUCTURED_ENVELOPE_KEYS = frozenset({"claims", "content_blocks", "answer"})
_STRUCTURED_ENVELOPE_KINDS = (NO_RESULT_KIND, INSUFFICIENT_EVIDENCE_KIND)
_STRUCTURED_ENVELOPE_PREFIX_RE = re.compile(
    r'^\{\s*(?:"(?:claims|content_blocks|answer)"\s*:|"kind"\s*:\s*"(?:no_result|insufficient_evidence)")'
)
# 预留行内句柄 [mN-K] 编译为 [[cite:N]] 后的长度余量，避免近上限分块编译后越过 MAX_FIELD_CHARS。
_SAFE_BLOCK_SPLIT_CHARS = MAX_FIELD_CHARS - 400
# 仅将紧贴首个标题前的短小无引用总领导语并入首节校验，不放行大段无来源论述或独立无引用章节。
_MAX_UNCITED_LEAD_CHARS = 400


def decode_answer_output(output: str) -> str | Mapping[str, Any]:
    """识别旧版 JSON 信封，其余内容（包括配置示例）保持 Markdown 原文。"""

    if not isinstance(output, str) or not output.strip():
        raise _model_error("INVALID_FINAL_OUTPUT", "final answer must be non-empty text")
    normalized = output.strip()
    if not normalized.startswith("{"):
        return normalized
    try:
        decoded = json.loads(normalized)
    except json.JSONDecodeError as exc:
        if _STRUCTURED_ENVELOPE_PREFIX_RE.match(normalized):
            raise _model_error("INVALID_ANSWER_ARTIFACT", "structured final answer is not valid JSON") from exc
        return normalized
    if _STRUCTURED_ENVELOPE_KEYS.intersection(decoded) or decoded.get("kind") in _STRUCTURED_ENVELOPE_KINDS:
        return decoded
    return normalized


def _update_fence_state(line: str, fence: tuple[str, int] | None) -> tuple[str, int] | None:
    """按 CommonMark 围栏规则跟踪当前是否位于代码块内部，避免代码块内标题或空行误切。"""

    if fence is None:
        if (match := _FENCE_OPEN_RE.match(line)) is not None:
            marker = match.group(1)
            return marker[0], len(marker)
        return None
    char, length = fence
    stripped = line.lstrip(" ")
    leading_spaces = len(line) - len(stripped)
    if leading_spaces <= 3 and stripped.startswith(char * length) and not stripped.lstrip(char).strip():
        return None
    return fence


def _split_paragraphs_outside_fences(text: str) -> list[str]:
    """按代码块外的空行拆分为段落，保留代码块完整性。"""

    paragraphs: list[str] = []
    current: list[str] = []
    fence: tuple[str, int] | None = None
    for line in text.splitlines():
        fence = _update_fence_state(line, fence)
        if fence is None and not line.strip():
            if current:
                block = "\n".join(current).strip()
                if block:
                    paragraphs.append(block)
                current = []
            continue
        current.append(line)
    if current:
        block = "\n".join(current).strip()
        if block:
            paragraphs.append(block)
    return paragraphs


def _split_oversized_paragraph(
    paragraph: str,
    limit: int = _SAFE_BLOCK_SPLIT_CHARS,
    *,
    first_chunk_limit: int | None = None,
) -> list[str]:
    """将超出单块字符或引用上限的长段落按行（超长单行再按字符）稳定切分。"""

    effective_first = limit if first_chunk_limit is None else max(256, min(limit, first_chunk_limit))
    if (
        len(paragraph) <= effective_first
        and len(extract_inline_citation_handles(paragraph)) <= MAX_SOURCES_PER_EVIDENCE
    ):
        return [paragraph]
    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0
    current_handles: set[str] = set()

    def _active_limit() -> int:
        return effective_first if not chunks else limit

    def _flush() -> None:
        nonlocal current_lines, current_len, current_handles
        if current_lines:
            block = "\n".join(current_lines).strip()
            if block:
                chunks.append(block)
            current_lines = []
            current_len = 0
            current_handles = set()

    for line in paragraph.splitlines():
        active_limit = _active_limit()
        if len(line) > active_limit:
            _flush()
            for start in range(0, len(line), _active_limit()):
                piece = line[start : start + _active_limit()].strip()
                if piece:
                    chunks.append(piece)
            continue
        line_handles = set(extract_inline_citation_handles(line))
        added_len = len(line) if not current_lines else len(line) + 1
        would_exceed_chars = bool(current_lines) and (current_len + added_len > active_limit)
        would_exceed_sources = bool(current_lines) and (len(current_handles | line_handles) > MAX_SOURCES_PER_EVIDENCE)
        if would_exceed_chars or would_exceed_sources:
            _flush()
            current_lines = [line]
            current_len = len(line)
            current_handles = set(line_handles)
        else:
            current_lines.append(line)
            current_len += added_len
            current_handles |= line_handles
    _flush()
    return chunks


def _merge_small_tail_blocks(blocks: list[str]) -> list[str]:
    """块数超过上限时仅合并放得下字符与引用上限的相邻块，绝不拼出超长坏块。"""

    merged = list(blocks)
    while len(merged) > MAX_CONTENT_BLOCKS:
        combined_index: int | None = None
        for idx in range(len(merged) - 2, -1, -1):
            candidate = f"{merged[idx]}\n\n{merged[idx + 1]}"
            if (
                len(candidate) <= _SAFE_BLOCK_SPLIT_CHARS
                and len(extract_inline_citation_handles(candidate)) <= MAX_SOURCES_PER_EVIDENCE
            ):
                combined_index = idx
                break
        if combined_index is None:
            break
        merged[combined_index] = f"{merged[combined_index]}\n\n{merged[combined_index + 1]}"
        del merged[combined_index + 1]
    return merged


def _pack_section_pieces(pieces: list[str]) -> list[str]:
    """在单块字符与引用上限内贪心合段，避免跨过 20 引用阈值时拆出孤立引导句或粗体小标题。"""

    grouped: list[str] = []
    idx = 0
    while idx < len(pieces):
        piece = pieces[idx]
        if (
            idx + 1 < len(pieces)
            and "\n" not in piece
            and _BOLD_SUBHEADING_RE.match(piece)
            and not extract_inline_citation_handles(piece)
        ):
            bound = f"{piece}\n\n{pieces[idx + 1]}"
            if (
                len(bound) <= _SAFE_BLOCK_SPLIT_CHARS
                and len(extract_inline_citation_handles(bound)) <= MAX_SOURCES_PER_EVIDENCE
            ):
                grouped.append(bound)
                idx += 2
                continue
        grouped.append(piece)
        idx += 1

    packed: list[str] = []
    current_parts: list[str] = []
    current_len = 0
    current_handles: set[str] = set()
    for piece in grouped:
        piece_handles = set(extract_inline_citation_handles(piece))
        added_len = len(piece) if not current_parts else len(piece) + 2
        if current_parts and (
            current_len + added_len > _SAFE_BLOCK_SPLIT_CHARS
            or len(current_handles | piece_handles) > MAX_SOURCES_PER_EVIDENCE
        ):
            packed.append("\n\n".join(current_parts))
            current_parts = [piece]
            current_len = len(piece)
            current_handles = set(piece_handles)
        else:
            current_parts.append(piece)
            current_len += added_len
            current_handles |= piece_handles
    if current_parts:
        packed.append("\n\n".join(current_parts))
    return packed


def split_markdown_sections(text: str) -> tuple[str, ...]:
    """按一级至三级 ATX 标题切分 Markdown；单节字符或引用超限时再按空行/行边界细分。"""

    normalized = text.strip()
    if not normalized:
        return ()

    raw_sections: list[str] = []
    current: list[str] = []
    fence: tuple[str, int] | None = None
    for line in normalized.splitlines():
        if fence is None and _SECTION_HEADING_RE.match(line) and current:
            section = "\n".join(current).strip()
            if section:
                raw_sections.append(section)
            current = [line]
            continue
        fence = _update_fence_state(line, fence)
        current.append(line)
    if current:
        section = "\n".join(current).strip()
        if section:
            raw_sections.append(section)

    refined: list[str] = []
    for section in raw_sections:
        needs_split = (
            len(section) > _SAFE_BLOCK_SPLIT_CHARS
            or len(extract_inline_citation_handles(section)) > MAX_SOURCES_PER_EVIDENCE
        )
        if not needs_split:
            refined.append(section)
            continue
        paragraphs = _split_paragraphs_outside_fences(section)
        leading_heading: str | None = None
        if len(paragraphs) > 1 and _SECTION_HEADING_RE.match(paragraphs[0]) and "\n" not in paragraphs[0]:
            leading_heading = paragraphs[0]
            paragraphs = paragraphs[1:]
        section_pieces: list[str] = []
        for p_idx, paragraph in enumerate(paragraphs):
            heading_prefix = f"{leading_heading}\n\n" if (p_idx == 0 and leading_heading is not None) else ""
            sub_chunks = _split_oversized_paragraph(
                paragraph,
                _SAFE_BLOCK_SPLIT_CHARS,
                first_chunk_limit=_SAFE_BLOCK_SPLIT_CHARS - len(heading_prefix) if heading_prefix else None,
            )
            if heading_prefix and sub_chunks:
                sub_chunks[0] = f"{heading_prefix}{sub_chunks[0]}"
            section_pieces.extend(sub_chunks)
        refined.extend(_pack_section_pieces(section_pieces))

    if (
        len(refined) >= 2
        and not _SECTION_HEADING_RE.match(refined[0])
        and not extract_inline_citation_handles(refined[0])
        and len(refined[0]) <= _MAX_UNCITED_LEAD_CHARS
        and _SECTION_HEADING_RE.match(refined[1])
        and extract_inline_citation_handles(refined[1])
    ):
        merged_lead = f"{refined[0]}\n\n{refined[1]}"
        if (
            len(merged_lead) <= _SAFE_BLOCK_SPLIT_CHARS
            and len(extract_inline_citation_handles(merged_lead)) <= MAX_SOURCES_PER_EVIDENCE
        ):
            refined[0] = merged_lead
            del refined[1]

    if len(refined) > MAX_CONTENT_BLOCKS:
        refined = _merge_small_tail_blocks(refined)
    return tuple(refined)


def compile_markdown_answer(
    output: str, *, has_tool_results: bool, allow_uncited_sections: bool = False
) -> AnswerArtifact:
    """将原生 Markdown 回答确定性编译为 AnswerArtifact；联网综合模式允许无引用的分析建议段。"""

    if not isinstance(output, str) or not output.strip():
        raise _model_error("INVALID_FINAL_OUTPUT", "final answer must be non-empty text")
    sections = split_markdown_sections(output)
    if not sections:
        raise _model_error("INVALID_FINAL_OUTPUT", "final answer must be non-empty text")
    try:
        blocks = tuple(AnswerContentBlock(f"claim-{idx + 1}", section) for idx, section in enumerate(sections))
        if not has_tool_results:
            return AnswerArtifact(content_blocks=blocks)
        evidence_list: list[EvidenceItem] = []
        binding_list: list[CitationBinding] = []
        for idx, section in enumerate(sections):
            handles = extract_inline_citation_handles(section)
            if allow_uncited_sections and not handles:
                continue
            eid = f"e{len(evidence_list) + 1}"
            evidence_list.append(
                EvidenceItem(
                    evidence_id=eid,
                    finding=section[:120],
                    criterion="cited_sources",
                    sufficiency="partial",
                    sources=tuple(EvidenceSource("supports", SourceHandleReference(handle)) for handle in handles),
                )
            )
            binding_list.append(CitationBinding(f"claim-{idx + 1}", (eid,)))
        return AnswerArtifact(
            content_blocks=blocks,
            citation_bindings=tuple(binding_list),
            evidence_items=tuple(evidence_list),
        )
    except AnswerContractError as exc:
        raise _model_error("INVALID_ANSWER_ARTIFACT", str(exc)) from exc


def build_recovered_markdown_artifact(
    normalized: str,
    *,
    has_tool_results: bool,
) -> tuple[AnswerArtifact, tuple[tuple[str, str], ...], tuple[str, ...], tuple[str, ...]]:
    """为 graceful recovery 构造 Markdown 产物，返回 (artifact, binding_targets, dropped_fields, overflow_evidence_ids)。"""

    sections = split_markdown_sections(normalized)
    if not sections:
        raise _model_error("INVALID_FINAL_OUTPUT", "final answer must be non-empty text")
    dropped_fields: list[str] = []
    if len(sections) > MAX_CONTENT_BLOCKS:
        dropped_fields.append("claims")
        sections = sections[:MAX_CONTENT_BLOCKS]
    try:
        blocks = tuple(AnswerContentBlock(f"claim-{idx + 1}", section) for idx, section in enumerate(sections))
    except AnswerContractError as exc:
        raise _model_error("INVALID_ANSWER_ARTIFACT", str(exc)) from exc
    if not has_tool_results:
        return AnswerArtifact(content_blocks=blocks), (), tuple(dropped_fields), ()
    evidence: list[EvidenceItem] = []
    binding_targets: list[tuple[str, str]] = []
    overflow_eids: list[str] = []
    for idx, section in enumerate(sections):
        handles = extract_inline_citation_handles(section)
        if not handles:
            continue
        if len(handles) > MAX_SOURCES_PER_EVIDENCE:
            dropped_fields.append(f"claims[{idx}].sources")
            handles = handles[:MAX_SOURCES_PER_EVIDENCE]
            overflow_eids.append(f"e{len(evidence) + 1}")
        evidence_id = f"e{len(evidence) + 1}"
        evidence.append(
            EvidenceItem(
                evidence_id=evidence_id,
                finding=section[:120],
                criterion="cited_sources",
                sufficiency="partial",
                sources=tuple(EvidenceSource("supports", SourceHandleReference(handle)) for handle in handles),
            )
        )
        binding_targets.append((f"claim-{idx + 1}", evidence_id))
    return (
        AnswerArtifact(content_blocks=blocks, evidence_items=tuple(evidence)),
        tuple(binding_targets),
        tuple(dropped_fields),
        tuple(overflow_eids),
    )
