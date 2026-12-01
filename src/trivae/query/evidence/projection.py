"""面向模型的预算受限 Tool Result 投影与压缩。"""

from __future__ import annotations

import json
from typing import Any, Mapping

from trivae.capabilities.contracts import ToolEnvelope, format_timestamp_utc
from trivae.config.limits import (
    DEFAULT_TOOL_RESULT_TOKEN_BUDGET,
    MAX_MESSAGE_CONTENT_PAGE_CHARS,
)
from trivae.query.evidence.tool_records import (
    ToolMessageItem,
    ToolResultRecord,
    _semantic_literal_ids,
)
from trivae.query.evidence.types import (
    MAX_MODEL_MESSAGE_CHARS,
    MODEL_MESSAGE_DEFAULTS,
    MODEL_TOKEN_CHAR_RATIO,
    ToolResultProjectionError,
)
from trivae.retrieval.context import MessageContextResult
from trivae.retrieval.semantic.contracts import SemanticRetrievalResult
from trivae.retrieval.structured import MessageProjection


def _model_content(content: str, maximum: int = MAX_MODEL_MESSAGE_CHARS) -> tuple[str, bool]:
    """把 canonical bounded excerpt再投影为 model budget 内的内容。"""

    if len(content) <= maximum:
        return content, False
    return content[: maximum - 1] + "…", True


def _set_model_message_content(
    entry: dict[str, object], full_content: str, maximum: int, canonical_truncated: bool,
) -> None:
    """按实际送达字符更新续读位置；预算进一步压缩正文时也不能跳过未读内容。"""
    content, shortened = _model_content(full_content, maximum)
    entry["content"] = content
    if shortened and "content_total_chars" not in entry:
        # 原本短消息也可能因本次预算被缩短，此时同样公开续读位置。
        entry["content_offset"] = 0
        entry["content_total_chars"] = len(full_content)
    offset = entry.get("content_offset", 0)
    entry["content_truncated"] = canonical_truncated or shortened or offset != 0
    if "content_total_chars" in entry:
        assert isinstance(offset, int)
        total_chars = entry["content_total_chars"]
        assert isinstance(total_chars, int)
        # 模型预览末尾的省略号不是原文字符，不计入下一页偏移。
        end = offset + len(content) - int(shortened)
        entry["content_end"] = end
        entry["next_content_offset"] = end if end < total_chars else None


def _reply_identity(message: MessageProjection, source_message_id: str) -> tuple[str, str | None, str | None, str]:
    """平台回复 ID 只能在同会话、同一个直接转发容器内关联。"""

    forward = message.forward
    return (
        message.session_id,
        None if forward is None else forward.parent_message_id,
        None if forward is None else forward.container_path,
        source_message_id,
    )


