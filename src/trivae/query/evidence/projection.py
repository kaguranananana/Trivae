from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict

from trivae.capabilities.contracts import ToolEnvelope, format_timestamp_beijing
from trivae.config.limits import DEFAULT_TOOL_RESULT_TOKEN_BUDGET, MAX_MESSAGE_CONTENT_PAGE_CHARS
from trivae.query.evidence.discussion import add_resource_index, discussion_selection
from trivae.query.evidence.projection_metrics import _projected_source_ids, _set_projection_metrics
from trivae.query.evidence.tool_records import (
    ReplyKey,
    ToolResultRecord,
    _semantic_literal_ids,
    reply_key,
)
from trivae.query.evidence.transcript import (
    INDEX_PREVIEW_CHARS,
    SMALL_INDEX_EXPAND_THRESHOLD,
    TOP_INDEX_EXPAND_COUNT,
    TOP_INDEX_PREVIEW_CHARS,
    DetailLevel,
    SeenMessage,
    SeenMessages,
    TranscriptLine,
    build_compact_message_data,
    render_compact_transcript,
)
from trivae.query.evidence.types import (
    MAX_MODEL_MESSAGE_CHARS,
    MODEL_TOKEN_CHAR_RATIO,
    ToolResultProjectionError,
    _is_int,
)
from trivae.query.evidence.web_evidence import structured_handle_prefix
from trivae.retrieval.context import MessageContextResult
from trivae.retrieval.hybrid import HybridRetrievalResult
from trivae.retrieval.semantic.contracts import SemanticRetrievalResult
from trivae.retrieval.structured import RetrievalResult, StructuredMessageResult, message_sort_key

_MessageResult = RetrievalResult | HybridRetrievalResult | SemanticRetrievalResult | StructuredMessageResult | MessageContextResult
_STRUCTURED_LIST_FIELDS = (
    ("candidates", "candidate"),
    ("tables", "table"),
    ("rows", "SQL row"),
    ("web_results", "web search hit"),
    ("web_page", "web page"),
    ("analysis", "python analysis"),
)
_TRUNCATABLE_STRUCTURED_TEXT_FIELDS = (
    ("web_page", "text"),
    ("analysis", "stdout"),
)


def _structured_projection(envelope: ToolEnvelope, record: ToolResultRecord, budget: int) -> dict[str, object]:
    payload = envelope.to_dict()
    data = payload["data"]
    struct_prefix = structured_handle_prefix(record.tool_name)
    if isinstance(data, dict):
        handles = {
            (item.locator_kind, item.locator): f"{struct_prefix}{record.model_scope_id}-{i}"
            for i, item in enumerate(record.structured_items, 1)
        }
        for field, label in _STRUCTURED_LIST_FIELDS:
            if not isinstance(rows := data.get(field), list):
                continue
            for i, row in enumerate(rows):
                if not isinstance(row, Mapping):
                    raise ToolResultProjectionError(f"canonical {label} {i} is not an object")
                handle = handles.get(("row", f"{field}[{i}]"))
                if handle is None:
                    raise ToolResultProjectionError("structured projection is missing from the canonical tool record")
                rows[i] = {**row, "source_id": handle}
    payload["provenance"] = record.to_model_provenance(source_ids=_projected_source_ids(data))
    max_chars = budget * MODEL_TOKEN_CHAR_RATIO
    truncated = False
    if isinstance(data, dict):
        for list_field, text_field in _TRUNCATABLE_STRUCTURED_TEXT_FIELDS:
            entries = data.get(list_field)
            if not (isinstance(entries, list) and entries and isinstance(entries[0], dict)):
                continue
            raw_text = entries[0].get(text_field)
            if not isinstance(raw_text, str):
                continue
            probe = _set_projection_metrics(
                payload, record, projected_messages=0, token_budget=budget, truncated=False,
                omitted_context_messages=0, omitted_hit_messages=0,
            )
            if probe > max_chars:
                if list_field == "analysis" and "stderr" in entries[0]:
                    entries[0] = {k: v for k, v in entries[0].items() if k != "stderr"}
                    truncated = True
                    probe = _set_projection_metrics(
                        payload, record, projected_messages=0, token_budget=budget, truncated=True,
                        omitted_context_messages=0, omitted_hit_messages=0,
                    )
            if probe > max_chars:
                suffix = "…(预算截断)"
                lo, hi, best = 0, len(raw_text), 0
                while lo <= hi:
                    mid = (lo + hi) // 2
                    entries[0] = {**entries[0], text_field: raw_text[:mid] + suffix}
                    candidate_size = _set_projection_metrics(
                        payload, record, projected_messages=0, token_budget=budget, truncated=True,
                        omitted_context_messages=0, omitted_hit_messages=0,
                    )
                    if candidate_size <= max_chars:
                        best = mid
                        lo = mid + 1
                    else:
                        hi = mid - 1
                entries[0] = {**entries[0], text_field: raw_text[:best] + suffix}
                truncated = True
            break
    size = _set_projection_metrics(
        payload, record, projected_messages=0, token_budget=budget, truncated=truncated,
        omitted_context_messages=0, omitted_hit_messages=0,
    )
    if size > max_chars:
        raise ToolResultProjectionError("canonical tool result cannot fit the independent model token budget")
    return payload


