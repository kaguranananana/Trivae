"""日报结构校验、原文摘录绑定与已完成批次进度统计（单一真源）。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from trivae.digest.contracts import CATEGORIES, DigestExcerpt
from trivae.query.json_repair import repair_unescaped_json_quotes

_BATCH_HANDLE_LINE_RE = re.compile(r"^(m\d+)(?=[ :])", re.MULTILINE)


def _load_json_object(content: str | None) -> Any:
    """优先标准解析；仅当对字符串内未转义引号补反斜杠后可严格解码为对象时复用修复器。"""

    text = content if content is not None else ""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        repaired = repair_unescaped_json_quotes(text)
        if repaired is None:
            raise
        return json.loads(repaired[0])


def _validate_items_against_lookup(
    raw: Any,
    lookup: dict[str, tuple[str, str, bool]],
    *,
    allow_cross_group_merged: bool = False,
) -> list[dict[str, Any]]:
    """统一校验条目结构与连续原文摘录；lookup 映射 handle -> (text, session_id, context_only)。"""

    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        raise ValueError("日报模型必须返回含 items 数组的 JSON 对象")
    items: list[dict[str, Any]] = []
    for item in raw["items"]:
        if not isinstance(item, dict) or item.get("category") not in CATEGORIES:
            raise ValueError("日报条目缺少合法方向")
        merged = item.get("merged", False)
        if not isinstance(merged, bool):
            raise ValueError("日报条目 merged 字段必须为布尔值")
        for field in ("title", "summary", "why_it_matters", "action"):
            if not isinstance(item.get(field), str) or (field != "action" and not item[field].strip()):
                raise ValueError(f"日报条目字段不合法：{field}")
        references = item.get("sources")
        if not isinstance(references, list) or not references:
            raise ValueError("日报条目必须附原文来源")
        has_new_source = False
        session_ids: set[str] = set()
        for reference in references:
            if not isinstance(reference, dict) or reference.get("id") not in lookup:
                raise ValueError("日报引用了本批输入之外的来源")
            handle = str(reference["id"])
            text, session_id, context_only = lookup[handle]
            quote = reference.get("quote")
            if not isinstance(quote, str) or not quote.strip() or quote not in text:
                raise ValueError(f"日报引用摘录与原文不符：{handle}")
            has_new_source |= not context_only
            session_ids.add(session_id)
        if len(session_ids) > 1 and not (allow_cross_group_merged and merged):
            raise ValueError("日报条目混合了不同群的来源，请按群分别整理")
        if not has_new_source:
            raise ValueError("日报条目只有旧上下文依据，不能冒充本期新增内容")
        validated = {key: item[key] for key in ("category", "title", "summary", "why_it_matters", "action", "sources")}
        if merged:
            validated["merged"] = True
        items.append(validated)
    return items


def _validate_items(
    raw: Any,
    sources: dict[str, DigestExcerpt],
    *,
    allow_cross_group_merged: bool = False,
) -> list[dict[str, Any]]:
    """批次与综合共用内容验证，综合先由主程序绑定已有摘录。"""

    lookup = {
        handle: (excerpt.text, excerpt.message.session_id, excerpt.context_only)
        for handle, excerpt in sources.items()
    }
    return _validate_items_against_lookup(raw, lookup, allow_cross_group_merged=allow_cross_group_merged)


def parse_items(content: str | None, sources: dict[str, DigestExcerpt]) -> list[dict[str, Any]]:
    """校验输出形状与原文引用；坏JSON、未知来源及编造摘录均明确失败。"""

    return _validate_items(_load_json_object(content), sources)


def parse_synthesis(
    content: str | None,
    sources: dict[str, DigestExcerpt],
    references: dict[str, dict[str, str]],
) -> list[dict[str, Any]]:
    """最终模型只选择引用编号；真实摘录由主程序绑定，不要求模型再抄一遍。"""

    raw = _load_json_object(content)
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        raise ValueError("日报综合必须返回含items数组的JSON对象")
    for item in raw["items"]:
        if not isinstance(item, dict) or not isinstance(item.get("sources"), list):
            raise ValueError("日报综合条目缺少引用编号数组")
        chosen = item["sources"]
        if any(not isinstance(reference, str) or reference not in references for reference in chosen):
            raise ValueError("日报综合引用了候选之外的编号")
        # 所选引用整体沿用通过验证的id与quote，模型不能改字、补字或替换标点。
        item["sources"] = [dict(references[reference]) for reference in chosen]
    return _validate_items(raw, sources, allow_cross_group_merged=True)


def count_completed_batches(directory: Path) -> int:
    """与断点续跑共用校验真源：仅统计已通过内容与批内来源校验的 batch-* 批次数。"""

    trace_path = directory / "trace.jsonl"
    if not trace_path.is_file():
        return 0
    try:
        lines = trace_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    verified: set[str] = set()
    stage_requests: dict[str, str] = {}
    latest_responses: dict[str, tuple[str | None, bool]] = {}
    has_stage_verified = False
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        stage = entry.get("stage")
        event = entry.get("event")
        if not isinstance(stage, str) or not stage.startswith("batch-"):
            continue
        if event == "stage_verified":
            verified.add(stage)
            has_stage_verified = True
        elif event == "reused_completed_stage":
            verified.add(stage)
        elif event == "request" and entry.get("attempt", 1) == 1 and isinstance(entry.get("prompt"), str):
            stage_requests[stage] = entry["prompt"]
        elif event == "response":
            observation = entry.get("observation")
            truncated = isinstance(observation, dict) and observation.get("finish_reason") == "length"
            latest_responses[stage] = (entry.get("content") if isinstance(entry.get("content"), str) else None, truncated)
    if has_stage_verified:
        return len(verified)
    # 兼容不含 stage_verified 标记的旧版 Trace（含旧版续跑及首批即失败的场景）：按各批自身来源范围逐批复验。
    inv_path = directory / "inventory.json"
    if not inv_path.is_file():
        return len(verified)
    try:
        inventory = json.loads(inv_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return len(verified)
    raw_messages = inventory.get("messages") if isinstance(inventory, dict) else None
    if not isinstance(raw_messages, list):
        return len(verified)
    lookup: dict[str, tuple[str, str, bool]] = {}
    for msg in raw_messages:
        if isinstance(msg, dict) and isinstance(msg.get("id"), str) and isinstance(msg.get("text"), str):
            lookup[msg["id"]] = (msg["text"], str(msg.get("session_id") or ""), bool(msg.get("context_only", False)))
    for stage, (content, truncated) in latest_responses.items():
        if stage in verified or truncated:
            continue
        if stage in stage_requests:
            allowed_handles = set(_BATCH_HANDLE_LINE_RE.findall(stage_requests[stage]))
            stage_lookup = {handle: lookup[handle] for handle in allowed_handles if handle in lookup}
        else:
            stage_lookup = lookup
        try:
            _validate_items_against_lookup(_load_json_object(content), stage_lookup)
        except (ValueError, json.JSONDecodeError):
            continue
        verified.add(stage)
    return len(verified)
