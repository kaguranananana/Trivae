from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import replace
from urllib.parse import urlsplit

from trivae.query.evidence.models import (
    AnswerArtifact,
    AnswerContentBlock,
    MessageSource,
    StructuredSource,
    answer_source_summaries,
    source_reference_key,
)
from trivae.query.evidence.tool_records import ToolResultRecord
from trivae.query.evidence.types import (
    _URL_PATTERN,
    MAX_ANSWER_CHARS,
    MAX_FIELD_CHARS,
    SourceRelation,
    extract_urls,
)
from trivae.query.evidence.web_evidence import structured_handle_prefix

_HANDLE_ATOM = r"[msw]\d+-\d+"
# The transcript marks direct message hits as [mN-K*]. Only the bracket
# grammar consumes the star. Lookup still verifies the exact mN-K handle.
_BRACKETED_ATOM = rf"(?:{_HANDLE_ATOM}|m\d+-\d+\*)"
_HANDLE_LIST = rf"{_BRACKETED_ATOM}(?:\s*[,，、;；…]\s*{_BRACKETED_ATOM})*"
_BRACKETED_HANDLES_RE = re.compile(
    rf"[ \t]*(?:"
    rf"\[\s*(?:(?:来源|见)\s*[:：]?\s*)?{_HANDLE_LIST}\s*\]"
    rf"|\(\s*(?:(?:来源|见)\s*[:：]?\s*)?{_HANDLE_LIST}\s*\)"
    rf"|（\s*(?:(?:来源|见)\s*[:：]?\s*)?{_HANDLE_LIST}\s*）"
    rf")"
)
_BARE_HANDLE_RE = re.compile(rf"([ \t]*)(?<![A-Za-z0-9_/:.\-])({_HANDLE_ATOM})(?![A-Za-z0-9_\-])")
_HANDLE_EXTRACT_RE = re.compile(_HANDLE_ATOM)
_SINGLE_INLINE_CITE_RE = re.compile(r"\[\[cite:(\d+)\]\]")
_INJECTED_INLINE_CITE_RE = re.compile(r"[ \t]*\[\[cite:\d+\]\]")
_URL_EMBEDDED_CITATION_RE = re.compile(
    rf"(?:"
    rf"\[\s*(?:(?:来源|见)\s*[:：]?\s*)?{_HANDLE_LIST}\s*\]"
    rf"|\(\s*(?:(?:来源|见)\s*[:：]?\s*)?{_HANDLE_LIST}\s*\)"
    rf"|\[\[cite:\d+\]\]"
    rf")"
)


def _iter_url_split_segments(text: str) -> Iterator[tuple[str, bool]]:
    cursor = 0
    for url_match in _URL_PATTERN.finditer(text):
        start, end = url_match.span()
        raw_url = url_match.group(0)
        if embedded := _URL_EMBEDDED_CITATION_RE.search(raw_url):
            if embedded.start() > 0:
                end = start + embedded.start()
                raw_url = raw_url[: embedded.start()]
        if start > cursor:
            yield text[cursor:start], False
        yield raw_url, True
        cursor = end
    if cursor < len(text):
        yield text[cursor:], False


def extract_inline_citation_handles(text: str) -> tuple[str, ...]:
    if not text or not _HANDLE_EXTRACT_RE.search(text):
        return ()
    handles: list[str] = []
    seen: set[str] = set()
    for segment, is_url in _iter_url_split_segments(text):
        if is_url:
            continue
        for bracket_match in _BRACKETED_HANDLES_RE.finditer(segment):
            for handle in _HANDLE_EXTRACT_RE.findall(bracket_match.group(0)):
                if handle not in seen:
                    seen.add(handle)
                    handles.append(handle)
    return tuple(handles)


def merge_inline_claim_sources(
    explicit_sources: tuple[tuple[str, SourceRelation], ...],
    text: str,
) -> tuple[tuple[str, SourceRelation], ...]:
    inline_handles = extract_inline_citation_handles(text)
    if not inline_handles:
        return explicit_sources
    seen_ids = {source_id for source_id, _ in explicit_sources}
    merged = list(explicit_sources)
    for handle in inline_handles:
        if handle not in seen_ids:
            seen_ids.add(handle)
            merged.append((handle, "supports"))
    return tuple(merged)


def strip_injected_inline_citations(text: str) -> str:
    if not text or "[[cite:" not in text:
        return text
    parts = [
        segment if is_url else _INJECTED_INLINE_CITE_RE.sub("", segment)
        for segment, is_url in _iter_url_split_segments(text)
    ]
    return "".join(parts)


def _compile_segment(text: str, handle_to_index: Mapping[str, int]) -> str:
    def _replace_bracketed(match: re.Match[str]) -> str:
        handles = _HANDLE_EXTRACT_RE.findall(match.group(0))
        seen: list[int] = []
        for handle in handles:
            idx = handle_to_index.get(handle)
            if idx is not None and idx not in seen:
                seen.append(idx)
        return "".join(f"[[cite:{idx}]]" for idx in seen)

    def _replace_bare(match: re.Match[str]) -> str:
        leading_ws, handle = match.group(1), match.group(2)
        idx = handle_to_index.get(handle)
        if idx is not None:
            return f"{leading_ws}[[cite:{idx}]]"
        after = match.string[match.end() : match.end() + 1]
        if leading_ws and after in (" ", "\t"):
            return ""
        return leading_ws

    compiled = _INJECTED_INLINE_CITE_RE.sub("", text)
    compiled = _BRACKETED_HANDLES_RE.sub(_replace_bracketed, compiled)
    compiled = _BARE_HANDLE_RE.sub(_replace_bare, compiled)
    if compiled != text and not text.startswith((" ", "\t")):
        compiled = compiled.lstrip(" \t")
    return compiled


