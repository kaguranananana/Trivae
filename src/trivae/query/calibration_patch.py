"""独立证据校准的静态风险预检与确定性 Surgical JSON Patch 应用。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Literal

from trivae.query import json_repair
from trivae.query.calibration_evidence import _EvidenceIndex
from trivae.query.evidence.inline_citations import extract_inline_citation_handles
from trivae.query.evidence.tool_records import reply_key


def build_static_risk_flags(draft_payload: Mapping[str, object], index: _EvidenceIndex) -> str:
    """只报告引用能证明的发言者数量、转发来源和回复关系。"""
    messages = {handle: item.message for handle, item in index.by_entry_key.values()}
    lines: list[str] = []
    claims = draft_payload["claims"]
    assert isinstance(claims, list)
    for idx, claim in enumerate(claims):
        handles = [src if isinstance(src, str) else src["source_id"] for src in claim["sources"]]
        authors: set[str] = set()
        forwards: list[str] = []
        replies: list[str] = []
        for handle in handles:
            msg = messages.get(handle)
            if msg is None:
                continue
            if msg.forward is not None:
                forwards.append(handle)
            elif author := msg.sender_user_id or msg.sender_platform_id or msg.sender_uin:
                authors.add(author)
            if msg.reply_to_source_message_id is not None:
                parent = index.reply_key_to_entry_key.get(reply_key(msg, msg.reply_to_source_message_id))
                if parent is not None:
                    parent_handle = index.by_entry_key[parent][0]
                    if parent_handle not in handles:
                        replies.append(f"{handle}->{parent_handle}")
        flags: list[str] = []
        if 0 < len(authors) <= 2:
            flags.append(f"CHECK_OVERGENERALIZE(speakers={len(authors)})")
        if forwards:
            flags.append(f"CHECK_FORWARD_ATTRIBUTION({','.join(forwards)})")
        if replies:
            flags.append(f"CHECK_REPLY_TARGET({','.join(replies)})")
        if flags:
            lines.append(f"- claim[{idx}]: {', '.join(flags)}")
    return "\n".join(lines) or "(none triggered; still verify every claim strictly against the evidence pack)"


def _patched_claim(patch: Mapping[str, object], previous: Mapping[str, object]) -> dict[str, object] | None:
    text = patch.get("text")
    limitations = patch.get("limitations", previous.get("limitations", []))
    if not isinstance(text, str) or not text.strip() or not isinstance(limitations, list):
        return None
    sources = patch.get("sources")
    if sources is None:
        # 省略 sources 时仍要保留行内引用原有的 context/contradicts 关系。
        inline = set(extract_inline_citation_handles(text))
        old_sources = previous.get("sources")
        sources = [
            src for src in old_sources
            if isinstance(src, Mapping) and src.get("source_id") in inline
        ] if isinstance(old_sources, list) else []
    if not isinstance(sources, list):
        return None
    claim: dict[str, object] = {"text": text, "sources": sources, "limitations": limitations}
    for key in ("finding", "criterion", "sufficiency"):
        if key in patch:
            claim[key] = patch[key]
    return claim


def apply_calibration_patch(
    raw: str,
    draft_payload: Mapping[str, object],
) -> tuple[Literal["unchanged", "patched", "full", "invalid"], str | None, int]:
    """解析并确定性应用 Surgical JSON Patch，兼容全量 `claims` 响应；任何异常返回 invalid 保底初版。"""

    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError):
        repaired = json_repair.repair_unescaped_json_quotes(raw)
        if repaired is None:
            return "invalid", None, 0
        decoded = json.loads(repaired[0])
    if not isinstance(decoded, Mapping):
        return "invalid", None, 0
    if "claims" in decoded:
        if not isinstance(decoded["claims"], list) or any(k in decoded for k in ("replace", "drop", "add")):
            return "invalid", None, 0
        return "full", raw, len(decoded["claims"])

    replacements = decoded.get("replace", [])
    drops = decoded.get("drop", [])
    additions = decoded.get("add", [])
    limitations = decoded.get("limitations")
    if not isinstance(replacements, list) or not isinstance(drops, list) or not isinstance(additions, list):
        return "invalid", None, 0
    if limitations is not None and (
        not isinstance(limitations, list) or not all(isinstance(x, str) for x in limitations)
    ):
        return "invalid", None, 0
    operations = len(replacements) + len(drops) + len(additions) + int(limitations is not None)
    if decoded.get("ok") is True and operations == 0:
        return "unchanged", None, 0
    if decoded.get("ok") is not False or not operations:
        return "invalid", None, 0

    draft = draft_payload.get("claims")
    if not isinstance(draft, list) or not all(isinstance(item, Mapping) for item in draft):
        return "invalid", None, 0
    claims = list(draft)
    changed: set[int] = set()
    for idx in drops:
        if type(idx) is not int or not 0 <= idx < len(claims) or idx in changed:
            return "invalid", None, 0
        changed.add(idx)
        claims[idx] = None
    for patch in replacements:
        if not isinstance(patch, Mapping):
            return "invalid", None, 0
        idx = patch.get("index")
        if type(idx) is not int or not 0 <= idx < len(claims) or idx in changed:
            return "invalid", None, 0
        changed.add(idx)
        replacement = _patched_claim(patch, claims[idx])
        if replacement is None:
            return "invalid", None, 0
        claims[idx] = replacement
    merged = [item for item in claims if item is not None]
    for patch in additions:
        if not isinstance(patch, Mapping) or (addition := _patched_claim(patch, {})) is None:
            return "invalid", None, 0
        merged.append(addition)
    if not merged:
        return "invalid", None, 0
    if limitations is None:
        limitations = draft_payload.get("limitations", [])
    return "patched", json.dumps({"claims": merged, "limitations": limitations}, ensure_ascii=False), operations
