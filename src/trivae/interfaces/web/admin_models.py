"""管理员模型配置。定义和通道选择原子写入同一份 YAML，本机密钥单独持有。"""

from __future__ import annotations

import asyncio
import fcntl
import os
import re
import tempfile
import uuid
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml  # type: ignore[import-untyped]
from fastapi import HTTPException

from trivae.auth import ChatGPTAuthError, ChatGPTAuthManager, resolve_chatgpt_runtime_auth
from trivae.bootstrap.status import ProviderReadiness
from trivae.config.limits import DEFAULT_MAX_TOOL_ROUNDS
from trivae.config.model_capabilities import resolve_reasoning_effort
from trivae.config.models import (
    ModelCatalog,
    ModelConfigurationError,
    load_model_catalog,
    models_config_path,
    parse_catalog,
)
from trivae.config.runtime_control import (
    RuntimeControlConfig,
    RuntimeControlError,
    list_model_profiles_status,
    resolve_effective_model_settings,
)
from trivae.config.settings import SettingsError, load_settings
from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter


async def check_web_model(config: RuntimeControlConfig) -> dict[str, str]:
    """Only send a fixed connection probe. No tools, sessions or chat data."""
    try:
        settings = resolve_effective_model_settings(config, channel="web")
        async with aclosing(OpenAIAgentsRuntimeAdapter(settings=settings)) as runtime:
            async with asyncio.timeout(30):
                reply = await runtime.complete_text_with_observation(
                    "Reply with OK.", json_mode=False, max_tokens_override=128,
                )
    except SettingsError as exc:
        raise HTTPException(400, "请先保存有效的网页模型和凭据。") from exc
    except TimeoutError as exc:
        raise HTTPException(504, "等待模型回复超时，请检查网络和接口地址。") from exc
    except Exception as exc:
        # Provider errors may contain endpoint credentials or response text.
        raise HTTPException(502, "连接失败，请检查模型 ID、接口地址、凭据和账户额度。") from exc
    if not reply.content or not reply.content.strip():
        raise HTTPException(502, "模型返回了空文本，请检查模型配置。")
    return {"model": settings.model_name}


def _effective_reasoning_effort(settings: Any) -> str | None:
    if settings.provider == "chatgpt-plan":
        return settings.chatgpt_reasoning_effort
    return settings.reasoning_effort or resolve_reasoning_effort(
        provider=settings.provider, model_name=settings.model_name
    )


def _service_defaults() -> dict[str, object]:
    raw_cal = os.environ.get("TRIVAE_ANSWER_CALIBRATION_ENABLED", "").strip().lower()
    raw_rounds = os.environ.get("TRIVAE_MAX_TOOL_ROUNDS", "").strip()
    try:
        default_rounds = int(raw_rounds) if raw_rounds and int(raw_rounds) > 0 else DEFAULT_MAX_TOOL_ROUNDS
    except ValueError:
        default_rounds = DEFAULT_MAX_TOOL_ROUNDS
    return {
        "answer_calibration_enabled": raw_cal in {"1", "true", "yes", "on"},
        "max_tool_rounds": default_rounds,
    }


def _effective(
    config: RuntimeControlConfig,
    channel: Literal["web", "onebot", "digest"],
    catalog: ModelCatalog,
) -> dict[str, object]:
    try:
        settings = resolve_effective_model_settings(config, channel=channel, catalog=catalog)
        status = ProviderReadiness.from_settings(settings)
        return {
            "status": status.status,
            "error": status.message,
            "error_code": status.error_code,
            "profile_id": settings.model_profile,
            "provider": settings.provider,
            "model": settings.model_name,
            "max_tool_rounds": settings.max_tool_rounds,
            "reasoning_effort": _effective_reasoning_effort(settings),
            "answer_calibration_enabled": settings.answer_calibration_enabled,
        }
    except SettingsError as exc:
        return {"status": "not_configured", "error": str(exc)}


