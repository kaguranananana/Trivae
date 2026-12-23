"""管理后台 HTTP API 路由（/api/admin/*）。"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from dataclasses import asdict
from typing import Any, Literal, cast

from fastapi import APIRouter, Body, HTTPException, Query, Request, Response
from pydantic import BaseModel

from trivae.bootstrap.application import TrivaeApplication
from trivae.capabilities.web_search import is_web_capability_ready
from trivae.config.models import ModelConfigurationError, load_model_catalog
from trivae.config.runtime_control import RuntimeControlError
from trivae.config.settings import SettingsError
from trivae.digest.mail import MailNotSubmittedError
from trivae.observability.admin_reader import (
    list_traces_summary,
    project_trace_admin_detail,
    summarize_trace_usage,
)
from trivae.observability.sqlite import ImportDiagnosticsError, TraceStoreError
from trivae.observability.text import TraceTextLogError, format_trace_text

from .admin_auth import AdminAuthGate
from .admin_chatgpt import mount_admin_chatgpt_routes
from .admin_digest import digest_overview_summary, mount_admin_digest_routes
from .admin_import import rebuild_lexical, upload_qce
from .admin_memory import mount_admin_memory_routes
from .admin_models import (
    check_web_model,
    delete_model_profile,
    models_catalog_lock,
    project_config,
    require_selectable,
    save_models,
)
from .admin_ops import (
    VALID_SEMANTIC_MODES,
    SemanticJobMode,
    SemanticUpdateRunner,
    collect_group_stats,
    collect_groups_dashboard,
    collect_notifications_status,
    onebot_admin_action,
    send_admin_test_mail,
)
from .system_status import (
    OneBotQRCodeError,
    SystemStatusConfig,
    collect_system_status,
    probe_onebot_health,
    read_onebot_qrcode,
    refresh_onebot_qrcode,
)

_POSITIVE_INT_RE = re.compile(r"^[1-9][0-9]*$")


class AdminLoginRequest(BaseModel):
    password: str


def create_admin_router(
    application: TrivaeApplication,
    *,
    allow_local: bool,
    system_status_config: SystemStatusConfig,
    admin_password: str | None = None,
) -> APIRouter:
    """构造 /admin 子路由（挂载在 /api 下成为 /api/admin/*）并绑定门禁、运行时控制面与 Trace/运维视图。"""

    router = APIRouter(prefix="/admin")
    auth = AdminAuthGate(allow_local=allow_local, password=admin_password)
    semantic_runner = SemanticUpdateRunner(application.store.database_path, application.control_store)
    digest_runner = mount_admin_digest_routes(router, application, auth)

    @router.post("/imports/qce")
    async def import_qce(request: Request) -> dict[str, object]:
        auth.require(request)
        return await upload_qce(request, application.store.database_path)

    @router.post("/imports/lexical")
    def build_lexical(request: Request) -> dict[str, int]:
        auth.require(request)
        if request.headers.get("content-type") != "application/json":
            raise HTTPException(415, "需要 JSON 请求")
        return rebuild_lexical(application.store.database_path)

    @router.get("/imports/diagnostics")
    async def admin_import_diagnostics(
        request: Request,
        limit: int = Query(default=30, ge=1, le=100),
    ) -> dict[str, object]:
        auth.require(request)
        try:
            projection = await asyncio.to_thread(application.read_import_diagnostics)
        except ImportDiagnosticsError as exc:
            raise HTTPException(503, detail={"error_code": "IMPORT_DIAGNOSTICS_FAILED", "message": str(exc)}) from exc
        newest = list(reversed(projection.batches))[:limit]
        return {
            "total": len(projection.batches),
            "batches": [
                {**asdict(batch), "errors": [asdict(err) for err in batch.errors[:50]]}
                for batch in newest
            ],
        }

    @router.get("/auth/status")
    def admin_auth_status(request: Request) -> dict[str, object]:
        return auth.status_payload(request)

    @router.post("/auth/login")
    def admin_auth_login(payload: AdminLoginRequest, request: Request, response: Response) -> dict[str, object]:
        if auth.is_local_only_blocked_for(request):
            raise HTTPException(
                status_code=403,
                detail={"error_code": "ADMIN_LOCAL_ONLY", "message": "未配置 TRIVAE_ADMIN_PASSWORD，禁止远程或反代免密登录"},
            )
        if not auth.password_configured:
            return {"status": "ok", "auth_required": False, "authenticated": True}
        if not auth.verify_password(payload.password):
            raise HTTPException(
                status_code=401,
                detail={"error_code": "ADMIN_INVALID_PASSWORD", "message": "管理口令不正确"},
            )
        is_https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        auth.set_session_cookie(response, secure=is_https)
        return {"status": "ok", "auth_required": True, "authenticated": True}

    @router.post("/auth/logout")
    def admin_auth_logout(response: Response) -> dict[str, object]:
        auth.clear_session_cookie(response)
        return {"status": "ok"}

    @router.get("/overview")
    async def admin_overview(request: Request) -> dict[str, object]:
        auth.require(request)
        status_payload = await asyncio.to_thread(
            collect_system_status,
            application,
            system_status_config,
            allow_qr=True,
        )
        config = application.control_store.read_config()
        usage = await asyncio.to_thread(summarize_trace_usage, application.store.database_path, days=7)
        notifications = await asyncio.to_thread(collect_notifications_status)
        events = application.control_store.list_events(limit=12)
        digest_summary = await asyncio.to_thread(digest_overview_summary, application, digest_runner)
        return {
            "system": status_payload,
            **project_config(config),
            "semantic_job": semantic_runner.status(),
            "digest": digest_summary,
            "web_search": {
                "available": is_web_capability_ready(application.capability_registry),
                "provider": "tinyfish",
            },
            "notifications": notifications,
            "usage_7d": usage.get("totals", {}),
            "recent_events": events,
        }

    @router.get("/config")
    def admin_get_config(request: Request) -> dict[str, object]:
        auth.require(request)
        return project_config(application.control_store.read_config())

    @router.post("/models/check")
    async def admin_check_model(request: Request) -> dict[str, str]:
        auth.require(request)
        content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if content_type != "application/json":
            raise HTTPException(415, "需要 JSON 请求")
        raw_body = await request.body()
        profile_id: str | None = None
        if raw_body.strip():
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise HTTPException(400, "请求体必须是合法 JSON") from exc
            if not isinstance(parsed, dict):
                raise HTTPException(400, "请求体必须是 JSON 对象")
            raw_pid = parsed.get("profile_id")
            if raw_pid is not None and not isinstance(raw_pid, str):
                raise HTTPException(400, "profile_id 必须是文本")
            profile_id = raw_pid
        return await check_web_model(application.control_store.read_config(), profile_id=profile_id)

    @router.post("/models")
    def admin_save_model(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, object]:
        auth.require(request)
        save_models(application.control_store.read_config(), payload, profile=True)
        application.control_store.record_event(level="info", category="config", message="更新模型目录")
        return project_config(application.control_store.read_config())

    @router.delete("/models/{profile_id}")
    def admin_delete_model(
        profile_id: str,
        request: Request,
        revision: str = Query(...),
    ) -> dict[str, object]:
        auth.require(request)
        delete_model_profile(application.control_store, profile_id=profile_id, revision=revision)
        application.control_store.record_event(level="info", category="config", message=f"删除模型配置（{profile_id}）")
        return project_config(application.control_store.read_config())

    @router.patch("/config")
    def admin_patch_config(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, object]:
        auth.require(request)
        if "models" in payload:
            save_models(application.control_store.read_config(), payload, profile=False)
            message = "更新网页、QQ 与日报模型设置"
        elif set(payload) == {"digest"}:
            try:
                saved = application.control_store.update_config(payload, validate_models=False)
            except RuntimeControlError as exc:
                raise HTTPException(400, detail={"error_code": "INVALID_ADMIN_CONFIG", "message": str(exc)}) from exc
            raw_digest = payload.get("digest")
            digest_patch: dict[str, Any] = raw_digest if isinstance(raw_digest, dict) else {}
            if "preferences" in digest_patch and "schedule_paused" not in digest_patch:
                message = "更新日报阅读偏好"
            else:
                message = "已暂停放行定时日报" if saved.digest.schedule_paused else "已允许定时日报执行"
        else:
            try:
                if set(payload) != {"onebot"}:
                    raise RuntimeControlError("请指定需要修改的配置")
                changes = payload["onebot"]
                if isinstance(changes, dict) and "groups" in changes:
                    raise RuntimeControlError("请通过分群接口修改群聊规则")
                saved = application.control_store.update_config(payload, validate_models=False)
            except RuntimeControlError as exc:
                raise HTTPException(400, detail={"error_code": "INVALID_ADMIN_CONFIG", "message": str(exc)}) from exc
            message = f"更新 QQ 全局设置（v{saved.version}）"
        application.control_store.record_event(level="info", category="config", message=message)
        return project_config(application.control_store.read_config())

    @router.get("/groups")
    async def admin_groups(request: Request, include_stats: bool = True) -> dict[str, object]:
        auth.require(request)
        try:
            return await asyncio.to_thread(
                collect_groups_dashboard, application, application.control_store, include_stats=include_stats,
            )
        except ValueError as exc:
            raise HTTPException(400, "请检查 QQ 群号和成员名单格式") from exc

    @router.get("/groups/stats")
    def admin_group_stats(request: Request) -> dict[str, dict[str, int | None]]:
        auth.require(request)
        try:
            return collect_group_stats(application.store.database_path)
        except sqlite3.Error as exc:
            raise HTTPException(503, "无法读取消息统计") from exc

    @router.get("/onebot/groups")
    def admin_onebot_groups(request: Request) -> dict[str, object]:
        auth.require(request)
        code, body = onebot_admin_action(system_status_config.onebot_health_url, "groups")
        if code >= 400:
            return {"error": body}
        return collect_groups_dashboard(application, application.control_store, include_stats=False, directory=body)

    @router.patch("/groups/{group_id}")
    def admin_patch_group(
        group_id: str,
        request: Request,
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, object]:
        auth.require(request)
        gid = group_id.strip()
        if not _POSITIVE_INT_RE.fullmatch(gid):
            raise HTTPException(
                status_code=400,
                detail={"error_code": "INVALID_GROUP_ID", "message": f"非法 QQ 群号：{group_id!r}"},
            )
        try:
            if payload.get("model_id") is not None:
                if not isinstance(payload["model_id"], str):
                    raise RuntimeControlError("模型 ID 无效")
                # 与模型删除共享目录锁，防止并发删除与分群绑定交叉产生悬空引用。
                with models_catalog_lock() as catalog_path:
                    require_selectable(load_model_catalog(catalog_path), payload["model_id"])
                    saved = application.control_store.update_config({"onebot": {"groups": {gid: payload}}}, validate_models=False)
            else:
                saved = application.control_store.update_config({"onebot": {"groups": {gid: payload}}}, validate_models=False)
        except (RuntimeControlError, ModelConfigurationError, SettingsError) as exc:
            raise HTTPException(
                status_code=400,
                detail={"error_code": "INVALID_GROUP_RULE", "message": str(exc)},
            ) from exc
        rule = saved.onebot.groups.get(gid)
        ingest_label = "继承默认" if (rule is None or rule.ingest_enabled is None) else ("开" if rule.ingest_enabled else "关")
        digest_label = "默认开" if (rule is None or rule.digest_enabled is None) else ("开" if rule.digest_enabled else "关")
        if rule is not None and rule.should_digest() and rule.effective_digest_priority() == "priority":
            digest_label += "/重点"
        application.control_store.record_event(
            level="info",
            category="group_policy",
            message=f"更新群 {gid} 策略（采集={ingest_label}，日报={digest_label}，回复={rule.reply_mode if rule and rule.reply_mode else '默认'}）",
            detail={"group_id": gid, "rule": None if rule is None else rule.to_dict()},
        )
        return {"group_id": gid, "version": saved.version, "rule": None if rule is None else rule.to_dict()}

    @router.get("/onebot-qrcode")
    async def admin_onebot_qrcode(request: Request) -> Response:
        auth.require(request)
        if not system_status_config.qr_configured:
            raise HTTPException(
                status_code=404,
                detail={"error_code": "QR_NOT_CONFIGURED", "message": "未配置 OneBot 二维码读取来源"},
            )
        if system_status_config.onebot_health_url is not None:
            health = await asyncio.to_thread(probe_onebot_health, system_status_config.onebot_health_url)
            if health.get("status") == "online":
                raise HTTPException(
                    status_code=409,
                    detail={"error_code": "ONEBOT_ALREADY_ONLINE", "message": "NapCat 已在线，无需扫码"},
                )
        try:
            png_bytes, updated_at_ms = await asyncio.to_thread(read_onebot_qrcode, system_status_config)
        except OneBotQRCodeError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"error_code": exc.error_code, "message": exc.message},
            ) from exc
        headers = {"Cache-Control": "no-store"}
        if updated_at_ms is not None:
            headers["X-QR-Updated-At"] = str(updated_at_ms)
        return Response(content=png_bytes, media_type="image/png", headers=headers)

    @router.post("/onebot-qrcode/refresh")
    async def admin_refresh_onebot_qrcode(request: Request) -> Response:
        auth.require(request)
        if not system_status_config.qr_configured:
            raise HTTPException(
                status_code=404,
                detail={"error_code": "QR_NOT_CONFIGURED", "message": "未配置 OneBot 二维码读取来源"},
            )
        if system_status_config.onebot_health_url is not None:
            health = await asyncio.to_thread(probe_onebot_health, system_status_config.onebot_health_url)
            if health.get("status") == "online":
                raise HTTPException(
                    status_code=409,
                    detail={"error_code": "ONEBOT_ALREADY_ONLINE", "message": "NapCat 已在线，无需扫码"},
                )
        try:
            png_bytes, updated_at_ms = await asyncio.to_thread(refresh_onebot_qrcode, system_status_config)
        except OneBotQRCodeError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"error_code": exc.error_code, "message": exc.message},
            ) from exc
        headers = {"Cache-Control": "no-store"}
        if updated_at_ms is not None:
            headers["X-QR-Updated-At"] = str(updated_at_ms)
        return Response(content=png_bytes, media_type="image/png", headers=headers)

    @router.post("/onebot/backfill")
    async def admin_trigger_backfill(request: Request) -> dict[str, object]:
        auth.require(request)
        code, body = await asyncio.to_thread(onebot_admin_action, system_status_config.onebot_health_url, "backfill")
        if code >= 400:
            raise HTTPException(status_code=code, detail=body)
        return body

    @router.get("/semantic/update")
    def admin_semantic_status(request: Request) -> dict[str, object]:
        auth.require(request)
        return semantic_runner.status()

    @router.post("/semantic/update")
    async def admin_trigger_semantic_update(request: Request) -> dict[str, object]:
        auth.require(request)
        raw_body = await request.body()
        mode: SemanticJobMode = "update"
        if raw_body.strip():
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise HTTPException(400, detail={"error_code": "INVALID_SEMANTIC_MODE", "message": "请求体必须是合法 JSON"}) from exc
            if not isinstance(parsed, dict):
                raise HTTPException(400, detail={"error_code": "INVALID_SEMANTIC_MODE", "message": "请求体必须是 JSON 对象"})
            raw_mode = parsed.get("mode", "update")
            if not isinstance(raw_mode, str) or raw_mode not in VALID_SEMANTIC_MODES:
                raise HTTPException(400, detail={"error_code": "INVALID_SEMANTIC_MODE", "message": f"不支持的索引模式：{raw_mode!r}"})
            mode = cast(SemanticJobMode, raw_mode)
        started, job_status = semantic_runner.trigger(mode=mode)
        return {"started": started, "job": job_status}

    @router.get("/traces")
    async def admin_list_traces(
        request: Request,
        limit: int = Query(default=40, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        channel: str | None = None,
        status: str | None = None,
        group_id: str | None = None,
        query: str | None = None,
    ) -> dict[str, object]:
        auth.require(request)
        return await asyncio.to_thread(
            list_traces_summary,
            application.store.database_path,
            limit=limit,
            offset=offset,
            channel=channel,
            status=status,
            group_id=group_id,
            query_text=query,
        )

    @router.get("/traces/{trace_id}")
    async def admin_trace_detail(trace_id: str, request: Request) -> dict[str, object]:
        auth.require(request)
        try:
            stored = await asyncio.to_thread(application._trace_store.read_trace, trace_id)
        except TraceStoreError as exc:
            raise HTTPException(
                status_code=404,
                detail={"error_code": "TRACE_NOT_FOUND", "message": str(exc)},
            ) from exc
        return await asyncio.to_thread(
            project_trace_admin_detail,
            stored,
            canonical_database_path=application.store.database_path,
        )

    @router.get("/traces/{trace_id}/export")
    async def admin_export_trace(
        trace_id: str,
        request: Request,
        view: Literal["transcript", "raw"] = Query(default="transcript"),
        context: Literal["delta", "full"] = Query(default="delta"),
    ) -> Response:
        auth.require(request)
        if view == "raw" and context != "delta":
            raise HTTPException(400, detail={"error_code": "INVALID_EXPORT_OPTIONS", "message": "raw 视图不支持 full 上下文"})
        try:
            stored = await asyncio.to_thread(application._trace_store.read_trace, trace_id)
            content = await asyncio.to_thread(format_trace_text, stored, view=view, context_mode=context)
        except TraceStoreError as exc:
            raise HTTPException(404, detail={"error_code": "TRACE_NOT_FOUND", "message": str(exc)}) from exc
        except (TraceTextLogError, ValueError) as exc:
            raise HTTPException(400, detail={"error_code": "TRACE_EXPORT_FAILED", "message": str(exc)}) from exc
        safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", stored.trace_id).strip("_") or "trace"
        filename = f"{safe_id}.{view}.log"
        return Response(
            content=content,
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
        )

    @router.get("/usage")
    async def admin_usage(
        request: Request,
        days: int = Query(default=7, ge=1, le=30),
    ) -> dict[str, object]:
        auth.require(request)
        trace_usage = await asyncio.to_thread(summarize_trace_usage, application.store.database_path, days=days)
        reply_history = application.control_store.daily_reply_history(days=days)
        return {**trace_usage, "qq_reply_history": reply_history}

    @router.get("/events")
    def admin_events(
        request: Request,
        limit: int = Query(default=60, ge=1, le=200),
        category: str | None = None,
        level: str | None = None,
    ) -> dict[str, object]:
        auth.require(request)
        return {"items": application.control_store.list_events(limit=limit, category=category, level=level)}

    @router.get("/notifications")
    async def admin_notifications(request: Request) -> dict[str, object]:
        auth.require(request)
        return await asyncio.to_thread(collect_notifications_status)

    @router.post("/notifications/test")
    async def admin_send_test_mail(request: Request) -> dict[str, object]:
        auth.require(request)
        try:
            return await asyncio.to_thread(send_admin_test_mail, application.control_store)
        except (ValueError, MailNotSubmittedError) as exc:
            raise HTTPException(
                status_code=400,
                detail={"error_code": "MAIL_SEND_FAILED", "message": str(exc)},
            ) from exc

    mount_admin_chatgpt_routes(router, application, auth)
    mount_admin_memory_routes(router, application, auth)
    return router


__all__ = ["create_admin_router"]
