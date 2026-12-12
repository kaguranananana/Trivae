"""按完整序列化结果结算模型投影的消息数和预算。"""

import json
from collections.abc import Mapping

from trivae.query.evidence.tool_records import ToolResultRecord
from trivae.query.evidence.types import MODEL_TOKEN_CHAR_RATIO


def serialize_projection(payload: Mapping[str, object]) -> str:
    """预算和 SDK 发送共用同一份紧凑 JSON 表示。"""

    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _projection_size(payload: Mapping[str, object]) -> int:
    return len(serialize_projection(payload).encode("utf-8"))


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
    projected_messages: int,
    token_budget: int,
    truncated: bool,
    omitted_context_messages: int,
    omitted_hit_messages: int,
) -> int:
    omitted_messages = max(0, len(record.message_items) - projected_messages)
    metrics: dict[str, object] = {
        "token_budget": token_budget,
        "estimated_tokens": 0,
        "truncated": truncated,
        "omitted_context_messages": omitted_context_messages,
        "omitted_hit_messages": omitted_hit_messages,
        "projected_messages": projected_messages,
        "projected_count": projected_messages,
        "omitted_messages": omitted_messages,
    }
    payload["model_projection"] = metrics
    if not record.message_items and isinstance(meta := payload.get("meta"), dict):
        meta.update({"projected_messages": projected_messages, "projected_count": projected_messages, "omitted_messages": omitted_messages})
    # 其余字段已经固定。估算值本身只改变十进制数字的位数，不再重复编码整段正文。
    base = _projection_size(payload) - 1
    size = base + 1
    while True:
        estimated = (size + MODEL_TOKEN_CHAR_RATIO - 1) // MODEL_TOKEN_CHAR_RATIO
        actual = base + len(str(estimated))
        if actual == size:
            metrics["estimated_tokens"] = estimated
            return size
        size = actual
