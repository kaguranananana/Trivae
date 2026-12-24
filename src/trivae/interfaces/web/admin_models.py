"""管理员模型配置。定义和通道选择原子写入同一份 YAML，本机密钥单独持有。"""

from __future__ import annotations

import asyncio
import fcntl
import os
import re
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

import yaml  # type: ignore[import-untyped]
from fastapi import HTTPException

from trivae.auth import ChatGPTAuthError, ChatGPTAuthManager
from trivae.bootstrap.status import ProviderReadiness
from trivae.config.limits import DEFAULT_MAX_TOOL_ROUNDS
from trivae.config.models import (
    DEFAULT_MODELS_PATH,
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
from trivae.config.runtime_control_store import RuntimeControlStore
from trivae.config.settings import SettingsError, load_settings
from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter

from .admin_model_capabilities import (
    FetchedCapabilities,
    apply_capabilities_to_entry,
    apply_context_window_override,
    fetch_chatgpt_catalog_map,
    parse_optional_context_window_tokens,
)
from .admin_model_probe import (
    build_draft_model_settings,
    generate_profile_id,
    probe_model_connection,
    validate_api_base_url,
    validate_api_key,
)


async def check_web_model(
    config: RuntimeControlConfig,
    *,
    profile_id: str | None = None,
    draft: dict[str, Any] | None = None,
    database_path: Path | None = None,
) -> dict[str, str]:
    """Only send a fixed connection probe. No tools, sessions or chat data."""
    try:
        if draft is not None:
            settings = build_draft_model_settings(draft, database_path=database_path)
        else:
            override = profile_id.strip() if isinstance(profile_id, str) and profile_id.strip() else None
            settings = resolve_effective_model_settings(
                config,
                channel="web",
                database_path=database_path,
                model_id_override=override,
            )
    except (ModelConfigurationError, SettingsError) as exc:
        if draft is not None:
            raise HTTPException(400, str(exc)) from exc
        msg = "所选模型不可用或缺少有效凭据。" if profile_id else "请先保存有效的网页模型和凭据。"
        raise HTTPException(400, msg) from exc
    return await probe_model_connection(settings, runtime_cls=OpenAIAgentsRuntimeAdapter)


def _effective_reasoning_effort(settings: Any) -> str | None:
    if settings.provider == "chatgpt-plan":
        return settings.chatgpt_reasoning_effort
    return settings.reasoning_effort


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
    *,
    database_path: Path | None = None,
) -> dict[str, object]:
    try:
        settings = resolve_effective_model_settings(config, channel=channel, catalog=catalog, database_path=database_path)
        status = ProviderReadiness.from_settings(settings)
        return {
            "status": status.status, "error": status.message, "error_code": status.error_code,
            "profile_id": settings.model_profile, "provider": settings.provider, "model": settings.model_name,
            "max_tool_rounds": settings.max_tool_rounds, "reasoning_effort": _effective_reasoning_effort(settings),
            "answer_calibration_enabled": settings.answer_calibration_enabled,
        }
    except SettingsError as exc:
        return {"status": "not_configured", "error": str(exc)}


def project_chat_models(config: RuntimeControlConfig, *, database_path: Path | None = None) -> dict[str, object]:
    """返回对话界面内联模型选择器所需的非敏感模型目录与当前生效配置。"""

    try:
        catalog = load_model_catalog(models_config_path(database_path=database_path))
    except ModelConfigurationError as exc:
        return {
            "status": "not_configured", "error": str(exc), "active_profile_id": None,
            "active_provider": None, "active_model": None, "active_reasoning_effort": None, "profiles": [],
        }
    effective = _effective(config, "web", catalog, database_path=database_path)

    def _profile_effective_effort(item: dict[str, object]) -> str | None:
        if not item["ready"]:
            return None
        try:
            return _effective_reasoning_effort(resolve_effective_model_settings(
                config, channel="web", catalog=catalog, database_path=database_path, model_id_override=str(item["id"]),
            ))
        except SettingsError:
            return None

    profiles = [
        {
            "id": item["id"], "provider": item["provider"], "model": item["model"], "ready": item["ready"],
            "error_code": item["error_code"], "message": item["message"],
            "default_reasoning_effort": item["default_reasoning_effort"],
            "effective_reasoning_effort": _profile_effective_effort(item),
            "supported_reasoning_efforts": item["supported_reasoning_efforts"],
        }
        for item in list_model_profiles_status(catalog)
    ]
    return {
        "status": effective.get("status", "not_configured"), "error": effective.get("error"),
        "active_profile_id": effective.get("profile_id"), "active_provider": effective.get("provider"),
        "active_model": effective.get("model"), "active_reasoning_effort": effective.get("reasoning_effort"),
        "profiles": profiles,
    }


