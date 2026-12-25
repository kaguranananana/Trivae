from __future__ import annotations

import ast
import json
from collections.abc import Mapping
from typing import Any

_HIDDEN_ITEM_TYPES = frozenset({"reasoning", "reasoning_item"})
_MODEL_ACTION_ITEM_TYPES = frozenset({"function_call", "custom_tool_call"})
_MODEL_RESULT_ITEM_TYPES = frozenset({"function_call_output", "custom_tool_call_output"})


def _item_mapping(item: Any) -> Mapping[str, object] | None:
    if isinstance(item, Mapping):
        return item
    model_dump = getattr(item, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump(exclude_unset=True)
        if isinstance(dumped, Mapping):
            return dumped
    return None


def _item_type(item: Any) -> str | None:
    direct_type = getattr(item, "type", None)
    if isinstance(direct_type, str):
        return direct_type
    mapping = _item_mapping(item)
    item_type = None if mapping is None else mapping.get("type")
    return item_type if isinstance(item_type, str) else None


def _project_plain_value(value: object) -> object:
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
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        pass
    try:
        return ast.literal_eval(value)
    except (SyntaxError, ValueError):
        return None


def _project_content(content: object) -> object | None:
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
            blocks.append({"type": block_type})
    return blocks or None


def _project_model_item(item: Any) -> dict[str, object] | None:
    item_mapping = _item_mapping(item)
    item_type = _item_type(item)
    if item_type in _HIDDEN_ITEM_TYPES:
        return None
    if item_mapping is None:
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
        projected_result: dict[str, object] = {"type": item_type}
        call_id = item_mapping.get("call_id")
        if isinstance(call_id, str):
            projected_result["call_id"] = call_id
        output = _project_plain_value(item_mapping.get("output"))
        projected_result["output"] = output
        if isinstance(output, str):
            parsed_output = _parse_serialized_output(output)
            if isinstance(parsed_output, (Mapping, list, tuple)):
                projected_result["output_projection"] = _project_plain_value(parsed_output)
        return projected_result

    role = item_mapping.get("role")
    content = _project_content(item_mapping.get("content"))
    if isinstance(role, str) and content is not None:
        return {"role": role, "content": content}

    if item_type is None:
        return None
    return {"type": "unsupported_visible_item", "item_type": item_type}


def _project_model_output(output: object) -> tuple[dict[str, object], ...] | None:
    if not isinstance(output, (list, tuple)):
        return None
    projected = []
    for item in output:
        item_projection = _project_model_item(item)
        if item_projection is not None:
            projected.append(item_projection)
    return tuple(projected) if projected else None


def _project_usage_mapping(usage: Any) -> dict[str, int | float]:
    if usage is None:
        return {}

    projected: dict[str, int | float] = {}
    for target_name, source_names in (
        ("requests", ("requests",)),
        ("input_tokens", ("input_tokens", "prompt_tokens")),
        ("output_tokens", ("output_tokens", "completion_tokens")),
        ("total_tokens", ("total_tokens",)),
    ):
        value = _first_numeric(usage, source_names)
        if value is not None:
            projected[target_name] = value

    cached_input_tokens = _cached_input_tokens(usage)
    if cached_input_tokens is not None:
        projected["cached_input_tokens"] = cached_input_tokens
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
    direct = _first_numeric(
        usage,
        ("cached_input_tokens", "cache_read_input_tokens", "cache_read_tokens", "cached_tokens"),
    )
    if direct is not None:
        return direct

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
    for name in names:
        value = _public_value(container, name)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    return None


def _public_value(container: Any, name: str) -> object | None:
    if isinstance(container, Mapping):
        return container.get(name)
    return getattr(container, name, None)
