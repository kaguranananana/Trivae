"""管理后台 ChatGPT 订阅账号管理路由（支持本机直连与 Mac 反向桥接双模式）。"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Request

from trivae.auth import (
    ChatGPTAuthError,
    ChatGPTAuthManager,
    ChatGPTAuthStore,
    bridge_auth_status,
    bridge_logout_account,
    bridge_select_account,
    bridge_start_login,
    chatgpt_bridge_url,
)
from trivae.bootstrap.application import TrivaeApplication

from .admin_auth import AdminAuthGate


async def _invalidate_chatgpt_runtimes(application: TrivaeApplication) -> None:
    """安全淘汰已缓存的 ChatGPT Runtime（在途查询不受中断，待最后一个使用者释放后关闭）。"""

    manager = getattr(application, "_runtime_manager", None)
    invalidate = getattr(manager, "invalidate_chatgpt", None)
    if not callable(invalidate):
        return
    result = invalidate()
    if inspect.isawaitable(result):
        await result


def _project_accounts(raw_accounts: object) -> list[dict[str, object]]:
    if not isinstance(raw_accounts, list):
        return []
    projected: list[dict[str, object]] = []
    for item in raw_accounts:
        if not isinstance(item, Mapping):
            continue
        account_id = item.get("account_id")
        if not isinstance(account_id, str) or not account_id:
            continue
        email = item.get("email") if isinstance(item.get("email"), str) else ""
        label = item.get("label") if isinstance(item.get("label"), str) else (email or account_id)
        expires_at = item.get("expires_at")
        projected.append(
            {
                "account_id": account_id,
                "email": email,
                "label": label,
                "signed_in": bool(item.get("signed_in")),
                "plan_usage_enabled": bool(item.get("plan_usage_enabled")),
                "expires_at": float(expires_at) if isinstance(expires_at, (int, float)) else None,
            }
        )
    return projected


def _format_payload(
    raw: Mapping[str, object],
    *,
    mode: str,
    bridge_online: bool | None,
    error: str | None = None,
    error_code: str | None = None,
    warning: str | None = None,
) -> dict[str, object]:
    selected = raw.get("selected_account") if isinstance(raw.get("selected_account"), str) else None
    active = raw.get("active_account") if isinstance(raw.get("active_account"), str) else selected
    raw_gen = raw.get("auth_generation")
    auth_gen = raw_gen if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) else None
    result: dict[str, object] = {
        "mode": mode,
        "bridge_online": bridge_online,
        "authenticated": bool(raw.get("authenticated")),
        "plan_usage_enabled": bool(raw.get("plan_usage_enabled")),
        "selected_account": selected,
        "active_account": active,
        "auth_generation": auth_gen,
        "accounts": _project_accounts(raw.get("accounts")),
        "login_in_progress": bool(raw.get("login_in_progress")),
        "last_login_error": raw.get("last_login_error") if isinstance(raw.get("last_login_error"), str) else None,
        "last_login_account_id": (
            raw.get("last_login_account_id") if isinstance(raw.get("last_login_account_id"), str) else None
        ),
        "error": error,
        "error_code": error_code,
    }
    if warning:
        result["warning"] = warning
    return result


def mount_admin_chatgpt_routes(
    router: APIRouter,
    application: TrivaeApplication,
    auth: AdminAuthGate,
) -> None:
    """挂载 /api/admin/chatgpt/* 账号查询、一键切号、浏览器授权登录与退出路由。"""

    local_lock = asyncio.Lock()
    local_login_tasks: set[asyncio.Task[None]] = set()
    local_login_in_progress = False
    local_last_login_error: str | None = None
    local_last_login_account_id: str | None = None
    last_observed_auth_key: tuple[object, object] | None = None

    async def _sync_observed_auth(payload: Mapping[str, object]) -> None:
        nonlocal last_observed_auth_key
        key = (payload.get("active_account"), payload.get("auth_generation"))
        if last_observed_auth_key is not None and key != last_observed_auth_key:
            await _invalidate_chatgpt_runtimes(application)
        last_observed_auth_key = key

    def _local_status() -> dict[str, object]:
        raw = ChatGPTAuthStore().status()
        return _format_payload(
            {
                **raw,
                "active_account": raw.get("selected_account"),
                "login_in_progress": local_login_in_progress,
                "last_login_error": local_last_login_error,
                "last_login_account_id": local_last_login_account_id,
            },
            mode="local",
            bridge_online=None,
        )

    def _resolve_bridge() -> str | None:
        try:
            return chatgpt_bridge_url()
        except ChatGPTAuthError as exc:
            raise HTTPException(
                status_code=400,
                detail={"error_code": exc.code, "message": str(exc)},
            ) from exc

    def _raise_auth_http(exc: ChatGPTAuthError) -> None:
        status_code = exc.status_code if exc.status_code in {400, 401, 404, 409, 502, 503} else 502
        if exc.code == "CHATGPT_BRIDGE_OFFLINE":
            status_code = 503
        elif exc.code in {"AUTH_REQUIRED", "AUTH_ACCOUNT_NOT_FOUND", "INVALID_REQUEST"}:
            status_code = 400
        elif exc.code == "AUTH_LOGIN_IN_PROGRESS":
            status_code = 409
        raise HTTPException(
            status_code=status_code,
            detail={"error_code": exc.code, "message": str(exc)},
        ) from exc

    @router.get("/chatgpt/accounts")
    async def admin_chatgpt_accounts(request: Request) -> dict[str, object]:
        auth.require(request)
        try:
            bridge = chatgpt_bridge_url()
        except ChatGPTAuthError as exc:
            return _format_payload(
                {},
                mode="bridge",
                bridge_online=False,
                error=str(exc),
                error_code=exc.code,
            )
        if bridge is not None:
            try:
                raw = await bridge_auth_status(bridge)
            except ChatGPTAuthError as exc:
                return _format_payload(
                    {},
                    mode="bridge",
                    bridge_online=False if exc.code == "CHATGPT_BRIDGE_OFFLINE" else True,
                    error=str(exc),
                    error_code=exc.code,
                )
            payload = _format_payload(raw, mode="bridge", bridge_online=True)
            await _sync_observed_auth(payload)
            return payload

        try:
            payload = _local_status()
            await _sync_observed_auth(payload)
            return payload
        except (ChatGPTAuthError, OSError) as exc:
            return _format_payload(
                {},
                mode="local",
                bridge_online=None,
                error=str(exc),
                error_code=getattr(exc, "code", type(exc).__name__),
            )

    @router.post("/chatgpt/accounts/select")
    async def admin_chatgpt_select(
        request: Request,
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, object]:
        nonlocal local_last_login_error, last_observed_auth_key
        auth.require(request)
        raw_id = payload.get("account_id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise HTTPException(400, detail={"error_code": "INVALID_REQUEST", "message": "请选择要切换的 ChatGPT 账号"})
        account_id = raw_id.strip()

        bridge = _resolve_bridge()
        if bridge is not None:
            try:
                raw = await bridge_select_account(bridge, account_id)
            except ChatGPTAuthError as exc:
                _raise_auth_http(exc)
            result = _format_payload(raw, mode="bridge", bridge_online=True)
        else:
            async with local_lock:
                if local_login_in_progress:
                    raise HTTPException(
                        409,
                        detail={"error_code": "AUTH_LOGIN_IN_PROGRESS", "message": "已有 ChatGPT 登录授权正在进行，请先完成"},
                    )
                try:
                    await ChatGPTAuthStore().async_select_account(account_id)
                    local_last_login_error = None
                    result = _local_status()
                except (ChatGPTAuthError, OSError) as exc:
                    raise HTTPException(
                        400,
                        detail={"error_code": getattr(exc, "code", "AUTH_SELECT_FAILED"), "message": str(exc)},
                    ) from exc

        await _invalidate_chatgpt_runtimes(application)
        last_observed_auth_key = (result.get("active_account"), result.get("auth_generation"))
        application.control_store.record_event(
            level="info",
            category="config",
            message=f"切换 ChatGPT 订阅账号（{account_id}）",
        )
        return result

    @router.post("/chatgpt/accounts/login", status_code=202)
    async def admin_chatgpt_login(
        request: Request,
        payload: dict[str, Any] = Body(default_factory=dict),
    ) -> dict[str, object]:
        nonlocal local_login_in_progress, local_last_login_error, local_last_login_account_id
        auth.require(request)
        new_account = payload.get("new_account", False)
        raw_id = payload.get("account_id")
        if not isinstance(new_account, bool):
            raise HTTPException(400, detail={"error_code": "INVALID_REQUEST", "message": "new_account 必须是布尔值"})
        if raw_id is not None and (not isinstance(raw_id, str) or not raw_id.strip()):
            raise HTTPException(400, detail={"error_code": "INVALID_REQUEST", "message": "account_id 必须是非空文本"})
        account_id = raw_id.strip() if isinstance(raw_id, str) else None
        if new_account and account_id is not None:
            raise HTTPException(400, detail={"error_code": "INVALID_REQUEST", "message": "登录新账号不能同时指定 account_id"})

        bridge = _resolve_bridge()
        if bridge is not None:
            try:
                raw = await bridge_start_login(bridge, new_account=new_account, account_id=account_id)
            except ChatGPTAuthError as exc:
                _raise_auth_http(exc)
            application.control_store.record_event(
                level="info",
                category="config",
                message="在 Mac 侧发起 ChatGPT 订阅账号授权登录",
            )
            return _format_payload(raw, mode="bridge", bridge_online=True)

        async with local_lock:
            if local_login_in_progress:
                raise HTTPException(
                    409,
                    detail={"error_code": "AUTH_LOGIN_IN_PROGRESS", "message": "已有 ChatGPT 登录授权正在进行，请在浏览器完成"},
                )
            if account_id is not None:
                raw_accounts = ChatGPTAuthStore().status().get("accounts")
                known = {
                    item.get("account_id")
                    for item in (raw_accounts if isinstance(raw_accounts, list) else [])
                    if isinstance(item, Mapping)
                }
                if account_id not in known:
                    raise HTTPException(400, detail={"error_code": "AUTH_ACCOUNT_NOT_FOUND", "message": "指定的 ChatGPT 账号不存在"})
            local_login_in_progress = True
            local_last_login_error = None
            local_last_login_account_id = None

            async def _run_local_login() -> None:
                nonlocal local_login_in_progress, local_last_login_error
                nonlocal local_last_login_account_id, last_observed_auth_key
                manager = ChatGPTAuthManager(account_id=None if new_account else account_id)
                try:
                    metadata = await manager.login(new_account=new_account, timeout_seconds=300)
                    logged_in_id = str(metadata["account_id"])
                    await _invalidate_chatgpt_runtimes(application)
                    refreshed = _local_status()
                    last_observed_auth_key = (refreshed.get("active_account"), refreshed.get("auth_generation"))
                    local_last_login_error = None
                    local_last_login_account_id = logged_in_id
                except asyncio.CancelledError:
                    raise
                except (ChatGPTAuthError, OSError) as exc:
                    local_last_login_error = manager.redact(str(exc))
                except Exception as exc:  # noqa: BLE001
                    local_last_login_error = manager.redact(f"{type(exc).__name__}: {exc}")
                finally:
                    await manager.aclose()
                    local_login_in_progress = False

            task = asyncio.create_task(_run_local_login())
            local_login_tasks.add(task)
            task.add_done_callback(local_login_tasks.discard)
            application.control_store.record_event(
                level="info",
                category="config",
                message="发起本机 ChatGPT 订阅账号授权登录",
            )
            return _local_status()

    @router.post("/chatgpt/accounts/logout")
    async def admin_chatgpt_logout(
        request: Request,
        payload: dict[str, Any] = Body(default_factory=dict),
    ) -> dict[str, object]:
        nonlocal local_last_login_error, last_observed_auth_key
        auth.require(request)
        raw_id = payload.get("account_id")
        if raw_id is not None and (not isinstance(raw_id, str) or not raw_id.strip()):
            raise HTTPException(400, detail={"error_code": "INVALID_REQUEST", "message": "account_id 必须是非空文本"})
        account_id = raw_id.strip() if isinstance(raw_id, str) else None

        bridge = _resolve_bridge()
        warning: str | None = None
        if bridge is not None:
            try:
                raw = await bridge_logout_account(bridge, account_id=account_id)
            except ChatGPTAuthError as exc:
                _raise_auth_http(exc)
            raw_warning = raw.get("warning")
            warning = raw_warning if isinstance(raw_warning, str) else None
            result = _format_payload(raw, mode="bridge", bridge_online=True, warning=warning)
        else:
            async with local_lock:
                if local_login_in_progress:
                    raise HTTPException(
                        409,
                        detail={"error_code": "AUTH_LOGIN_IN_PROGRESS", "message": "已有 ChatGPT 登录授权正在进行，请先完成"},
                    )
                manager = ChatGPTAuthManager(account_id=account_id)
                try:
                    await manager.logout()
                except ChatGPTAuthError as exc:
                    if exc.code == "AUTH_REVOCATION":
                        warning = manager.redact(str(exc))
                    else:
                        _raise_auth_http(exc)
                except OSError as exc:
                    raise HTTPException(500, detail={"error_code": "AUTH_LOGOUT_FAILED", "message": str(exc)}) from exc
                finally:
                    await manager.aclose()
                local_last_login_error = None
                raw_local = ChatGPTAuthStore().status()
                result = _format_payload(
                    {
                        **raw_local,
                        "active_account": raw_local.get("selected_account"),
                        "login_in_progress": local_login_in_progress,
                        "last_login_error": local_last_login_error,
                        "last_login_account_id": local_last_login_account_id,
                    },
                    mode="local",
                    bridge_online=None,
                    warning=warning,
                )

        await _invalidate_chatgpt_runtimes(application)
        last_observed_auth_key = (result.get("active_account"), result.get("auth_generation"))
        application.control_store.record_event(
            level="info",
            category="config",
            message=f"退出 ChatGPT 订阅账号（{account_id or '当前账号'}）",
        )
        return result


__all__ = ["mount_admin_chatgpt_routes"]