def _message_header(data: _MessageResult, detail: DetailLevel) -> dict[str, object]:
    facts: dict[str, object] = {
        "strategy": data.strategy, "coverage": data.coverage.to_dict(),
        "partial": data.partial, "truncated": data.truncated,
        "metadata": {"details": data.metadata.details},
    }
    if isinstance(data, MessageContextResult):
        facts["returned_messages"] = len(data.messages)
    else:
        facts["query"] = data.query.to_dict()
        facts["total_hits"] = data.total_hits
        if isinstance(data, StructuredMessageResult):
            facts["returned_count"] = data.returned_count
        else:
            facts["returned_messages"] = data.returned_messages
    return build_compact_message_data(facts, transcript="", detail=detail, visible_count=0)


def _message_lines(
    data: _MessageResult, record: ToolResultRecord, *, detail: DetailLevel, seen: SeenMessages | None,
    reply_counts: Mapping[str, int] | None, expand: set[str], hidden: set[str],
) -> tuple[list[TranscriptLine], str | None]:
    messages = data.messages if isinstance(data, (MessageContextResult, StructuredMessageResult)) else data.expanded_messages
    expected = {message.internal_message_id for message in messages}
    if isinstance(data, (RetrievalResult, HybridRetrievalResult)):
        expected.update(hit.message.internal_message_id for hit in data.hits)
    if len(expected) != len(record.message_items) or any(
        item.message.internal_message_id not in expected for item in record.message_items
    ):
        raise ToolResultProjectionError("message identities do not match the canonical tool record")

    targets: dict[ReplyKey, str | None] = {}
    for handle, item in record.model_messages():
        msg = item.message
        if msg.source_message_id is not None:
            key = reply_key(msg, msg.source_message_id)
            targets[key] = None if key in targets else handle

    lines = []
    anchor = None
    top = 0
    if isinstance(data, (RetrievalResult, HybridRetrievalResult)):
        top = len(data.hits) if len(data.hits) <= SMALL_INDEX_EXPAND_THRESHOLD else TOP_INDEX_EXPAND_COUNT
    for i, (handle, item) in enumerate(record.model_messages()):
        msg = item.message
        mid = msg.internal_message_id
        if mid in hidden:
            continue
        is_anchor = isinstance(data, MessageContextResult) and data.message_id == mid
        if is_anchor:
            anchor = handle
            maximum = MAX_MESSAGE_CONTENT_PAGE_CHARS
        elif detail == "index":
            maximum = TOP_INDEX_PREVIEW_CHARS if i < top and item.is_hit else INDEX_PREVIEW_CHARS
        else:
            maximum = MAX_MODEL_MESSAGE_CHARS
        parent = msg.reply_to_source_message_id
        previous = seen.get((mid, item.content_offset)) if seen and not is_anchor else None
        if previous and mid in expand and previous.shown < len(msg.normalized_content):
            previous = None
        lines.append(TranscriptLine.create(
            handle, item, targets.get(reply_key(msg, parent)) if parent is not None else None,
            detail=detail, maximum=maximum, previous=previous, replies=reply_counts.get(mid, 0) if reply_counts else 0,
        ))

    if isinstance(data, MessageContextResult) and data.metadata.details.get("include_replies"):
        source = next(line.item.message.source_message_id for line in lines if line.handle == anchor)
        lines.sort(key=lambda line: line.handle != anchor and line.item.message.reply_to_source_message_id != source)
    if isinstance(data, (SemanticRetrievalResult, HybridRetrievalResult)):
        rank = {mid: i for i, mid in enumerate(data.primary_message_ids)}
        lines.sort(key=lambda line: rank.get(line.key[0], len(rank)))
    return lines, anchor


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
    seen_messages: SeenMessages | None = None,
    reply_counts: Mapping[str, int] | None = None,
    projected_message_handles: set[str] | None = None,
    full_message_handles: set[str] | None = None,
) -> dict[str, object]:
    if not _is_int(token_budget) or token_budget <= 0:
        raise ToolResultProjectionError("tool result token budget must be positive")
    data = envelope.data
    if not isinstance(data, _MessageResult):
        return _structured_projection(envelope, record, token_budget)

    expand, hidden = discussion_selection(record, index=detail == "index")
    lines, anchor = _message_lines(
        data, record, detail=detail, seen=seen_messages, reply_counts=reply_counts, expand=expand, hidden=hidden,
    )
    ordered = sorted(lines, key=lambda line: (
        line.item.message.session_id, message_sort_key(line.item.message), line.item.content_offset, line.handle,
    ))
    header = _message_header(data, detail)
    if hidden:
        header["filtered_neighbors"] = len(hidden)
    meta = {k: v for k, v in envelope.meta.items() if k not in header or header[k] != v}
    if isinstance(data, MessageContextResult) and data.message_id.startswith("wechat:"):
        # The transcript already exposes anchor_source_id. The canonical key
        # would also disclose the original group and platform message IDs.
        meta.pop("message_id", None)
    if meta.get("resolved_time_range") is not None and meta["resolved_time_range"] == data.metadata.details.get("resolved_time_range"):
        meta.pop("resolved_time_range")
    payload: dict[str, object] = {
        "status": envelope.status, "meta": meta, "error": asdict(envelope.error) if envelope.error else None,
        "provenance": record.to_model_provenance(),
    }
    max_bytes = token_budget * MODEL_TOKEN_CHAR_RATIO
    discussion = record.query_scope_snapshot.get("discussion")
    resource_bytes: int | None = None
    size = 0
    visible: dict[str, TranscriptLine] = {}
    truncated = bool(hidden)
    omitted_context, omitted_hits = len(hidden), 0

    def fits() -> bool:
        nonlocal size, visible
        visible = {line.handle: line for line in lines}
        compact = dict(header)
        compact["shown_messages"] = len(visible)
        if seen_messages:
            reused = sum(
                1 for line in visible.values()
                if (prev := seen_messages.get(line.key)) is not None and prev.matches(line.item)
            )
            if reused:
                compact["new_messages"] = len(visible) - reused
                compact["reused_messages"] = reused
        if anchor in visible:
            compact["anchor_source_id"] = anchor
        if isinstance(data, StructuredMessageResult) and visible and (data.partial or truncated):
            timestamps = [line.item.message.timestamp for line in visible.values()]
            compact["shown_time_span"] = (
                f"[{format_timestamp_beijing(min(timestamps))}, {format_timestamp_beijing(max(timestamps))}] (北京时间)"
            )
        compact["transcript"] = render_compact_transcript(ordered, visible)
        if resource_bytes is not None:
            add_resource_index(compact, lines, resource_bytes)
        payload["data"] = compact
        size = _set_projection_metrics(
            payload, record, projected_messages=len(visible), token_budget=token_budget, truncated=truncated,
            omitted_context_messages=omitted_context, omitted_hit_messages=omitted_hits,
        )
        return size <= max_bytes

    protected = _semantic_literal_ids(data) if isinstance(data, SemanticRetrievalResult) else set()

    def fit_previews() -> bool:
        nonlocal truncated
        maxima = (96, 64, 32) if detail == "index" else (512, 384, 256, 192, 128, 96, 64, 32)
        for maximum in maxima:
            for line in ordered:
                if line.key[0] not in protected:
                    line.preview(maximum)
            truncated = True
            if fits():
                return True
        return False

    priority = data.metadata.context_priority if isinstance(data, (RetrievalResult, HybridRetrievalResult)) else ()
    rank = {mid: i for i, mid in enumerate(priority)}
    hits = {line.handle for line in lines if line.item.is_hit}
    parents = {line.parent for line in lines if line.item.is_hit and line.parent}

    def trim_context(*, linked: bool) -> bool:
        candidates = sorted(
            (line for line in lines if not line.item.is_hit and linked == (
                line.handle in parents or line.parent in hits
            )),
            key=lambda line: (
                line.handle not in parents, not (discussion and line.item.urls), rank.get(line.key[0], len(rank)),
            ),
        )
        if not candidates:
            return False
        original = lines.copy()
        already_omitted = omitted_context

        def try_context(count: int) -> bool:
            nonlocal omitted_context, truncated
            removed = {line.handle for line in candidates[len(candidates) - count:]}
            lines[:] = [line for line in original if line.handle not in removed]
            omitted_context, truncated = already_omitted + count, True
            return fits()

        if not linked and detail == "index" and not try_context(len(candidates)):
            fit_previews()
        return try_context(_binary_search_min(len(candidates), try_context))

    if not (fits() or trim_context(linked=False) or fit_previews() or trim_context(linked=True)):
        original = lines.copy()

        def try_hits(count: int) -> bool:
            nonlocal omitted_hits
            lines[:] = original[:len(original) - count]
            omitted_hits = count
            return fits()

        if not original or not try_hits(_binary_search_min(len(original), try_hits)):
            raise ToolResultProjectionError("canonical tool result cannot fit the independent model token budget")

    if any(line.item.urls for line in lines) and not isinstance(data, MessageContextResult):
        resource_bytes = max(0, min(max_bytes // 8, max_bytes - size - 64))
        if not fits():
            resource_bytes = None
            fits()

    if discussion and not omitted_hits:
        expandable = [
            (line, line.shown + 1) for line in lines
            if not line.same_as and line.key[0] in expand and line.shown < len(line.item.message.normalized_content)
        ]
        if expandable:
            for maximum in (MAX_MESSAGE_CONTENT_PAGE_CHARS, 2000, 1000, 600, 260, 0):
                for line, minimum in expandable:
                    line.preview(max(minimum, maximum))
                if fits():
                    break
            short = [(line, minimum) for line, minimum in expandable if line.shown < len(line.item.message.normalized_content)]
            if short:
                def try_shortened(count: int) -> bool:
                    for i, (line, minimum) in enumerate(short):
                        line.preview(MAX_MESSAGE_CONTENT_PAGE_CHARS if i < len(short) - count else max(minimum, maximum))
                    return fits()

                try_shortened(_binary_search_min(len(short), try_shortened))

    if projected_message_handles is not None:
        projected_message_handles.update(visible)
    if full_message_handles is not None:
        full_message_handles.update(
            handle for handle, line in visible.items()
            if not line.same_as and not line.item.content_truncated and not line.item.content_offset
            and line.shown == len(line.item.message.normalized_content)
            and line.item.content_total_chars in (None, line.shown)
        )
    if seen_messages is not None:
        full = detail == "full"
        for line in lines:
            if line.same_as:
                continue
            prev = seen_messages.get(line.key)
            if (prev is None or not prev.matches(line.item) or (full and not prev.full)
                    or (full == prev.full and line.shown > prev.shown)):
                seen_messages[line.key] = SeenMessage(line.handle, line.shown, full, line.item)
    return payload
