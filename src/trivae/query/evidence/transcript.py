"""面向模型的紧凑时间线聊天记录投影（Progressive Disclosure: index / full）。"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal, NamedTuple

from trivae.capabilities.contracts import format_timestamp_beijing
from trivae.query.evidence.tool_records import ToolMessageItem

DetailLevel = Literal["index", "full"]
INDEX_PREVIEW_CHARS = 120
TOP_INDEX_PREVIEW_CHARS = 260
TOP_INDEX_EXPAND_COUNT = 5
SMALL_INDEX_EXPAND_THRESHOLD = 8
REPLY_SNIPPET_CHARS = 40

_TRANSCRIPT_HANDLE_RE = re.compile(r"^\[(?P<handle>m[^\s\]*]+)\*?\]", re.MULTILINE)
_KEEP_META_DETAIL_KEYS = frozenset({
    "resolved_time_range",
    "next_cursor",
    "has_more",
    "retrieved_count",
    "returned_replies",
    "has_more_replies",
    "include_replies",
    "returned_hits",
    "search_keywords",
    "lexical_total_hits",
    "lexical_candidates",
    "semantic_candidates",
    "zero_hit_term_counts",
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


class SeenMessage(NamedTuple):
    handle: str
    shown: int
    full: bool
    item: ToolMessageItem

    def matches(self, item: ToolMessageItem) -> bool:
        if self.item.content_total_chars != item.content_total_chars:
            return False
        old, new = self.item.message, item.message
        if old == new:
            return True
        # 回读分页和普通搜索可能截取不同长度。只复用相同前缀，作者、转发、回复等属性也须一致。
        return (
            len(old.normalized_content) != len(new.normalized_content)
            and (old.normalized_content.startswith(new.normalized_content)
                 or new.normalized_content.startswith(old.normalized_content))
            and replace(old, normalized_content=new.normalized_content) == new
        )


SeenMessages = dict[tuple[str, int], SeenMessage]


@dataclass(slots=True)
class TranscriptLine:
    """保留同一消息的位置和当前预览。试算预算只重排可见集合，不再反复复制整份消息。"""

    handle: str
    item: ToolMessageItem
    parent: str | None
    display: str
    date: str
    tag: str
    time: str
    detail: DetailLevel
    replies: int
    author: str
    previous: SeenMessage | None
    body: str = ""
    shown: int = -1
    same_as: str | None = None

    @property
    def key(self) -> tuple[str, int]:
        return self.item.message.internal_message_id, self.item.content_offset

    @classmethod
    def create(
        cls, handle: str, item: ToolMessageItem, parent: str | None, *,
        detail: DetailLevel, replies: int, maximum: int, previous: SeenMessage | None,
    ) -> TranscriptLine:
        msg = item.message
        beijing = format_timestamp_beijing(msg.timestamp)
        marker = "*" if item.is_hit else ""
        if previous and ((not previous.full and detail == "full") or not previous.matches(item)):
            previous = None
        line = cls(
            handle, item, parent, _sanitize_inline(msg.session_display or msg.session_id),
            beijing[:10], f"[{handle}{marker}]", beijing[11:19], detail, replies,
            _sanitize_inline(msg.sender_name or msg.sender_user_id or "unknown") or "unknown", previous,
        )
        line.preview(maximum)
        return line

    def preview(self, maximum: int) -> None:
        item = self.item
        msg = item.message
        raw = msg.normalized_content
        shortened = len(raw) > maximum
        shown = maximum - 1 if shortened else len(raw)
        if self.shown == shown:
            return
        self.shown = shown
        content = _clean_content(raw[:shown] + ("…" if shortened else ""), single_line=self.detail == "index")
        parts = []
        if msg.forward is not None:
            original = msg.forward.original_timestamp
            orig = format_timestamp_beijing(original) if original is not None else "unknown"
            parts.append(f"(fwd orig={orig})")
        if msg.message_type != "text":
            parts.append(f"({msg.message_type})")
        tags: list[str] = []
        offset = item.content_offset
        if item.content_truncated or shortened or offset:
            total = item.content_total_chars if item.content_total_chars is not None else len(raw)
            end = offset + shown
            tags.append(f"offset={offset}..{end}/{total}c" if offset else f"len={total}c")
            if end < total:
                tags.append(f"next_offset={end}")
        if self.replies:
            tags.append(f"replies={self.replies}")
        if msg.unexpanded_forward_paths:
            tags.append(f"unexpanded_fwd={len(msg.unexpanded_forward_paths)}")
        suffix = f" [{' '.join(tags)}]" if tags else ""
        qualifiers = " " + " ".join(parts) if parts else ""
        self.body = f"{qualifiers}: {content}{suffix}"
        self.same_as = None
        # 试算缩短预览后才可能命中。放大预览时也要重新判断，不能由旧编号挡住新内容。
        if self.previous is not None and self.previous.shown >= shown:
            alias = f" same_as={self.previous.handle}" + (f" [replies={self.replies}]" if self.replies else "")
            if len(alias) < len(self.body):
                self.same_as = alias


def render_compact_transcript(ordered: Sequence[TranscriptLine], visible: Mapping[str, TranscriptLine]) -> str:
    """消息头只来自真实槽位。裁掉父消息后不留下悬空回复编号。"""

    displays: dict[str, set[str]] = {}
    for line in ordered:
        if line.handle in visible:
            displays.setdefault(line.display, set()).add(line.item.message.session_id)
    lines: list[str] = []
    current_group = None
    current_minute: str | None = None
    for line in ordered:
        if line.handle not in visible:
            continue
        msg = line.item.message
        group = (msg.session_id, line.date)
        if group != current_group:
            display = line.display
            if len(displays[display]) > 1:
                display += f" ({_sanitize_inline(msg.session_id)})"
            lines.append(f"=== {display} | {line.date} 北京时间 ===")
            current_group = group
            current_minute = None
        hhmm = line.time[:5]
        if hhmm != current_minute:
            timestamp = line.time
            current_minute = hhmm
        else:
            timestamp = line.time[5:]
        prefix = f"{line.tag} {timestamp}"
        reply = f" ->{line.parent}" if line.parent in visible else ""
        alias = line.same_as
        if alias and line.detail == "full" and line.parent is not None and line.parent in visible:
            parent = visible[line.parent]
            target = parent.item.message
            snippet = _clean_content(target.normalized_content[:parent.shown], single_line=True)
            if len(snippet) > REPLY_SNIPPET_CHARS:
                snippet = snippet[: REPLY_SNIPPET_CHARS - 1] + "…"
            quoted = f'({parent.author}:"{snippet}"){alias}'
            alias = quoted if len(quoted.encode()) < len(line.body.encode()) else None
        if alias:
            lines.append(f"{prefix}{reply}{alias}")
        else:
            lines.append(f"{prefix} {line.author}{reply}{line.body}")
    return "\n".join(lines)


def project_resolved_time_range_for_model(raw: object) -> object:
    """将面向模型的已解析时间窗投影为北京时间展示，保留毫秒精度与底层边界语义。"""

    if not isinstance(raw, Mapping):
        return raw
    projected: dict[str, object] = {}
    for key, value in raw.items():
        if key in {"anchor_utc", "resolved_start_utc", "resolved_end_utc", "resolved_interval_utc"}:
            continue
        projected[key] = value
    anchor_ts = raw.get("anchor_timestamp")
    start_ts = raw.get("resolved_start_timestamp")
    end_ts = raw.get("resolved_end_timestamp")
    if isinstance(anchor_ts, int) and not isinstance(anchor_ts, bool):
        projected["anchor_time"] = format_timestamp_beijing(anchor_ts, include_ms=True)
    if isinstance(start_ts, int) and not isinstance(start_ts, bool):
        projected["resolved_start_time"] = format_timestamp_beijing(start_ts, include_ms=True)
    if isinstance(end_ts, int) and not isinstance(end_ts, bool):
        projected["resolved_end_time"] = format_timestamp_beijing(end_ts, include_ms=True)
    if (
        isinstance(start_ts, int)
        and not isinstance(start_ts, bool)
        and isinstance(end_ts, int)
        and not isinstance(end_ts, bool)
    ):
        projected["resolved_interval"] = (
            f"[{format_timestamp_beijing(start_ts, include_ms=True)}, "
            f"{format_timestamp_beijing(end_ts, include_ms=True)}) (北京时间)"
        )
    return projected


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
            if "resolved_time_range" in kept:
                kept["resolved_time_range"] = project_resolved_time_range_for_model(kept["resolved_time_range"])
            if kept:
                out.update(kept)

    query = canonical_data.get("query")
    if isinstance(query, Mapping) and "resolved_time_range" in query and "resolved_time_range" not in out:
        rtr = query.get("resolved_time_range")
        if rtr is not None:
            out["resolved_time_range"] = project_resolved_time_range_for_model(rtr)

    out["transcript"] = transcript
    return out
