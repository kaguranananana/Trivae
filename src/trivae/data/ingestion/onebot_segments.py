"""OneBot 11 字段校验与消息段 / CQ 码归一化辅助模块。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from trivae.data.ingestion.qq_export import QQExportParser
from trivae.data.model import RecordValidationError

ONEBOT_MESSAGE_ID_PREFIX = "onebot:"
POSITIVE_INT_RE = re.compile(r"[1-9]\d*")
_CQ_SEGMENT_RE = re.compile(r"\[CQ:([a-zA-Z0-9_.-]+)((?:,[^\]]*)?)\]")
_MAX_FORWARD_DEPTH = 8


def optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def require_positive_id(value: Any, field_name: str) -> str:
    if isinstance(value, bool):
        raise RecordValidationError(f"OneBot event.{field_name} must be a positive integer ID")
    if isinstance(value, int):
        if value <= 0:
            raise RecordValidationError(f"OneBot event.{field_name} must be positive")
        return str(value)
    if isinstance(value, str):
        text = value.strip()
        if POSITIVE_INT_RE.fullmatch(text):
            return text
    raise RecordValidationError(f"OneBot event.{field_name} must be a positive integer ID")


def require_message_id(value: Any, field_name: str = "message_id") -> str:
    if isinstance(value, bool) or value is None:
        raise RecordValidationError(f"OneBot event.{field_name} is required")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    raise RecordValidationError(f"OneBot event.{field_name} must be an int or non-empty string")


def require_timestamp_ms(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise RecordValidationError("OneBot event.time must be a positive Unix timestamp in seconds")
    # OneBot 11 规范中 time 为秒级 Unix 时间戳；Trivae Canonical Store 统一保存毫秒级整数。
    return value * 1000 if value < 100_000_000_000 else value


def optional_non_negative_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _cq_unescape(text: str, *, in_param: bool) -> str:
    unescaped = text.replace("&#91;", "[").replace("&#93;", "]")
    if in_param:
        unescaped = unescaped.replace("&#44;", ",")
    return unescaped.replace("&amp;", "&")


def parse_cq_string_segments(raw_message: str) -> list[dict[str, Any]]:
    """按 OneBot 11 字符串消息规范将 CQ 码字符串拆解为标准消息段数组。"""

    segments: list[dict[str, Any]] = []
    position = 0
    for match in _CQ_SEGMENT_RE.finditer(raw_message):
        if match.start() > position:
            plain = _cq_unescape(raw_message[position : match.start()], in_param=False)
            if plain:
                segments.append({"type": "text", "data": {"text": plain}})
        seg_type = match.group(1)
        params_raw = match.group(2)
        data: dict[str, Any] = {}
        if params_raw:
            for item in params_raw[1:].split(","):
                if not item:
                    continue
                key, sep, value = item.partition("=")
                if sep and key:
                    data[key] = _cq_unescape(value, in_param=True)
        segments.append({"type": seg_type, "data": data})
        position = match.end()
    if position < len(raw_message):
        tail = _cq_unescape(raw_message[position:], in_param=False)
        if tail:
            segments.append({"type": "text", "data": {"text": tail}})
    return segments


def normalize_onebot_forward_nodes(raw_nodes: Any, *, depth: int = 0) -> list[dict[str, Any]]:
    """将 OneBot 11 / NapCat forward.data.content 递归归一化为 qq_forward 标准 messages 列表。"""

    if not isinstance(raw_nodes, list) or not raw_nodes or depth >= _MAX_FORWARD_DEPTH:
        return []
    normalized: list[dict[str, Any]] = []
    for raw_item in raw_nodes:
        if not isinstance(raw_item, Mapping):
            continue
        raw_node_data = raw_item.get("data")
        node: Mapping[Any, Any] = (
            raw_node_data
            if raw_item.get("type") == "node" and isinstance(raw_node_data, Mapping)
            else raw_item
        )
        raw_child_message = node.get("message")
        if raw_child_message is None:
            raw_child_message = node.get("content")
        raw_child_text = node.get("raw_message")
        if raw_child_message is None and not isinstance(raw_child_text, str):
            continue
        try:
            child_elements, child_text, _ = normalize_segments(
                raw_child_message if raw_child_message is not None else [],
                raw_child_text,
                _depth=depth + 1,
            )
        except RecordValidationError:
            continue

        sender_raw = node.get("sender")
        sender_map: Mapping[str, Any] = sender_raw if isinstance(sender_raw, Mapping) else {}
        raw_uin = optional_text(sender_map.get("user_id")) or optional_text(node.get("user_id")) or optional_text(node.get("uin"))
        sender_uin = raw_uin if raw_uin and POSITIVE_INT_RE.fullmatch(raw_uin) else None
        sender_name = (
            optional_text(sender_map.get("card"))
            or optional_text(sender_map.get("nickname"))
            or optional_text(node.get("nickname"))
            or optional_text(node.get("name"))
            or sender_uin
        )
        sender_payload: dict[str, Any] = {}
        if sender_uin is not None:
            sender_payload["uin"] = sender_uin
        if sender_name is not None:
            sender_payload["name"] = sender_name

        raw_time = node.get("time")
        timestamp_ms: int | None = None
        if isinstance(raw_time, int) and not isinstance(raw_time, bool) and raw_time > 0:
            timestamp_ms = require_timestamp_ms(raw_time)

        raw_msg_id = node.get("message_id")
        child_id: str | None = None
        if isinstance(raw_msg_id, int) and not isinstance(raw_msg_id, bool):
            child_id = f"{ONEBOT_MESSAGE_ID_PREFIX}{raw_msg_id}"
        elif isinstance(raw_msg_id, str) and raw_msg_id.strip():
            child_id = f"{ONEBOT_MESSAGE_ID_PREFIX}{raw_msg_id.strip()}"

        normalized.append({
            "id": child_id,
            "timestamp": timestamp_ms,
            "sender": sender_payload,
            "content": {"text": child_text, "elements": child_elements},
            "recalled": False,
            "system": False,
        })
    return normalized


def normalize_segments(
    raw_message: Any,
    raw_text_fallback: Any,
    *,
    _depth: int = 0,
) -> tuple[list[dict[str, Any]], str, str | None]:
    """把 OneBot 11 message 段数组（或标准 CQ 码字符串）归一化为 Canonical elements 与正文。"""

    segment_input: Any = raw_message
    if isinstance(raw_message, str):
        segment_input = parse_cq_string_segments(raw_message)
    elif not isinstance(raw_message, list):
        if isinstance(raw_text_fallback, str):
            segment_input = parse_cq_string_segments(raw_text_fallback)
        else:
            raise RecordValidationError("OneBot event.message must be a segment array or string")

    elements: list[dict[str, Any]] = []
    text_parts: list[str] = []
    reply_target: str | None = None

    for index, segment in enumerate(segment_input):
        if not isinstance(segment, Mapping):
            raise RecordValidationError(f"OneBot event.message[{index}] must be an object")
        seg_type = optional_text(segment.get("type"))
        if seg_type is None:
            raise RecordValidationError(f"OneBot event.message[{index}].type is required")
        raw_data = segment.get("data")
        data: dict[str, Any] = dict(raw_data) if isinstance(raw_data, Mapping) else {}

        if seg_type == "text":
            text_value = str(data.get("text", ""))
            elements.append({"type": "text", "data": {"text": text_value}})
            text_parts.append(text_value)
        elif seg_type == "at":
            qq_target = optional_text(data.get("qq")) or ""
            at_name = optional_text(data.get("name"))
            elements.append({"type": "at", "data": data})
            if qq_target.lower() == "all":
                text_parts.append("@全体成员")
            elif at_name:
                text_parts.append(f"@{at_name}")
            elif qq_target:
                text_parts.append(f"@{qq_target}")
        elif seg_type == "reply":
            raw_reply_id = optional_text(data.get("id"))
            normalized_reply_id = (
                f"{ONEBOT_MESSAGE_ID_PREFIX}{raw_reply_id}"
                if raw_reply_id and raw_reply_id != "0"
                else None
            )
            if reply_target is None and normalized_reply_id is not None:
                reply_target = normalized_reply_id
            reply_data = dict(data)
            if normalized_reply_id is not None:
                reply_data["referencedMessageId"] = normalized_reply_id
            elements.append({"type": "reply", "data": reply_data})
        elif seg_type == "image":
            elements.append({"type": "image", "data": data})
            summary = optional_text(data.get("summary"))
            text_parts.append(summary if summary else "[图片]")
        elif seg_type in {"face", "mface"}:
            elements.append({"type": "face", "data": data})
            summary = optional_text(data.get("summary"))
            text_parts.append(summary if summary else "[表情]")
        elif seg_type == "record":
            elements.append({"type": "audio", "data": data})
            text_parts.append("[语音]")
        elif seg_type == "video":
            elements.append({"type": "video", "data": data})
            text_parts.append("[视频]")
        elif seg_type == "file":
            elements.append({"type": "file", "data": data})
            file_name = optional_text(data.get("name")) or optional_text(data.get("file"))
            text_parts.append(f"[文件:{file_name}]" if file_name else "[文件]")
        elif seg_type == "json":
            elements.append({"type": "json", "data": data})
            text_parts.append("[卡片消息]")
        elif seg_type == "forward":
            forward_data = dict(data)
            if "messages" not in forward_data and "content" in forward_data:
                normalized_children = normalize_onebot_forward_nodes(forward_data.get("content"), depth=_depth)
                if normalized_children:
                    forward_data.pop("content", None)
                    forward_data["messages"] = normalized_children
            elements.append({"type": "forward", "data": forward_data})
            text_parts.append("[合并转发]")
        else:
            elements.append({"type": seg_type, "data": data})
            text_parts.append(f"[{seg_type}]")

    combined = "".join(text_parts).strip()
    if not combined and isinstance(raw_text_fallback, str) and raw_text_fallback.strip():
        combined = raw_text_fallback.strip()
    return elements, QQExportParser._normalize_content_text(combined), reply_target