def project_config(config: RuntimeControlConfig, *, database_path: Path | None = None) -> dict[str, object]:
    defaults = _service_defaults()
    try:
        catalog = load_model_catalog(models_config_path(database_path=database_path))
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
            "web": _effective(config, "web", catalog, database_path=database_path),
            "onebot": _effective(config, "onebot", catalog, database_path=database_path),
            "digest": _effective(config, "digest", catalog, database_path=database_path),
        },
    }


async def _verify_subscription(model: str) -> FetchedCapabilities:
    try:
        models_map = await fetch_chatgpt_catalog_map(timeout=8.0, manager_factory=ChatGPTAuthManager)
    except (ChatGPTAuthError, TimeoutError, OSError) as exc:
        raise ModelConfigurationError("无法核实订阅模型，请检查 ChatGPT 登录与连接") from exc
    if model not in models_map:
        raise ModelConfigurationError("当前订阅账号的模型目录中没有此型号")
    declared, supported, default, ctx_window = models_map[model]
    return FetchedCapabilities(True, declared, supported, default, ctx_window)


def _put_profile(
    raw: dict[str, Any],
    spec: Any,
    edit: bool,
    *,
    capabilities: FetchedCapabilities | None = None,
) -> tuple[str, tuple[str, str] | None]:
    if not isinstance(spec, dict) or set(spec) - {"id", "model", "provider", "base_url", "api_key", "model_context_window_tokens"}:
        raise ModelConfigurationError("模型字段不正确")
    has_ctx = "model_context_window_tokens" in spec
    ctx_window = parse_optional_context_window_tokens(spec.get("model_context_window_tokens")) if has_ctx else None
    if not all(isinstance(v, str) for k, v in spec.items() if k != "model_context_window_tokens"):
        raise ModelConfigurationError("模型字段必须是文本")
    pid, model, provider = spec.get("id", "").strip(), spec.get("model", "").strip(), spec.get("provider")
    key, base = spec.get("api_key", "").strip(), spec.get("base_url", "").strip()
    if not model or len(model) > 200:
        raise ModelConfigurationError("请填写有效的模型 ID")
    if not pid:
        if edit:
            raise ModelConfigurationError("请填写有效的配置名称和模型 ID")
        pid = generate_profile_id(model, base, raw["models"])
    elif not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", pid):
        raise ModelConfigurationError("请填写有效的配置名称和模型 ID")
    old = raw["models"].get(pid)
    if bool(old) != edit or (old and not old.get("selectable", True)):
        raise ModelConfigurationError("配置名称已占用或不可修改，请刷新后重试")
    if old and old["provider"] != provider:
        raise ModelConfigurationError("请新增配置来更换服务类型")
    entry = dict(old or {}, provider=provider, model=model)
    raw["models"][pid] = entry
    model_changed = not old or old["model"] != model
    if provider == "chatgpt-plan":
        if key or base:
            raise ModelConfigurationError("订阅模型仅使用官方地址和本机授权")
        if model_changed:
            if capabilities is None or not capabilities.fetched:
                capabilities = asyncio.run(_verify_subscription(model))
            entry.pop("parameters", None)
            entry.pop("capabilities", None)
        if has_ctx:
            apply_context_window_override(entry, ctx_window)
        if capabilities is not None and capabilities.fetched:
            apply_capabilities_to_entry(entry, capabilities)
        entry["auth"] = {"type": "chatgpt_oauth"}
        return pid, None
    if provider not in {"deepseek", "openai-compatible"}:
        raise ModelConfigurationError("不支持的服务类型")
    validated_base = validate_api_base_url(base)
    if model_changed or not old or old.get("base_url") != validated_base:
        entry.pop("parameters", None)
        entry.pop("capabilities", None)
    if has_ctx:
        apply_context_window_override(entry, ctx_window)
    if capabilities is not None and capabilities.fetched:
        apply_capabilities_to_entry(entry, capabilities)
    entry["base_url"] = validated_base
    if not key:
        if old and old["base_url"] == validated_base:
            return pid, None
        raise ModelConfigurationError("新增配置或修改服务地址时必须填写 API Key")
    validated_key, key_id = validate_api_key(key), uuid.uuid4().hex
    entry["auth"] = {"type": "api_key", "key_id": key_id}
    return pid, (key_id, validated_key)


def require_selectable(catalog: ModelCatalog, pid: str) -> None:
    profile = catalog.profiles.get(pid)
    if not profile or not profile.selectable:
        raise ModelConfigurationError("请选择已启用的模型")
    status = ProviderReadiness.from_settings(load_settings(model_id=pid, catalog=catalog))
    if status.status != "ready":
        raise ModelConfigurationError("模型凭据未配置，请先完成授权")