def project_chat_models(config: RuntimeControlConfig) -> dict[str, object]:
    """返回对话界面内联模型选择器所需的非敏感模型目录与当前生效配置。"""

    try:
        catalog = load_model_catalog(models_config_path())
    except ModelConfigurationError as exc:
        return {
            "status": "not_configured",
            "error": str(exc),
            "active_profile_id": None,
            "active_provider": None,
            "active_model": None,
            "active_reasoning_effort": None,
            "profiles": [],
        }
    effective = _effective(config, "web", catalog)
    profiles = [
        {
            "id": item["id"],
            "provider": item["provider"],
            "model": item["model"],
            "ready": item["ready"],
            "error_code": item["error_code"],
            "message": item["message"],
            "default_reasoning_effort": item["default_reasoning_effort"],
            "supported_reasoning_efforts": item["supported_reasoning_efforts"],
        }
        for item in list_model_profiles_status(catalog)
    ]
    return {
        "status": effective.get("status", "not_configured"),
        "error": effective.get("error"),
        "active_profile_id": effective.get("profile_id"),
        "active_provider": effective.get("provider"),
        "active_model": effective.get("model"),
        "active_reasoning_effort": effective.get("reasoning_effort"),
        "profiles": profiles,
    }


def project_config(config: RuntimeControlConfig) -> dict[str, object]:
    defaults = _service_defaults()
    try:
        catalog = load_model_catalog(models_config_path())
    except ModelConfigurationError as exc:
        return {
            "config": config.to_dict(), "model_profiles": [], "catalog_revision": None,
            "service_defaults": defaults,
            "effective_models": {c: {"status": "not_configured", "error": str(exc)} for c in ("web", "onebot", "digest")},
        }
    models = catalog.channels or config.models
    return {
        "config": replace(config, models=models).to_dict(),
        "catalog_revision": catalog.revision,
        "service_defaults": defaults,
        "model_profiles": list_model_profiles_status(catalog),
        "effective_models": {
            "web": _effective(config, "web", catalog),
            "onebot": _effective(config, "onebot", catalog),
            "digest": _effective(config, "digest", catalog),
        },
    }


async def _verify_subscription(model: str) -> None:
    manager, _ = resolve_chatgpt_runtime_auth(manager_factory=ChatGPTAuthManager)
    try:
        models = await asyncio.wait_for(manager.list_models(), timeout=8)
        if not any(m["slug"] == model for m in models):
            raise ModelConfigurationError("当前订阅账号的模型目录中没有此型号")
    except (ChatGPTAuthError, TimeoutError, OSError) as exc:
        raise ModelConfigurationError("无法核实订阅模型，请检查 ChatGPT 登录与连接") from exc
    finally:
        await manager.aclose()


def _put_profile(raw: dict[str, Any], spec: Any, edit: bool) -> tuple[str, str] | None:
    if not isinstance(spec, dict) or set(spec) - {"id", "model", "provider", "base_url", "api_key"}:
        raise ModelConfigurationError("模型字段不正确")
    if not all(isinstance(v, str) for v in spec.values()):
        raise ModelConfigurationError("模型字段必须是文本")
    pid = spec.get("id", "").strip()
    model = spec.get("model", "").strip()
    provider = spec.get("provider")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", pid) or not model or len(model) > 200:
        raise ModelConfigurationError("请填写有效的配置名称和模型 ID")
    old = raw["models"].get(pid)
    if bool(old) != edit or (old and not old.get("selectable", True)):
        raise ModelConfigurationError("配置名称已占用或不可修改，请刷新后重试")
    if old and old["provider"] != provider:
        raise ModelConfigurationError("请新增配置来更换服务类型")
    entry = dict(old or {}, provider=provider, model=model)
    raw["models"][pid] = entry
    key = spec.get("api_key", "").strip()
    base = spec.get("base_url", "").strip()
    if provider == "chatgpt-plan":
        if key or base:
            raise ModelConfigurationError("订阅模型仅使用官方地址和本机授权")
        if not old or old["model"] != model:
            asyncio.run(_verify_subscription(model))
            entry.pop("parameters", None)
        entry["auth"] = {"type": "chatgpt_oauth"}
        return None
    if provider not in {"deepseek", "openai-compatible"}:
        raise ModelConfigurationError("不支持的服务类型")
    if old and old["model"] != model:
        entry.pop("parameters", None)
    url = urlsplit(base)
    if not url.hostname or (url.scheme != "https" and not (
        url.scheme == "http" and url.hostname in {"localhost", "::1", "127.0.0.1"}
    )):
        raise ModelConfigurationError("服务地址须使用 HTTPS，本机可用 HTTP")
    if url.port == 0:
        raise ModelConfigurationError("服务端口无效")
    entry["base_url"] = base
    if not key:
        if old and old["base_url"] == base:
            return None
        raise ModelConfigurationError("新增配置或修改服务地址时必须填写 API Key")
    if not key.isascii() or not key.isprintable() or len(key) > 8192:
        raise ModelConfigurationError("API Key 格式错误")
    key_id = uuid.uuid4().hex
    entry["auth"] = {"type": "api_key", "key_id": key_id}
    return key_id, key


