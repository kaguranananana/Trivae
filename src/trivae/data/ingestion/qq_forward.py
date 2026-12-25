from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any, Literal

from trivae.data.ingestion.onebot_segments import normalize_onebot_forward_nodes
from trivae.data.ingestion.qq_export import QQExportParser
from trivae.data.model import CanonicalMessage
from trivae.retrieval.structured import ForwardProvenance, MessageProjection, RetrievalError

FORWARD_ID_MARKER = "#forward:"
FORWARD_PROJECTION_VERSION = "qq-forward-occurrence-v1"
_FORWARD_LOCATOR = re.compile(r"\d+\.\d+(?:\.\d+\.\d+)*\Z")


@dataclass(frozen=True)
class ForwardMessageTree:
    root: MessageProjection
    messages: tuple[MessageProjection, ...]


def classify_forward_change(
    message: CanonicalMessage, previous_content: dict[str, Any], incoming_content: dict[str, Any],
) -> Literal["equal", "enriched", "less_complete", "conflict"]:
    root = MessageProjection(
        internal_message_id=message.internal_message_id, session_id=message.session_id,
        source_message_id=message.source_message_id, sender_user_id=message.sender_user_id,
        sender_platform_id=message.sender_platform_id, sender_uin=message.sender_uin,
        sender_name=message.sender_name, timestamp=message.timestamp, seq=message.seq,
        message_type=message.message_type, normalized_content=message.content_text,
        reply_to_source_message_id=message.reply_to_source_message_id, recalled=message.recalled,
        system=message.system,
    )

    def facts(content: dict[str, Any]) -> dict[str, tuple[object, ...]]:
        tree = project_forward_tree(root, content)
        return {
            item.internal_message_id: (
                item.source_message_id, item.sender_platform_id, item.sender_uin,
                item.message_type, item.normalized_content, item.reply_to_source_message_id,
                item.recalled, item.system,
                None if item.forward is None else item.forward.original_timestamp,
            )
            for item in (tree.root, *tree.messages)
        }

    previous, incoming = facts(previous_content), facts(incoming_content)
    if any(previous[key] != incoming[key] for key in previous.keys() & incoming.keys()):
        return "conflict"
    if previous.keys() < incoming.keys():
        return "enriched"
    if incoming.keys() < previous.keys():
        return "less_complete"
    return "equal" if previous.keys() == incoming.keys() else "conflict"


def forward_message_id(root_message_id: str, positions: tuple[int, ...]) -> str:
    return root_message_id + FORWARD_ID_MARKER + ".".join(str(position) for position in positions)


def split_forward_message_id(internal_message_id: str) -> tuple[str, tuple[int, ...]] | None:
    root_id, marker, locator = internal_message_id.rpartition(FORWARD_ID_MARKER)
    if not marker or not _FORWARD_LOCATOR.fullmatch(locator):
        return None
    return root_id, tuple(int(position) for position in locator.split("."))


def _own_content_text(content: dict[str, Any]) -> str:
    elements = content.get("elements", [])
    if any(isinstance(element, dict) and element.get("type") == "forward" for element in elements):
        texts = [
            str(element["data"]["text"])
            for element in elements
            if isinstance(element, dict)
            and element.get("type") == "text"
            and isinstance(element.get("data"), dict)
            and element["data"].get("text") is not None
        ]
        return QQExportParser._normalize_content_text("\n".join(texts))
    return QQExportParser._normalize_content_text(QQExportParser._optional_text(content.get("text")) or "")


def project_forward_tree(
    root: MessageProjection,
    content: dict[str, Any],
    *,
    source_file: str | None = None,
    source_record_index: int | None = None,
) -> ForwardMessageTree:
    descendants: list[MessageProjection] = []

    def fail(path: str, field: str) -> RetrievalError:
        return RetrievalError(f"Invalid QQ forward content: {root.internal_message_id}/{path}: {field}")

    def visit(
        parent: MessageProjection,
        parent_content: dict[str, Any],
        prefix: str,
        positions: tuple[int, ...],
    ) -> tuple[str, ...]:
        elements = parent_content.get("elements", [])
        if not isinstance(elements, list):
            raise fail(prefix, "elements must be an array")
        missing: list[str] = []
        for element_index, element in enumerate(elements):
            if not isinstance(element, dict) or element.get("type") != "forward":
                continue
            element_path = f"{prefix}.elements[{element_index}]"
            data = element.get("data")
            if not isinstance(data, dict):
                raise fail(element_path, "data must be an object")
            children = data.get("messages")
            if children is None and isinstance(data.get("content"), list):
                children = normalize_onebot_forward_nodes(data.get("content"))
            if children is None or children == []:
                missing.append(element_path)
                continue
            if not isinstance(children, list):
                raise fail(element_path, "data.messages must be an array")
            for message_index, child in enumerate(children):
                path = f"{element_path}.data.messages[{message_index}]"
                if not isinstance(child, dict) or not isinstance(child.get("content"), dict):
                    raise fail(path, "message/content must be an object")
                child_content = child["content"]
                child_elements = child_content.get("elements", [])
                if not isinstance(child_elements, list):
                    raise fail(path, "content.elements must be an array")
                timestamp = child.get("timestamp")
                if isinstance(timestamp, str) and re.fullmatch(r"-?\d+", timestamp):
                    timestamp = int(timestamp)
                if timestamp is not None and (isinstance(timestamp, bool) or not isinstance(timestamp, int)):
                    raise fail(path, "timestamp must be an integer or null")
                sender = child.get("sender") or {}
                if not isinstance(sender, dict):
                    raise fail(path, "sender must be an object")
                uid, uin, identity = QQExportParser._sender_identity(sender)
                child_positions = (*positions, element_index, message_index)
                occurrence = forward_message_id(root.internal_message_id, child_positions)
                projection = MessageProjection(
                    internal_message_id=occurrence,
                    session_id=root.session_id,
                    session_display=root.session_display,
                    source_message_id=QQExportParser._optional_text(child.get("id")),
                    sender_user_id=f"qq:{identity}" if identity else None,
                    sender_platform_id=uid,
                    sender_uin=uin,
                    sender_name=QQExportParser._optional_text(sender.get("name")),
                    timestamp=root.timestamp,
                    seq=len(descendants),
                    message_type=QQExportParser._canonical_message_type(child, child_elements),
                    normalized_content=_own_content_text(child_content),
                    reply_to_source_message_id=QQExportParser._reply_target(child_elements),
                    recalled=bool(child.get("recalled", False)),
                    system=bool(child.get("system", False)),
                    forward=ForwardProvenance(
                        root_message_id=root.internal_message_id,
                        parent_message_id=parent.internal_message_id,
                        path=path,
                        original_timestamp=timestamp,
                        root_source_message_id=root.source_message_id,
                        source_file=source_file,
                        source_record_index=source_record_index,
                    ),
                )
                ordinal = len(descendants)
                descendants.append(projection)
                child_missing = visit(projection, child_content, f"{path}.content", child_positions)
                descendants[ordinal] = replace(projection, unexpanded_forward_paths=child_missing)
                missing.extend(child_missing)
        return tuple(missing)

    unexpanded_paths = visit(root, content, "content", ())
    return ForwardMessageTree(
        root=replace(root, normalized_content=_own_content_text(content), unexpanded_forward_paths=unexpanded_paths),
        messages=tuple(descendants),
    )
