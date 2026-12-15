"""管理后台长期记忆 API（/api/admin/memory/*）：只读查看、过期清理、状态切换与版本回滚。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal, cast

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from trivae.bootstrap.application import TrivaeApplication
from trivae.capabilities.search_memory import default_memory_database_path
from trivae.memory.contracts import MEMORY_KINDS, MEMORY_STATUSES, MemoryKind, MemoryStatus
from trivae.memory.readonly import (
    count_entries_readonly,
    ensure_separate_memory_database,
    get_entry_readonly,
    list_entries_readonly,
    list_revisions_readonly,
    list_runs_readonly,
)
from trivae.memory.store import SQLiteMemoryStore

from .admin_auth import AdminAuthGate


class MemoryStatusUpdateRequest(BaseModel):
    status: Literal["active", "archived"]


def _resolve_app_memory_db(application: TrivaeApplication) -> Path:
    tool = application.capability_registry.get("search_memory")
    capability = getattr(tool, "capability", None)
    configured = getattr(capability, "memory_database", None)
    candidate = configured if isinstance(configured, Path) else default_memory_database_path(application.store.database_path)
    return ensure_separate_memory_database(application.store.database_path, candidate)


def mount_admin_memory_routes(router: APIRouter, application: TrivaeApplication, auth: AdminAuthGate) -> None:
    """挂载长期记忆后台接口，列表与详情全程只读、不建空记忆库。"""

    @router.get("/memory/entries")
    async def admin_list_memory_entries(
        request: Request,
        session_id: str | None = None,
        status: str | None = None,
        kind: str | None = None,
        query: str | None = None,
        limit: int = Query(default=60, ge=1, le=200),
    ) -> dict[str, object]:
        auth.require(request)
        if status is not None and status not in MEMORY_STATUSES:
            raise HTTPException(400, detail={"error_code": "INVALID_MEMORY_STATUS", "message": f"未知状态: {status}"})
        if kind is not None and kind not in MEMORY_KINDS:
            raise HTTPException(400, detail={"error_code": "INVALID_MEMORY_KIND", "message": f"未知类型: {kind}"})

        memory_db = _resolve_app_memory_db(application)
        sessions = await asyncio.to_thread(application.list_sessions)
        session_items = [{"session_id": s.session_id, "name": s.name} for s in sessions]
        session_names = {s.session_id: s.name for s in sessions}
        if not memory_db.is_file():
            return {
                "initialized": False,
                "total": 0,
                "sessions": session_items,
                "items": [],
                "recent_runs": [],
            }

        entries = await asyncio.to_thread(
            list_entries_readonly,
            memory_db,
            session_id=session_id or None,
            status=cast(MemoryStatus | None, status),
            kind=cast(MemoryKind | None, kind),
            query=query,
            limit=limit,
        )
        total = await asyncio.to_thread(
            count_entries_readonly,
            memory_db,
            session_id=session_id or None,
            status=cast(MemoryStatus | None, status),
            kind=cast(MemoryKind | None, kind),
            query=query,
        )
        runs = await asyncio.to_thread(list_runs_readonly, memory_db, limit=10)
        return {
            "initialized": True,
            "total": total,
            "sessions": session_items,
            "items": [
                {**entry.to_dict(), "session_name": session_names.get(entry.session_id, entry.session_id)}
                for entry in entries
            ],
            "recent_runs": [
                {**run, "session_name": session_names.get(str(run.get("session_id", "")), str(run.get("session_id", "")))}
                for run in runs
            ],
        }

    @router.get("/memory/entries/{entry_id}")
    async def admin_memory_entry_detail(entry_id: str, request: Request) -> dict[str, object]:
        auth.require(request)
        memory_db = _resolve_app_memory_db(application)
        entry = await asyncio.to_thread(get_entry_readonly, memory_db, entry_id)
        if entry is None:
            raise HTTPException(404, detail={"error_code": "MEMORY_NOT_FOUND", "message": f"记忆卡片不存在: {entry_id}"})
        revisions = await asyncio.to_thread(list_revisions_readonly, memory_db, entry_id=entry_id, limit=30)
        sessions = {s.session_id: s.name for s in await asyncio.to_thread(application.list_sessions)}
        return {
            "entry": {**entry.to_dict(), "session_name": sessions.get(entry.session_id, entry.session_id)},
            "revisions": [rev.to_dict() for rev in revisions],
        }

    @router.post("/memory/expire")
    async def admin_expire_memories(request: Request) -> dict[str, object]:
        auth.require(request)
        memory_db = _resolve_app_memory_db(application)
        if not memory_db.is_file():
            return {"initialized": False, "expired": 0}

        def _expire() -> int:
            with SQLiteMemoryStore(memory_db) as store:
                return store.expire_stale_entries()

        expired = await asyncio.to_thread(_expire)
        application.control_store.record_event(
            level="info", category="memory", message=f"清理过期长期记忆卡片：{expired} 条"
        )
        return {"initialized": True, "expired": expired}

    @router.post("/memory/entries/{entry_id}/status")
    async def admin_update_memory_status(
        entry_id: str, payload: MemoryStatusUpdateRequest, request: Request
    ) -> dict[str, object]:
        auth.require(request)
        memory_db = _resolve_app_memory_db(application)
        if not memory_db.is_file():
            raise HTTPException(404, detail={"error_code": "MEMORY_NOT_INITIALIZED", "message": "尚未初始化记忆库"})

        def _set_status() -> dict[str, object]:
            with SQLiteMemoryStore(memory_db) as store:
                updated = store.set_entry_status(entry_id, payload.status)
                return updated.to_dict()

        try:
            entry_dict = await asyncio.to_thread(_set_status)
        except ValueError as exc:
            code = 404 if "not found" in str(exc) else 400
            raise HTTPException(code, detail={"error_code": "MEMORY_STATUS_ERROR", "message": str(exc)}) from exc
        application.control_store.record_event(
            level="info", category="memory", message=f"更新记忆卡片 {entry_id} 状态为 {payload.status}"
        )
        return {"status": "ok", "entry": entry_dict}

    @router.post("/memory/revisions/{revision_id}/rollback")
    async def admin_rollback_memory_revision(revision_id: int, request: Request) -> dict[str, object]:
        auth.require(request)
        memory_db = _resolve_app_memory_db(application)
        if not memory_db.is_file():
            raise HTTPException(404, detail={"error_code": "MEMORY_NOT_INITIALIZED", "message": "尚未初始化记忆库"})

        def _rollback() -> dict[str, object] | None:
            with SQLiteMemoryStore(memory_db) as store:
                restored = store.rollback_revision(revision_id)
                return None if restored is None else restored.to_dict()

        try:
            restored_dict = await asyncio.to_thread(_rollback)
        except ValueError as exc:
            code = 404 if "not found" in str(exc) else 400
            raise HTTPException(code, detail={"error_code": "MEMORY_ROLLBACK_ERROR", "message": str(exc)}) from exc
        application.control_store.record_event(
            level="info", category="memory", message=f"回滚长期记忆变更 revision #{revision_id}"
        )
        return {"status": "rolled_back", "entry": restored_dict}
