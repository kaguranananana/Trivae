"""OpenAI Agents SDK 模型输出项与用量字典的无状态安全投影。"""

from __future__ import annotations

import ast
import json
from collections.abc import Mapping
from typing import Any

_HIDDEN_ITEM_TYPES = frozenset({"reasoning", "reasoning_item"})
_MODEL_ACTION_ITEM_TYPES = frozenset({"function_call", "custom_tool_call"})
_MODEL_RESULT_ITEM_TYPES = frozenset({"function_call_output", "custom_tool_call_output"})


def _item_mapping(item: Any) -> Mapping[str, object] | None:
    """只从公开 mapping/model_dump 读取 SDK item，不把对象 repr 带入 Trace。"""

    if isinstance(item, Mapping):
        # SDK 当前通常已经把 Pydantic item 转成 dict；这里保留其普通 mapping 形态。
        return item
    model_dump = getattr(item, "model_dump", None)
    if callable(model_dump):
        # typed SDK item 只在 adapter 内转换为普通值，后续只读取白名单字段。
        dumped = model_dump(exclude_unset=True)
        if isinstance(dumped, Mapping):
            return dumped
    return None


def _item_type(item: Any) -> str | None:
    """读取 item type 供生命周期判断，优先使用公开 type 字段。"""

    direct_type = getattr(item, "type", None)
    if isinstance(direct_type, str):
        return direct_type
    mapping = _item_mapping(item)
    item_type = None if mapping is None else mapping.get("type")
    return item_type if isinstance(item_type, str) else None


def _project_plain_value(value: object) -> object:
    """递归保留 SDK 允许的 JSON-like 值，拒绝用 repr 猜测未知对象。"""

    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        projected: dict[str, object] = {}
        for key, nested in value.items():
            if not isinstance(key, str) or not key:
                raise TypeError("model-visible value contains a non-string key")
            projected[key] = _project_plain_value(nested)
        return projected
    if isinstance(value, (list, tuple)):
        return [_project_plain_value(item) for item in value]
    raise TypeError(f"model-visible value contains unsupported type: {type(value).__name__}")


def _parse_serialized_output(value: str) -> object | None:
    """解析 SDK 为模型准备的 JSON/Python 文本，失败时不猜测其业务含义。"""

    try:
        return json.loads(value)
    except (TypeError, ValueError):
        pass
    try:
        return ast.literal_eval(value)
    except (SyntaxError, ValueError):
        return None


def _project_content(content: object) -> object | None:
    """只保留 message content 的公开文本 block，跳过 reasoning block。"""

    if isinstance(content, str):
        return content
    if not isinstance(content, (list, tuple)):
        return None

    blocks: list[object] = []
    for block in content:
        if isinstance(block, str):
            blocks.append(block)
            continue
        block_mapping = _item_mapping(block)
        if block_mapping is None:
            # 未知 content object 没有安全字段可投影，不能用 repr 伪造正文。
            continue
        block_type = block_mapping.get("type")
        if isinstance(block_type, str) and block_type in _HIDDEN_ITEM_TYPES:
            continue
        text = block_mapping.get("text")
        if not isinstance(text, str):
            text = block_mapping.get("refusal")
        if isinstance(text, str):
            blocks.append(
                {
                    "type": block_type if isinstance(block_type, str) else "text",
                    "text": text,
                }
            )
        elif isinstance(block_type, str):
            # image/audio 等公开 block 只保留类型标记，不复制 provider-specific payload。
            blocks.append({"type": block_type})
    return blocks or None


