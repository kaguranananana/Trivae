"""面向模型的紧凑时间线聊天记录投影（Progressive Disclosure: index / full）。"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from trivae.capabilities.contracts import format_timestamp_utc
from trivae.query.evidence.tool_records import ToolMessageItem
from trivae.retrieval.structured import message_sort_key

DetailLevel = Literal["index", "full"]
INDEX_PREVIEW_CHARS = 120
TOP_INDEX_PREVIEW_CHARS = 260
TOP_INDEX_EXPAND_COUNT = 5
SMALL_INDEX_EXPAND_THRESHOLD = 8
REPLY_SNIPPET_CHARS = 40
MIN_DEDUP_CONTENT_CHARS = 60

_TRANSCRIPT_HANDLE_RE = re.compile(r"^\[(?P<handle>m[^\s\]*]+)\*?\]", re.MULTILINE)
_KEEP_META_DETAIL_KEYS = frozenset({
    "resolved_time_range",
    "next_cursor",
    "has_more",
    "retrieved_count",
    "returned_replies",
    "has_more_replies",
    "include_replies",
    "lexical_total_hits",
    "lexical_candidates",
    "semantic_candidates",
})


def extract_transcript_source_ids(transcript: str) -> set[str]:
    """从紧凑聊天记录中提取当前可见的消息 handle（mN-K）。"""

    return {match.group("handle") for match in _TRANSCRIPT_HANDLE_RE.finditer(transcript)}


def _sanitize_inline(text: str) -> str:
    return re.sub(r"[\r\n]+", " ", text).strip()


def _clean_content(text: str, *, single_line: bool) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if single_line:
        return re.sub(r"\s+", " ", normalized.strip())
    # 完整视图保留页首缩进与原始空行；续行统一缩进两空格，防止正文行首 [mN-K] 与消息头混淆。
    return normalized.replace("\n", "\n  ")


def render_compact_transcript(
    entries: Sequence[tuple[dict[str, object], ToolMessageItem]],
    *,
    detail: DetailLevel,
    reply_counts: Mapping[str, int] | None = None,
) -> str:
    """将可见消息槽位渲染为按会话+日期分组的紧凑时间线聊天记录。"""

    if not entries:
        return ""
    display_to_session_ids: dict[str, set[str]] = {}
    for _entry, item in entries:
        display = _sanitize_inline(item.message.session_display or item.message.session_id)
        display_to_session_ids.setdefault(display, set()).add(item.message.session_id)
    ordered = sorted(
        entries,
        key=lambda pair: (
            pair[1].message.session_id,
            message_sort_key(pair[1].message),
            pair[1].content_offset,
            str(pair[0].get("source_id", "")),
        ),
    )
    by_source_id: dict[str, tuple[str, str]] = {}
    for entry, item in ordered:
        sid = str(entry["source_id"])
        author = _sanitize_inline(item.message.sender_name or item.message.sender_user_id or "unknown") or "unknown"
        snippet = _clean_content(item.message.normalized_content, single_line=True)
        if len(snippet) > REPLY_SNIPPET_CHARS:
            snippet = snippet[: REPLY_SNIPPET_CHARS - 1] + "…"
        by_source_id[sid] = (author, snippet)
    lines: list[str] = []
    current_group: tuple[str, str] | None = None
    single_line = detail == "index"

    for entry, item in ordered:
        msg = item.message
        sid = str(entry["source_id"])
        marker = "*" if item.is_hit else ""
        utc = format_timestamp_utc(msg.timestamp)
        date_part, time_part = utc[:10], utc[11:19]
        display = _sanitize_inline(msg.session_display or msg.session_id)
        group = (msg.session_id, date_part)
        if group != current_group:
            header_session = (
                f"{display} ({msg.session_id})"
                if len(display_to_session_ids.get(display, ())) > 1
                else display
            )
            lines.append(f"=== {header_session} | {date_part} UTC ===")
            current_group = group

        reply_target = entry.get("reply_to_source_id")
        if isinstance(reply_target, str):
            parent_meta = by_source_id.get(reply_target)
            if parent_meta is not None and detail == "full":
                p_author, p_snip = parent_meta
                reply_tag = f' ->{reply_target}({p_author}:"{p_snip}")'
            else:
                reply_tag = f" ->{reply_target}"
        else:
            reply_tag = ""

        same_as = entry.get("same_as")
        if isinstance(same_as, str):
            rc = reply_counts.get(msg.internal_message_id, 0) if reply_counts is not None else 0
            rc_suffix = f" [replies={rc}]" if rc > 0 else ""
            lines.append(f"[{sid}{marker}] {time_part}{reply_tag} same_as={same_as}{rc_suffix}")
            continue

        author = _sanitize_inline(msg.sender_name or msg.sender_user_id or "unknown") or "unknown"
        parts = [f"[{sid}{marker}]", time_part, author]
        if reply_tag:
            parts.append(f"->{reply_target}")
        if msg.forward is not None:
            orig = (
                format_timestamp_utc(msg.forward.original_timestamp)
                if msg.forward.original_timestamp is not None
                else "unknown"
            )
            parts.append(f"(fwd orig={orig})")
        if msg.message_type != "text":
            parts.append(f"({msg.message_type})")

        raw_content = str(entry.get("content", ""))
        content = _clean_content(raw_content, single_line=single_line)

        tags: list[str] = []
        total_chars = entry.get("content_total_chars")
        offset = entry.get("content_offset", 0)
        next_offset = entry.get("next_content_offset")
        truncated = bool(entry.get("content_truncated", False))
        if isinstance(total_chars, int) and (truncated or (isinstance(offset, int) and offset > 0)):
            end = entry.get("content_end")
            if isinstance(offset, int) and offset > 0 and isinstance(end, int):
                page_tag = f"offset={offset}..{end}/{total_chars}c"
            else:
                page_tag = f"len={total_chars}c"
            if isinstance(next_offset, int):
                page_tag += f" next_offset={next_offset}"
            tags.append(page_tag)
        if reply_counts is not None:
            rc = reply_counts.get(msg.internal_message_id, 0)
            if rc > 0:
                tags.append(f"replies={rc}")
        if msg.unexpanded_forward_paths:
            tags.append(f"unexpanded_fwd={len(msg.unexpanded_forward_paths)}")

        suffix = f" [{' '.join(tags)}]" if tags else ""
        lines.append(f"{' '.join(parts)}: {content}{suffix}")

    return "\n".join(lines)


def build_compact_message_data(
    canonical_data: Mapping[str, Any],
    *,
    transcript: str,
    detail: DetailLevel,
    visible_count: int,
    anchor_source_id: str | None = None,
) -> dict[str, object]:
    """构造精简后的消息工具 data 容器：仅保留核心计数/分页/覆盖事实 + transcript。"""

    out: dict[str, object] = {}
    strategy = canonical_data.get("strategy")
    if isinstance(strategy, str):
        out["strategy"] = strategy
    if strategy in {"lexical", "semantic", "hybrid"}:
        out["detail"] = detail
    if anchor_source_id is not None:
        out["anchor_source_id"] = anchor_source_id
    for key in ("total_hits", "returned_messages", "returned_count", "partial", "truncated"):
        if key in canonical_data:
            out[key] = canonical_data[key]
    out["shown_messages"] = visible_count

    coverage = canonical_data.get("coverage")
    if isinstance(coverage, Mapping):
        if coverage.get("status") != "complete" or coverage.get("known_gaps"):
            out["coverage"] = dict(coverage)

    metadata = canonical_data.get("metadata")
    if isinstance(metadata, Mapping):
        details = metadata.get("details")
        if isinstance(details, Mapping):
            kept = {k: v for k, v in details.items() if k in _KEEP_META_DETAIL_KEYS and v is not None}
            if kept:
                out.update(kept)

    query = canonical_data.get("query")
    if isinstance(query, Mapping) and "resolved_time_range" in query and "resolved_time_range" not in out:
        rtr = query.get("resolved_time_range")
        if rtr is not None:
            out["resolved_time_range"] = rtr

    out["transcript"] = transcript
    return out
