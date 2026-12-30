from __future__ import annotations

import asyncio
import logging
import re
import threading
import webbrowser
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from trivae.bootstrap.application import TrivaeApplication, create_application
from trivae.capabilities.python_sandbox import aclose_sandbox_tool, warmup_sandbox_tool
from trivae.config.dotenv import load_environment_file
from trivae.data.storage.sqlite_weflow import WeFlowTargetError

from .routes import create_api_router
from .streaming import QueryStopRegistry
from .system_status import SystemStatusConfig

DEFAULT_WEB_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 8710
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
_WEB_DIST_CANDIDATES = (
    Path(__file__).resolve().parents[4] / "web" / "dist",
    Path.cwd() / "web" / "dist",
)


@dataclass(frozen=True)
class WebServerSettings:
    database_path: Path
    host: str = DEFAULT_WEB_HOST
    port: int = DEFAULT_WEB_PORT
    open_browser: bool = True
    weflow: bool = False

    def __post_init__(self) -> None:
        _validate_binding(self.weflow, self.host)


def _validate_binding(weflow: bool, host: str) -> None:
    if weflow and host not in LOCAL_HOSTS:
        raise WeFlowTargetError("微信问答只允许本机访问，请使用 127.0.0.1。")


def _local_request(request: Request) -> bool:
    # Check the browser origin and Host too. A loopback bind by itself does
    # not guarantee a request came from the local UI.
    if request.client is None or request.client.host not in LOCAL_HOSTS:
        return False
    host = request.headers.get("host", "").lower()
    if not re.fullmatch(r"(?:127[.]0[.]0[.]1|localhost|\[::1\])(?::[0-9]+)?", host):
        return False
    origin = request.headers.get("origin")
    return origin is None or origin == f"{request.url.scheme}://{host}"


def _resolve_dist_directory() -> Path | None:
    for candidate in _WEB_DIST_CANDIDATES:
        if (candidate / "index.html").is_file():
            return candidate.resolve()
    return None


def create_web_app(
    application: TrivaeApplication,
    *,
    host: str = DEFAULT_WEB_HOST,
    enable_warmup: bool = False,
    system_status_config: SystemStatusConfig | None = None,
    admin_password: str | None = None,
) -> FastAPI:
    _validate_binding(application.weflow_mode, host)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if enable_warmup:
            application.warmup_background()
            warmup_sandbox_tool(application.capability_registry)
        try:
            yield
        finally:
            await aclose_sandbox_tool(application.capability_registry)

    app = FastAPI(title="Trivae Local Web", docs_url=None, redoc_url=None, lifespan=lifespan)
    allow_reveal = host in LOCAL_HOSTS and not application.weflow_mode
    registry = QueryStopRegistry()

    @app.middleware("http")
    async def _cache_static_assets(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if application.weflow_mode and not _local_request(request):
            return Response(status_code=403)
        response = await call_next(request)
        if request.url.path.startswith("/assets/"):
            response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
        return response

    app.include_router(
        create_api_router(
            application,
            registry=registry,
            allow_reveal=allow_reveal,
            system_status_config=system_status_config,
            admin_password=admin_password,
        )
    )
    dist = _resolve_dist_directory()
    if dist is not None:
        index_html = dist / "index.html"

        if not application.weflow_mode:
            @app.get("/admin")
            @app.get("/admin/{subpath:path}")
            @app.get("/digests")
            @app.get("/digests/{subpath:path}")
            def serve_admin_spa(subpath: str = "") -> FileResponse:
                _ = subpath
                return FileResponse(index_html)

        app.mount("/", StaticFiles(directory=dist, html=True), name="web")
    else:
        logging.getLogger(__name__).warning(
            "WEB_DIST_MISSING message='frontend build not found; run pnpm -C web build' path=%s",
            _WEB_DIST_CANDIDATES[0],
        )
    return app


def _open_browser(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001 - 打不开浏览器不改变服务可用性
        logging.getLogger(__name__).warning("WEB_BROWSER_OPEN_FAILED url=%s", url)


def run_web_server(settings: WebServerSettings) -> int:
    import uvicorn

    load_environment_file(None)
    host = f"[{settings.host}]" if settings.host == "::1" else settings.host
    url = f"http://{host}:{settings.port}"
    if settings.weflow:
        print("微信问答仅限本机。提问时，所选群的相关消息会发送给当前配置的模型。")
    with create_application(settings.database_path, weflow=settings.weflow) as application:
        app = create_web_app(application, host=settings.host, enable_warmup=not settings.weflow)
        if settings.open_browser:
            timer = threading.Timer(1.0, _open_browser, args=(url,))
            timer.daemon = True
            timer.start()

        async def serve() -> None:
            try:
                server = uvicorn.Server(
                    uvicorn.Config(app, host=settings.host, port=settings.port, log_level="warning")
                )
                await server.serve()
            finally:
                await application.aclose()

        asyncio.run(serve())
    return 0


__all__ = ["WebServerSettings", "create_web_app", "run_web_server"]
