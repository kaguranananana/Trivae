"""按完整序列化结果结算模型投影的消息数和预算。"""

import json
from collections.abc import Mapping

from trivae.query.evidence.tool_records import ToolResultRecord
from trivae.query.evidence.types import MODEL_TOKEN_CHAR_RATIO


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
