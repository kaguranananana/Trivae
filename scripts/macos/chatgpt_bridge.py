"""Mac 本机 ChatGPT OAuth 私有桥接服务。

仅监听用户私有目录下的 0600 Unix Socket，由独立 SSH -R 通道反向映射给云端回环端口使用。
云端进程不接触任何 OAuth 凭证；所有令牌读取、刷新与上游官方端点访问都在本机完成。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import urllib.request
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from trivae.auth import ChatGPTAuthError, ChatGPTAuthManager, ChatGPTAuthStore
from trivae.query.runtime.chatgpt_responses import RESPONSES_ENDPOINT


def _proxy_snapshot() -> tuple[tuple[str, str], ...]:
    """读取当前进程可见的代理配置快照（含 macOS 系统代理）。"""

    return tuple(sorted(urllib.request.getproxies().items()))


def _new_upstream_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(connect=15.0, read=180.0, write=30.0, pool=15.0),
        follow_redirects=False,
    )


def create_bridge_app() -> FastAPI:
    upstream_client: httpx.AsyncClient | None = None
    auth_manager: ChatGPTAuthManager | None = None
    proxy_snapshot: tuple[tuple[str, str], ...] | None = None
    in_flight: dict[httpx.AsyncClient, int] = {}
    retired_clients: set[httpx.AsyncClient] = set()
    manager_in_flight: dict[ChatGPTAuthManager, int] = {}
    retired_managers: set[ChatGPTAuthManager] = set()
    state_lock = asyncio.Lock()
    login_task: asyncio.Task[None] | None = None
    login_in_progress = False
    last_login_error: str | None = None
    last_login_account_id: str | None = None

    async def _parse_optional_json(request: Request) -> tuple[Mapping[str, Any] | None, JSONResponse | None]:
        raw = await request.body()
        if not raw.strip():
            return {}, None
        try:
            payload: Any = json.loads(raw)
        except ValueError:
            return None, JSONResponse(
                status_code=400,
                content={"error": {"code": "INVALID_REQUEST", "message": "请求体不是有效的 JSON"}},
            )
        if not isinstance(payload, Mapping):
            return None, JSONResponse(
                status_code=400,
                content={"error": {"code": "INVALID_REQUEST", "message": "需要 JSON 对象请求"}},
            )
        return payload, None

    def _new_manager(account_id: str | None = None) -> ChatGPTAuthManager:
        return ChatGPTAuthManager(account_id=account_id) if account_id is not None else ChatGPTAuthManager()

    def _store() -> ChatGPTAuthStore:
        return auth_manager.store if auth_manager is not None and hasattr(auth_manager, "store") else ChatGPTAuthStore()

    async def _retire_manager(old_manager: ChatGPTAuthManager | None) -> None:
        if old_manager is None:
            return
        if manager_in_flight.get(old_manager, 0) > 0:
            retired_managers.add(old_manager)
        else:
            await old_manager.aclose()

    async def _release_manager(manager: ChatGPTAuthManager) -> None:
        remaining = manager_in_flight.get(manager, 0) - 1
        if remaining > 0:
            manager_in_flight[manager] = remaining
            return
        manager_in_flight.pop(manager, None)
        if manager in retired_managers:
            retired_managers.discard(manager)
            await manager.aclose()

    async def _swap_manager(target_account_id: str | None) -> None:
        nonlocal auth_manager
        old_manager = auth_manager
        auth_manager = _new_manager(target_account_id)
        await _retire_manager(old_manager)

    def _build_auth_status() -> dict[str, object]:
        status = _store().status()
        pinned_id = getattr(auth_manager, "account_id", None)
        selected_id = status.get("selected_account")
        raw_gen = status.get("auth_generation", 0)
        persisted_gen = raw_gen if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) else 0
        accounts = status.get("accounts")
        account_list = [item for item in accounts if isinstance(item, dict)] if isinstance(accounts, list) else []
        active_id = pinned_id if isinstance(pinned_id, str) and pinned_id else (
            selected_id if isinstance(selected_id, str) and selected_id else None
        )
        if pinned_id is not None:
            matched = next((item for item in account_list if item.get("account_id") == pinned_id), None)
            authenticated = bool(matched.get("signed_in")) if matched else False
            plan_enabled = bool(matched.get("plan_usage_enabled")) if matched else False
        else:
            authenticated = bool(status.get("authenticated"))
            plan_enabled = bool(status.get("plan_usage_enabled"))
        return {
            "provider": "chatgpt-plan",
            "authenticated": authenticated,
            "plan_usage_enabled": plan_enabled,
            "selected_account": selected_id if isinstance(selected_id, str) else None,
            "active_account": active_id,
            "auth_generation": persisted_gen,
            "accounts": account_list,
            "login_in_progress": login_in_progress,
            "last_login_error": last_login_error,
            "last_login_account_id": last_login_account_id,
        }

    async def refresh_clients_if_proxy_changed() -> tuple[httpx.AsyncClient, ChatGPTAuthManager]:
        nonlocal upstream_client, auth_manager, proxy_snapshot
        async with state_lock:
            assert upstream_client is not None and auth_manager is not None
            current_proxies = _proxy_snapshot()
            if current_proxies == proxy_snapshot:
                return upstream_client, auth_manager

            old_client = upstream_client
            old_manager = auth_manager
            pinned_id = getattr(old_manager, "account_id", None)
            upstream_client = _new_upstream_client()
            auth_manager = _new_manager(pinned_id)
            proxy_snapshot = current_proxies

        if in_flight.get(old_client, 0) > 0:
            retired_clients.add(old_client)
        else:
            await old_client.aclose()
        await _retire_manager(old_manager)
        return upstream_client, auth_manager

    async def release_upstream_client(client: httpx.AsyncClient) -> None:
        remaining = in_flight.get(client, 0) - 1
        if remaining > 0:
            in_flight[client] = remaining
            return
        in_flight.pop(client, None)
        if client in retired_clients:
            retired_clients.discard(client)
            await client.aclose()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        nonlocal upstream_client, auth_manager, proxy_snapshot, login_task, login_in_progress
        proxy_snapshot = _proxy_snapshot()
        upstream_client = _new_upstream_client()
        # 复用同一个 AuthManager，首次使用后固定账号，避免目录校验与请求切换不同账号。
        auth_manager = _new_manager()
        try:
            yield
        finally:
            if login_task is not None and not login_task.done():
                login_task.cancel()
                with suppress(asyncio.CancelledError):
                    await login_task
            login_task = None
            login_in_progress = False
            if auth_manager is not None:
                await auth_manager.aclose()
            for manager in list(retired_managers):
                retired_managers.discard(manager)
                await manager.aclose()
            if upstream_client is not None:
                await upstream_client.aclose()
            for client in list(retired_clients):
                retired_clients.discard(client)
                await client.aclose()
            in_flight.clear()
            manager_in_flight.clear()
            auth_manager = None
            upstream_client = None
            proxy_snapshot = None

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.get("/health")
    def health() -> JSONResponse:
        try:
            summary = _build_auth_status()
            return JSONResponse(
                {
                    "status": "ok",
                    "authenticated": bool(summary["authenticated"]),
                    "plan_usage_enabled": bool(summary["plan_usage_enabled"]),
                    "active_account": summary["active_account"],
                    "auth_generation": summary["auth_generation"],
                }
            )
        except (ChatGPTAuthError, OSError) as exc:
            return JSONResponse(
                {
                    "status": "error",
                    "authenticated": False,
                    "plan_usage_enabled": False,
                    "error": type(exc).__name__,
                }
            )

    @app.get("/auth/status")
    def auth_status() -> JSONResponse:
        try:
            return JSONResponse(_build_auth_status())
        except (ChatGPTAuthError, OSError) as exc:
            return JSONResponse(
                status_code=500,
                content={"error": {"code": getattr(exc, "code", "AUTH_STORAGE"), "message": str(exc)}},
            )

    @app.post("/auth/select")
    async def auth_select(request: Request) -> JSONResponse:
        nonlocal last_login_error
        payload, err_response = await _parse_optional_json(request)
        if err_response is not None:
            return err_response
        assert payload is not None
        if not isinstance(payload.get("account_id"), str) or not payload["account_id"].strip():
            return JSONResponse(status_code=400, content={"error": {"code": "INVALID_REQUEST", "message": "缺少有效的 account_id"}})
        target_id = payload["account_id"].strip()
        async with state_lock:
            if login_in_progress:
                return JSONResponse(
                    status_code=409,
                    content={"error": {"code": "AUTH_LOGIN_IN_PROGRESS", "message": "已有 ChatGPT 登录授权正在进行，请先完成或稍候重试"}},
                )
            try:
                await _store().async_select_account(target_id)
                await _swap_manager(target_id)
                last_login_error = None
                return JSONResponse(_build_auth_status())
            except (ChatGPTAuthError, OSError) as exc:
                return JSONResponse(
                    status_code=400,
                    content={"error": {"code": getattr(exc, "code", "AUTH_SELECT_FAILED"), "message": str(exc)}},
                )

    @app.post("/auth/login")
    async def auth_login(request: Request) -> JSONResponse:
        nonlocal login_task, login_in_progress, last_login_error, last_login_account_id
        payload, err_response = await _parse_optional_json(request)
        if err_response is not None:
            return err_response
        assert payload is not None
        new_account = payload.get("new_account", False)
        raw_account = payload.get("account_id")
        if not isinstance(new_account, bool):
            return JSONResponse(status_code=400, content={"error": {"code": "INVALID_REQUEST", "message": "new_account 必须是布尔值"}})
        if raw_account is not None and (not isinstance(raw_account, str) or not raw_account.strip()):
            return JSONResponse(status_code=400, content={"error": {"code": "INVALID_REQUEST", "message": "account_id 必须是非空文本"}})
        target_id = raw_account.strip() if isinstance(raw_account, str) else None
        if new_account and target_id is not None:
            return JSONResponse(status_code=400, content={"error": {"code": "INVALID_REQUEST", "message": "新增账号不能同时指定 account_id"}})

        async with state_lock:
            if login_in_progress:
                return JSONResponse(
                    status_code=409,
                    content={"error": {"code": "AUTH_LOGIN_IN_PROGRESS", "message": "已有 ChatGPT 登录授权正在进行，请在浏览器完成授权"}},
                )
            if target_id is not None:
                status = _store().status()
                known = {
                    item.get("account_id")
                    for item in (status.get("accounts") or [])
                    if isinstance(item, Mapping)
                }
                if target_id not in known:
                    return JSONResponse(
                        status_code=400,
                        content={"error": {"code": "AUTH_ACCOUNT_NOT_FOUND", "message": "指定的 ChatGPT 账号不存在"}},
                    )
            login_in_progress = True
            last_login_error = None
            last_login_account_id = None

            async def _run_login() -> None:
                nonlocal login_task, login_in_progress, last_login_error, last_login_account_id
                manager = _new_manager(None if new_account else target_id)
                try:
                    metadata = await manager.login(new_account=new_account, timeout_seconds=300)
                    logged_in_id = str(metadata["account_id"])
                    async with state_lock:
                        await _swap_manager(logged_in_id)
                        last_login_error = None
                        last_login_account_id = logged_in_id
                except asyncio.CancelledError:
                    raise
                except (ChatGPTAuthError, OSError) as exc:
                    last_login_error = manager.redact(str(exc))
                except Exception as exc:  # noqa: BLE001
                    last_login_error = manager.redact(f"{type(exc).__name__}: {exc}")
                finally:
                    await manager.aclose()
                    login_in_progress = False
                    login_task = None

            login_task = asyncio.create_task(_run_login())
            return JSONResponse(status_code=202, content=_build_auth_status())

    @app.post("/auth/logout")
    async def auth_logout(request: Request) -> JSONResponse:
        nonlocal last_login_error
        payload, err_response = await _parse_optional_json(request)
        if err_response is not None:
            return err_response
        assert payload is not None
        raw_account = payload.get("account_id")
        if raw_account is not None and (not isinstance(raw_account, str) or not raw_account.strip()):
            return JSONResponse(status_code=400, content={"error": {"code": "INVALID_REQUEST", "message": "account_id 必须是非空文本"}})
        requested_id = raw_account.strip() if isinstance(raw_account, str) else None

        async with state_lock:
            if login_in_progress:
                return JSONResponse(
                    status_code=409,
                    content={"error": {"code": "AUTH_LOGIN_IN_PROGRESS", "message": "已有 ChatGPT 登录授权正在进行，请先完成或稍候重试"}},
                )
            pinned_id = getattr(auth_manager, "account_id", None)
            target_id = requested_id or (pinned_id if isinstance(pinned_id, str) else None)
            manager = _new_manager(target_id)
            warning: str | None = None
            try:
                await manager.logout()
            except ChatGPTAuthError as exc:
                if exc.code == "AUTH_REVOCATION":
                    warning = manager.redact(str(exc))
                else:
                    return JSONResponse(
                        status_code=exc.status_code or 400,
                        content={"error": {"code": exc.code, "message": manager.redact(str(exc))}},
                    )
            except OSError as exc:
                return JSONResponse(
                    status_code=500,
                    content={"error": {"code": "AUTH_LOGOUT_FAILED", "message": str(exc)}},
                )
            finally:
                await manager.aclose()

            if target_id is None or pinned_id == target_id:
                await _swap_manager(None)
            last_login_error = None
            body = _build_auth_status()
            if warning:
                body["warning"] = warning
            return JSONResponse(body)

    @app.get("/v1/models")
    async def list_models() -> JSONResponse:
        _, manager = await refresh_clients_if_proxy_changed()
        manager_in_flight[manager] = manager_in_flight.get(manager, 0) + 1
        try:
            models = await manager.list_models()
            account_id = getattr(manager, "account_id", None)
            headers = {"X-Trivae-Account-Id": account_id} if isinstance(account_id, str) and account_id else None
            return JSONResponse({"models": models, "account_id": account_id}, headers=headers)
        except ChatGPTAuthError as exc:
            return JSONResponse(
                status_code=exc.status_code or 502,
                content={"error": {"code": exc.code, "message": manager.redact(str(exc))}},
            )
        except (httpx.HTTPError, OSError) as exc:
            return JSONResponse(
                status_code=502,
                content={"error": {"code": "BRIDGE_UPSTREAM_ERROR", "message": type(exc).__name__}},
            )
        finally:
            await _release_manager(manager)

    @app.post("/v1/responses", response_model=None)
    async def proxy_responses(request: Request) -> Response:
        client, manager = await refresh_clients_if_proxy_changed()
        body = await request.body()
        requested_account = (request.headers.get("x-trivae-account-id") or "").strip() or None
        ephemeral_manager: ChatGPTAuthManager | None = None
        if requested_account is not None and getattr(manager, "account_id", None) != requested_account:
            # 在途查询携带其目录校验时绑定的账号 ID，切号后继续用同一账号完成剩余轮次。
            ephemeral_manager = _new_manager(requested_account)
            active_manager = ephemeral_manager
        else:
            active_manager = manager
            manager_in_flight[manager] = manager_in_flight.get(manager, 0) + 1
        try:
            token = await active_manager.access_token()
        except ChatGPTAuthError as exc:
            return JSONResponse(
                status_code=exc.status_code or 401,
                content={"error": {"code": exc.code, "message": active_manager.redact(str(exc))}},
            )
        except (httpx.HTTPError, OSError) as exc:
            return JSONResponse(
                status_code=502,
                content={"error": {"code": "BRIDGE_AUTH_ERROR", "message": type(exc).__name__}},
            )
        finally:
            if ephemeral_manager is not None:
                await ephemeral_manager.aclose()
            else:
                await _release_manager(manager)

        in_flight[client] = in_flight.get(client, 0) + 1
        upstream_req = client.build_request(
            "POST",
            RESPONSES_ENDPOINT,
            content=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "Accept-Encoding": "identity",
            },
        )
        try:
            upstream_resp = await client.send(upstream_req, stream=True)
        except httpx.HTTPError as exc:
            await release_upstream_client(client)
            message = manager.redact(f"{type(exc).__name__}: {exc}")
            return JSONResponse(
                status_code=502,
                content={"error": {"code": "BRIDGE_UPSTREAM_ERROR", "message": message}},
            )

        headers: dict[str, str] = {"Cache-Control": "no-store"}
        req_id = upstream_resp.headers.get("x-request-id")
        if req_id:
            headers["x-request-id"] = req_id
        media_type = upstream_resp.headers.get("content-type")

        async def iterate() -> AsyncIterator[bytes]:
            try:
                # 使用 aiter_bytes() 透明解压上游可能的 gzip/deflate 响应，保证云端收到明文 SSE。
                async for chunk in upstream_resp.aiter_bytes():
                    if chunk:
                        yield chunk
            finally:
                await upstream_resp.aclose()
                await release_upstream_client(client)

        return StreamingResponse(
            iterate(),
            status_code=upstream_resp.status_code,
            media_type=media_type,
            headers=headers,
        )

    return app


def _bind_private_unix_socket(socket_path: Path) -> socket.socket:
    """预绑定 0600 Unix Socket，避免 Uvicorn 的 uds 路径将其放宽为 0666。"""

    socket_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(socket_path.parent, 0o700)
    if socket_path.exists():
        socket_path.unlink()
    previous_umask = os.umask(0o077)
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(socket_path))
        os.chmod(socket_path, 0o600)
        sock.listen(128)
        return sock
    finally:
        os.umask(previous_umask)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run local private ChatGPT OAuth bridge over Unix socket")
    parser.add_argument("--socket", required=True, help="Unix domain socket path (mode 0600)")
    args = parser.parse_args(argv)
    socket_path = Path(args.socket).expanduser()
    sock = _bind_private_unix_socket(socket_path)
    try:
        uvicorn.run(
            create_bridge_app(),
            fd=sock.fileno(),
            log_level="warning",
            access_log=False,
        )
    finally:
        sock.close()
        socket_path.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