def _project_model_item(item: Any) -> dict[str, object] | None:
    """将一个 SDK input/output item 转成可持久化的 Trivae-owned plain item。"""

    item_mapping = _item_mapping(item)
    item_type = _item_type(item)
    if item_type in _HIDDEN_ITEM_TYPES:
        # hidden reasoning item 直接丢弃，既不保存正文，也不保留 SDK 内部字段。
        return None
    if item_mapping is None:
        # 对不可观察的未知对象保留明确的 capture 状态，而不是静默把它当成普通消息。
        return {"type": "unsupported_visible_item", "item_type": item_type or "unknown"}

    if item_type in _MODEL_ACTION_ITEM_TYPES:
        projected_action: dict[str, object] = {"type": item_type}
        name = item_mapping.get("name")
        if isinstance(name, str):
            projected_action["name"] = name
        if "arguments" in item_mapping:
            projected_action["arguments"] = _project_plain_value(item_mapping["arguments"])
        call_id = item_mapping.get("call_id")
        if isinstance(call_id, str):
            projected_action["call_id"] = call_id
        return projected_action

    if item_type in _MODEL_RESULT_ITEM_TYPES:
        # output 是 SDK 已经准备发送给下一轮模型的内容，不能从 DB 或 ToolResultRecord 重建。
        projected_result: dict[str, object] = {"type": item_type}
        call_id = item_mapping.get("call_id")
        if isinstance(call_id, str):
            projected_result["call_id"] = call_id
        output = _project_plain_value(item_mapping.get("output"))
        projected_result["output"] = output
        if isinstance(output, str):
            # SDK 当前会把普通 dict tool output 转成 Python 文本；保留同一文本的结构化投影，
            # 让 CapturePolicy 截断长字符串后，Transcript 仍能读取模型实际收到的消息正文。
            parsed_output = _parse_serialized_output(output)
            if isinstance(parsed_output, (Mapping, list, tuple)):
                projected_result["output_projection"] = _project_plain_value(parsed_output)
        return projected_result

    role = item_mapping.get("role")
    content = _project_content(item_mapping.get("content"))
    if isinstance(role, str) and content is not None:
        # 保持既有 role/content 形状，避免破坏已消费 model_visible_context 的调用方。
        return {"role": role, "content": content}

    if item_type is None:
        return None
    # 当前 Trivae 只启用 function tool；其他公开 item 不复制 raw payload，只标记投影边界。
    return {"type": "unsupported_visible_item", "item_type": item_type}


def _project_model_output(output: object) -> tuple[dict[str, object], ...] | None:
    """从 ModelResponse.output 提取 assistant visible text/tool action。"""

    if not isinstance(output, (list, tuple)):
        return None
    projected = []
    for item in output:
        item_projection = _project_model_item(item)
        if item_projection is not None:
            projected.append(item_projection)
    return tuple(projected) if projected else None


def _project_usage_mapping(usage: Any) -> dict[str, int | float]:
    """在 adapter 边界归一化常见 usage 字段，不为未知字段伪造数值。"""

    if usage is None:
        return {}

    projected: dict[str, int | float] = {}
    # Agents SDK 和 Chat Completions 对输入/输出字段使用过两组命名，统一成 Trivae key。
    for target_name, source_names in (
        ("requests", ("requests",)),
        ("input_tokens", ("input_tokens", "prompt_tokens")),
        ("output_tokens", ("output_tokens", "completion_tokens")),
        ("total_tokens", ("total_tokens",)),
    ):
        value = _first_numeric(usage, source_names)
        if value is not None:
            projected[target_name] = value

    # cached input/cache read 只在 Provider 真实返回时写入，缺失时保持 unknown。
    cached_input_tokens = _cached_input_tokens(usage)
    if cached_input_tokens is not None:
        projected["cached_input_tokens"] = cached_input_tokens
    # Provider 若公开推理 token 明细，就保留数值以区分预算消耗与可见 JSON 长度。
    # Agents SDK Usage 使用 output_tokens_details，Chat Completions 使用 completion_tokens_details。
    reasoning_tokens: int | float | None = None
    for details_name in ("completion_tokens_details", "output_tokens_details"):
        details = _public_value(usage, details_name)
        reasoning_tokens = _first_numeric(details, ("reasoning_tokens",))
        if reasoning_tokens is not None:
            break
    if reasoning_tokens is not None:
        projected["reasoning_tokens"] = reasoning_tokens
    return projected


def _cached_input_tokens(usage: Any) -> int | float | None:
    """读取 flat 或 token-details 形式的 cache-read usage 字段。"""

    # 先检查已经归一化或部分 Provider 直接返回的 flat 字段。
    direct = _first_numeric(
        usage,
        ("cached_input_tokens", "cache_read_input_tokens", "cache_read_tokens", "cached_tokens"),
    )
    if direct is not None:
        return direct

    # OpenAI-compatible Chat Completions 常把 cached_tokens 放在 prompt/input details 中。
    for details_name in ("prompt_tokens_details", "input_tokens_details"):
        details = _public_value(usage, details_name)
        cached = _first_numeric(
            details,
            ("cached_tokens", "cache_read_input_tokens", "cache_read_tokens"),
        )
        if cached is not None:
            return cached
    return None


def _first_numeric(container: Any, names: tuple[str, ...]) -> int | float | None:
    """从 mapping 或 SDK 普通对象读取第一个真实数字字段。"""

    for name in names:
        value = _public_value(container, name)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    return None


def _public_value(container: Any, name: str) -> object | None:
    """只读取公开 mapping/属性，不把 SDK 对象 repr 或异常正文带入 projection。"""

    if isinstance(container, Mapping):
        return container.get(name)
    return getattr(container, name, None)