def _model_message_projection(
    record: ToolResultRecord,
    item: ToolMessageItem,
    source_id: str,
    reply_handles: Mapping[tuple[str, str | None, str | None, str], str | None],
    *,
    maximum_chars: int = MAX_MODEL_MESSAGE_CHARS,
    include_content_range: bool = False,
) -> tuple[dict[str, object], tuple[dict[str, object], bool, str, bool]]:
    """生成正文与必要转发来源 projection，并返回 budget trimming slot。"""

    message = item.message
    entry: dict[str, object] = {
        "source_id": source_id,
        "timestamp": message.timestamp,
        # 模型可直接读取 Host 派生的 UTC 日期；canonical 毫秒时间仍保留供契约校验。
        "timestamp_utc": format_timestamp_utc(message.timestamp),
        "author": message.sender_name or message.sender_user_id,
        "session": message.session_display or message.session_id,
        "message_type": message.message_type,
        "urls": item.urls,
        "hit": item.is_hit,
    }
    # 短普通消息不搬运额外元数据；长消息预览和显式正文页公开准确长度及续读位置。
    if include_content_range or item.content_truncated or len(message.normalized_content) > maximum_chars:
        entry["content_offset"] = item.content_offset
        entry["content_total_chars"] = (
            item.content_total_chars if item.content_total_chars is not None else len(message.normalized_content)
        )
    _set_model_message_content(entry, message.normalized_content, maximum_chars, item.content_truncated)
    # 只给真实回复增加关系字段，避免给所有普通命中重复搬运平台 ID、挤占调查预算。
    if message.reply_to_source_message_id is not None:
        entry["reply_to_source_message_id"] = message.reply_to_source_message_id
        target_handle = reply_handles.get(_reply_identity(message, message.reply_to_source_message_id))
        if target_handle is not None:
            # 目标在本结果内且能唯一定位时，直接关联模型已经认识的 source handle。
            entry["reply_to_source_id"] = target_handle
    if message.forward is not None:
        # 使用同一个 canonical provenance，模型无需从预览或相邻消息猜测父消息与作者。
        entry["forward"] = message.forward.to_dict()
        # 时间范围按当前群转发时间过滤，原始发送时间单独给出可直接引用的 UTC 文本。
        entry["timestamp_semantics"] = "forwarded_at"
        entry["original_timestamp_utc"] = (
            None
            if message.forward.original_timestamp is None
            else format_timestamp_utc(message.forward.original_timestamp)
        )
        entry["source_message_id"] = message.source_message_id
        entry["sender_platform_id"] = message.sender_platform_id
        entry["sender_uin"] = message.sender_uin
    if message.unexpanded_forward_paths:
        # 只说明该位置没有导出正文；预览不能证明缺失子消息的具体内容。
        entry["unexpanded_forward_paths"] = list(message.unexpanded_forward_paths)
        entry["forward_content_limitation"] = "Exported forward messages are empty; previews are not full message content."
    # slot 只存在 Host 内存中，full_content 不会随 model payload 返回。
    return entry, (entry, item.is_hit, message.normalized_content, item.content_truncated)


def _compact_model_message_fields(projected: dict[str, Any], entries: list[dict[str, object]]) -> None:
    """无损编码消息默认字段，排序实现细节继续由Host保留。"""
    if entries:
        # 声明省略字段的唯一含义；非默认值（链接、非文本、已截断）仍逐条保留。
        projected["message_defaults"] = dict(MODEL_MESSAGE_DEFAULTS)
        for entry in entries:
            for key, default in MODEL_MESSAGE_DEFAULTS.items():
                if entry.get(key) == default:
                    entry.pop(key)
    if projected.get("strategy") == "lexical":
        # 检索顺序和每条命中身份不变；模型不用根据BM25分数推断事实或质量。
        for hit in projected.get("hits", []):
            for key in ("matched_terms", "score", "score_type"):
                hit.pop(key)
    if projected.get("strategy") == "context":
        metadata = projected.get("metadata")
        if isinstance(metadata, dict) and isinstance(metadata.get("details"), dict):
            # Canonical抓取页与模型实际投影可能因预算不同；只让逐消息范围指导模型续读。
            metadata["details"].pop("content_page", None)


