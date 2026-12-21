"""前台只读日报 API（/api/digests）：读取已生成的每日精选日报、置顶链接与可展开原文引用。"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

from trivae.bootstrap.application import TrivaeApplication
from trivae.digest.contracts import CATEGORIES
from trivae.digest.render import _RESOURCE_URL

_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,96}$")


def _digest_state_path(database_path: Path) -> Path:
    return database_path.with_name(f"{database_path.stem}.digest.sqlite3")


def _digest_output_dir(database_path: Path) -> Path:
    return database_path.parent / "digests"


def _report_day(report: dict[str, Any], fallback_day: str | None = None) -> str:
    delivery = report.get("delivery_day")
    if isinstance(delivery, str) and delivery.strip():
        return delivery.strip()
    if fallback_day:
        return fallback_day
    window_end = report.get("window_end")
    if isinstance(window_end, str):
        try:
            return (datetime.fromisoformat(window_end) - timedelta(milliseconds=1)).date().isoformat()
        except ValueError:
            pass
    return "未知日期"


def _load_report_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("items"), list):
        return None
    return parsed


def _read_state_runs(state_path: Path) -> list[dict[str, Any]]:
    if not state_path.is_file():
        return []
    try:
        with closing(sqlite3.connect(state_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'digest_runs'"
            ).fetchone()
            if has_table is None:
                return []
            rows = conn.execute(
                "SELECT run_id, day, status, report_directory, created_at, sent_at "
                "FROM digest_runs ORDER BY day DESC, created_at DESC LIMIT 60"
            ).fetchall()
            return [dict(row) for row in rows]
    except sqlite3.Error:
        return []


def _extract_item_groups(report: dict[str, Any]) -> list[str]:
    sources = report.get("sources")
    if not isinstance(sources, dict):
        return []
    seen: list[str] = []
    for item in report.get("items", []):
        if not isinstance(item, dict):
            continue
        for ref in item.get("sources", []):
            src = sources.get(ref.get("id")) if isinstance(ref, dict) else None
            group = str(src.get("group") or "").strip() if isinstance(src, dict) else ""
            if group and group not in seen:
                seen.append(group)
    return seen


def _list_digests_readonly(database_path: Path) -> list[dict[str, object]]:
    state_runs = _read_state_runs(_digest_state_path(database_path))
    digests_dir = _digest_output_dir(database_path)
    entries: list[dict[str, object]] = []
    seen_ids: set[str] = set()

    def _append(run_id: str, report: dict[str, Any], *, day: str | None, status: str, sent_at: str | None) -> None:
        if run_id in seen_ids:
            return
        seen_ids.add(run_id)
        items = [i for i in report.get("items", []) if isinstance(i, dict)]
        entries.append({
            "run_id": run_id,
            "day": _report_day(report, day),
            "status": status,
            "item_count": len(items),
            "group_count": int(report.get("group_count") or 0),
            "root_message_count": int(report.get("root_message_count") or 0),
            "window_start": str(report.get("window_start") or ""),
            "window_end": str(report.get("window_end") or ""),
            "sent_at": sent_at,
            "groups": _extract_item_groups(report),
            "preview_titles": [str(i.get("title") or "") for i in items[:4] if i.get("title")],
        })

    for row in state_runs:
        run_id = str(row.get("run_id") or "")
        report_dir = Path(str(row.get("report_directory") or ""))
        report = _load_report_json(report_dir / "report.json")
        if report is None:
            continue
        _append(
            run_id,
            report,
            day=str(row.get("day") or "") or None,
            status=str(row.get("status") or "ready"),
            sent_at=None if row.get("sent_at") is None else str(row["sent_at"]),
        )

    if digests_dir.is_dir():
        candidates = sorted(
            (p for p in digests_dir.iterdir() if p.is_dir() and _SAFE_RUN_ID_RE.fullmatch(p.name)),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for folder in candidates[:60]:
            if folder.name in seen_ids:
                continue
            report = _load_report_json(folder / "report.json")
            if report is None:
                continue
            status = "preview" if folder.name.startswith("preview-") else "ready"
            _append(folder.name, report, day=None, status=status, sent_at=None)

    entries.sort(key=lambda item: (str(item["day"]), str(item["window_end"]), str(item["run_id"])), reverse=True)
    return entries


def _hydrate_digest_detail(
    run_id: str,
    report: dict[str, Any],
    *,
    day: str | None,
    status: str,
    sent_at: str | None,
) -> dict[str, object]:
    raw_sources_val = report.get("sources")
    raw_sources: dict[str, Any] = raw_sources_val if isinstance(raw_sources_val, dict) else {}
    speakers: dict[tuple[str, str | None], str] = {}
    counts: dict[str, int] = {}
    for src in raw_sources.values():
        if not isinstance(src, dict):
            continue
        sid = str(src.get("session_id") or "")
        sender = None if src.get("sender") is None else str(src["sender"])
        key = (sid, sender)
        if key not in speakers:
            counts[sid] = counts.get(sid, 0) + 1
            speakers[key] = f"群友{counts[sid]}"

    enriched_items: list[dict[str, object]] = []
    for idx, item in enumerate(report.get("items", [])):
        if not isinstance(item, dict):
            continue
        category = str(item.get("category") or "tools")
        raw_refs_val = item.get("sources")
        raw_refs: list[Any] = raw_refs_val if isinstance(raw_refs_val, list) else []
        urls: list[str] = []
        resolved_sources: list[dict[str, object]] = []
        session_ids: list[str] = []
        group_names: list[str] = []
        for ref in raw_refs:
            if not isinstance(ref, dict):
                continue
            quote = str(ref.get("quote") or "")
            for url in _RESOURCE_URL.findall(quote):
                cleaned = url.rstrip(".,;，。；、")
                if cleaned and cleaned not in urls:
                    urls.append(cleaned)
            src_id = str(ref.get("id") or "")
            src = raw_sources.get(src_id) if isinstance(raw_sources, dict) else None
            if isinstance(src, dict):
                sid = str(src.get("session_id") or "")
                group = str(src.get("group") or sid)
                sender = None if src.get("sender") is None else str(src["sender"])
                if sid and sid not in session_ids:
                    session_ids.append(sid)
                if group and group not in group_names:
                    group_names.append(group)
                time_str = str(src.get("time") or "").replace("T", " ").removesuffix("+08:00")
                resolved_sources.append({
                    "id": src_id,
                    "session_id": sid,
                    "group": group,
                    "time": time_str,
                    "speaker": speakers.get((sid, sender), "群友"),
                    "context_only": bool(src.get("context_only", False)),
                    "quote": quote,
                })
        enriched_items.append({
            "index": idx,
            "category": category,
            "category_label": CATEGORIES.get(category, category),
            "title": str(item.get("title") or ""),
            "summary": str(item.get("summary") or ""),
            "why_it_matters": str(item.get("why_it_matters") or ""),
            "action": str(item.get("action") or ""),
            "urls": urls,
            "session_ids": session_ids,
            "groups": group_names,
            "sources": resolved_sources,
        })

    return {
        "run_id": run_id,
        "day": _report_day(report, day),
        "status": status,
        "sent_at": sent_at,
        "window_start": str(report.get("window_start") or ""),
        "window_end": str(report.get("window_end") or ""),
        "group_count": int(report.get("group_count") or 0),
        "root_message_count": int(report.get("root_message_count") or 0),
        "items": enriched_items,
    }


def _read_digest_detail_readonly(database_path: Path, run_id: str) -> dict[str, object] | None:
    if not _SAFE_RUN_ID_RE.fullmatch(run_id):
        return None
    for row in _read_state_runs(_digest_state_path(database_path)):
        if str(row.get("run_id") or "") == run_id:
            report_dir = Path(str(row.get("report_directory") or ""))
            report = _load_report_json(report_dir / "report.json")
            if report is not None:
                return _hydrate_digest_detail(
                    run_id,
                    report,
                    day=str(row.get("day") or "") or None,
                    status=str(row.get("status") or "ready"),
                    sent_at=None if row.get("sent_at") is None else str(row["sent_at"]),
                )
    digests_dir = _digest_output_dir(database_path).resolve()
    candidate_dir = (digests_dir / run_id).resolve()
    if candidate_dir.parent != digests_dir:
        return None
    report = _load_report_json(candidate_dir / "report.json")
    if report is None:
        return None
    status = "preview" if run_id.startswith("preview-") else "ready"
    return _hydrate_digest_detail(run_id, report, day=None, status=status, sent_at=None)


def mount_digest_routes(router: APIRouter, application: TrivaeApplication) -> None:
    """挂载前台只读日报接口，绝不初始化数据库或写入文件。"""

    @router.get("/digests")
    async def list_digests() -> dict[str, object]:
        items = await asyncio.to_thread(_list_digests_readonly, application.store.database_path)
        return {"items": items}

    @router.get("/digests/{run_id}")
    async def read_digest_detail(run_id: str) -> dict[str, object]:
        detail = await asyncio.to_thread(_read_digest_detail_readonly, application.store.database_path, run_id)
        if detail is None:
            raise HTTPException(
                status_code=404,
                detail={"error_code": "DIGEST_NOT_FOUND", "message": f"未找到日报：{run_id}"},
            )
        return detail
