"""本机 ChatGPT OAuth 回环桥接：云端仅经受限回环通道转发，不持有任何 OAuth 凭证。"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from urllib.parse import urlsplit

import httpx

from trivae.auth.chatgpt import ChatGPTAuthError, ChatGPTAuthManager

ENV_CHATGPT_BRIDGE_URL = "TRIVAE_CHATGPT_BRIDGE_URL"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def chatgpt_bridge_url(environ: Mapping[str, str] | None = None) -> str | None:
    """读取并校验受限回环桥接地址；未配置返回 None，非法或非回环地址显式拒绝。"""

    values = os.environ if environ is None else environ
    raw = values.get(ENV_CHATGPT_BRIDGE_URL, "").strip()
    if not raw:
        return None
    if "?" in raw or "#" in raw:
        raise ChatGPTAuthError(
            "BRIDGE_URL_INVALID",
            f"{ENV_CHATGPT_BRIDGE_URL} must not contain query or fragment components",
        )
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise ChatGPTAuthError(
            "BRIDGE_URL_INVALID",
            f"{ENV_CHATGPT_BRIDGE_URL} must be an explicit loopback HTTP origin (http://127.0.0.1:<port>)",
        ) from exc
    if (
        parsed.scheme != "http"
        or parsed.hostname not in _LOOPBACK_HOSTS
        or port is None
        or not (1 <= port <= 65535)
        or parsed.path not in {"", "/"}
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ChatGPTAuthError(
            "BRIDGE_URL_INVALID",
            f"{ENV_CHATGPT_BRIDGE_URL} must be an explicit loopback HTTP origin (http://127.0.0.1:<port>)",
        )
    host = f"[{parsed.hostname}]" if parsed.hostname == "::1" else parsed.hostname
    return f"http://{host}:{port}"


def probe_bridge_status(bridge_url: str, *, timeout: float = 1.5) -> dict[str, object]:
    """同步探测本机桥接与授权就绪态；不走系统代理，不返回任何凭证。"""

    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            response = client.get(f"{bridge_url}/health")
        if response.status_code != 200:
            return {
                "online": False,
                "authenticated": False,
                "plan_usage_enabled": False,
                "error": f"bridge returned HTTP {response.status_code}",
            }
        payload = response.json()
        if not isinstance(payload, Mapping):
            return {"online": False, "authenticated": False, "plan_usage_enabled": False, "error": "invalid payload"}
        return {
            "online": True,
            "authenticated": bool(payload.get("authenticated")),
            "plan_usage_enabled": bool(payload.get("plan_usage_enabled")),
            "error": None,
        }
    except (httpx.HTTPError, ValueError, OSError) as exc:
        return {
            "online": False,
            "authenticated": False,
            "plan_usage_enabled": False,
            "error": f"{type(exc).__name__}: {exc}",
        }


class BridgedChatGPTAuth:
    """无凭证的云端代理认证适配：仅通过回环桥接拉取模型目录，真实 OAuth 留在 Mac 侧。"""

    def __init__(self, bridge_url: str, *, client: httpx.AsyncClient | None = None) -> None:
        self._bridge_url = bridge_url.rstrip("/")
        self._client = client or httpx.AsyncClient(timeout=15.0, trust_env=False)
        self._owns_client = client is None

    async def access_token(self) -> str:
        return ""

    async def list_models(self) -> list[dict[str, object]]:
        try:
            response = await self._client.get(f"{self._bridge_url}/v1/models")
        except httpx.HTTPError:
            raise ChatGPTAuthError(
                "CHATGPT_BRIDGE_OFFLINE",
                "本机 ChatGPT 桥接离线，请唤醒 Mac 或切换其他模型",
            ) from None
        if response.status_code != 200:
            raise ChatGPTAuthError(
                "BRIDGE_MODELS_ERROR",
                f"本机 ChatGPT 桥接返回错误（HTTP {response.status_code}）",
                status_code=response.status_code,
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise ChatGPTAuthError("BRIDGE_MODELS_ERROR", "本机 ChatGPT 桥接返回了无效 JSON") from exc
        if isinstance(payload, list):
            return [dict(item) for item in payload if isinstance(item, Mapping)]
        if isinstance(payload, Mapping) and isinstance(payload.get("models"), list):
            return [dict(item) for item in payload["models"] if isinstance(item, Mapping)]
        raise ChatGPTAuthError("BRIDGE_MODELS_ERROR", "本机 ChatGPT 桥接未返回有效的模型目录")

    def redact(self, message: str) -> str:
        return message

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def resolve_chatgpt_runtime_auth(
    environ: Mapping[str, str] | None = None,
    *,
    manager_factory: Callable[[], ChatGPTAuthManager] = ChatGPTAuthManager,
) -> tuple[ChatGPTAuthManager | BridgedChatGPTAuth, str | None]:
    """配置回环桥接时严格使用无凭证桥接，不触碰云端本地 OAuth 凭证库。"""

    bridge = chatgpt_bridge_url(environ)
    if bridge is not None:
        return BridgedChatGPTAuth(bridge), bridge
    return manager_factory(), None


__all__ = [
    "BridgedChatGPTAuth",
    "ENV_CHATGPT_BRIDGE_URL",
    "chatgpt_bridge_url",
    "probe_bridge_status",
    "resolve_chatgpt_runtime_auth",
]