def _resolve_writable_target(database_path: Path | None) -> Path:
    """解析真实写入目标路径（沿软链接定位到目标文件）；未显式指定 TRIVAE_MODELS_CONFIG 时拒绝覆盖受 Git 跟踪的模板。"""

    resolved = models_config_path(database_path=database_path, for_write=True).resolve()
    if not os.environ.get("TRIVAE_MODELS_CONFIG", "").strip():
        if resolved == DEFAULT_MODELS_PATH.resolve():
            raise ModelConfigurationError("默认模型写入路径不能指向仓库模板 config/models.yaml，请将数据库放到独立数据目录或设置 TRIVAE_MODELS_CONFIG")
    return resolved


def _write_key_file(keys_dir: Path, key_id: str, key_text: str) -> Path:
    keys_dir.mkdir(mode=0o700, exist_ok=True)
    target = keys_dir / key_id
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with open(fd, "w", encoding="utf-8") as key_file:
            fd = -1
            key_file.write(key_text)
            key_file.flush()
            os.fsync(key_file.fileno())
    except BaseException:
        if fd >= 0:
            os.close(fd)
        target.unlink(missing_ok=True)
        raise
    return target


def _write_catalog(
    read_path: Path,
    write_target: Path,
    raw: dict[str, Any],
    secret: tuple[str, str] | None,
) -> None:
    created_keys: list[Path] = []
    write_target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=write_target.parent, delete=False, mode="w", encoding="utf-8") as out:
        temp = Path(out.name)
        try:
            yaml.safe_dump(raw, out, allow_unicode=True, sort_keys=False)
            out.flush()
            os.fsync(out.fileno())
            os.fchmod(out.fileno(), read_path.stat().st_mode & 0o777)
            dst_keys_dir = write_target.parent / ".trivae-keys"
            # 首次由只读模板落盘到数据目录时，一并迁移最终 YAML 仍引用的已有本机密钥；任一步失败全量回滚。
            if read_path.resolve() != write_target.resolve():
                src_keys_dir = read_path.parent / ".trivae-keys"
                models_map = raw.get("models") if isinstance(raw, dict) else None
                new_key_id = secret[0] if secret else None
                if isinstance(models_map, dict):
                    for item in models_map.values():
                        auth = item.get("auth") if isinstance(item, dict) else None
                        key_id = auth.get("key_id") if isinstance(auth, dict) else None
                        if not isinstance(key_id, str) or key_id == new_key_id or not re.fullmatch(r"[0-9a-f]{32}", key_id):
                            continue
                        src_key = src_keys_dir / key_id
                        if src_key.is_file() and not (dst_keys_dir / key_id).exists():
                            created_keys.append(_write_key_file(dst_keys_dir, key_id, src_key.read_text(encoding="utf-8")))
            if secret:
                created_keys.append(_write_key_file(dst_keys_dir, secret[0], secret[1]))
            temp.replace(write_target)
        except BaseException:
            temp.unlink(missing_ok=True)
            for key_path in created_keys:
                key_path.unlink(missing_ok=True)
            raise


@contextmanager
def models_catalog_lock(
    path: Path | None = None,
    *,
    database_path: Path | None = None,
) -> Iterator[Path]:
    """锁目标模型目录 inode，统一序列化写入与分群绑定；严格复用 models_config_path 解析读路径。"""

    lock_target = (path or models_config_path(database_path=database_path, for_write=True)).resolve()
    lock_dir = lock_target.parent
    lock_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_dir, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        read_path = path if path is not None else models_config_path(database_path=database_path)
        yield read_path.resolve()
    finally:
        os.close(fd)


def save_models(
    config: RuntimeControlConfig,
    payload: dict[str, Any],
    *,
    profile: bool,
    database_path: Path | None = None,
    capabilities: FetchedCapabilities | None = None,
) -> str | None:
    try:
        write_target = _resolve_writable_target(database_path)
        with models_catalog_lock(database_path=database_path) as read_path:
            catalog = load_model_catalog(read_path)
            if payload.get("revision") != catalog.revision:
                raise HTTPException(409, "模型文件已更新，请刷新后重试")
            raw = yaml.safe_load(read_path.read_text(encoding="utf-8"))
            secret = None
            saved_pid: str | None = None
            if profile:
                saved_pid, secret = _put_profile(
                    raw, payload.get("profile"), payload.get("edit") is True, capabilities=capabilities
                )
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
            updated = parse_catalog(raw, revision="", source_path=read_path)
            if not profile and updated.channels:
                for pid in (
                    updated.channels.web_model_id,
                    updated.channels.onebot_model_id,
                    updated.channels.digest_model_id,
                ):
                    if pid:
                        require_selectable(updated, pid)
            if load_model_catalog(read_path).revision != catalog.revision:
                raise HTTPException(409, "模型文件已更新，请刷新后重试")
            _write_catalog(read_path, write_target, raw, secret)
            return saved_pid
    except (ModelConfigurationError, SettingsError, RuntimeControlError) as exc:
        raise HTTPException(400, str(exc)) from exc
    except (ValueError, yaml.YAMLError) as exc:
        raise HTTPException(400, "请检查模型文件与服务地址格式") from exc
    except OSError as exc:
        raise HTTPException(500, "无法写入模型配置，请检查文件和目录权限") from exc


