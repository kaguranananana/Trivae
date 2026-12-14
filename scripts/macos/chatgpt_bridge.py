"""Mac 本机 ChatGPT OAuth 私有桥接服务。

仅监听用户私有目录下的 0600 Unix Socket，由独立 SSH -R 通道反向映射给云端回环端口使用。
云端进程不接触任何 OAuth 凭证；所有令牌读取、刷新与上游官方端点访问都在本机完成。
"""

from __future__ import annotations

import argparse
import os
import socket
import urllib.request
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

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

    async def refresh_clients_if_proxy_changed() -> tuple[httpx.AsyncClient, ChatGPTAuthManager]:
        nonlocal upstream_client, auth_manager, proxy_snapshot
        assert upstream_client is not None and auth_manager is not None
        current_proxies = _proxy_snapshot()
        if current_proxies == proxy_snapshot:
            return upstream_client, auth_manager

        old_client = upstream_client
        old_manager = auth_manager
        pinned_id = getattr(old_manager, "account_id", None)
        upstream_client = _new_upstream_client()
        auth_manager = ChatGPTAuthManager(account_id=pinned_id) if pinned_id is not None else ChatGPTAuthManager()
        proxy_snapshot = current_proxies

        if in_flight.get(old_client, 0) > 0:
            retired_clients.add(old_client)
        else:
            await old_client.aclose()
        await old_manager.aclose()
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
        nonlocal upstream_client, auth_manager, proxy_snapshot
        proxy_snapshot = _proxy_snapshot()
        upstream_client = _new_upstream_client()
        # 复用同一个 AuthManager，首次使用后固定账号，避免目录校验与请求切换不同账号。
        auth_manager = ChatGPTAuthManager()
        try:
            yield
        finally:
            if auth_manager is not None:
                await auth_manager.aclose()
            if upstream_client is not None:
                await upstream_client.aclose()
            for client in list(retired_clients):
                retired_clients.discard(client)
                await client.aclose()
            in_flight.clear()
            auth_manager = None
            upstream_client = None
            proxy_snapshot = None

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.get("/health")
    def health() -> JSONResponse:
        try:
            store = auth_manager.store if auth_manager is not None and hasattr(auth_manager, "store") else ChatGPTAuthStore()
            status = store.status()
            pinned_id = getattr(auth_manager, "account_id", None)
            if pinned_id is not None:
                accounts = status.get("accounts")
                matched = next(
                    (item for item in accounts if isinstance(item, dict) and item.get("account_id") == pinned_id),
                    None,
                ) if isinstance(accounts, list) else None
                authenticated = bool(matched.get("signed_in")) if matched else False
                plan_enabled = bool(matched.get("plan_usage_enabled")) if matched else False
            else:
                authenticated = bool(status.get("authenticated"))
                plan_enabled = bool(status.get("plan_usage_enabled"))
            return JSONResponse(
                {
                    "status": "ok",
                    "authenticated": authenticated,
                    "plan_usage_enabled": plan_enabled,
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

    @app.get("/v1/models")
    async def list_models() -> JSONResponse:
        _, manager = await refresh_clients_if_proxy_changed()
        try:
            models = await manager.list_models()
            return JSONResponse({"models": models})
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

    @app.post("/v1/responses", response_model=None)
    async def proxy_responses(request: Request) -> Response:
        client, manager = await refresh_clients_if_proxy_changed()
        body = await request.body()
        try:
            token = await manager.access_token()
        except ChatGPTAuthError as exc:
            return JSONResponse(
                status_code=exc.status_code or 401,
                content={"error": {"code": exc.code, "message": manager.redact(str(exc))}},
            )
        except (httpx.HTTPError, OSError) as exc:
            return JSONResponse(
                status_code=502,
                content={"error": {"code": "BRIDGE_AUTH_ERROR", "message": type(exc).__name__}},
            )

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
