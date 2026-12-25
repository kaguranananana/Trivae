from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from trivae.config.settings import ModelSettings
from trivae.retrieval.semantic.contracts import SemanticIndexStatusReport

ProviderStatus = Literal["ready", "not_configured"]
DatabaseStatus = Literal["ready", "unavailable"]


@dataclass(frozen=True)
class ProviderReadiness:
    status: ProviderStatus
    provider: str | None
    model: str | None
    error_code: str | None = None
    message: str | None = None
    auth_mode: str | None = None
    protocol: str | None = None

    @classmethod
    def from_settings(cls, settings: ModelSettings) -> ProviderReadiness:
        if settings.provider == "chatgpt-plan":
            from trivae.auth import ChatGPTAuthError, ChatGPTAuthStore, chatgpt_bridge_url, probe_bridge_status

            try:
                bridge = chatgpt_bridge_url()
            except ChatGPTAuthError as exc:
                return cls(
                    status="not_configured", provider=settings.provider, model=settings.model_name,
                    error_code=exc.code, message=str(exc),
                    auth_mode="chatgpt_oauth", protocol="responses",
                )
            if bridge is not None:
                probed = probe_bridge_status(bridge)
                if not probed["online"]:
                    return cls(
                        status="not_configured", provider=settings.provider, model=settings.model_name,
                        error_code="CHATGPT_BRIDGE_OFFLINE",
                        message="本机 ChatGPT 桥接离线，请唤醒 Mac 或切换其他模型",
                        auth_mode="chatgpt_oauth", protocol="responses",
                    )
                authenticated = bool(probed["authenticated"])
                plan_enabled = bool(probed["plan_usage_enabled"])
                return cls(
                    status="ready" if authenticated and plan_enabled else "not_configured",
                    provider=settings.provider,
                    model=settings.model_name,
                    error_code=None if authenticated and plan_enabled else (
                        "CHATGPT_PLAN_SCOPE_REQUIRED" if authenticated else "CHATGPT_LOGIN_REQUIRED"
                    ),
                    message=None if authenticated and plan_enabled else (
                        "Mac 侧 ChatGPT 缺少订阅权限，请在 Mac 运行 trivae auth login --provider chatgpt"
                        if authenticated else "Mac 侧 ChatGPT 未登录，请在 Mac 运行 trivae auth login --provider chatgpt"
                    ),
                    auth_mode="chatgpt_oauth",
                    protocol="responses",
                )

            try:
                auth = ChatGPTAuthStore().status()
            except (ChatGPTAuthError, OSError) as exc:
                return cls(
                    status="not_configured", provider=settings.provider, model=settings.model_name,
                    error_code=getattr(exc, "code", type(exc).__name__), message=str(exc),
                    auth_mode="chatgpt_oauth", protocol="responses",
                )
            authenticated = bool(auth["authenticated"])
            plan_enabled = bool(auth["plan_usage_enabled"])
            return cls(
                status="ready" if authenticated and plan_enabled else "not_configured",
                provider=settings.provider,
                model=settings.model_name,
                error_code=None if authenticated and plan_enabled else (
                    "CHATGPT_PLAN_SCOPE_REQUIRED" if authenticated else "CHATGPT_LOGIN_REQUIRED"
                ),
                message=None if authenticated and plan_enabled else (
                    "ChatGPT plan usage scopes are missing; run trivae auth login --provider chatgpt"
                    if authenticated else "Run trivae auth login --provider chatgpt"
                ),
                auth_mode="chatgpt_oauth",
                protocol="responses",
            )

        return cls(
            status="ready",
            provider=settings.provider,
            model=settings.model_name,
        )

    @classmethod
    def not_configured(cls, error_code: str, message: str) -> ProviderReadiness:
        return cls(
            status="not_configured",
            provider=None,
            model=None,
            error_code=error_code,
            message=message,
        )

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "status": self.status,
            "provider": self.provider,
            "model": self.model,
            "error_code": self.error_code,
            "message": self.message,
        }
        if self.auth_mode is not None:
            result["auth_mode"] = self.auth_mode
            result["protocol"] = self.protocol
        return result


@dataclass(frozen=True)
class ApplicationReadiness:
    database_status: DatabaseStatus
    session_count: int | None
    message_count: int | None
    database_error_code: str | None
    database_message: str | None
    semantic: SemanticIndexStatusReport | None
    semantic_error_code: str | None
    semantic_message: str | None
    provider: ProviderReadiness

    def to_dict(self) -> dict[str, object]:
        return {
            "database": {
                "status": self.database_status,
                "session_count": self.session_count,
                "message_count": self.message_count,
                "error_code": self.database_error_code,
                "message": self.database_message,
            },
            "semantic": (
                None
                if self.semantic is None
                else self.semantic.to_dict()
            ),
            "semantic_error_code": self.semantic_error_code,
            "semantic_message": self.semantic_message,
            "provider": self.provider.to_dict(),
        }