def delete_model_profile(
    control_store: RuntimeControlStore,
    *,
    profile_id: str,
    revision: str,
    database_path: Path | None = None,
) -> None:
    """带目录锁、乐观锁与最新引用保护地删除未占用的可选模型配置，并清理无引用密钥文件。"""

    pid = profile_id.strip()
    if not pid:
        raise HTTPException(400, "请指定要删除的模型名称")
    try:
        write_target = _resolve_writable_target(database_path)
        with models_catalog_lock(database_path=database_path) as read_path:
            catalog = load_model_catalog(read_path)
            if revision != catalog.revision:
                raise HTTPException(409, "模型文件已更新，请刷新后重试")
            raw = yaml.safe_load(read_path.read_text(encoding="utf-8"))
            models_map = raw.get("models") if isinstance(raw, dict) else None
            if not isinstance(models_map, dict) or pid not in models_map:
                raise HTTPException(404, f"模型配置不存在：{pid}")
            target = models_map[pid]
            if not isinstance(target, dict) or not target.get("selectable", True):
                raise ModelConfigurationError("内置或不可选模型不能删除")

            # 在持锁状态下读取最新控制库配置，并沿正式通道解析链路核对旧部署环境变量选择与当前通道占用。
            fresh_config = control_store.read_config()
            in_use: list[str] = []
            defaults = raw.get("defaults") or {}
            evaluation = raw.get("evaluation") or {}
            if defaults.get("web") == pid or defaults.get("query") == pid:
                in_use.append("系统默认模型")
            if evaluation.get("agent") == pid or evaluation.get("judge") == pid:
                in_use.append("评测配置")
            channels = catalog.channels or fresh_config.models
            env_legacy_override = "TRIVAE_MODEL_PROVIDER" in os.environ or "TRIVAE_MODEL_NAME" in os.environ
            env_model_id = None if env_legacy_override else (os.environ.get("TRIVAE_MODEL_ID", "").strip() or None)
            channel_checks: tuple[tuple[str | None, str], ...] = (
                (channels.web_model_id, "网页对话"),
                (channels.onebot_model_id or channels.web_model_id, "QQ 机器人"),
                (channels.digest_model_id or channels.web_model_id, "每日日报"),
            )
            for explicit_id, label in channel_checks:
                active_id = explicit_id
                if active_id is None and not env_legacy_override:
                    try:
                        active_id = catalog.select("web", env_model_id).profile_id
                    except ModelConfigurationError:
                        active_id = env_model_id
                if active_id == pid:
                    in_use.append(label)
            used_groups = [gid for gid, rule in sorted(fresh_config.onebot.groups.items()) if rule.model_id == pid]
            if used_groups:
                in_use.append(f"QQ 群 {', '.join(used_groups[:3])}")
            if in_use:
                raise ModelConfigurationError(f"模型正在被{'、'.join(in_use)}使用，请先切换后再删除")

            removed = models_map.pop(pid)
            parse_catalog(raw, revision="", source_path=read_path)
            if load_model_catalog(read_path).revision != catalog.revision:
                raise HTTPException(409, "模型文件已更新，请刷新后重试")
            _write_catalog(read_path, write_target, raw, None)

            removed_auth = removed.get("auth") if isinstance(removed, dict) else None
            removed_key_id = removed_auth.get("key_id") if isinstance(removed_auth, dict) else None
            if isinstance(removed_key_id, str) and re.fullmatch(r"[0-9a-f]{32}", removed_key_id):
                still_used = any(
                    isinstance(item, dict)
                    and isinstance(item.get("auth"), dict)
                    and item["auth"].get("key_id") == removed_key_id
                    for item in models_map.values()
                )
                if not still_used:
                    (write_target.parent / ".trivae-keys" / removed_key_id).unlink(missing_ok=True)
    except HTTPException:
        raise
    except (ModelConfigurationError, SettingsError, RuntimeControlError) as exc:
        raise HTTPException(400, str(exc)) from exc
    except (ValueError, yaml.YAMLError) as exc:
        raise HTTPException(400, "无法解析模型配置文件") from exc
    except OSError as exc:
        raise HTTPException(500, "无法更新模型配置，请检查文件和目录权限") from exc
