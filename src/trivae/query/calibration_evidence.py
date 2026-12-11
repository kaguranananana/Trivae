"""证据核验校准与空白恢复共享的证据索引、分页保留、时区格式化与提示词构造。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from trivae.capabilities.contracts import BEIJING_TIMEZONE, format_timestamp_beijing
from trivae.query.contracts import QueryRequest
from trivae.query.evidence import (
    AnswerArtifact,
    EvidenceItem,
    MessageSource,
    StructuredSource,
    ToolMessageItem,
    ToolResultRecord,
    ToolStructuredItem,
    answer_source_summaries,
    has_incomplete_empty_result_evidence,
    has_verified_zero_result_evidence,
    source_reference_key,
)
from trivae.query.evidence.inline_citations import (
    artifact_index_to_handle_map,
    restore_inline_citation_handles,
)
from trivae.query.evidence.transcript import project_resolved_time_range_for_model
from trivae.query.runtime.prompt import CALIBRATION_AUDIT_PROMPT
from trivae.retrieval.structured import MessageProjection, message_sort_key

_MAX_EVIDENCE_PACK_BYTES = 28_000
_MAX_OTHER_HITS = 15
_NEIGHBOR_WINDOW = 3
_MAX_SNIPPET_CHARS = 160
_MAX_MESSAGE_CHARS = 900

_ReplyKey = tuple[str, str | None, str | None, str]
_EntryKey = tuple[str, str]


@dataclass(frozen=True)
class _EvidenceIndex:
    by_entry_key: dict[_EntryKey, tuple[str, ToolMessageItem]]
    preferred_by_msg_id: dict[str, _EntryKey]
    reply_key_to_entry_key: dict[_ReplyKey, _EntryKey]
    structured_entries: list[tuple[str, ToolResultRecord, ToolStructuredItem]]
    handle_by_struct_key: dict[tuple[str, str, str], str]
    record_entry_sequences: list[list[_EntryKey]]


def _reply_key(message: MessageProjection, source_message_id: str) -> _ReplyKey:
    fwd = message.forward
    return (
        message.session_id,
        None if fwd is None else fwd.parent_message_id,
        None if fwd is None else fwd.container_path,
        source_message_id,
    )


def _truncate_text(text: str, limit: int) -> str:
    cleaned = text.replace("\r\n", "\n").strip()
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


def _format_message_time(timestamp_ms: int) -> str:
    local_dt = datetime.fromtimestamp(timestamp_ms / 1000, tz=BEIJING_TIMEZONE)
    return f"{local_dt.strftime('%Y-%m-%d %H:%M')}+08:00"


def _project_query_scope_for_model(scope_snapshot: Mapping[str, object]) -> dict[str, object]:
    """将空白恢复提示中的查询范围统一投影为北京时间，避免向模型暴露 UTC 时间窗或翻页令牌。"""

    projected: dict[str, object] = {}
    for key, value in scope_snapshot.items():
        if key == "resolved_time_range" and isinstance(value, Mapping):
            projected[key] = project_resolved_time_range_for_model(value)
        elif key in {"next_cursor", "anchor_utc", "resolved_start_utc", "resolved_end_utc", "resolved_interval_utc"}:
            continue
        else:
            projected[key] = value
    if not isinstance(projected.get("resolved_time_range"), Mapping):
        start_ts = scope_snapshot.get("start_timestamp")
        end_ts = scope_snapshot.get("end_timestamp")
        if isinstance(start_ts, int) and not isinstance(start_ts, bool):
            projected["start_time_beijing"] = format_timestamp_beijing(start_ts, include_ms=True)
        if isinstance(end_ts, int) and not isinstance(end_ts, bool):
            projected["end_time_beijing"] = format_timestamp_beijing(end_ts, include_ms=True)
    return projected


def _index_tool_results(tool_results: tuple[ToolResultRecord, ...]) -> _EvidenceIndex:
    """按精确 (tool_result_id, result_item_id) 建立索引，避免长消息不同分页被覆盖或改绑。"""
    by_entry_key: dict[_EntryKey, tuple[str, ToolMessageItem]] = {}
    preferred_by_msg_id: dict[str, _EntryKey] = {}
    reply_key_to_entry_key: dict[_ReplyKey, _EntryKey] = {}
    structured_entries: list[tuple[str, ToolResultRecord, ToolStructuredItem]] = []
    handle_by_struct_key: dict[tuple[str, str, str], str] = {}
    record_entry_sequences: list[list[_EntryKey]] = []

    for record in tool_results:
        seq: list[_EntryKey] = []
        for idx, item in enumerate(record.message_items, start=1):
            handle = f"m{record.model_scope_id}-{idx}"
            entry_key = (record.tool_result_id, item.result_item_id)
            by_entry_key[entry_key] = (handle, item)
            seq.append(entry_key)
            msg_id = item.message.internal_message_id
            prev_key = preferred_by_msg_id.get(msg_id)
            if prev_key is None or (
                item.content_offset == 0
                and len(item.message.normalized_content) > len(by_entry_key[prev_key][1].message.normalized_content)
            ):
                preferred_by_msg_id[msg_id] = entry_key
            if item.message.source_message_id is not None:
                reply_key_to_entry_key.setdefault(_reply_key(item.message, item.message.source_message_id), entry_key)
        if seq:
            record_entry_sequences.append(seq)
        for idx, s_item in enumerate(record.structured_items, start=1):
            if s_item.locator_kind == "field":
                continue
            s_handle = f"s{record.model_scope_id}-{idx}"
            structured_entries.append((s_handle, record, s_item))
            handle_by_struct_key[(record.tool_result_id, s_item.locator_kind, s_item.locator)] = s_handle
    return _EvidenceIndex(
        by_entry_key,
        preferred_by_msg_id,
        reply_key_to_entry_key,
        structured_entries,
        handle_by_struct_key,
        record_entry_sequences,
    )


def _format_evidence_line(
    index: _EvidenceIndex,
    entry_key: _EntryKey,
    *,
    cited_keys: set[_EntryKey],
) -> str:
    handle, item = index.by_entry_key[entry_key]
    msg = item.message
    is_cited = entry_key in cited_keys
    author = msg.sender_name or msg.sender_user_id or "unknown"
    session = msg.session_display or msg.session_id
    tags = ["CITED" if is_cited else ("HIT" if item.is_hit else "CTX")]
    if item.content_offset > 0:
        tags.append(f"PAGE_OFFSET={item.content_offset}")
    if msg.forward is not None:
        orig_time = (
            format_timestamp_beijing(msg.forward.original_timestamp)
            if msg.forward.original_timestamp is not None
            else "unknown"
        )
        tags.append(f"FORWARDED orig={orig_time}")
    raw_content = msg.normalized_content.replace("\r\n", "\n").strip()
    # 已引用消息保留完整正文（含 8,000 字分页），仅对非引用上下文做 900 字截断，且任何截断均明确标注 TRUNCATED。
    shortened = not is_cited and len(raw_content) > _MAX_MESSAGE_CHARS
    display_content = raw_content[: _MAX_MESSAGE_CHARS - 1] + "…" if shortened else raw_content
    if item.content_truncated or shortened:
        tags.append("TRUNCATED")
    reply_info = ""
    if msg.reply_to_source_message_id is not None:
        parent_key = index.reply_key_to_entry_key.get(_reply_key(msg, msg.reply_to_source_message_id))
        if parent_key is not None and parent_key in index.by_entry_key:
            p_handle, p_item = index.by_entry_key[parent_key]
            p_author = p_item.message.sender_name or p_item.message.sender_user_id or "unknown"
            p_snippet = _truncate_text(p_item.message.normalized_content, _MAX_SNIPPET_CHARS).replace("\n", " ")
            reply_info = f' | reply_to={p_handle} ({p_author}: "{p_snippet}")'
        else:
            reply_info = f" | reply_to_unfetched={msg.reply_to_source_message_id}"
    header = (
        f"[{handle}] {_format_message_time(msg.timestamp)} | session={session} | "
        f"author={author} | {' '.join(tags)}{reply_info}"
    )
    return f"{header}\n{display_content}"


def _render_evidence_sections(
    index: _EvidenceIndex,
    priority_groups: tuple[list[_EntryKey], ...],
    *,
    cited_keys: set[_EntryKey],
    cited_struct_keys: set[tuple[str, str, str]],
    max_bytes: int,
) -> tuple[str, int, int, bool]:
    """按「全部已引用（消息 + 结构化）优先，再装未引用上下文」组装证据包，并回报已引用项是否完整装入。"""
    selected: list[_EntryKey] = []
    seen_slices: set[tuple[str, int]] = set()
    used_bytes = 0
    cited_complete = True

    cited_struct_entries = [
        e for e in index.structured_entries if (e[1].tool_result_id, e[2].locator_kind, e[2].locator) in cited_struct_keys
    ]
    other_struct_entries = [
        e for e in index.structured_entries if (e[1].tool_result_id, e[2].locator_kind, e[2].locator) not in cited_struct_keys
    ]
    struct_lines: list[str] = []

    def _struct_line(entry: tuple[str, ToolResultRecord, ToolStructuredItem]) -> str:
        s_handle, record, s_item = entry
        return (
            f"[{s_handle}] tool={record.tool_name} {s_item.locator_kind}:{s_item.locator} = "
            f"{json.dumps(s_item.value_snapshot, ensure_ascii=False)}"
        )

    # 先为全部已引用结构化行预留预算，严守 max_bytes（首条超限亦不豁免，标记 cited_complete=False）。
    for entry in cited_struct_entries:
        line = _struct_line(entry)
        size = len(line.encode("utf-8")) + 1
        if used_bytes + size > max_bytes:
            cited_complete = False
            continue
        struct_lines.append(line)
        used_bytes += size

    for group in priority_groups:
        for entry_key in group:
            item = index.by_entry_key[entry_key][1]
            is_cited = entry_key in cited_keys
            slice_id = (item.message.internal_message_id, item.content_offset)
            if not is_cited and slice_id in seen_slices:
                continue
            rendered = _format_evidence_line(index, entry_key, cited_keys=cited_keys)
            size = len(rendered.encode("utf-8")) + 2
            if used_bytes + size > max_bytes:
                if is_cited:
                    cited_complete = False
                continue
            selected.append(entry_key)
            seen_slices.add(slice_id)
            used_bytes += size

    for entry in other_struct_entries:
        line = _struct_line(entry)
        size = len(line.encode("utf-8")) + 1
        if used_bytes + size > max_bytes:
            break
        struct_lines.append(line)
        used_bytes += size

    selected.sort(
        key=lambda ek: (
            index.by_entry_key[ek][1].message.session_id,
            message_sort_key(index.by_entry_key[ek][1].message),
            index.by_entry_key[ek][1].content_offset,
        )
    )
    sections: list[str] = []
    if selected:
        sections.append(
            "### Retrieved Chat Messages (Chronological by Session)\n"
            + "\n\n".join(_format_evidence_line(index, ek, cited_keys=cited_keys) for ek in selected)
        )
    if struct_lines:
        sections.append("### Retrieved Structured Results\n" + "\n".join(struct_lines))
    return "\n\n".join(sections), len(selected), len(struct_lines), cited_complete


def _draft_claims_payload(artifact: AnswerArtifact, index: _EvidenceIndex) -> dict[str, object]:
    """按精确 tool_result_id + result_item_id 还原初版 claims，严防长消息分页引用改绑。"""
    evidence_by_id: dict[str, EvidenceItem] = {item.evidence_id: item for item in artifact.evidence_items}
    binding_by_block = {binding.content_block_id: binding.evidence_ids for binding in artifact.citation_bindings}
    key_to_index = {source_reference_key(summary.reference): summary.index for summary in answer_source_summaries(artifact)}
    index_to_handle = artifact_index_to_handle_map(
        artifact,
        resolve_message_handle={ek: h for ek, (h, _) in index.by_entry_key.items()},
        fallback_message_handle={mid: index.by_entry_key[ek][0] for mid, ek in index.preferred_by_msg_id.items()},
        resolve_structured_handle=index.handle_by_struct_key,
    )
    claims: list[dict[str, object]] = []
    for block in artifact.content_blocks:
        eids = binding_by_block.get(block.block_id, ())
        primary = evidence_by_id.get(eids[0]) if eids else None
        sources_payload: list[object] = []
        seen_handles: set[str] = set()
        block_index_to_handles: dict[int, list[str]] = {}
        for eid in eids:
            ev_item = evidence_by_id.get(eid)
            if ev_item is None:
                continue
            for src in ev_item.sources:
                ref = src.reference
                handle: str | None = None
                if isinstance(ref, MessageSource):
                    exact = index.by_entry_key.get((ref.tool_result_id, ref.result_item_id))
                    if exact is not None:
                        handle = exact[0]
                    elif (fallback_key := index.preferred_by_msg_id.get(ref.internal_message_id)) is not None:
                        handle = index.by_entry_key[fallback_key][0]
                elif isinstance(ref, StructuredSource):
                    handle = index.handle_by_struct_key.get((ref.tool_result_id, ref.locator_kind, ref.locator))
                if handle is not None:
                    src_idx = key_to_index.get(source_reference_key(ref))
                    if src_idx is not None:
                        handles_for_idx = block_index_to_handles.setdefault(src_idx, [])
                        if handle not in handles_for_idx:
                            handles_for_idx.append(handle)
                    if handle not in seen_handles:
                        seen_handles.add(handle)
                        sources_payload.append(
                            handle if src.relation == "supports" else {"source_id": handle, "relation": src.relation}
                        )
        effective_index_map: dict[int, str | tuple[str, ...]] = dict(index_to_handle)
        for src_idx, handles_for_idx in block_index_to_handles.items():
            effective_index_map[src_idx] = tuple(handles_for_idx)
        restored_text = restore_inline_citation_handles(block.text, effective_index_map)
        claim_entry: dict[str, object] = {
            "text": restored_text,
            "sources": sources_payload,
            "limitations": list(primary.limitations) if primary is not None else [],
        }
        if primary is not None:
            if primary.finding != block.text[:120] and primary.finding != restored_text[:120]:
                claim_entry["finding"] = primary.finding
            if primary.criterion != "cited_sources":
                claim_entry["criterion"] = primary.criterion
            if primary.sufficiency != "partial":
                claim_entry["sufficiency"] = primary.sufficiency
        claims.append(claim_entry)
    return {"claims": claims, "limitations": list(artifact.limitations)}


def _prior_context_text(prior_context: tuple[object, ...]) -> str:
    lines = [
        f"{getattr(msg, 'role', 'user')}: {getattr(msg, 'content', '')}"
        for msg in prior_context
        if isinstance(getattr(msg, "content", None), str) and getattr(msg, "content").strip()
    ]
    return "\n".join(lines[-4:]) if lines else "(none)"


def build_calibration_evidence_pack(
    artifact: AnswerArtifact,
    tool_results: tuple[ToolResultRecord, ...],
    *,
    max_bytes: int = _MAX_EVIDENCE_PACK_BYTES,
    prior_context: tuple[object, ...] = (),
) -> tuple[str, dict[str, object], int, int, bool]:
    """从当前 Run 的 ToolResultRecord 构造去重、保留分页精度、按时间线排列的证据核验包。"""
    index = _index_tool_results(tool_results)
    cited_keys: list[_EntryKey] = []
    cited_struct_keys: set[tuple[str, str, str]] = set()
    for ev_item in artifact.evidence_items:
        for src in ev_item.sources:
            ref = src.reference
            if isinstance(ref, MessageSource):
                key: _EntryKey | None = (ref.tool_result_id, ref.result_item_id)
                if key not in index.by_entry_key:
                    key = index.preferred_by_msg_id.get(ref.internal_message_id)
                if key is not None and key not in cited_keys:
                    cited_keys.append(key)
            elif isinstance(ref, StructuredSource):
                cited_struct_keys.add((ref.tool_result_id, ref.locator_kind, ref.locator))

    cited_set = set(cited_keys)
    parent_keys: list[_EntryKey] = []
    neighbor_keys: list[_EntryKey] = []
    for entry_key in cited_keys:
        msg = index.by_entry_key[entry_key][1].message
        if msg.reply_to_source_message_id is not None:
            parent = index.reply_key_to_entry_key.get(_reply_key(msg, msg.reply_to_source_message_id))
            if parent is not None and parent not in cited_set and parent not in parent_keys:
                parent_keys.append(parent)
    for seq in index.record_entry_sequences:
        for pos, entry_key in enumerate(seq):
            if entry_key not in cited_set:
                continue
            for nb_key in seq[max(0, pos - _NEIGHBOR_WINDOW) : min(len(seq), pos + _NEIGHBOR_WINDOW + 1)]:
                if nb_key not in cited_set and nb_key not in parent_keys and nb_key not in neighbor_keys:
                    neighbor_keys.append(nb_key)
    other_hit_keys = [
        ek for ek, (_, item) in index.by_entry_key.items()
        if item.is_hit and ek not in cited_set and ek not in parent_keys and ek not in neighbor_keys
    ][:_MAX_OTHER_HITS]

    pack, msg_count, struct_count, cited_complete = _render_evidence_sections(
        index,
        (cited_keys, parent_keys, neighbor_keys, other_hit_keys),
        cited_keys=cited_set,
        cited_struct_keys=cited_struct_keys,
        max_bytes=max_bytes,
    )
    return pack, _draft_claims_payload(artifact, index), msg_count, struct_count, cited_complete


def build_calibration_prompt(
    request: QueryRequest,
    evidence_pack: str,
    draft_payload: Mapping[str, object],
    *,
    risk_flags: str = "(none)",
) -> str:
    """构造高专注度的六维证据核验与认知校准提示词（支持静态风险预检与 Surgical JSON Patch）。"""
    return CALIBRATION_AUDIT_PROMPT.format(
        query=request.query,
        prior_context=_prior_context_text(request.prior_context),
        risk_flags=risk_flags,
        draft_json=json.dumps(draft_payload, ensure_ascii=False, indent=2),
        evidence_pack=evidence_pack,
    )


def build_empty_output_recovery_prompt(
    query: str,
    prior_context: tuple[object, ...],
    tool_results: tuple[ToolResultRecord, ...],
    *,
    max_bytes: int = _MAX_EVIDENCE_PACK_BYTES,
) -> str:
    """当 Provider 在无工具终态意外返回纯空白文本时，复用主合成资格判定构造确定性 JSON 恢复提示。"""
    zero_allowed = has_verified_zero_result_evidence(tool_results)
    incomplete_empty = has_incomplete_empty_result_evidence(tool_results)
    if zero_allowed or incomplete_empty:
        scope_facts = [
            {
                "tool": r.tool_name,
                "status": r.status,
                "query_scope": _project_query_scope_for_model(r.query_scope_snapshot),
                "limitations": list(r.limitations),
            }
            for r in tool_results
        ]
        if zero_allowed:
            shape = '{"kind":"no_result","summary":"<state plainly what was searched based ONLY on Tool Execution Facts below, without claiming unverified emptiness or inventing timestamps/filters>","limitations":["<bounded caveats>"]}'
            rule = (
                "Host-verified no_result eligibility: allowed. Report strictly what Tool Execution Facts actually executed: "
                "only cite a Beijing Time (UTC+8) range if query_scope explicitly contains concrete start/end bounds (never output UTC timestamps; never invent timestamps for an empty archive or null bounds); "
                "if any keyword, sender, or message_type filter was applied, preserve those exact filters and do NOT claim the entire time window had no messages; "
                "if an unfiltered time window had zero messages (even with an auxiliary SQL count), do NOT invent non-existent keywords or filters. "
                "Return ONLY this no_result JSON object with no positive topic claims."
            )
        else:
            shape = '{"kind":"insufficient_evidence","summary":"<report no matches in recoverable material and explain incomplete coverage; do not claim full scope is empty>","limitations":[]}'
            rule = "Host-verified insufficient_evidence eligibility: allowed. Return ONLY this insufficient_evidence JSON object without inventing handles."
        return (
            f"Return ONLY one valid JSON object starting immediately with `{{` (no markdown fences, no commentary):\n{shape}\n"
            f"{rule}\n\n## User Question\n{query}\n\n## Reference / Prior Context\n{_prior_context_text(prior_context)}\n\n"
            f"## Tool Execution Facts\n{json.dumps(scope_facts, ensure_ascii=False, indent=2)}\n"
        )

    index = _index_tool_results(tool_results)
    hit_keys = [ek for ek, (_, item) in index.by_entry_key.items() if item.is_hit]
    ctx_keys = [ek for ek, (_, item) in index.by_entry_key.items() if not item.is_hit]
    evidence_text, _, _, _ = _render_evidence_sections(
        index,
        (hit_keys, ctx_keys),
        cited_keys=set(),
        cited_struct_keys=set(),
        max_bytes=max_bytes,
    )
    return (
        "Synthesize a well-grounded final answer JSON for the user's question using ONLY the retrieved Trivae evidence below.\n"
        "Return ONLY one valid JSON object starting immediately with `{` (no markdown fences, no commentary):\n"
        '{"claims":[{"text":"... [m1-1]","limitations":[]}],"limitations":[]}\n'
        "Rules: lead with a clear takeaway; express all dates and times in Beijing Time (UTC+8) and never output UTC timestamps; "
        "attribute personal opinions accurately without overgeneralizing into consensus; "
        "separate bot/forwarded posts from human firsthand experience; never cite messages replying to an unrelated topic; "
        "cite 1..20 verbatim handles per claim inline as `[mN-K]`/`[sN-K]` (optional `sources` array only needed for extra non-inline handles).\n\n"
        f"## User Question\n{query}\n\n## Reference / Prior Context\n{_prior_context_text(prior_context)}\n\n## Retrieved Evidence\n{evidence_text}\n"
    )
