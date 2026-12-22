"""本机 ChatGPT OAuth 回环桥接：云端仅经受限回环通道转发，不持有任何 OAuth 凭证。"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from urllib.parse import urlsplit

import httpx

from trivae.auth.chatgpt import ChatGPTAuthError, ChatGPTAuthManager, ChatGPTAuthStore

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
                "active_account": None,
                "auth_generation": None,
                "error": f"bridge returned HTTP {response.status_code}",
            }
        payload = response.json()
        if not isinstance(payload, Mapping):
            return {
                "online": False,
                "authenticated": False,
                "plan_usage_enabled": False,
                "active_account": None,
                "auth_generation": None,
                "error": "invalid payload",
            }
        raw_gen = payload.get("auth_generation")
        auth_gen = raw_gen if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) else None
        raw_active = payload.get("active_account")
        active_account = raw_active if isinstance(raw_active, str) and raw_active else None
        return {
            "online": True,
            "authenticated": bool(payload.get("authenticated")),
            "plan_usage_enabled": bool(payload.get("plan_usage_enabled")),
            "active_account": active_account,
            "auth_generation": auth_gen,
            "error": None,
        }
    except (httpx.HTTPError, ValueError, OSError) as exc:
        return {
            "online": False,
            "authenticated": False,
            "plan_usage_enabled": False,
            "active_account": None,
            "auth_generation": None,
            "error": f"{type(exc).__name__}: {exc}",
        }


class BridgedChatGPTAuth:
    """无凭证的云端代理认证适配：仅通过回环桥接拉取模型目录，真实 OAuth 留在 Mac 侧。"""

    def __init__(self, bridge_url: str, *, client: httpx.AsyncClient | None = None) -> None:
        self._bridge_url = bridge_url.rstrip("/")
        self._client = client or httpx.AsyncClient(timeout=15.0, trust_env=False)
        self._owns_client = client is None
        self.account_id: str | None = None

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
        header_account = (response.headers.get("x-trivae-account-id") or "").strip() or None
        if isinstance(payload, list):
            if self.account_id is None and header_account:
                self.account_id = header_account
            return [dict(item) for item in payload if isinstance(item, Mapping)]
        if isinstance(payload, Mapping) and isinstance(payload.get("models"), list):
            raw_acct = payload.get("account_id")
            resolved_acct = raw_acct.strip() if isinstance(raw_acct, str) and raw_acct.strip() else header_account
            if self.account_id is None and resolved_acct:
                self.account_id = resolved_acct
            return [dict(item) for item in payload["models"] if isinstance(item, Mapping)]
        raise ChatGPTAuthError("BRIDGE_MODELS_ERROR", "本机 ChatGPT 桥接未返回有效的模型目录")

    def redact(self, message: str) -> str:
        return message

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


async def _bridge_json_request(
    method: str,
    bridge_url: str,
    path: str,
    *,
    payload: Mapping[str, object] | None = None,
    timeout: float = 5.0,
) -> dict[str, object]:
    url = f"{bridge_url.rstrip('/')}{path}"
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            response = await client.request(method, url, json=dict(payload) if payload is not None else None)
    except httpx.HTTPError:
        raise ChatGPTAuthError(
            "CHATGPT_BRIDGE_OFFLINE",
            "本机 ChatGPT 桥接离线，请唤醒 Mac 或检查 Trivae 云端入口",
        ) from None
    if response.status_code == 404:
        raise ChatGPTAuthError(
            "CHATGPT_BRIDGE_OUTDATED",
            "本机 ChatGPT 桥接版本过旧，请更新并重启 Mac 侧桥接服务",
            status_code=404,
        )
    try:
        body = response.json()
    except ValueError as exc:
        raise ChatGPTAuthError(
            "BRIDGE_INVALID_RESPONSE",
            f"本机 ChatGPT 桥接返回了无效响应（HTTP {response.status_code}）",
            status_code=response.status_code,
        ) from exc
    if not isinstance(body, Mapping):
        raise ChatGPTAuthError(
            "BRIDGE_INVALID_RESPONSE",
            f"本机 ChatGPT 桥接响应格式异常（HTTP {response.status_code}）",
            status_code=response.status_code,
        )
    if response.status_code >= 400:
        err = body.get("error")
        if isinstance(err, Mapping):
            code = str(err.get("code") or "BRIDGE_AUTH_ERROR")
            message = str(err.get("message") or f"桥接操作失败（HTTP {response.status_code}）")
        else:
            code = "BRIDGE_AUTH_ERROR"
            message = f"桥接操作失败（HTTP {response.status_code}）"
        raise ChatGPTAuthError(code, message, status_code=response.status_code)
    return dict(body)


async def bridge_auth_status(bridge_url: str, *, timeout: float = 3.0) -> dict[str, object]:
    """查询 Mac 侧 ChatGPT 账号列表与当前绑定状态（不含任何令牌）。"""

    return await _bridge_json_request("GET", bridge_url, "/auth/status", timeout=timeout)


async def bridge_select_account(bridge_url: str, account_id: str, *, timeout: float = 5.0) -> dict[str, object]:
    """在 Mac 侧切换当前 ChatGPT 账号并立即热更新桥接绑定。"""

    return await _bridge_json_request(
        "POST", bridge_url, "/auth/select", payload={"account_id": account_id}, timeout=timeout
    )


async def bridge_start_login(
    bridge_url: str,
    *,
    new_account: bool = False,
    account_id: str | None = None,
    timeout: float = 5.0,
) -> dict[str, object]:
    """通知 Mac 侧唤起系统浏览器启动 ChatGPT OAuth 授权。"""

    payload: dict[str, object] = {"new_account": new_account}
    if account_id is not None:
        payload["account_id"] = account_id
    return await _bridge_json_request("POST", bridge_url, "/auth/login", payload=payload, timeout=timeout)


async def bridge_logout_account(
    bridge_url: str,
    *,
    account_id: str | None = None,
    timeout: float = 10.0,
) -> dict[str, object]:
    """在 Mac 侧撤销并清除指定或当前 ChatGPT 账号的本地令牌。"""

    payload: dict[str, object] = {"account_id": account_id} if account_id is not None else {}
    return await _bridge_json_request("POST", bridge_url, "/auth/logout", payload=payload, timeout=timeout)


def chatgpt_auth_epoch(environ: Mapping[str, str] | None = None) -> tuple[object, ...]:
    """返回当前 ChatGPT 授权代际，供缓存键在无页面轮询或同号重登时自动感知变化。"""

    try:
        bridge = chatgpt_bridge_url(environ)
    except ChatGPTAuthError:
        return ("bridge-invalid",)
    if bridge is not None:
        probed = probe_bridge_status(bridge)
        return ("bridge", bridge, probed.get("active_account"), probed.get("auth_generation"))
    try:
        status = ChatGPTAuthStore().status()
        return ("local", status.get("selected_account"), status.get("auth_generation"))
    except (ChatGPTAuthError, OSError):
        return ("local", None, None)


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
    "bridge_auth_status",
    "bridge_logout_account",
    "bridge_select_account",
    "bridge_start_login",
    "chatgpt_auth_epoch",
    "chatgpt_bridge_url",
    "probe_bridge_status",
    "resolve_chatgpt_runtime_auth",
]