def _project_model_data(
    data: object,
    record: ToolResultRecord,
) -> tuple[object, list[tuple[list[dict[str, object]], dict[str, object], dict[str, object], bool, str, bool]]]:
    """把 canonical envelope data 转成 slim model data，同时保留 Host trimming 索引。"""

    if not isinstance(data, Mapping):
        return data, []
    projected = dict(data)
    # 先建立 canonical identity 索引；大 lexical 结果不应因逐项线性查找退化为 O(n²)。
    message_items_by_internal_id = {
        item.message.internal_message_id: (index, item)
        for index, item in enumerate(record.message_items)
    }
    reply_handles: dict[tuple[str, str | None, str | None, str], str | None] = {}
    for index, item in enumerate(record.message_items):
        if item.message.source_message_id is not None:
            key = _reply_identity(item.message, item.message.source_message_id)
            # 转发导出允许重复平台 ID；有歧义时只保留原始关系，不指认任意一个 occurrence。
            reply_handles[key] = None if key in reply_handles else f"m{record.model_scope_id}-{index + 1}"
    structured_items_by_locator = {
        (item.locator_kind, item.locator): (index, item)
        for index, item in enumerate(record.structured_items)
    }
    slots: list[
        tuple[list[dict[str, object]], dict[str, object], dict[str, object], bool, str, bool]
    ] = []

    if projected.get("strategy") == "semantic":
        # chunk/parent/index identity 是 Host provenance，不是模型回答语义；只保留排序和质量摘要。
        raw_hits = projected.get("hits")
        if isinstance(raw_hits, list):
            projected["hits"] = [
                {
                    "score": hit.get("score"),
                    "score_type": hit.get("score_type"),
                    "dense_rank": hit.get("dense_rank"),
                }
                for hit in raw_hits
                if isinstance(hit, Mapping)
            ]
        raw_metadata = projected.get("metadata")
        if isinstance(raw_metadata, Mapping):
            metadata = dict(raw_metadata)
            raw_details = metadata.get("details")
            if isinstance(raw_details, Mapping):
                visible_detail_names = {
                    "index_status",
                    "canonical_message_count",
                    "indexed_message_count",
                    "indexed_chunk_count",
                    "dense_candidate_pool",
                    "dense_candidates_returned",
                    "accepted_candidates",
                    "ranking_strategy",
                    "literal_candidate_count",
                    "candidate_scores",
                    "score_type",
                    "context_before",
                    "context_after",
                    "expanded_candidate_messages",
                    "reply_source_hits",
                    "expanded_reply_messages",
                    "known_gaps",
                    "unexpanded_forward_node_count",
                    "unexpanded_forward_nodes",
                }
                metadata["details"] = {
                    name: value for name, value in raw_details.items() if name in visible_detail_names
                }
            projected["metadata"] = metadata

    raw_hits = projected.get("hits")
    hit_message_ids: set[str] = set()
    if isinstance(raw_hits, list):
        projected_hits: list[dict[str, object]] = []
        for index, raw_hit in enumerate(raw_hits):
            if not isinstance(raw_hit, Mapping):
                raise ToolResultProjectionError(f"canonical hit {index} is not an object")
            hit = dict(raw_hit)
            raw_message = hit.get("message")
            if isinstance(raw_message, Mapping):
                internal_id = raw_message.get("internal_message_id")
                if not isinstance(internal_id, str) or not internal_id:
                    raise ToolResultProjectionError(f"canonical hit {index} has no message identity")
                indexed_item = message_items_by_internal_id.get(internal_id)
                if indexed_item is None:
                    raise ToolResultProjectionError("message projection is missing from the canonical tool record")
                message_index, item = indexed_item
                entry, slot = _model_message_projection(
                    record,
                    item,
                    f"m{record.model_scope_id}-{message_index + 1}",
                    reply_handles,
                )
                hit["message"] = entry
                hit_message_ids.add(internal_id)
                projected_hits.append(hit)
                # hit 的可编辑 message entry 与可移除的 hit wrapper 是两个不同字典。
                slots.append((projected_hits, entry, hit, *slot[1:]))
            else:
                # semantic hit 是 range candidate，没有 message body；canonical range metadata 仍可审计。
                projected_hits.append(hit)
        projected["hits"] = projected_hits

    def project_message_list(name: str, *, skip_hit_messages: bool = False) -> None:
        """转换指定列表，并让 lexical hit 不在 expanded context 中重复搬运正文。"""

        raw_messages = projected.get(name)
        if not isinstance(raw_messages, list):
            return
        projected_messages: list[dict[str, object]] = []
        indexed_messages: list[tuple[int, ToolMessageItem]] = []
        for index, raw_message in enumerate(raw_messages):
            if not isinstance(raw_message, Mapping):
                raise ToolResultProjectionError(f"canonical {name}[{index}] is not an object")
            internal_id = raw_message.get("internal_message_id")
            if not isinstance(internal_id, str) or not internal_id:
                raise ToolResultProjectionError(f"canonical {name}[{index}] has no message identity")
            if skip_hit_messages and internal_id in hit_message_ids:
                continue
            indexed_item = message_items_by_internal_id.get(internal_id)
            if indexed_item is None:
                raise ToolResultProjectionError("message projection is missing from the canonical tool record")
            indexed_messages.append(indexed_item)
        if name == "expanded_messages" and projected.get("strategy") == "semantic":
            # Host record 已保留真实命中优先序；模型正文与 trimming slots 必须使用同一顺序。
            indexed_messages.sort(key=lambda indexed: indexed[0])
        for message_index, item in indexed_messages:
            # 显式读取的锚点按正文页送达；引用卡片的1000字边界不再截断阅读内容。
            is_context_anchor = projected.get("strategy") == "context" and (
                item.message.internal_message_id == projected.get("message_id")
            )
            entry, slot = _model_message_projection(
                record,
                item,
                f"m{record.model_scope_id}-{message_index + 1}",
                reply_handles,
                # 普通邻居沿用600字；点名原文按单页边界读取，继续受本轮Token预算控制。
                maximum_chars=MAX_MESSAGE_CONTENT_PAGE_CHARS if is_context_anchor else MAX_MODEL_MESSAGE_CHARS,
                include_content_range=is_context_anchor,
            )
            projected_messages.append(entry)
            slots.append((projected_messages, entry, entry, *slot[1:]))
        projected[name] = projected_messages

    if "expanded_messages" in projected:
        project_message_list("expanded_messages", skip_hit_messages=bool(hit_message_ids))
    if "messages" in projected:
        project_message_list("messages")

    raw_candidates = projected.get("candidates")
    if isinstance(raw_candidates, list):
        projected_candidates: list[dict[str, object]] = []
        for index, raw_candidate in enumerate(raw_candidates):
            if not isinstance(raw_candidate, Mapping):
                raise ToolResultProjectionError(f"candidate {index} is not an object")
            candidate = dict(raw_candidate)
            structured_indexed_item = structured_items_by_locator.get(("row", f"candidates[{index}]"))
            if structured_indexed_item is None:
                raise ToolResultProjectionError("structured projection is missing from the canonical tool record")
            structured_index, _structured_item = structured_indexed_item
            candidate["source_id"] = f"s{record.model_scope_id}-{structured_index + 1}"
            projected_candidates.append(candidate)
        projected["candidates"] = projected_candidates

    raw_tables = projected.get("tables")
    if isinstance(raw_tables, list):
        projected_tables: list[dict[str, object]] = []
        for index, raw_table in enumerate(raw_tables):
            if not isinstance(raw_table, Mapping):
                raise ToolResultProjectionError(f"table {index} is not an object")
            table = dict(raw_table)
            structured_indexed_item = structured_items_by_locator.get(("row", f"tables[{index}]"))
            if structured_indexed_item is None:
                raise ToolResultProjectionError("structured projection is missing from the canonical tool record")
            structured_index, _structured_item = structured_indexed_item
            table["source_id"] = f"s{record.model_scope_id}-{structured_index + 1}"
            projected_tables.append(table)
        projected["tables"] = projected_tables

    raw_rows = projected.get("rows")
    if isinstance(raw_rows, list):
        projected_rows: list[dict[str, object]] = []
        for index, raw_row in enumerate(raw_rows):
            if not isinstance(raw_row, Mapping):
                raise ToolResultProjectionError(f"SQL row {index} is not an object")
            row = dict(raw_row)
            structured_indexed_item = structured_items_by_locator.get(("row", f"rows[{index}]"))
            if structured_indexed_item is None:
                raise ToolResultProjectionError("structured projection is missing from the canonical tool record")
            structured_index, _structured_item = structured_indexed_item
            row["source_id"] = f"s{record.model_scope_id}-{structured_index + 1}"
            projected_rows.append(row)
        projected["rows"] = projected_rows

    # 预算裁剪之前先去掉可还原的重复字段，不以删正文或观点来为后续调查腾空间。
    import trivae.query.evidence as evidence_pkg

    evidence_pkg._compact_model_message_fields(projected, [slot[1] for slot in slots])
    return projected, slots


