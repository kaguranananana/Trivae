from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence

from trivae.config.limits import DEFAULT_CONTEXT_WINDOW
from trivae.query.evidence.tool_records import ToolMessageItem, ToolResultRecord, reply_key
from trivae.query.evidence.transcript import TranscriptLine
from trivae.retrieval.structured import message_sort_key


def discussion_selection(record: ToolResultRecord, *, index: bool) -> tuple[set[str], set[str]]:
    options = record.query_scope_snapshot.get("discussion")
    if not isinstance(options, Mapping):
        return set(), set()
    compact = index and options.get("compact_neighbors")
    groups: dict[tuple[str, str | None, str | None], list[ToolMessageItem]] = defaultdict(list)
    expand: set[str] = set()
    nearby: set[str] = set()
    for item in record.message_items:
        msg = item.message
        groups[reply_key(msg, "")[:3]].append(item)
        if item.is_hit or item.urls:
            expand.add(msg.internal_message_id)

    for group in groups.values():
        if compact:
            group.sort(key=lambda i: message_sort_key(i.message))
        hits = {i.message.source_message_id for i in group if i.is_hit and i.message.source_message_id}
        parents = {i.message.reply_to_source_message_id for i in group if i.is_hit and i.message.reply_to_source_message_id}
        for pos, item in enumerate(group):
            msg = item.message
            if msg.reply_to_source_message_id in hits or msg.source_message_id in parents:
                expand.add(msg.internal_message_id)
            if not compact or not item.is_hit:
                continue
            participants = {
                turn.message.sender_user_id for turn in group[max(0, pos - 2):pos + 3] if turn.message.sender_user_id
            }
            for idx in range(max(0, pos - DEFAULT_CONTEXT_WINDOW), min(len(group), pos + DEFAULT_CONTEXT_WINDOW + 1)):
                neighbor = group[idx].message
                if abs(idx - pos) <= 2 or neighbor.sender_user_id in participants:
                    nearby.add(neighbor.internal_message_id)
    hidden = {item.message.internal_message_id for item in record.message_items} - expand - nearby if compact else set()
    return expand, hidden


def discussion_hit_priority(lines: list[TranscriptLine]) -> list[TranscriptLine]:
    """Choose what fits without changing source handles or transcript order."""
    def already_shown(line: TranscriptLine) -> bool:
        return line.previous is not None and line.previous.shown >= line.shown

    if len({line.date[:7] for line in lines}) <= 1:
        return sorted(lines, key=already_shown)

    # Short repeats can crowd out other months. Keep each bucket's top-ranked
    # hit, then prefer fuller previews (already capped by the budget pass).
    buckets: dict[tuple[bool, str, str], list[TranscriptLine]] = defaultdict(list)
    for line in lines:
        buckets[already_shown(line), line.item.message.session_id, line.date[:7]].append(line)

    ranked: list[tuple[bool, int, TranscriptLine]] = []
    for (reused, _, _), group in buckets.items():
        group[1:] = sorted(group[1:], key=lambda line: -line.shown)
        ranked.extend((reused, position, line) for position, line in enumerate(group))
    return [line for _, _, line in sorted(ranked, key=lambda entry: entry[:2])]


def add_resource_index(
    data: dict[str, object],
    entries: Sequence[TranscriptLine],
    max_bytes: int,
) -> None:
    seen: set[str] = set()
    resources: dict[str, list[str]] = {}
    for line in entries:
        for url in line.item.urls:
            if url in seen:
                continue
            seen.add(url)
            max_bytes -= len(url.encode()) + len(line.handle) + 8
            if max_bytes < 0:
                data["resource_index_truncated"] = True
                continue
            resources.setdefault(line.handle, []).append(url)
    if resources:
        data["resources"] = resources
