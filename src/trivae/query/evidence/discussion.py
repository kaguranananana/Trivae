"""讨论索引的可见范围、长文阅读与原消息资源。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence

from trivae.config.limits import DEFAULT_CONTEXT_WINDOW
from trivae.query.evidence.tool_records import ToolMessageItem, ToolResultRecord, reply_key
from trivae.query.evidence.transcript import TranscriptLine
from trivae.retrieval.structured import message_sort_key


def discussion_selection(record: ToolResultRecord, *, index: bool) -> tuple[set[str], set[str]]:
    """返回优先读全文和可从索引收起的消息 ID。明确回复和网址在两处共用同一判断。"""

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
            # 接话的人也可能分几条发完。按真实发送者身份保留近邻参与者的补充，不能按昵称合并。
            participants = {
                turn.message.sender_user_id for turn in group[max(0, pos - 2):pos + 3] if turn.message.sender_user_id
            }
            for idx in range(max(0, pos - DEFAULT_CONTEXT_WINDOW), min(len(group), pos + DEFAULT_CONTEXT_WINDOW + 1)):
                neighbor = group[idx].message
                if abs(idx - pos) <= 2 or neighbor.sender_user_id in participants:
                    nearby.add(neighbor.internal_message_id)
    hidden = {item.message.internal_message_id for item in record.message_items} - expand - nearby if compact else set()
    return expand, hidden


def add_resource_index(
    data: dict[str, object],
    entries: Sequence[TranscriptLine],
    max_bytes: int,
) -> None:
    """仅索引可见消息的完整原网址。长列表保留补读入口，不能挤光讨论正文。"""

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