def _projection_size(payload: Mapping[str, object]) -> int:
    """以 UTF-8 byte 数估算 transport size；不把估算值冒充 provider token usage。"""

    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _projected_source_ids(value: object) -> set[str]:
    """收集当前 model data 中真正可见的 source handle，过滤被省略的 context locator。"""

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
    token_budget: int,
    truncated: bool,
    omitted_context_messages: int,
    omitted_hit_messages: int,
) -> None:
    """写入公开 projection 预算事实，避免 Host 侧 trim 变成 hidden truncation。"""

    visible_source_ids = _projected_source_ids(payload.get("data"))
    projected_messages = sum(
        1 for source_id in visible_source_ids if source_id.startswith("m")
    )
    omitted_messages = max(0, len(record.message_items) - projected_messages)
    payload["model_projection"] = {
        "token_budget": token_budget,
        "estimated_tokens": (_projection_size(payload) + MODEL_TOKEN_CHAR_RATIO - 1) // MODEL_TOKEN_CHAR_RATIO,
        "truncated": truncated,
        "omitted_context_messages": omitted_context_messages,
        "omitted_hit_messages": omitted_hit_messages,
        "projected_messages": projected_messages,
        "projected_count": projected_messages,
        "omitted_messages": omitted_messages,
    }
    # meta 属于当前 projection 的公开摘要；canonical ToolEnvelope 本身仍保留 retrieved/total。
    meta = payload.get("meta")
    if isinstance(meta, dict):
        meta["projected_messages"] = projected_messages
        meta["projected_count"] = projected_messages
        meta["omitted_messages"] = omitted_messages
    # 估算必须包含 metrics 和新增 meta 自身，旧实现遗漏了这部分 transport 开销。
    metrics = payload["model_projection"]
    assert isinstance(metrics, dict)
    while True:
        # 数字位数可能使序列化长度变化，收敛到完整 payload 的精确 byte/ratio 估算。
        estimated = (_projection_size(payload) + MODEL_TOKEN_CHAR_RATIO - 1) // MODEL_TOKEN_CHAR_RATIO
        if metrics["estimated_tokens"] == estimated:
            break
        metrics["estimated_tokens"] = estimated


