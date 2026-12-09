"""独立证据校准的静态风险预检与确定性 Surgical JSON Patch 应用。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Literal

from trivae.query.calibration_evidence import _index_tool_results, _reply_key
from trivae.query.evidence import ToolResultRecord
from trivae.query.evidence.inline_citations import extract_inline_citation_handles
from trivae.query.json_repair import repair_unescaped_json_quotes

_OVERGENERALIZE_RE = re.compile(
    r"共识|一致认为|大家普遍|普遍认为|主流观点|主流做法|最主流|常见做法|常见折中|相当一部分|倾向判断|多数人|大家都|高性价比|通行做法|被提到最多|最省事|最典型|最值得关注|常有"
)
_FWD_LABEL_RE = re.compile(r"转发|转述|汇总|摘要|整理|转载|日报", re.IGNORECASE)
_TIME_OR_NUM_RE = re.compile(r"(?:\d{4}[-/年]\d{1,2}|\d{1,2}月\d{1,2}[日号]|免费|套餐|额度|折扣|学生|小时|分钟|起冲|限量|\$|￥)")


def build_static_risk_flags(
    draft_payload: Mapping[str, object],
    tool_results: tuple[ToolResultRecord, ...],
) -> str:
    """对初版 claims 执行零成本静态预检，向独立核验器高亮高风险声明索引。"""

    index = _index_tool_results(tool_results)
    handle_to_entry = {handle: entry_key for entry_key, (handle, _) in index.by_entry_key.items()}
    claims_raw = draft_payload.get("claims")
    claims_list = claims_raw if isinstance(claims_raw, list) else []
    flag_lines: list[str] = []
    for idx, raw_claim in enumerate(claims_list):
        if not isinstance(raw_claim, Mapping):
            continue
        text = str(raw_claim.get("text", ""))
        raw_sources = raw_claim.get("sources")
        sources = (
            [
                str(s["source_id"]) if isinstance(s, Mapping) and "source_id" in s else str(s)
                for s in raw_sources
            ]
            if isinstance(raw_sources, list)
            else []
        )
        flags: list[str] = []
        distinct_authors: set[str] = set()
        has_forward = False
        unlinked_replies: list[str] = []
        source_set = set(sources)
        for s in sources:
            ek_opt = handle_to_entry.get(s)
            if ek_opt is None:
                continue
            msg = index.by_entry_key[ek_opt][1].message
            author = msg.sender_name or msg.sender_user_id or "unknown"
            if msg.forward is not None:
                has_forward = True
            else:
                distinct_authors.add(author)
            if msg.reply_to_source_message_id is not None:
                pk = index.reply_key_to_entry_key.get(_reply_key(msg, msg.reply_to_source_message_id))
                if pk is not None and pk in index.by_entry_key:
                    p_handle = index.by_entry_key[pk][0]
                    if p_handle not in source_set:
                        unlinked_replies.append(f"{s}->{p_handle}")
        if _OVERGENERALIZE_RE.search(text) and len(distinct_authors) <= 2:
            flags.append(f"OVERGENERALIZE(speakers={len(distinct_authors)})")
        if has_forward and not _FWD_LABEL_RE.search(text):
            flags.append("UNLABELED_FORWARD")
        if unlinked_replies:
            flags.append(f"CHECK_REPLY_TARGET({','.join(unlinked_replies[:3])})")
        if _TIME_OR_NUM_RE.search(text):
            flags.append("CHECK_DATE_OR_NUMERIC")
        if flags:
            flag_lines.append(f"- claim[{idx}]: {', '.join(flags)}")
    if not flag_lines:
        return "(none triggered; still verify every claim strictly against the evidence pack)"
    return "\n".join(flag_lines)


def apply_calibration_patch(
    raw: str,
    draft_payload: Mapping[str, object],
) -> tuple[Literal["unchanged", "patched", "full", "invalid"], str | None, int]:
    """解析并确定性应用 Surgical JSON Patch，兼容全量 `claims` 响应；任何异常返回 invalid 保底初版。"""

    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError):
        repaired = repair_unescaped_json_quotes(raw)
        if repaired is None:
            return "invalid", None, 0
        try:
            decoded = json.loads(repaired[0])
        except (TypeError, ValueError):
            return "invalid", None, 0
    if not isinstance(decoded, Mapping):
        return "invalid", None, 0
    if "claims" in decoded:
        return "full", raw, len(decoded["claims"]) if isinstance(decoded["claims"], list) else 0

    replace_items = decoded.get("replace") or []
    drop_items = decoded.get("drop") or []
    add_items = decoded.get("add") or []
    new_limitations = decoded.get("limitations")
    if (
        decoded.get("ok") is True
        and not replace_items
        and not drop_items
        and not add_items
        and new_limitations is None
    ):
        return "unchanged", None, 0

    if not isinstance(replace_items, list) or not isinstance(drop_items, list) or not isinstance(add_items, list):
        return "invalid", None, 0
    if new_limitations is not None and (
        not isinstance(new_limitations, list) or not all(isinstance(x, str) for x in new_limitations)
    ):
        return "invalid", None, 0
    draft_claims = draft_payload.get("claims")
    if not isinstance(draft_claims, list):
        return "invalid", None, 0
    claims: list[dict[str, object]] = [dict(item) for item in draft_claims if isinstance(item, Mapping)]
    claim_count = len(claims)

    drop_set: set[int] = set()
    for idx in drop_items:
        if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0 or idx >= claim_count:
            return "invalid", None, 0
        drop_set.add(idx)

    replaced_count = 0
    for patch in replace_items:
        if not isinstance(patch, Mapping):
            return "invalid", None, 0
        idx = patch.get("index")
        if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0 or idx >= claim_count or idx in drop_set:
            return "invalid", None, 0
        text = patch.get("text")
        raw_sources = patch.get("sources")
        if not isinstance(text, str) or not text.strip():
            return "invalid", None, 0
        if raw_sources is None:
            # Patch 省略 sources 时，为仍在正文中引用的 handle 保留初版的非 supports relation（如 context/contradicts）。
            inline_set = set(extract_inline_citation_handles(text))
            prev_sources = claims[idx].get("sources")
            sources: list[object] = (
                [
                    entry
                    for entry in prev_sources
                    if isinstance(entry, Mapping)
                    and isinstance(entry.get("source_id"), str)
                    and entry["source_id"] in inline_set
                ]
                if isinstance(prev_sources, list)
                else []
            )
        elif isinstance(raw_sources, list):
            sources = raw_sources
        else:
            return "invalid", None, 0
        lims = patch.get("limitations", claims[idx].get("limitations", []))
        if not isinstance(lims, list):
            return "invalid", None, 0
        replacement_claim: dict[str, object] = {"text": text, "sources": sources, "limitations": lims}
        for opt_key in ("finding", "criterion", "sufficiency"):
            if opt_key in patch:
                replacement_claim[opt_key] = patch[opt_key]
        claims[idx] = replacement_claim
        replaced_count += 1

    merged_claims = [claim for idx, claim in enumerate(claims) if idx not in drop_set]
    for added in add_items:
        if not isinstance(added, Mapping):
            return "invalid", None, 0
        text = added.get("text")
        raw_sources = added.get("sources")
        lims = added.get("limitations", [])
        if not isinstance(text, str) or not text.strip() or not isinstance(lims, list):
            return "invalid", None, 0
        if raw_sources is None:
            sources = []
        elif isinstance(raw_sources, list):
            sources = raw_sources
        else:
            return "invalid", None, 0
        added_claim: dict[str, object] = {"text": text, "sources": sources, "limitations": lims}
        for opt_key in ("finding", "criterion", "sufficiency"):
            if opt_key in added:
                added_claim[opt_key] = added[opt_key]
        merged_claims.append(added_claim)

    if not merged_claims:
        return "invalid", None, 0
    draft_lims = draft_payload.get("limitations")
    final_lims = list(new_limitations) if new_limitations is not None else (list(draft_lims) if isinstance(draft_lims, list) else [])
    patched_json = json.dumps({"claims": merged_claims, "limitations": final_lims}, ensure_ascii=False)
    patch_ops = replaced_count + len(drop_set) + len(add_items) + (1 if new_limitations is not None else 0)
    return "patched", patched_json, patch_ops
