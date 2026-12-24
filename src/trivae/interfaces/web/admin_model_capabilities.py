"""从各服务商 /models 拉取并同步模型推理强度能力，不持有任何静态硬编码档位。"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]
from fastapi import HTTPException
from openai import AsyncOpenAI

from trivae.auth import ChatGPTAuthError, ChatGPTAuthManager, chatgpt_auth_epoch, resolve_chatgpt_runtime_auth
from trivae.config.model_capabilities import (
    extract_model_context_window,
    extract_model_reasoning_capabilities_status,
)
from trivae.config.models import (
    ModelConfigurationError,
    load_model_catalog,
    models_config_path,
    parse_catalog,
)
from trivae.config.settings import SettingsError, load_settings

_CACHE_TTL_SECONDS = 60.0
_CACHE_MAX_ENTRIES = 32
_SYNC_TIMEOUT_SECONDS = 8.0
_SAVE_API_TIMEOUT_SECONDS = 5.0

CapabilityStatus = tuple[bool, tuple[str, ...], str | None, int | None]


@dataclass(frozen=True)
class FetchedCapabilities:
    """保存/同步拉取结果。

    - ``fetched=False``：远端拉取失败或未包含该模型；编辑同模型时保留已有能力。
    - ``declared=False``：远端返回了模型 ID，但未提供任何推理强度元数据字段；不得据此抹掉已有配置。
    - ``declared=True``：远端明确声明了可用推理强度集合（含显式空列表）。
    """

    fetched: bool
    declared: bool = False
    supported: tuple[str, ...] = ()
    default: str | None = None
    context_window_tokens: int | None = None


_DISCOVERY_CACHE: dict[tuple[object, ...], tuple[float, dict[str, CapabilityStatus]]] = {}


def clear_discovery_cache() -> None:
    _DISCOVERY_CACHE.clear()


def serialize_capabilities(
    supported: tuple[str, ...],
    default: str | None,
    *,
    include_empty: bool = False,
    context_window_tokens: int | None = None,
) -> dict[str, object] | None:
    if not supported and not include_empty and context_window_tokens is None:
        return None
    result: dict[str, object] = {"supported_reasoning_efforts": list(supported)}
    if default is not None and default in supported:
        result["default_reasoning_effort"] = default
    if context_window_tokens is not None:
        result["context_window_tokens"] = context_window_tokens
    return result


def _api_cache_key(provider: str, base_url: str, api_key: str) -> tuple[object, ...]:
    return (provider, base_url, hashlib.sha256(api_key.encode("utf-8")).digest())


def _chatgpt_cache_key() -> tuple[object, ...]:
    return ("chatgpt-plan", chatgpt_auth_epoch())


def _cache_get(key: tuple[object, ...]) -> dict[str, CapabilityStatus] | None:
    entry = _DISCOVERY_CACHE.get(key)
    if entry is None:
        return None
    expires_at, data = entry
    if time.monotonic() > expires_at:
        _DISCOVERY_CACHE.pop(key, None)
        return None
    return data


def _cache_put(key: tuple[object, ...], data: dict[str, CapabilityStatus]) -> None:
    now = time.monotonic()
    if len(_DISCOVERY_CACHE) >= _CACHE_MAX_ENTRIES:
        expired = [k for k, (exp, _) in _DISCOVERY_CACHE.items() if now > exp]
        for k in expired:
            _DISCOVERY_CACHE.pop(k, None)
        if len(_DISCOVERY_CACHE) >= _CACHE_MAX_ENTRIES:
            _DISCOVERY_CACHE.pop(next(iter(_DISCOVERY_CACHE)))
    _DISCOVERY_CACHE[key] = (now + _CACHE_TTL_SECONDS, dict(data))


def remember_discovered_capabilities(
    *,
    provider: str,
    capabilities_by_model: Mapping[str, CapabilityStatus],
    base_url: str = "",
    api_key: str = "",
) -> None:
    key = _chatgpt_cache_key() if provider == "chatgpt-plan" else _api_cache_key(provider, base_url, api_key)
    _cache_put(key, dict(capabilities_by_model))


async def _fetch_api_capabilities_map(
    *,
    provider: str,
    base_url: str,
    api_key: str,
    timeout: float,
    client_cls: type[AsyncOpenAI],
    use_cache: bool,
) -> dict[str, CapabilityStatus] | None:
    key = _api_cache_key(provider, base_url, api_key)
    if use_cache:
        cached = _cache_get(key)
        if cached is not None:
            return cached
    try:
        async with client_cls(api_key=api_key, base_url=base_url, max_retries=0) as client:
            async with asyncio.timeout(timeout):
                page = await client.models.list()
    except Exception:
        return None
    raw_items = getattr(page, "data", page)
    if not isinstance(raw_items, (list, tuple)):
        return None
    found: dict[str, CapabilityStatus] = {}
    for item in raw_items:
        raw_id = item.get("id") if isinstance(item, Mapping) else getattr(item, "id", None)
        if isinstance(raw_id, str):
            cleaned = raw_id.strip()
            if cleaned and len(cleaned) <= 200 and cleaned not in found:
                declared, supported, default = extract_model_reasoning_capabilities_status(item)
                found[cleaned] = (declared, supported, default, extract_model_context_window(item))
    _cache_put(key, found)
    return found


async def fetch_chatgpt_catalog_map(
    *,
    timeout: float = _SYNC_TIMEOUT_SECONDS,
    manager_factory: Callable[[], ChatGPTAuthManager] = ChatGPTAuthManager,
) -> dict[str, CapabilityStatus]:
    manager, _ = resolve_chatgpt_runtime_auth(manager_factory=manager_factory)
    try:
        items = await asyncio.wait_for(manager.list_models(), timeout=timeout)
    finally:
        await manager.aclose()
    found: dict[str, CapabilityStatus] = {}
    for item in items:
        if not isinstance(item, Mapping):
            continue
        raw_slug = item.get("slug")
        if isinstance(raw_slug, str) and raw_slug.strip():
            slug = raw_slug.strip()
            if slug not in found:
                declared, supported, default = extract_model_reasoning_capabilities_status(item)
                found[slug] = (declared, supported, default, extract_model_context_window(item))
    _cache_put(_chatgpt_cache_key(), found)
    return found


async def resolve_profile_capabilities_for_save(
    spec: Any,
    *,
    edit: bool,
    database_path: Path | None,
    manager_factory: Callable[[], ChatGPTAuthManager] = ChatGPTAuthManager,
    client_cls: type[AsyncOpenAI] = AsyncOpenAI,
) -> FetchedCapabilities:
    """在获取目录写锁前拉取目标模型的推理强度能力，并对订阅模型执行账号目录核验。"""

    from .admin_model_probe import resolve_draft_api_key, validate_api_base_url

    if not isinstance(spec, dict) or set(spec) - {
        "id", "model", "provider", "base_url", "api_key", "model_context_window_tokens",
    }:
        return FetchedCapabilities(fetched=False)
    if "model_context_window_tokens" in spec:
        parse_optional_context_window_tokens(spec.get("model_context_window_tokens"))
    if not all(isinstance(v, str) for k, v in spec.items() if k != "model_context_window_tokens"):
        return FetchedCapabilities(fetched=False)
    provider = str(spec.get("provider") or "").strip()
    model = str(spec.get("model") or "").strip()
    pid = str(spec.get("id") or "").strip()
    base = str(spec.get("base_url") or "").strip()
    key = str(spec.get("api_key") or "").strip()
    if not model or len(model) > 200:
        return FetchedCapabilities(fetched=False)

    existing_same_model = False
    try:
        catalog = load_model_catalog(models_config_path(database_path=database_path))
    except ModelConfigurationError:
        catalog = None
    if catalog is not None and pid:
        old = catalog.profiles.get(pid)
        if bool(old) != edit or (old and not old.selectable) or (old and old.provider != provider):
            return FetchedCapabilities(fetched=False)
        existing_same_model = bool(old and old.model == model)

    if provider == "chatgpt-plan":
        if key or base:
            return FetchedCapabilities(fetched=False)
        try:
            models_map = await fetch_chatgpt_catalog_map(timeout=8.0, manager_factory=manager_factory)
        except (ChatGPTAuthError, TimeoutError, OSError) as exc:
            if existing_same_model:
                return FetchedCapabilities(fetched=False)
            raise ModelConfigurationError("无法核实订阅模型，请检查 ChatGPT 登录与连接") from exc
        if model not in models_map:
            if existing_same_model:
                return FetchedCapabilities(fetched=False)
            raise ModelConfigurationError("当前订阅账号的模型目录中没有此型号")
        declared, supported, default, ctx_window = models_map[model]
        return FetchedCapabilities(
            fetched=True, declared=declared, supported=supported, default=default, context_window_tokens=ctx_window,
        )

    if provider not in {"deepseek", "openai-compatible"}:
        return FetchedCapabilities(fetched=False)
    try:
        validated_base = validate_api_base_url(base)
        api_key = resolve_draft_api_key(
            provider=provider,
            base_url=validated_base,
            raw_api_key=key,
            profile_id=pid if edit else None,
            database_path=database_path,
        )
    except ModelConfigurationError:
        return FetchedCapabilities(fetched=False)

    api_models_map = await _fetch_api_capabilities_map(
        provider=provider,
        base_url=validated_base,
        api_key=api_key,
        timeout=_SAVE_API_TIMEOUT_SECONDS,
        client_cls=client_cls,
        use_cache=True,
    )
    if api_models_map is None or model not in api_models_map:
        return FetchedCapabilities(fetched=False)
    declared, supported, default, ctx_window = api_models_map[model]
    return FetchedCapabilities(
        fetched=True, declared=declared, supported=supported, default=default, context_window_tokens=ctx_window,
    )


def parse_optional_context_window_tokens(raw: object) -> int | None:
    """解析可选的上下文窗口 token 数；留空返回 None，非法值报错。"""

    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ModelConfigurationError("上下文窗口必须是正整数（如 128000）")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None
        if not cleaned.isdigit():
            raise ModelConfigurationError("上下文窗口必须是正整数（如 128000）")
        value = int(cleaned)
    else:
        raise ModelConfigurationError("上下文窗口必须是正整数（如 128000）")
    if value <= 0 or value > 100_000_000:
        raise ModelConfigurationError("上下文窗口必须是正整数（如 128000）")
    return value


def apply_context_window_override(entry: dict[str, Any], value: int | None) -> None:
    """将表单显式指定的上下文窗口写入或清除出 entry.parameters。"""

    params = dict(entry.get("parameters") or {}) if isinstance(entry.get("parameters"), dict) else {}
    if value is None:
        params.pop("model_context_window_tokens", None)
    else:
        params["model_context_window_tokens"] = value
    if params:
        entry["parameters"] = params
    else:
        entry.pop("parameters", None)


def apply_capabilities_to_entry(entry: dict[str, Any], capabilities: FetchedCapabilities) -> bool:
    """更新服务商明确声明的推理强度与上下文窗口至 capabilities，绝不覆盖手动 parameters。"""

    if not capabilities.fetched:
        return False
    changed = False
    existing_caps = dict(entry.get("capabilities") or {}) if isinstance(entry.get("capabilities"), dict) else {}
    updated_caps = dict(existing_caps)
    if capabilities.declared:
        serialized = serialize_capabilities(capabilities.supported, capabilities.default, include_empty=True)
        assert serialized is not None
        updated_caps.pop("supported_reasoning_efforts", None)
        updated_caps.pop("default_reasoning_effort", None)
        updated_caps.update(serialized)
        params = entry.get("parameters")
        if isinstance(params, dict) and "reasoning_effort" in params:
            if not capabilities.supported or params["reasoning_effort"] not in capabilities.supported:
                params = dict(params)
                params.pop("reasoning_effort", None)
                if params:
                    entry["parameters"] = params
                else:
                    entry.pop("parameters", None)
                changed = True
    if capabilities.context_window_tokens is not None:
        updated_caps["context_window_tokens"] = capabilities.context_window_tokens
    if updated_caps and updated_caps != existing_caps:
        entry["capabilities"] = updated_caps
        changed = True
    return changed


async def sync_catalog_capabilities(
    *,
    revision: str,
    database_path: Path | None = None,
    manager_factory: Callable[[], ChatGPTAuthManager] = ChatGPTAuthManager,
    client_cls: type[AsyncOpenAI] = AsyncOpenAI,
) -> dict[str, object]:
    """带乐观锁并发拉取所有已就绪可选模型的 /models 推理强度，并原子更新模型目录。"""

    from .admin_models import _resolve_writable_target, _write_catalog, models_catalog_lock

    if not isinstance(revision, str) or not revision.strip():
        raise HTTPException(409, "模型文件已更新，请刷新后重试")
    try:
        catalog = load_model_catalog(models_config_path(database_path=database_path))
    except ModelConfigurationError as exc:
        raise HTTPException(400, str(exc)) from exc
    if revision != catalog.revision:
        raise HTTPException(409, "模型文件已更新，请刷新后重试")

    selectable = [profile for profile in catalog.profiles.values() if profile.selectable]
    chatgpt_targets: list[tuple[str, str]] = []
    api_groups: dict[tuple[str, str, str], list[tuple[str, str, str | None, str | None]]] = {}
    skipped: list[str] = []

    for profile in selectable:
        if profile.provider == "chatgpt-plan":
            chatgpt_targets.append((profile.profile_id, profile.model))
            continue
        try:
            settings = load_settings(model_id=profile.profile_id, catalog=catalog)
        except SettingsError:
            skipped.append(profile.profile_id)
            continue
        api_groups.setdefault((profile.provider, profile.base_url, settings.api_key), []).append(
            (profile.profile_id, profile.model, profile.key_id, profile.auth_env)
        )

    initial_chatgpt_epoch = chatgpt_auth_epoch() if chatgpt_targets else None
    fetched_by_profile: dict[str, tuple[str, str, str, str | None, str | None, FetchedCapabilities]] = {}

    async def _run_chatgpt() -> None:
        if not chatgpt_targets:
            return
        try:
            models_map = await fetch_chatgpt_catalog_map(timeout=_SYNC_TIMEOUT_SECONDS, manager_factory=manager_factory)
        except (ChatGPTAuthError, TimeoutError, OSError):
            skipped.extend(pid for pid, _ in chatgpt_targets)
            return
        for pid, model in chatgpt_targets:
            if model in models_map:
                declared, supported, default, ctx_window = models_map[model]
                if declared or ctx_window is not None:
                    fetched_by_profile[pid] = (
                        "chatgpt-plan", model, "", None, None,
                        FetchedCapabilities(True, declared, supported, default, ctx_window),
                    )
                    continue
            skipped.append(pid)

    async def _run_api_group(
        group_key: tuple[str, str, str],
        targets: list[tuple[str, str, str | None, str | None]],
    ) -> None:
        provider, base_url, api_key = group_key
        models_map = await _fetch_api_capabilities_map(
            provider=provider,
            base_url=base_url,
            api_key=api_key,
            timeout=_SYNC_TIMEOUT_SECONDS,
            client_cls=client_cls,
            use_cache=False,
        )
        if models_map is None:
            skipped.extend(pid for pid, *_ in targets)
            return
        for pid, model, key_id, auth_env in targets:
            if model in models_map:
                declared, supported, default, ctx_window = models_map[model]
                if declared or ctx_window is not None:
                    fetched_by_profile[pid] = (
                        provider, model, base_url, key_id, auth_env,
                        FetchedCapabilities(True, declared, supported, default, ctx_window),
                    )
                    continue
            skipped.append(pid)

    await asyncio.gather(
        _run_chatgpt(),
        *(_run_api_group(group_key, targets) for group_key, targets in api_groups.items()),
    )

    synced = sorted(fetched_by_profile.keys())
    try:
        with models_catalog_lock(database_path=database_path) as read_path:
            locked_catalog = load_model_catalog(read_path)
            if locked_catalog.revision != catalog.revision:
                raise HTTPException(409, "模型文件已更新，请刷新后重试")
            if chatgpt_targets and chatgpt_auth_epoch() != initial_chatgpt_epoch:
                raise HTTPException(409, "ChatGPT 账号状态已变化，请刷新后重新同步")
            if not fetched_by_profile:
                return {"synced": [], "skipped": sorted(set(skipped)), "changed": False}
            raw = yaml.safe_load(read_path.read_text(encoding="utf-8"))
            models_map = raw.get("models") if isinstance(raw, dict) else None
            if not isinstance(models_map, dict):
                raise ModelConfigurationError("无法解析模型配置文件")
            changed = False
            for pid, (provider, model, base_url, key_id, auth_env, caps) in fetched_by_profile.items():
                entry = models_map.get(pid)
                if not isinstance(entry, dict) or not entry.get("selectable", True):
                    continue
                if entry.get("provider") != provider or entry.get("model") != model:
                    continue
                if provider != "chatgpt-plan":
                    raw_auth = entry.get("auth")
                    auth = raw_auth if isinstance(raw_auth, Mapping) else {}
                    if entry.get("base_url") != base_url or auth.get("key_id") != key_id or auth.get("env") != auth_env:
                        continue
                if apply_capabilities_to_entry(entry, caps):
                    changed = True
            if changed:
                write_target = _resolve_writable_target(database_path)
                parse_catalog(raw, revision="", source_path=read_path)
                _write_catalog(read_path, write_target, raw, None)
    except HTTPException:
        raise
    except (ModelConfigurationError, SettingsError, ValueError, yaml.YAMLError) as exc:
        raise HTTPException(400, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(500, "无法写入模型配置，请检查文件和目录权限") from exc

    return {"synced": synced, "skipped": sorted(set(skipped)), "changed": changed}


__all__ = [
    "CapabilityStatus",
    "FetchedCapabilities",
    "apply_capabilities_to_entry",
    "clear_discovery_cache",
    "fetch_chatgpt_catalog_map",
    "remember_discovered_capabilities",
    "resolve_profile_capabilities_for_save",
    "serialize_capabilities",
    "sync_catalog_capabilities",
]