def project_tool_result_for_model(
    envelope: ToolEnvelope,
    record: ToolResultRecord,
    *,
    token_budget: int = DEFAULT_TOOL_RESULT_TOKEN_BUDGET,
) -> dict[str, object]:
    """保留 canonical host record，同时向模型返回独立、有界且可审计的 slim projection。"""

    if isinstance(token_budget, bool) or not isinstance(token_budget, int) or token_budget <= 0:
        raise ToolResultProjectionError("tool result token budget must be positive")
    canonical_payload = envelope.to_dict()
    projected_data, slots = _project_model_data(canonical_payload.get("data"), record)
    # 预算二分会反复删减或恢复消息；独立保存原始关联，避免产生指向已省略来源的 handle。
    reply_target_entries = tuple(
        (slot[1], slot[1]["reply_to_source_id"])
        for slot in slots if "reply_to_source_id" in slot[1]
    )
    if isinstance(envelope.data, MessageContextResult) and envelope.data.metadata.details.get("include_replies"):
        # 只改变预算省略优先级：先保留 anchor 和显式请求的回复，再保留普通邻居。
        # canonical 返回顺序、来源 handle 与 hit/context 语义均保持原值。
        anchor_id = envelope.data.message_id
        anchor = next(item.message for item in record.message_items if item.message.internal_message_id == anchor_id)
        reply_handles = {
            f"m{record.model_scope_id}-{index + 1}"
            for index, item in enumerate(record.message_items)
            if item.message.internal_message_id == anchor_id
            or item.message.reply_to_source_message_id == anchor.source_message_id
        }
        slots.sort(key=lambda slot: slot[1]["source_id"] not in reply_handles)
    literal_ids = _semantic_literal_ids(envelope.data) if isinstance(envelope.data, SemanticRetrievalResult) else set()
    if isinstance(envelope.data, SemanticRetrievalResult):
        # 上游已按字面证据/检索排名保留核心；预算裁剪继续此优先序，展示仍沿 canonical 顺序。
        primary_rank = {message_id: rank for rank, message_id in enumerate(envelope.data.primary_message_ids)}
        source_rank = {
            f"m{record.model_scope_id}-{index + 1}": primary_rank[item.message.internal_message_id]
            for index, item in enumerate(record.message_items)
            if item.message.internal_message_id in primary_rank
        }
        slots.sort(key=lambda slot: source_rank.get(str(slot[1]["source_id"]), len(primary_rank)))
    # 已核验命中保留最初的有界原文；否则先缩到 32 字再省略其他来源会丢掉正文中段的查询词。
    protected_source_ids = {
        f"m{record.model_scope_id}-{index + 1}"
        for index, item in enumerate(record.message_items)
        if item.message.internal_message_id in literal_ids
    }
    # 搜索命中的原消息与其明确直接回复共同构成证据；回复仍保留非 hit 身份。
    hit_handles = {slot[1]["source_id"] for slot in slots if slot[3]}
    context_reply_targets = {
        id(slot[2]): slot[1]["reply_to_source_id"] for slot in slots
        if not slot[3] and slot[1].get("reply_to_source_id") in hit_handles
    }
    raw_meta = canonical_payload.get("meta")
    projected_meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else raw_meta
    payload: dict[str, object] = {
        "status": canonical_payload["status"],
        "data": projected_data,
        "meta": projected_meta,
        "error": canonical_payload["error"],
        "provenance": record.to_model_provenance(),
    }
    max_bytes = token_budget * MODEL_TOKEN_CHAR_RATIO
    truncated = False
    omitted_context_messages = 0
    omitted_hit_messages = 0

    def fits() -> bool:
        """每次检查都包含 projection metrics，保证公开 payload 本身不越预算。"""

        # context trim 后同步缩小 model provenance；Host canonical record 不受此 projection 变化影响。
        visible_source_ids = _projected_source_ids(payload["data"])
        for entry, target_handle in reply_target_entries:
            if target_handle in visible_source_ids:
                entry["reply_to_source_id"] = target_handle
            else:
                # 原始平台回复 ID 仍保留，但不再暗示被裁掉的目标正文已经对模型可见。
                entry.pop("reply_to_source_id", None)
        payload["provenance"] = record.to_model_provenance(source_ids=visible_source_ids)
        payload.pop("model_projection", None)
        _set_projection_metrics(
            payload,
            record,
            token_budget=token_budget,
            truncated=truncated,
            omitted_context_messages=omitted_context_messages,
            omitted_hit_messages=omitted_hit_messages,
        )
        return _projection_size(payload) <= max_bytes

    if not fits():
        # 只从普通邻居尾部省略刚好需要的数量，已关联到命中的回复暂不删除。
        ordinary_context = tuple(slot for slot in slots if not slot[3] and id(slot[2]) not in context_reply_targets)
        context_base = {id(slot[0]): (slot[0], list(slot[0])) for slot in slots}

        def apply_context_omission(count: int) -> set[int]:
            """每次从同一基线重建，二分裁剪不会反复丢失候选。"""
            removed = {id(slot[2]) for slot in ordinary_context[len(ordinary_context) - count:]}
            for container, original in context_base.values():
                container[:] = [entry for entry in original if id(entry) not in removed]
            return removed

        low, high = 0, len(ordinary_context)
        while low < high:
            candidate = (low + high) // 2
            apply_context_omission(candidate)
            omitted_context_messages = candidate
            truncated = candidate > 0
            if fits():
                high = candidate
            else:
                low = candidate + 1
        removed = apply_context_omission(low)
        omitted_context_messages = low
        truncated = low > 0
        slots = [slot for slot in slots if id(slot[2]) not in removed]

    if not fits():
        # 第二阶段只缩短正文；source、canonical/UTC timestamp、author、URL 和 hit identity 不被删除。
        for maximum in (512, 384, 256, 192, 128, 96, 64, 32):
            for _container, entry, _remove_entry, _is_hit, full_content, canonical_truncated in slots:
                # 优先来源已受既有 excerpt 上限约束；预算不足时继续省略后面的其他 hit。
                if entry["source_id"] in protected_source_ids:
                    continue
                _set_model_message_content(entry, full_content, maximum, canonical_truncated)
            truncated = True
            if fits():
                break
        else:
            # 直击仍无法容纳时，按 retrieval 稳定顺序从尾部省略 direct hit；
            # canonical record 保留完整候选，model-visible provenance 随 payload 同步收缩。
            hit_slots = tuple(slot for slot in slots if slot[3])
            if not hit_slots:
                raise ToolResultProjectionError(
                    "canonical tool result cannot fit the independent model token budget"
                )

            # 省略数量对 payload 大小单调递减，用二分搜索避免逐条 remove + JSON 序列化退化为 O(n²)。
            base_contents = {
                id(container): (container, list(container))
                for container, _entry, _remove_entry, _is_hit, _full_content, _canonical_truncated in slots
            }
            context_omitted_before_hits = omitted_context_messages

            def apply_hit_omission(count: int) -> int:
                """从当前 context-trim 基线重建列表，只移除稳定顺序尾部 hit。"""

                omitted_entries = {
                    id(slot[2])
                    for slot in hit_slots[len(hit_slots) - count :]
                }
                # 原消息被省略时，它的附属回复也不再占用可见预算，避免孤立回复挤掉其他命中。
                retained_hits = {slot[1]["source_id"] for slot in hit_slots[:len(hit_slots) - count]}
                removed_replies = {entry_id for entry_id, target in context_reply_targets.items()
                    if target not in retained_hits}
                omitted_entries.update(removed_replies)
                for container, original in base_contents.values():
                    # 通过 identity 过滤可避免 list.remove 对每个尾部 hit 重复扫描前缀。
                    container[:] = [entry for entry in original if id(entry) not in omitted_entries]
                return len(removed_replies)

            low = 0
            high = len(hit_slots)
            while low < high:
                candidate = (low + high) // 2
                omitted_context_messages = context_omitted_before_hits + apply_hit_omission(candidate)
                omitted_hit_messages = candidate
                truncated = True
                if fits():
                    high = candidate
                else:
                    low = candidate + 1

            omitted_context_messages = context_omitted_before_hits + apply_hit_omission(low)
            omitted_hit_messages = low
            truncated = True
            slots = [slot for slot in slots if slot[3] and id(slot[2]) not in {
                id(hit_slot[2]) for hit_slot in hit_slots[len(hit_slots) - low :]
            }]
            if not fits():
                # 所有 direct hit 都移除仍不能满足最低 projection 时，必须显式报告 contract 错误。
                raise ToolResultProjectionError(
                    "canonical tool result cannot fit the independent model token budget"
                )

    # fits() 已把 metrics 写入 payload；最后一次 size check 防止修改后产生隐式超限。
    if _projection_size(payload) > max_bytes:
        raise ToolResultProjectionError("model tool result projection exceeds its token budget")
    return payload
