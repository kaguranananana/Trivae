"""Web 运行状态聚合（今日新增、最近入库、语义索引、OneBot 实时连接与断线扫码）。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from trivae.bootstrap.application import TrivaeApplication
from trivae.data.storage.sqlite_read import RetrievalError
from trivae.digest.contracts import TIMEZONE
from trivae.retrieval.structured import MessageQuery, ScopeFilters

ENV_ONEBOT_HEALTH_URL = "TRIVAE_ONEBOT_HEALTH_URL"
ENV_ONEBOT_QR_PATH = "TRIVAE_ONEBOT_QR_PATH"
ENV_ONEBOT_QR_DOCKER_CONTAINER = "TRIVAE_ONEBOT_QR_DOCKER_CONTAINER"

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_NAPCAT_CONTAINER_QR_PATH = "/app/napcat/cache/qrcode.png"
_NAPCAT_CONTAINER_WEBUI_CONFIG_PATH = "/app/napcat/config/webui.json"
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_MAX_QR_BYTES = 2 * 1024 * 1024
_HEALTH_TIMEOUT_SECONDS = 1.5
_DOCKER_TIMEOUT_SECONDS = 5.0
_QR_REFRESH_LOGIN_TIMEOUT_SECONDS = 5.0
_QR_REFRESH_ACTION_TIMEOUT_SECONDS = 12.0
_QR_FILE_SYNC_TIMEOUT_SECONDS = 3.0
_QR_FILE_SYNC_POLL_SECONDS = 0.15
_qr_refresh_lock = threading.Lock()


class OneBotQRCodeError(RuntimeError):
    """读取 OneBot 登录二维码失败。"""

    def __init__(self, error_code: str, message: str, status_code: int = 503) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class SystemStatusConfig:
    """可选的本机 OneBot 状态探活与扫码二维码只读来源。"""

    onebot_health_url: str | None = None
    qr_path: Path | None = None
    qr_docker_container: str | None = None

    def __post_init__(self) -> None:
        if self.onebot_health_url is not None:
            parsed = urlsplit(self.onebot_health_url)
            if parsed.scheme != "http" or parsed.hostname not in _LOOPBACK_HOSTS:
                raise ValueError(
                    f"{ENV_ONEBOT_HEALTH_URL} must use http on loopback (127.0.0.1/localhost/::1)"
                )
        if self.qr_docker_container is not None and not _CONTAINER_NAME_RE.fullmatch(self.qr_docker_container):
            raise ValueError(f"Invalid container name in {ENV_ONEBOT_QR_DOCKER_CONTAINER}")

    @property
    def qr_configured(self) -> bool:
        return self.qr_path is not None or self.qr_docker_container is not None

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> SystemStatusConfig:
        values = os.environ if environ is None else environ
        health_url = values.get(ENV_ONEBOT_HEALTH_URL, "").strip() or None
        raw_qr_path = values.get(ENV_ONEBOT_QR_PATH, "").strip()
        qr_path = Path(raw_qr_path) if raw_qr_path else None
        qr_container = values.get(ENV_ONEBOT_QR_DOCKER_CONTAINER, "").strip() or None
        return cls(
            onebot_health_url=health_url,
            qr_path=qr_path,
            qr_docker_container=qr_container,
        )


def probe_onebot_health(health_url: str, *, timeout: float = _HEALTH_TIMEOUT_SECONDS) -> dict[str, Any]:
    """探测本机 OneBot receiver `/healthz`，绝不抛未捕获网络异常到前端。"""

    # 强制绕过系统 HTTP_PROXY，确保回环探活直连本机。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(health_url, method="GET")
    try:
        with opener.open(request, timeout=timeout) as response:
            status_code = getattr(response, "status", 200)
            raw = response.read(65_536)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {
            "configured": True,
            "status": "unreachable",
            "ws_connections": 0,
            "error": type(exc).__name__,
        }

    if status_code != 200:
        return {
            "configured": True,
            "status": "unreachable",
            "ws_connections": 0,
            "error": f"HTTP_{status_code}",
        }
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {
            "configured": True,
            "status": "unreachable",
            "ws_connections": 0,
            "error": "INVALID_JSON",
        }
    if not isinstance(payload, dict):
        return {
            "configured": True,
            "status": "unreachable",
            "ws_connections": 0,
            "error": "INVALID_PAYLOAD",
        }

    ws_connections = int(payload.get("ws_connections") or 0)
    raw_bot_online = payload.get("bot_online")
    bot_online = raw_bot_online if isinstance(raw_bot_online, bool) else None
    is_online = ws_connections > 0 and bot_online is not False
    return {
        "configured": True,
        "status": "online" if is_online else "offline",
        "ws_connections": ws_connections,
        "bot_online": bot_online,
        "inserted": int(payload.get("inserted") or 0),
        "errors": int(payload.get("errors") or 0),
        "backfill_inserted": int(payload.get("backfill_inserted") or 0),
        "last_backfill_at": payload.get("last_backfill_at"),
        "last_connected_at": payload.get("last_connected_at"),
        "last_disconnected_at": payload.get("last_disconnected_at"),
    }


def _today_start_ms(now: datetime | None = None) -> int:
    current = datetime.now(TIMEZONE) if now is None else now.astimezone(TIMEZONE)
    start_of_day = current.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start_of_day.timestamp() * 1000)


def collect_system_status(
    application: TrivaeApplication,
    config: SystemStatusConfig,
    *,
    now: datetime | None = None,
    allow_qr: bool = True,
) -> dict[str, object]:
    """汇总 WebUI 状态条所需的实时入库与系统健康信息。"""

    current = datetime.now(TIMEZONE) if now is None else now.astimezone(TIMEZONE)
    checked_at_ms = int(current.timestamp() * 1000)
    today_start_ms = _today_start_ms(current)

    readiness = application.readiness()
    today_message_count: int | None = None
    latest_message_timestamp_ms: int | None = None
    if readiness.database_status == "ready":
        try:
            today_message_count = application.read_repository.count_messages(
                MessageQuery(start_timestamp=today_start_ms, limit=1)
            )
            latest_message_timestamp_ms = application.read_repository.latest_message_timestamp(ScopeFilters())
        except (RetrievalError, OSError):
            today_message_count = None
            latest_message_timestamp_ms = None

    semantic_summary: dict[str, object] | None = None
    if readiness.semantic is not None:
        canonical = readiness.semantic.canonical_message_count
        indexed = readiness.semantic.indexed_message_count
        lag = None if canonical is None or indexed is None else max(0, canonical - indexed)
        semantic_summary = {
            "status": readiness.semantic.status,
            "canonical_message_count": canonical,
            "indexed_message_count": indexed,
            "lag_messages": lag,
            "last_error": readiness.semantic.last_error,
            "updated_at": readiness.semantic.updated_at,
        }

    if config.onebot_health_url is None:
        onebot: dict[str, Any] = {
            "configured": False,
            "status": "unconfigured",
            "ws_connections": 0,
            "qr_available": False,
        }
    else:
        onebot = probe_onebot_health(config.onebot_health_url)
        onebot["qr_available"] = bool(allow_qr and config.qr_configured and onebot["status"] != "online")

    return {
        "checked_at_ms": checked_at_ms,
        "today_start_ms": today_start_ms,
        "database": {
            "status": readiness.database_status,
            "session_count": readiness.session_count,
            "message_count": readiness.message_count,
            "today_message_count": today_message_count,
            "latest_message_timestamp_ms": latest_message_timestamp_ms,
        },
        "semantic": semantic_summary,
        "provider": {
            "status": readiness.provider.status,
            "provider": readiness.provider.provider,
            "model": readiness.provider.model,
        },
        "onebot": onebot,
    }


def _validate_png(raw: bytes) -> bytes:
    if not raw or len(raw) > _MAX_QR_BYTES or not raw.startswith(_PNG_SIGNATURE):
        raise OneBotQRCodeError("QR_INVALID", "OneBot login QR code image is missing or invalid", 503)
    return raw


def read_onebot_qrcode(config: SystemStatusConfig) -> tuple[bytes, int | None]:
    """只读获取最新 NapCat 登录二维码 PNG 及修改时间（毫秒）。"""

    if config.qr_path is not None:
        try:
            stat_result = config.qr_path.stat()
            if stat_result.st_size > _MAX_QR_BYTES:
                raise OneBotQRCodeError("QR_TOO_LARGE", "QR code file exceeds size limit", 503)
            raw = config.qr_path.read_bytes()
        except FileNotFoundError as exc:
            raise OneBotQRCodeError("QR_NOT_FOUND", "登录二维码尚未生成，请稍后刷新重试", 404) from exc
        except OSError as exc:
            raise OneBotQRCodeError("QR_UNREADABLE", f"无法读取二维码文件：{type(exc).__name__}", 503) from exc
        return _validate_png(raw), int(stat_result.st_mtime * 1000)

    if config.qr_docker_container is not None:
        container = config.qr_docker_container
        try:
            cat_proc = subprocess.run(
                ["docker", "exec", container, "cat", _NAPCAT_CONTAINER_QR_PATH],
                capture_output=True,
                timeout=_DOCKER_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise OneBotQRCodeError("QR_DOCKER_FAILED", f"读取容器二维码失败：{type(exc).__name__}", 503) from exc
        if cat_proc.returncode != 0:
            raise OneBotQRCodeError("QR_NOT_FOUND", "登录二维码尚未生成，请稍后刷新重试", 404)
        png = _validate_png(cat_proc.stdout)

        updated_at_ms: int | None = None
        try:
            stat_proc = subprocess.run(
                ["docker", "exec", container, "stat", "-c", "%Y", _NAPCAT_CONTAINER_QR_PATH],
                capture_output=True,
                text=True,
                timeout=_DOCKER_TIMEOUT_SECONDS,
                check=False,
            )
            if stat_proc.returncode == 0 and stat_proc.stdout.strip().isdigit():
                updated_at_ms = int(stat_proc.stdout.strip()) * 1000
        except (OSError, subprocess.TimeoutExpired):
            updated_at_ms = None
        return png, updated_at_ms

    raise OneBotQRCodeError("QR_NOT_CONFIGURED", "未配置 OneBot 二维码读取来源", 404)


def _read_napcat_webui_target(container: str) -> tuple[str, int, str]:
    try:
        proc = subprocess.run(
            ["docker", "exec", container, "cat", _NAPCAT_CONTAINER_WEBUI_CONFIG_PATH],
            capture_output=True,
            text=True,
            timeout=_DOCKER_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OneBotQRCodeError("QR_REFRESH_CONFIG_FAILED", f"读取 NapCat WebUI 配置失败：{type(exc).__name__}", 503) from exc
    if proc.returncode != 0:
        raise OneBotQRCodeError("QR_REFRESH_CONFIG_FAILED", "无法读取 NapCat WebUI 配置", 503)
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise OneBotQRCodeError("QR_REFRESH_CONFIG_FAILED", "NapCat WebUI 配置格式无效", 503) from exc
    if not isinstance(payload, dict):
        raise OneBotQRCodeError("QR_REFRESH_CONFIG_FAILED", "NapCat WebUI 配置格式无效", 503)

    raw_host = str(payload.get("host") or "").strip()
    host = "127.0.0.1" if raw_host in {"", "0.0.0.0", "::"} else raw_host
    if host not in _LOOPBACK_HOSTS:
        raise OneBotQRCodeError("QR_REFRESH_UNSAFE_HOST", "NapCat WebUI 未监听本机回环地址，已拒绝刷新请求", 503)
    raw_port = payload.get("port")
    if isinstance(raw_port, bool) or not isinstance(raw_port, int) or not (1 <= raw_port <= 65535):
        raise OneBotQRCodeError("QR_REFRESH_CONFIG_FAILED", "NapCat WebUI 端口配置无效", 503)
    token = str(payload.get("token") or "").strip()
    if not token:
        raise OneBotQRCodeError("QR_REFRESH_CONFIG_FAILED", "NapCat WebUI 缺少访问令牌", 503)
    return host, raw_port, token


def _napcat_webui_post(
    base_url: str,
    path: str,
    payload: dict[str, Any],
    *,
    credential: str | None = None,
    timeout: float,
) -> dict[str, Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    headers = {"Content-Type": "application/json"}
    if credential is not None:
        headers["Authorization"] = f"Bearer {credential}"
    request = urllib.request.Request(
        f"{base_url}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(65_536)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise OneBotQRCodeError("QR_REFRESH_UNREACHABLE", f"无法连接 NapCat WebUI：{type(exc).__name__}", 503) from exc
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OneBotQRCodeError("QR_REFRESH_INVALID_RESPONSE", "NapCat WebUI 返回了无效响应", 503) from exc
    if not isinstance(body, dict):
        raise OneBotQRCodeError("QR_REFRESH_INVALID_RESPONSE", "NapCat WebUI 返回了无效响应", 503)
    if body.get("code") != 0:
        message = str(body.get("message") or "NapCat 拒绝刷新二维码").strip()
        if "QQ Is Logined" in message:
            raise OneBotQRCodeError("ONEBOT_ALREADY_ONLINE", "NapCat 已在线，无需扫码", 409)
        raise OneBotQRCodeError("QR_REFRESH_FAILED", f"重新生成二维码失败：{message}", 503)
    return body


def refresh_onebot_qrcode(config: SystemStatusConfig) -> tuple[bytes, int | None]:
    """通知 NapCat 重新向腾讯申请登录二维码并读取最新 PNG 及修改时间。"""

    if config.qr_docker_container is None:
        if config.qr_path is not None:
            return read_onebot_qrcode(config)
        raise OneBotQRCodeError("QR_NOT_CONFIGURED", "未配置 OneBot 二维码读取来源", 404)

    if not _qr_refresh_lock.acquire(blocking=False):
        raise OneBotQRCodeError("QR_REFRESH_IN_PROGRESS", "正在重新生成二维码，请稍候", 409)
    try:
        prev_png: bytes | None = None
        prev_updated_at_ms: int | None = None
        try:
            prev_png, prev_updated_at_ms = read_onebot_qrcode(config)
        except OneBotQRCodeError:
            pass

        host, port, token = _read_napcat_webui_target(config.qr_docker_container)
        host_part = f"[{host}]" if ":" in host else host
        base_url = f"http://{host_part}:{port}"

        password_hash = hashlib.sha256(f"{token}.napcat".encode("utf-8")).hexdigest()
        login_resp = _napcat_webui_post(
            base_url,
            "/api/auth/login",
            {"hash": password_hash},
            timeout=_QR_REFRESH_LOGIN_TIMEOUT_SECONDS,
        )
        login_data = login_resp.get("data")
        if not isinstance(login_data, dict):
            raise OneBotQRCodeError("QR_REFRESH_AUTH_FAILED", "NapCat WebUI 认证响应无效", 503)
        if login_data.get("require2FA"):
            raise OneBotQRCodeError("QR_REFRESH_AUTH_FAILED", "NapCat WebUI 已启用两步验证，请前往 NapCat 面板手动刷新", 503)
        credential = str(login_data.get("Credential") or "").strip()
        if not credential:
            raise OneBotQRCodeError("QR_REFRESH_AUTH_FAILED", "NapCat WebUI 未返回会话凭证", 503)

        refresh_resp = _napcat_webui_post(
            base_url,
            "/api/QQLogin/RefreshQRcode",
            {},
            credential=credential,
            timeout=_QR_REFRESH_ACTION_TIMEOUT_SECONDS,
        )
        refresh_data = refresh_resp.get("data")
        if isinstance(refresh_data, dict) and refresh_data.get("restarting"):
            raise OneBotQRCodeError("QR_NAPCAT_RESTARTING", "NapCat 正在重启登录服务，请几秒后再试", 503)

        deadline = time.monotonic() + _QR_FILE_SYNC_TIMEOUT_SECONDS
        while True:
            try:
                png, updated_at_ms = read_onebot_qrcode(config)
                changed = (
                    prev_png is None
                    or png != prev_png
                    or (
                        updated_at_ms is not None
                        and prev_updated_at_ms is not None
                        and updated_at_ms > prev_updated_at_ms
                    )
                )
                if changed:
                    return png, updated_at_ms
            except OneBotQRCodeError:
                pass
            if time.monotonic() >= deadline:
                raise OneBotQRCodeError("QR_REFRESH_STALE", "NapCat 尚未写入新二维码图片，请稍后再试", 503)
            time.sleep(_QR_FILE_SYNC_POLL_SECONDS)
    finally:
        _qr_refresh_lock.release()


__all__ = [
    "ENV_ONEBOT_HEALTH_URL",
    "ENV_ONEBOT_QR_DOCKER_CONTAINER",
    "ENV_ONEBOT_QR_PATH",
    "OneBotQRCodeError",
    "SystemStatusConfig",
    "collect_system_status",
    "probe_onebot_health",
    "read_onebot_qrcode",
    "refresh_onebot_qrcode",
]
