"""面向模型的预算受限 Tool Result 投影与压缩。"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any, Callable, Mapping

from trivae.capabilities.contracts import ToolEnvelope, format_timestamp_utc
from trivae.config.limits import DEFAULT_TOOL_RESULT_TOKEN_BUDGET, MAX_MESSAGE_CONTENT_PAGE_CHARS
from trivae.query.evidence.tool_records import ToolMessageItem, ToolResultRecord, _semantic_literal_ids
from trivae.query.evidence.transcript import (
    INDEX_PREVIEW_CHARS,
    MIN_DEDUP_CONTENT_CHARS,
    SMALL_INDEX_EXPAND_THRESHOLD,
    TOP_INDEX_EXPAND_COUNT,
    TOP_INDEX_PREVIEW_CHARS,
    DetailLevel,
    build_compact_message_data,
    render_compact_transcript,
)
from trivae.query.evidence.types import (
    MAX_MODEL_MESSAGE_CHARS,
    MODEL_MESSAGE_DEFAULTS,
    MODEL_TOKEN_CHAR_RATIO,
    ToolResultProjectionError,
    _is_int,
)
from trivae.retrieval.context import MessageContextResult
from trivae.retrieval.hybrid import HybridRetrievalResult
from trivae.retrieval.semantic.contracts import SemanticRetrievalResult
from trivae.retrieval.structured import MessageProjection

_STRUCTURED_LIST_FIELDS = (("candidates", "candidate"), ("tables", "table"), ("rows", "SQL row"))


def _model_content(content: str, maximum: int = MAX_MODEL_MESSAGE_CHARS) -> tuple[str, bool]:
    return (content, False) if len(content) <= maximum else (content[: maximum - 1] + "…", True)


def _set_model_message_content(
    entry: dict[str, object], full_content: str, maximum: int, canonical_truncated: bool
) -> None:
    content, shortened = _model_content(full_content, maximum)
    entry["content"] = content
    if shortened and "content_total_chars" not in entry:
        entry["content_offset"] = 0
        entry["content_total_chars"] = len(full_content)
    offset = entry.get("content_offset", 0)
    entry["content_truncated"] = canonical_truncated or shortened or offset != 0
    if "content_total_chars" in entry:
        assert isinstance(offset, int) and isinstance(entry["content_total_chars"], int)
        end = offset + len(content) - int(shortened)
        entry["content_end"] = end
        entry["next_content_offset"] = end if end < entry["content_total_chars"] else None


def _reply_identity(message: MessageProjection, source_message_id: str) -> tuple[str, str | None, str | None, str]:
    fwd = message.forward
    return (message.session_id, None if fwd is None else fwd.parent_message_id, None if fwd is None else fwd.container_path, source_message_id)


def _model_message_projection(
    item: ToolMessageItem,
    source_id: str,
    reply_handles: Mapping[tuple[str, str | None, str | None, str], str | None],
    *,
    maximum_chars: int = MAX_MODEL_MESSAGE_CHARS,
    include_content_range: bool = False,
    detail: DetailLevel = "full",
    seen_messages: Mapping[tuple[str, int], tuple[str, int, bool]] | None = None,
) -> tuple[dict[str, object], tuple[dict[str, object], bool, str, bool, tuple[str, int]]]:
    message = item.message
    dedup_key = (message.internal_message_id, item.content_offset)
    raw_len = len(message.normalized_content)
    target_len = raw_len if raw_len <= maximum_chars else maximum_chars - 1
    is_full = detail == "full"
    if (
        seen_messages is not None
        and not include_content_range
        and target_len >= MIN_DEDUP_CONTENT_CHARS
        and (prev := seen_messages.get(dedup_key)) is not None
        and prev[1] >= target_len
        and (prev[2] or not is_full)
    ):
        entry: dict[str, object] = {
            "source_id": source_id,
            "same_as": prev[0],
            "hit": item.is_hit,
        }
        if message.reply_to_source_message_id is not None:
            if (target := reply_handles.get(_reply_identity(message, message.reply_to_source_message_id))) is not None:
                entry["reply_to_source_id"] = target
        return entry, (entry, item.is_hit, message.normalized_content, item.content_truncated, dedup_key)

    entry = {
        "source_id": source_id,
        "timestamp_utc": format_timestamp_utc(message.timestamp),
        "author": message.sender_name or message.sender_user_id,
        "session": message.session_display or message.session_id,
        "message_type": message.message_type,
        "hit": item.is_hit,
    }
    if include_content_range or item.content_truncated or len(message.normalized_content) > maximum_chars:
        entry["content_offset"] = item.content_offset
        entry["content_total_chars"] = item.content_total_chars if item.content_total_chars is not None else len(message.normalized_content)
    _set_model_message_content(entry, message.normalized_content, maximum_chars, item.content_truncated)
    if message.reply_to_source_message_id is not None:
        if (target := reply_handles.get(_reply_identity(message, message.reply_to_source_message_id))) is not None:
            entry["reply_to_source_id"] = target
    if message.forward is not None:
        entry.update({
            "forward": message.forward.to_dict(),
            "timestamp_semantics": "forwarded_at",
            "original_timestamp_utc": None if message.forward.original_timestamp is None else format_timestamp_utc(message.forward.original_timestamp),
        })
    if message.unexpanded_forward_paths:
        entry["unexpanded_forward_paths"] = list(message.unexpanded_forward_paths)
        entry["forward_content_limitation"] = "Exported forward messages are empty; previews are not full message content."
    return entry, (entry, item.is_hit, message.normalized_content, item.content_truncated, dedup_key)


def _compact_model_message_fields(projected: dict[str, Any], entries: list[dict[str, object]]) -> None:
    """无损编码消息默认字段，排序实现细节继续由Host保留。"""
    if entries:
        defaults: dict[str, object] = dict(MODEL_MESSAGE_DEFAULTS)
        if len(entries) >= 2:
            counts = Counter(entry["session"] for entry in entries if "session" in entry)
            if counts:
                most_common, freq = counts.most_common(1)[0]
                if freq >= 2:
                    defaults["session"] = most_common
        projected["message_defaults"] = defaults
        for entry in entries:
            for key, default in defaults.items():
                if entry.get(key) == default:
                    entry.pop(key)
    if projected.get("strategy") == "lexical":
        for hit in projected.get("hits", []):
            for key in ("matched_terms", "score", "score_type"):
                hit.pop(key)
    if projected.get("strategy") == "context":
        metadata = projected.get("metadata")
        if isinstance(metadata, dict) and isinstance(metadata.get("details"), dict):
            metadata["details"].pop("content_page", None)


def _project_model_data(
    data: object,
    record: ToolResultRecord,
    *,
    detail: DetailLevel = "full",
    seen_messages: Mapping[tuple[str, int], tuple[str, int, bool]] | None = None,
) -> tuple[object, list[tuple[list[dict[str, object]], dict[str, object], dict[str, object], bool, str, bool, tuple[str, int]]]]:
    if not isinstance(data, Mapping):
        return data, []
    default_max_chars = INDEX_PREVIEW_CHARS if detail == "index" else MAX_MODEL_MESSAGE_CHARS
    projected = dict(data)
    scope_id = record.model_scope_id
    by_internal_id = {item.message.internal_message_id: (idx, item) for idx, item in enumerate(record.message_items)}
    reply_handles: dict[tuple[str, str | None, str | None, str], str | None] = {}
    for idx, item in enumerate(record.message_items):
        if item.message.source_message_id is not None:
            key = _reply_identity(item.message, item.message.source_message_id)
            reply_handles[key] = None if key in reply_handles else f"m{scope_id}-{idx + 1}"
    by_locator = {(item.locator_kind, item.locator): (idx, item) for idx, item in enumerate(record.structured_items)}
    slots: list[tuple[list[dict[str, object]], dict[str, object], dict[str, object], bool, str, bool, tuple[str, int]]] = []

    hit_message_ids: set[str] = set()
    if isinstance(raw_hits := projected.get("hits"), list):
        projected_hits: list[dict[str, object]] = []
        expand_top_limit = len(raw_hits) if len(raw_hits) <= SMALL_INDEX_EXPAND_THRESHOLD else TOP_INDEX_EXPAND_COUNT
        for idx, raw_hit in enumerate(raw_hits):
            if not isinstance(raw_hit, Mapping):
                raise ToolResultProjectionError(f"canonical hit {idx} is not an object")
            hit = dict(raw_hit)
            if isinstance(raw_message := hit.get("message"), Mapping):
                internal_id = raw_message.get("internal_message_id")
                if not isinstance(internal_id, str) or not internal_id:
                    raise ToolResultProjectionError(f"canonical hit {idx} has no message identity")
                indexed = by_internal_id.get(internal_id)
                if indexed is None:
                    raise ToolResultProjectionError("message projection is missing from the canonical tool record")
                hit_max_chars = (
                    TOP_INDEX_PREVIEW_CHARS
                    if detail == "index" and idx < expand_top_limit
                    else default_max_chars
                )
                entry, slot = _model_message_projection(
                    indexed[1],
                    f"m{scope_id}-{indexed[0] + 1}",
                    reply_handles,
                    maximum_chars=hit_max_chars,
                    detail=detail,
                    seen_messages=seen_messages,
                )
                hit["message"] = entry
                hit_message_ids.add(internal_id)
                projected_hits.append(hit)
                slots.append((projected_hits, entry, hit, *slot[1:]))
            else:
                projected_hits.append(hit)
        projected["hits"] = projected_hits

    def project_message_list(name: str, *, skip_hit_messages: bool = False) -> None:
        if not isinstance(raw_messages := projected.get(name), list):
            return
        indexed_messages: list[tuple[int, ToolMessageItem]] = []
        for idx, raw_msg in enumerate(raw_messages):
            if not isinstance(raw_msg, Mapping):
                raise ToolResultProjectionError(f"canonical {name}[{idx}] is not an object")
            internal_id = raw_msg.get("internal_message_id")
            if not isinstance(internal_id, str) or not internal_id:
                raise ToolResultProjectionError(f"canonical {name}[{idx}] has no message identity")
            if skip_hit_messages and internal_id in hit_message_ids:
                continue
            indexed = by_internal_id.get(internal_id)
            if indexed is None:
                raise ToolResultProjectionError("message projection is missing from the canonical tool record")
            indexed_messages.append(indexed)
        if name == "expanded_messages" and projected.get("strategy") == "semantic":
            indexed_messages.sort(key=lambda pair: pair[0])
        projected_messages: list[dict[str, object]] = []
        for msg_idx, item in indexed_messages:
            is_anchor = projected.get("strategy") == "context" and item.message.internal_message_id == projected.get("message_id")
            entry, slot = _model_message_projection(
                item,
                f"m{scope_id}-{msg_idx + 1}",
                reply_handles,
                maximum_chars=MAX_MESSAGE_CONTENT_PAGE_CHARS if is_anchor else default_max_chars,
                include_content_range=is_anchor,
                detail="full" if is_anchor else detail,
                seen_messages=seen_messages,
            )
            projected_messages.append(entry)
            slots.append((projected_messages, entry, entry, *slot[1:]))
        projected[name] = projected_messages

    if "expanded_messages" in projected:
        project_message_list("expanded_messages", skip_hit_messages=bool(hit_message_ids))
    if "messages" in projected:
        project_message_list("messages")

    for field_name, label in _STRUCTURED_LIST_FIELDS:
        if not isinstance(raw_list := projected.get(field_name), list):
            continue
        items_out: list[dict[str, object]] = []
        for idx, raw_item in enumerate(raw_list):
            if not isinstance(raw_item, Mapping):
                raise ToolResultProjectionError(f"{label} {idx} is not an object")
            indexed_struct = by_locator.get(("row", f"{field_name}[{idx}]"))
            if indexed_struct is None:
                raise ToolResultProjectionError("structured projection is missing from the canonical tool record")
            items_out.append({**raw_item, "source_id": f"s{scope_id}-{indexed_struct[0] + 1}"})
        projected[field_name] = items_out

    import trivae.query.evidence as evidence_pkg

    evidence_pkg._compact_model_message_fields(projected, [slot[1] for slot in slots])
    return projected, slots


def _projection_size(payload: Mapping[str, object]) -> int:
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _projected_source_ids(value: object) -> set[str]:
    source_ids: set[str] = set()
    if isinstance(value, Mapping):
        for key, nested in value.items():
            if key == "source_id" and isinstance(nested, str):
                source_ids.add(nested)
            else:
                source_ids.update(_projected_source_ids(nested))
    elif isinstance(value, (list, tuple)):
        for nested in value:
            source_ids.update(_projected_source_ids(nested))
    return source_ids


def _set_projection_metrics(
    payload: dict[str, object],
    record: ToolResultRecord,
    *,
    visible_ids: set[str],
    token_budget: int,
    truncated: bool,
    omitted_context_messages: int,
    omitted_hit_messages: int,
) -> None:
    projected_messages = sum(1 for sid in visible_ids if sid.startswith("m"))
    omitted_messages = max(0, len(record.message_items) - projected_messages)
    metrics: dict[str, object] = {
        "token_budget": token_budget,
        "estimated_tokens": (_projection_size(payload) + MODEL_TOKEN_CHAR_RATIO - 1) // MODEL_TOKEN_CHAR_RATIO,
        "truncated": truncated,
        "omitted_context_messages": omitted_context_messages,
        "omitted_hit_messages": omitted_hit_messages,
        "projected_messages": projected_messages,
        "projected_count": projected_messages,
        "omitted_messages": omitted_messages,
    }
    payload["model_projection"] = metrics
    if isinstance(meta := payload.get("meta"), dict):
        meta.update({"projected_messages": projected_messages, "projected_count": projected_messages, "omitted_messages": omitted_messages})
    while True:
        estimated = (_projection_size(payload) + MODEL_TOKEN_CHAR_RATIO - 1) // MODEL_TOKEN_CHAR_RATIO
        if metrics["estimated_tokens"] == estimated:
            break
        metrics["estimated_tokens"] = estimated


def _binary_search_min(high: int, predicate: Callable[[int], bool]) -> int:
    low = 0
    while low < high:
        mid = (low + high) // 2
        if predicate(mid):
            high = mid
        else:
            low = mid + 1
    return low


def project_tool_result_for_model(
    envelope: ToolEnvelope,
    record: ToolResultRecord,
    *,
    token_budget: int = DEFAULT_TOOL_RESULT_TOKEN_BUDGET,
    detail: DetailLevel = "full",
    seen_messages: dict[tuple[str, int], tuple[str, int, bool]] | None = None,
    reply_counts: Mapping[str, int] | None = None,
) -> dict[str, object]:
    """保留 canonical host record，同时向模型返回独立、有界且可审计的 slim projection。"""

    if not _is_int(token_budget) or token_budget <= 0:
        raise ToolResultProjectionError("tool result token budget must be positive")
    canonical = envelope.to_dict()
    canonical_data = canonical.get("data")
    working_data, slots = _project_model_data(canonical_data, record, detail=detail, seen_messages=seen_messages)
    scope_id = record.model_scope_id
    item_by_handle = {f"m{scope_id}-{i + 1}": item for i, item in enumerate(record.message_items)}
    use_transcript = (
        isinstance(canonical_data, Mapping)
        and canonical_data.get("strategy") in {"lexical", "semantic", "hybrid", "context", "structured"}
        and "buckets" not in canonical_data
    )
    reply_target_entries = tuple((slot[1], slot[1]["reply_to_source_id"]) for slot in slots if "reply_to_source_id" in slot[1])
    anchor_source_id: str | None = (
        next(
            (f"m{scope_id}-{i + 1}" for i, item in enumerate(record.message_items) if item.message.internal_message_id == envelope.data.message_id),
            None,
        )
        if isinstance(envelope.data, MessageContextResult)
        else None
    )
    if isinstance(envelope.data, MessageContextResult) and envelope.data.metadata.details.get("include_replies"):
        anchor_id = envelope.data.message_id
        anchor = next(item.message for item in record.message_items if item.message.internal_message_id == anchor_id)
        keep_handles = {f"m{scope_id}-{i + 1}" for i, item in enumerate(record.message_items) if item.message.internal_message_id == anchor_id or item.message.reply_to_source_message_id == anchor.source_message_id}
        slots.sort(key=lambda slot: slot[1]["source_id"] not in keep_handles)
    literal_ids = _semantic_literal_ids(envelope.data) if isinstance(envelope.data, SemanticRetrievalResult) else set()
    if isinstance(envelope.data, (SemanticRetrievalResult, HybridRetrievalResult)):
        primary_rank = {mid: rank for rank, mid in enumerate(envelope.data.primary_message_ids)}
        source_rank = {
            f"m{scope_id}-{i + 1}": primary_rank[item.message.internal_message_id]
            for i, item in enumerate(record.message_items)
            if item.message.internal_message_id in primary_rank
        }
        slots.sort(key=lambda slot: source_rank.get(str(slot[1]["source_id"]), len(primary_rank)))
    protected_source_ids = {f"m{scope_id}-{i + 1}" for i, item in enumerate(record.message_items) if item.message.internal_message_id in literal_ids}
    hit_handles = {slot[1]["source_id"] for slot in slots if slot[3]}
    hit_reply_parent_handles = {
        slot[1]["reply_to_source_id"]
        for slot in slots
        if slot[3] and isinstance(slot[1].get("reply_to_source_id"), str)
    }
    context_reply_targets = {id(slot[2]): slot[1]["reply_to_source_id"] for slot in slots if not slot[3] and slot[1].get("reply_to_source_id") in hit_handles}
    all_slots = tuple(slots)
    raw_meta = canonical.get("meta")
    payload: dict[str, object] = {
        "status": canonical["status"],
        "data": working_data,
        "meta": dict(raw_meta) if isinstance(raw_meta, Mapping) else raw_meta,
        "error": canonical["error"],
        "provenance": record.to_model_provenance(),
    }
    max_bytes = token_budget * MODEL_TOKEN_CHAR_RATIO
    truncated, omitted_context_messages, omitted_hit_messages = False, 0, 0

    def fits() -> bool:
        visible_ids = _projected_source_ids(working_data)
        for entry, target_handle in reply_target_entries:
            if target_handle in visible_ids:
                entry["reply_to_source_id"] = target_handle
            else:
                entry.pop("reply_to_source_id", None)
        if use_transcript and isinstance(canonical_data, Mapping):
            surviving = [
                (slot[1], item_by_handle[str(slot[1]["source_id"])])
                for slot in all_slots
                if slot[1]["source_id"] in visible_ids
            ]
            transcript = render_compact_transcript(surviving, detail=detail, reply_counts=reply_counts)
            payload["data"] = build_compact_message_data(
                canonical_data,
                transcript=transcript,
                detail=detail,
                visible_count=len(surviving),
                anchor_source_id=anchor_source_id if anchor_source_id in visible_ids else None,
            )
        else:
            payload["data"] = working_data
        payload["provenance"] = record.to_model_provenance(source_ids=visible_ids)
        payload.pop("model_projection", None)
        _set_projection_metrics(
            payload, record, visible_ids=visible_ids, token_budget=token_budget, truncated=truncated,
            omitted_context_messages=omitted_context_messages, omitted_hit_messages=omitted_hit_messages,
        )
        return _projection_size(payload) <= max_bytes

    if not fits():
        # 被 hit 指向的上游原消息排在普通邻居前面，预算裁剪时先删无关邻居再删上游原消息。
        ordinary_context = tuple(sorted(
            (slot for slot in slots if not slot[3] and id(slot[2]) not in context_reply_targets),
            key=lambda slot: slot[1]["source_id"] not in hit_reply_parent_handles,
        ))
        context_base = {id(slot[0]): (slot[0], list(slot[0])) for slot in slots}

        def apply_context_omission(count: int) -> set[int]:
            removed = {id(slot[2]) for slot in ordinary_context[len(ordinary_context) - count :]}
            for container, original in context_base.values():
                container[:] = [entry for entry in original if id(entry) not in removed]
            return removed

        def try_context(count: int) -> bool:
            nonlocal omitted_context_messages, truncated
            apply_context_omission(count)
            omitted_context_messages, truncated = count, count > 0
            return fits()

        low = _binary_search_min(len(ordinary_context), try_context)
        removed = apply_context_omission(low)
        omitted_context_messages, truncated = low, low > 0
        slots = [slot for slot in slots if id(slot[2]) not in removed]

    if not fits():
        maxima = (96, 64, 32) if detail == "index" else (512, 384, 256, 192, 128, 96, 64, 32)
        for maximum in maxima:
            for _c, entry, _r, _h, full_content, canonical_truncated, _dk in slots:
                if "content" in entry and entry["source_id"] not in protected_source_ids:
                    _set_model_message_content(entry, full_content, maximum, canonical_truncated)
            truncated = True
            if fits():
                break
        else:
            hit_slots = tuple(slot for slot in slots if slot[3])
            if not hit_slots:
                raise ToolResultProjectionError("canonical tool result cannot fit the independent model token budget")
            base_contents = {id(slot[0]): (slot[0], list(slot[0])) for slot in slots}
            context_omitted_before_hits = omitted_context_messages

            def apply_hit_omission(count: int) -> int:
                omitted = {id(slot[2]) for slot in hit_slots[len(hit_slots) - count :]}
                retained = {slot[1]["source_id"] for slot in hit_slots[: len(hit_slots) - count]}
                removed_replies = {eid for eid, target in context_reply_targets.items() if target not in retained}
                omitted.update(removed_replies)
                for container, original in base_contents.values():
                    container[:] = [entry for entry in original if id(entry) not in omitted]
                return len(removed_replies)

            def try_hits(count: int) -> bool:
                nonlocal omitted_context_messages, omitted_hit_messages, truncated
                omitted_context_messages = context_omitted_before_hits + apply_hit_omission(count)
                omitted_hit_messages, truncated = count, True
                return fits()

            low = _binary_search_min(len(hit_slots), try_hits)
            omitted_context_messages = context_omitted_before_hits + apply_hit_omission(low)
            omitted_hit_messages, truncated = low, True
            if not fits():
                raise ToolResultProjectionError("canonical tool result cannot fit the independent model token budget")

    if _projection_size(payload) > max_bytes:
        raise ToolResultProjectionError("model tool result projection exceeds its token budget")
    if seen_messages is not None:
        final_visible = _projected_source_ids(working_data)
        is_full_view = detail == "full"
        for _c, entry, _r, _h, _fc, _ct, dedup_key in slots:
            sid = entry.get("source_id")
            content_val = entry.get("content")
            if isinstance(sid, str) and sid in final_visible and isinstance(content_val, str):
                end_v, off_v = entry.get("content_end"), entry.get("content_offset")
                shown_chars = end_v - off_v if isinstance(end_v, int) and isinstance(off_v, int) else len(content_val)
                prev = seen_messages.get(dedup_key)
                if prev is None or (is_full_view and not prev[2]) or (is_full_view == prev[2] and shown_chars > prev[1]):
                    seen_messages[dedup_key] = (sid, shown_chars, is_full_view)
    return payload
