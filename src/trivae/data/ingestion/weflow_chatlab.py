"""WeFlow 的 ChatLab JSON 群聊快照。文件身份和解析结果来自同一份字节。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from trivae.data.ingestion.auto_import_contracts import FileVersion
from trivae.data.model import (
    CanonicalMessage,
    ChatSession,
    ParsedExport,
    RecordValidationError,
    SourceDescriptor,
    SourceFormatError,
    SourceIdentityError,
)

MAX_BYTES = 32 * 1024 * 1024
ADAPTER = "weflow_chatlab"
_MESSAGE_KINDS = {
    0: "text", 1: "image", 2: "audio", 3: "video", 4: "file", 25: "reply", 80: "system", 81: "recall_notice",
}


@dataclass(frozen=True)
class WeFlowSource(SourceDescriptor):
    """仅在微信专用库中保留原名和导出元数据。"""

    original_name: str
    owner_id: str | None
    generator: str | None
    exported_at: int
    missing_ids: int

    @property
    def snapshot_only(self) -> bool:
        return self.missing_ids > 0


@dataclass(frozen=True)
class WeFlowExport(ParsedExport):
    source: WeFlowSource


def _identifier(value: object) -> str | None:
    # 数字型 ID 可能已在导出端丢失精度。不能再转成字符串冒充稳定身份。
    if isinstance(value, str) and value and value == value.strip() and value.isprintable():
        return value
    return None


def _seconds(value: object) -> bool:
    return type(value) is int and 0 < value < 10_000_000_000


def _unique_fields(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    if len(result) != len(items):
        raise SourceFormatError("JSON 中存在同名字段，请重新导出。")
    return result


def _read_snapshot(path: Path) -> tuple[dict[str, Any], str]:
    if path.suffix.lower() != ".json" or not path.is_file():
        raise SourceFormatError("请选择单个 ChatLab JSON 文件，不支持目录或 JSONL。")
    before = FileVersion.read(path)
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise SourceFormatError("文件超过 32 MiB，请缩小导出时间范围。")
    if len(data) != before.size or before != FileVersion.read(path):
        raise SourceFormatError("文件正在变化，请等待导出完成后重试。")
    try:
        payload = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_fields)
        # 拒绝 JSON 转义得到的孤立代理码位和非有限数，避免写入中途发生编码错误。
        json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError) as exc:
        raise SourceFormatError("请选择 UTF-8 编码的完整 ChatLab JSON 文件。") from exc
    if not isinstance(payload, dict):
        raise SourceFormatError("ChatLab JSON 根节点应为对象。")
    return payload, hashlib.sha256(data).hexdigest()


class WeFlowChatLabParser:
    adapter_name = ADAPTER

    def parse(self, path: Path) -> WeFlowExport:
        payload, digest = _read_snapshot(path)
        header = payload.get("chatlab")
        meta = payload.get("meta")
        rows = payload.get("messages")
        if not isinstance(header, dict) or not isinstance(meta, dict):
            raise SourceFormatError("请在 WeFlow 中选择 ChatLab JSON，普通 JSON 不适用。")
        if header.get("version") != "0.0.2" or not _seconds(header.get("exportedAt")):
            raise SourceFormatError("需要 ChatLab 0.0.2 和秒级整数 exportedAt。")
        if str(meta.get("platform")).lower() != "wechat" or meta.get("type") != "group":
            raise SourceFormatError("仅支持微信 group 群聊，请核对 meta.platform 和 meta.type。")
        if not isinstance(payload.get("members"), list) or not isinstance(rows, list) or not rows:
            raise SourceFormatError("需要 members 数组和非空 messages 数组。")
        group = _identifier(meta.get("groupId"))
        if not group:
            raise SourceIdentityError("缺少有效的 meta.groupId，无法绑定群聊。")
        owner = _identifier(meta.get("ownerId"))
        if owner is None and meta.get("ownerId") not in (None, ""):
            raise SourceIdentityError("meta.ownerId 必须是有效字符串。")
        name = meta.get("name")
        if not isinstance(name, str) or not name.strip():
            raise SourceFormatError("缺少群名称 meta.name。")

        seen: set[str] = set()
        missing = 0
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                continue  # 交给逐行校验，保留错误下标。
            value = row.get("platformMessageId")
            if value in (None, ""):
                missing += 1
                continue
            key = _identifier(value)
            if not key or key in seen:
                raise SourceIdentityError(f"messages[{index}].platformMessageId 无效或在文件内重复。")
            seen.add(key)

        filename = f"weflow-{digest}.json"
        # ownerId 可能指群所有者，不能据此标注某一条发言属于本人。
        session = ChatSession("wechat", group, name, "group", None, None)
        source = WeFlowSource(
            source_id=f"{ADAPTER}:{filename}", file_name=filename, adapter=ADAPTER,
            format_version=header["version"], platform=session.platform, external_chat_id=group,
            chat_name=name, chat_type=session.chat_type, self_uid=None, self_uin=None,
            original_name=path.name, owner_id=owner, generator=_identifier(header.get("generator")),
            exported_at=header["exportedAt"], missing_ids=missing,
        )
        return WeFlowExport(source=source, session=session, messages=rows)

    def iter_normalized_messages(
        self, parsed: ParsedExport, record_index_offset: int = 0
    ) -> Iterator[tuple[int, CanonicalMessage]]:
        if not isinstance(parsed.source, WeFlowSource):
            raise SourceFormatError("需要使用同一微信解析器读取来源。")
        for index, row in enumerate(parsed.messages, start=record_index_offset):
            yield index, self._normalize(parsed.source, parsed.session.session_id, row, index)

    @staticmethod
    def _normalize(source: WeFlowSource, session_id: str, row: dict[str, Any], index: int) -> CanonicalMessage:
        if not isinstance(row, dict):
            raise RecordValidationError("message must be an object")
        kind = row.get("type")
        if type(kind) is not int or kind < 0:
            raise RecordValidationError("invalid type")
        if not _seconds(row.get("timestamp")):
            raise RecordValidationError("invalid timestamp (expected integer seconds)")
        content = row.get("content")
        if "content" not in row or (not isinstance(content, str) and (kind == 0 or content is not None)):
            raise RecordValidationError("invalid content")
        system = kind in (80, 81)
        sender = _identifier(row.get("sender"))
        if sender == "SYSTEM":
            sender = None  # ChatLab 保留的系统占位符，不能生成真实成员。
        nickname, card = row.get("accountName"), row.get("groupNickname")
        if not system and (not sender or not isinstance(nickname, str)):
            raise RecordValidationError("missing sender or accountName")
        if any(v is not None and not isinstance(v, str) for v in (nickname, card)):
            raise RecordValidationError("invalid display name")

        target = _identifier(row.get("replyToMessageId")) if kind == 25 else None
        if kind == 25 and target is None and row.get("replyToMessageId") not in (None, ""):
            raise RecordValidationError("invalid replyToMessageId")
        # 一份文件只采用一种身份规则。缺 ID 时整份按原始下标重放，不猜测回复。
        if source.snapshot_only:
            message_id = target = None
            fallback = f"{source.file_name}:{index}"
            suffix = f"snapshot:{fallback}"
        else:
            message_id = row["platformMessageId"]
            fallback = None
            suffix = quote(message_id, safe="")
        group = quote(source.external_chat_id, safe="@")
        text = content or ""
        message_type = _MESSAGE_KINDS.get(kind, f"chatlab_{kind}")
        element: dict[str, Any] = {"type": message_type, "chatlabType": kind}
        if target:
            element["data"] = {"referencedMessageId": target}
        return CanonicalMessage(
            internal_message_id=f"wechat:{group}:{suffix}", session_id=session_id, platform=source.platform,
            source_message_id=message_id, fallback_identity_key=fallback, seq=None,
            timestamp=row["timestamp"] * 1000, message_type=message_type, content_text=text,
            content_json=json.dumps({"text": text, "elements": [element]}, ensure_ascii=False, separators=(",", ":")),
            raw_payload_json=json.dumps(row, ensure_ascii=False, separators=(",", ":")),
            sender_user_id=f"wechat:uid:{sender}" if sender else None,
            sender_platform_id=sender, sender_uin=None, sender_name=card or nickname,
            sender_nickname=nickname, sender_group_card=card, sender_remark=None,
            reply_to_source_message_id=target, recalled=False, system=system,
            canonical_source_id=source.source_id, canonical_source_record_index=index,
        )