def compile_inline_citations_text(text: str, handle_to_index: Mapping[str, int]) -> str:
    if not text or (not _HANDLE_EXTRACT_RE.search(text) and "[[cite:" not in text):
        return text
    parts = [
        segment if is_url else _compile_segment(segment, handle_to_index)
        for segment, is_url in _iter_url_split_segments(text)
    ]
    return "".join(parts)


def _attach_discussion_links(artifact: AnswerArtifact, records: tuple[ToolResultRecord, ...]) -> AnswerArtifact:
    discussion_ids = {
        item.message.internal_message_id
        for record in records if record.query_scope_snapshot.get("discussion")
        for _, item in record.model_messages() if item.urls
    }
    if not discussion_ids:
        return artifact
    links = {
        summary.index: ref.snapshot.urls
        for summary in answer_source_summaries(artifact)
        if isinstance(ref := summary.reference, MessageSource) and ref.snapshot and ref.internal_message_id in discussion_ids
    }
    seen = {url for part, is_url in _iter_url_split_segments(artifact.answer_text) if is_url for url in extract_urls(part)}
    remaining = MAX_ANSWER_CHARS - len(artifact.answer_text)
    blocks = []
    for block in artifact.content_blocks:
        text = block.text
        for citation in _SINGLE_INLINE_CITE_RE.finditer(block.text):
            for url in links.get(int(citation[1]), ()):
                if url in seen or any(c in url for c in "[]`\\") or urlsplit(url).username is not None:
                    continue
                line = f"\n\n{citation[0]} <{url}>"
                if len(line) <= min(remaining, MAX_FIELD_CHARS - len(text)):
                    seen.add(url)
                    text += line
                    remaining -= len(line)
        blocks.append(replace(block, text=text) if text != block.text else block)
    return replace(artifact, content_blocks=tuple(blocks))


def compile_artifact_inline_citations(
    artifact: AnswerArtifact,
    *,
    tool_results: tuple[ToolResultRecord, ...] = (),
) -> AnswerArtifact:
    if not artifact.content_blocks:
        return artifact
    summaries = answer_source_summaries(artifact)
    key_to_index = {source_reference_key(summary.reference): summary.index for summary in summaries}

    handles_by_msg_id: dict[str, list[str]] = {
        ref.internal_message_id: [] for summary in summaries if isinstance(ref := summary.reference, MessageSource)
    }
    handles_by_struct_key: dict[tuple[str, str, str], list[str]] = {}
    for record in tool_results:
        for handle, msg_item in record.model_messages():
            if (aliases := handles_by_msg_id.get(msg_item.message.internal_message_id)) is not None:
                aliases.append(handle)
        struct_prefix = structured_handle_prefix(record.tool_name)
        for struct_pos, struct_item in enumerate(record.structured_items, start=1):
            handles_by_struct_key.setdefault(
                (record.tool_result_id, struct_item.locator_kind, struct_item.locator), []
            ).append(f"{struct_prefix}{record.model_scope_id}-{struct_pos}")

    evidence_by_id = {ev.evidence_id: ev for ev in artifact.evidence_items}
    bindings = {binding.content_block_id: binding.evidence_ids for binding in artifact.citation_bindings}

    new_blocks: list[AnswerContentBlock] = []
    changed = False
    for block in artifact.content_blocks:
        block_handle_to_index: dict[str, int] = {}
        for eid in bindings.get(block.block_id, ()):
            ev_item = evidence_by_id.get(eid)
            if ev_item is None:
                continue
            for src in ev_item.sources:
                ref = src.reference
                src_idx = key_to_index.get(source_reference_key(ref))
                if src_idx is None:
                    continue
                if isinstance(ref, MessageSource):
                    for handle in handles_by_msg_id.get(ref.internal_message_id, ()):
                        block_handle_to_index.setdefault(handle, src_idx)
                elif isinstance(ref, StructuredSource):
                    for handle in handles_by_struct_key.get((ref.tool_result_id, ref.locator_kind, ref.locator), ()):
                        block_handle_to_index.setdefault(handle, src_idx)
                source_id = getattr(ref, "source_id", None)
                if isinstance(source_id, str) and source_id:
                    block_handle_to_index.setdefault(source_id, src_idx)
        compiled_text = compile_inline_citations_text(block.text, block_handle_to_index)
        if compiled_text != block.text:
            changed = True
            new_blocks.append(AnswerContentBlock(block.block_id, compiled_text))
        else:
            new_blocks.append(block)
    compiled = replace(artifact, content_blocks=tuple(new_blocks)) if changed else artifact
    return _attach_discussion_links(compiled, tool_results)
