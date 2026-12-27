from __future__ import annotations

import json
import logging
import re
from collections.abc import Collection
from pathlib import Path
from typing import Any

from trivae.digest.contracts import CATEGORIES, DigestExcerpt
from trivae.query.json_repair import repair_unescaped_json_quotes

logger = logging.getLogger(__name__)
_BATCH_HANDLE_LINE_RE = re.compile(r"^(m\d+)(?=[ :])", re.MULTILINE)


def _load_json_object(content: str | None) -> Any:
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
    root_error_message: str = "日报模型必须返回含 items 数组的 JSON 对象",
    unknown_source_message: str = "日报引用了本批输入之外的来源",
) -> list[dict[str, Any]]:
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        raise ValueError(root_error_message)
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
        seen_handles: set[str] = set()
        bound_sources: list[dict[str, str]] = []
        for reference in references:
            if not isinstance(reference, str) or reference not in lookup:
                raise ValueError(f"{unknown_source_message}：{reference!r}")
            if reference in seen_handles:
                continue
            seen_handles.add(reference)
            text, session_id, context_only = lookup[reference]
            bound_sources.append({"id": reference, "quote": text})
            has_new_source |= not context_only
            session_ids.add(session_id)
        if len(session_ids) > 1 and not (allow_cross_group_merged and merged):
            raise ValueError(f"日报条目「{item['title']}」混合了不同群的来源，请按群分别整理")
        if not has_new_source:
            logger.info("跳过仅含旧上下文依据的日报条目：%s（%s）", item["title"], ", ".join(sorted(seen_handles)))
            continue
        validated: dict[str, Any] = {
            "category": item["category"],
            "title": item["title"],
            "summary": item["summary"],
            "why_it_matters": item["why_it_matters"],
            "action": item["action"],
            "sources": bound_sources,
        }
        if merged:
            validated["merged"] = True
        items.append(validated)
    return items


def _validate_items(
    raw: Any,
    sources: dict[str, DigestExcerpt],
    *,
    allow_cross_group_merged: bool = False,
    root_error_message: str = "日报模型必须返回含 items 数组的 JSON 对象",
    unknown_source_message: str = "日报引用了本批输入之外的来源",
) -> list[dict[str, Any]]:
    lookup = {
        handle: (excerpt.text, excerpt.message.session_id, excerpt.context_only)
        for handle, excerpt in sources.items()
    }
    return _validate_items_against_lookup(
        raw,
        lookup,
        allow_cross_group_merged=allow_cross_group_merged,
        root_error_message=root_error_message,
        unknown_source_message=unknown_source_message,
    )


def parse_items(content: str | None, sources: dict[str, DigestExcerpt]) -> list[dict[str, Any]]:
    return _validate_items(_load_json_object(content), sources)


def parse_synthesis(
    content: str | None,
    sources: dict[str, DigestExcerpt],
    allowed_handles: Collection[str],
) -> list[dict[str, Any]]:
    missing = [handle for handle in allowed_handles if handle not in sources]
    if missing:
        raise ValueError(f"日报综合候选编号不在快照中：{missing[0]!r}")
    allowed_sources = {handle: sources[handle] for handle in allowed_handles}
    return _validate_items(
        _load_json_object(content),
        allowed_sources,
        allow_cross_group_merged=True,
        root_error_message="日报综合必须返回含items数组的JSON对象",
        unknown_source_message="日报综合引用了候选之外的编号",
    )


def count_completed_batches(directory: Path) -> int:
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