def require_selectable(catalog: ModelCatalog, pid: str) -> None:
    profile = catalog.profiles.get(pid)
    if not profile or not profile.selectable:
        raise ModelConfigurationError("请选择已启用的模型")
    status = ProviderReadiness.from_settings(load_settings(model_id=pid, catalog=catalog))
    if status.status != "ready":
        raise ModelConfigurationError("模型凭据未配置，请先完成授权")


def _write_catalog(path: Path, raw: dict[str, Any], secret: tuple[str, str] | None) -> None:
    new_key = None
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as out:
        temp = Path(out.name)
        try:
            yaml.safe_dump(raw, out, allow_unicode=True, sort_keys=False)
            out.flush()
            os.fsync(out.fileno())
            os.fchmod(out.fileno(), path.stat().st_mode & 0o777)
            if secret:
                key_id, key = secret
                directory = path.parent / ".trivae-keys"
                directory.mkdir(mode=0o700, exist_ok=True)
                target = directory / key_id
                with open(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as key_file:
                    new_key = target
                    key_file.write(key)
                    key_file.flush()
                    os.fsync(key_file.fileno())
            temp.replace(path)
        except BaseException:
            temp.unlink(missing_ok=True)
            if new_key:
                new_key.unlink(missing_ok=True)
            raise


def save_models(config: RuntimeControlConfig, payload: dict[str, Any], *, profile: bool) -> None:
    path = models_config_path().resolve()
    try:
        # 锁目录 inode，避免原子替换后另一进程仍锁在旧文件上。
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            catalog = load_model_catalog(path)
            if payload.get("revision") != catalog.revision:
                raise HTTPException(409, "模型文件已更新，请刷新后重试")
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            secret = None
            if profile:
                secret = _put_profile(raw, payload.get("profile"), payload.get("edit") is True)
            else:
                changes = payload.get("models")
                if not isinstance(changes, dict) or set(payload) - {"models", "revision"}:
                    raise ModelConfigurationError("请分别保存模型和群聊设置")
                merged_channels = {**(catalog.channels or config.models).to_dict(), **changes}
                if merged_channels.get("api_reasoning_effort") is None:
                    merged_channels.pop("api_reasoning_effort", None)
                if merged_channels.get("digest_model_id") is None:
                    merged_channels.pop("digest_model_id", None)
                raw["channels"] = merged_channels
            updated = parse_catalog(raw, revision="")
            if not profile and updated.channels:
                for pid in (
                    updated.channels.web_model_id,
                    updated.channels.onebot_model_id,
                    updated.channels.digest_model_id,
                ):
                    if pid:
                        require_selectable(updated, pid)
            if load_model_catalog(path).revision != catalog.revision:
                raise HTTPException(409, "模型文件已更新，请刷新后重试")
            _write_catalog(path, raw, secret)
        finally:
            os.close(fd)
    except (ModelConfigurationError, SettingsError, RuntimeControlError) as exc:
        raise HTTPException(400, str(exc)) from exc
    except (ValueError, yaml.YAMLError) as exc:
        raise HTTPException(400, "请检查模型文件与服务地址格式") from exc
    except OSError as exc:
        raise HTTPException(500, "无法写入模型配置，请检查文件和目录权限") from exc
