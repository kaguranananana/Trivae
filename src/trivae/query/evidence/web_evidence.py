from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

from trivae.query.evidence.types import _model_error, extract_urls
from trivae.web_search.client import WebFetchResult, WebSearchResult

if TYPE_CHECKING:
    from trivae.query.evidence.models import AnswerArtifact
    from trivae.query.evidence.tool_records import ToolResultRecord, ToolStructuredItem

WEB_TOOL_NAMES: frozenset[str] = frozenset({"web_search", "web_fetch"})
WEB_LOCATOR_PREFIXES: tuple[str, ...] = ("web_results[", "web_page[")


def structured_handle_prefix(tool_name: str) -> str:
    return "w" if tool_name in WEB_TOOL_NAMES else "s"


def is_web_locator(locator: str) -> bool:
    return locator.startswith(WEB_LOCATOR_PREFIXES)


def has_web_tool_results(tool_results: tuple[ToolResultRecord, ...]) -> bool:
    return any(record.tool_name in WEB_TOOL_NAMES and record.status != "error" for record in tool_results)


def build_web_tool_items(data: object) -> tuple[tuple[ToolStructuredItem, ...], Mapping[str, object]] | None:
    from trivae.query.evidence.tool_records import ToolStructuredItem

    if isinstance(data, WebSearchResult):
        items = tuple(
            ToolStructuredItem("row", f"web_results[{idx}]", hit.to_dict()) for idx, hit in enumerate(data.hits)
        )
        return items, data.query_snapshot()
    if isinstance(data, WebFetchResult):
        items = (ToolStructuredItem("row", "web_page[0]", data.structured_summary()),)
        return items, data.query_snapshot()
    return None


def _evidence_url_key(raw_url: str) -> str | None:
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    try:
        parsed = urlsplit(cleaned)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError:
        return None
    if scheme not in {"http", "https"} or not host:
        return None
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc = host if port is None or default_port else f"{host}:{port}"
    path = parsed.path or "/"
    return urlunsplit((scheme, netloc, path, parsed.query, parsed.fragment))


def url_match_keys(raw_url: str) -> tuple[str, ...]:
    cleaned = raw_url.strip()
    if not cleaned:
        return ()
    keys = [cleaned]
    canonical = _evidence_url_key(cleaned)
    if canonical and canonical not in keys:
        keys.append(canonical)
    return tuple(keys)


_url_match_keys = url_match_keys


def collect_verified_urls(tool_results: tuple[ToolResultRecord, ...]) -> set[str]:
    verified: set[str] = set()
    for record in tool_results:
        for _, msg_item in record.model_messages():
            for url in msg_item.urls:
                verified.update(_url_match_keys(url))
        for struct_item in record.structured_items:
            val = struct_item.value_snapshot
            if isinstance(val, Mapping):
                raw_url = val.get("url")
                if isinstance(raw_url, str) and raw_url.strip():
                    verified.update(_url_match_keys(raw_url))
                raw_urls = val.get("urls")
                if isinstance(raw_urls, (list, tuple)):
                    for u in raw_urls:
                        if isinstance(u, str) and u.strip():
                            verified.update(_url_match_keys(u))
                for field_name in ("snippet", "excerpt"):
                    text_val = val.get(field_name)
                    if isinstance(text_val, str):
                        for u in extract_urls(text_val):
                            verified.update(_url_match_keys(u))
        page_urls = record.query_scope_snapshot.get("page_urls")
        if isinstance(page_urls, (list, tuple)):
            for u in page_urls:
                if isinstance(u, str) and u.strip():
                    verified.update(_url_match_keys(u))
    return verified


def _is_url_verified(url: str, verified: set[str]) -> bool:
    return any(key in verified for key in _url_match_keys(url))


def _url_target_from_segment(segment: str) -> str:
    extracted = extract_urls(segment)
    return extracted[0] if extracted else segment


def validate_answer_web_urls(
    artifact: AnswerArtifact,
    tool_results: tuple[ToolResultRecord, ...],
) -> None:
    if not has_web_tool_results(tool_results):
        return
    from trivae.query.evidence.inline_citations import _iter_url_split_segments

    verified = collect_verified_urls(tool_results)
    for idx, block in enumerate(artifact.content_blocks):
        for segment, is_url in _iter_url_split_segments(block.text):
            if not is_url:
                continue
            target = _url_target_from_segment(segment)
            if not _is_url_verified(target, verified):
                raise _model_error(
                    "UNVERIFIED_WEB_URL",
                    f"answer contains an unverified URL not returned by current-run tools: {target[:200]}",
                    f"content_blocks[{idx}].text",
                )


def strip_unverified_web_urls(
    artifact: AnswerArtifact,
    tool_results: tuple[ToolResultRecord, ...],
) -> tuple[AnswerArtifact, int]:
    if not has_web_tool_results(tool_results):
        return artifact, 0
    from trivae.query.evidence.inline_citations import _iter_url_split_segments

    verified = collect_verified_urls(tool_results)
    removed = 0
    new_blocks = []
    for block in artifact.content_blocks:
        parts: list[str] = []
        changed = False
        for segment, is_url in _iter_url_split_segments(block.text):
            if not is_url:
                parts.append(segment)
                continue
            target = _url_target_from_segment(segment)
            if _is_url_verified(target, verified):
                parts.append(segment)
                continue
            removed += 1
            changed = True
            parts.append(segment.replace(target, "[未核验链接已移除]", 1))
        updated = "".join(parts) if changed else block.text
        new_blocks.append(replace(block, text=updated) if changed else block)
    if removed == 0:
        return artifact, 0
    return replace(artifact, content_blocks=tuple(new_blocks)), removed
