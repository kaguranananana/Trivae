"""管理员模型表单校验、远端模型列表发现与草稿连通探测。"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from contextlib import aclosing
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Body, HTTPException, Query, Request
from openai import APIStatusError, AsyncOpenAI

from trivae.auth import ChatGPTAuthError, ChatGPTAuthManager, resolve_chatgpt_runtime_auth
from trivae.bootstrap.application import TrivaeApplication
from trivae.config.model_capabilities import (
    extract_model_context_window,
    extract_model_reasoning_capabilities_status,
)
from trivae.config.models import ModelConfigurationError, load_model_catalog, models_config_path
from trivae.config.settings import CHATGPT_PLAN_BASE_URL, ModelSettings, SettingsError, load_settings
from trivae.query.completion import CompletionProviderError

from .admin_auth import AdminAuthGate
from .admin_model_capabilities import (
    CapabilityStatus,
    parse_optional_context_window_tokens,
    remember_discovered_capabilities,
    resolve_profile_capabilities_for_save,
    serialize_capabilities,
    sync_catalog_capabilities,
)

_PROFILE_ID_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")
_DISCOVERY_LIMIT = 500
_DISCOVERY_TIMEOUT_SECONDS = 15.0


def validate_api_base_url(raw: str) -> str:
    """校验 API-key 模型的接口地址：远程须用 HTTPS，仅本机回环允许 HTTP。"""

    base = raw.strip()
    try:
        parsed = urlsplit(base)
        port = parsed.port
    except ValueError as exc:
        raise ModelConfigurationError("服务地址格式不正确") from exc
    if (
        not parsed.hostname
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
        or "\\" in base
        or any(ch.isspace() for ch in base)
    ):
        raise ModelConfigurationError("服务地址格式不正确，请填写不含查询参数和凭据的基础地址")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in {"localhost", "::1", "127.0.0.1"}
    ):
        raise ModelConfigurationError("服务地址须使用 HTTPS，本机可用 HTTP")
    if port == 0:
        raise ModelConfigurationError("服务端口无效")
    return base


def validate_api_key(raw: str) -> str:
    """校验 API Key 文本格式，不输出密钥内容。"""

    key = raw.strip()
    if not key:
        raise ModelConfigurationError("请先填写 API Key")
    if not key.isascii() or not key.isprintable() or len(key) > 8192:
        raise ModelConfigurationError("API Key 格式错误")
    return key


def _slugify_segment(raw: str, *, max_len: int) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]+", "-", raw.strip().lower()).strip(".-_")
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    if not cleaned or not cleaned[0].isalnum():
        cleaned = re.sub(r"^[^a-zA-Z0-9]+", "", cleaned)
    return cleaned[:max_len].rstrip(".-_")


def _host_label(base_url: str) -> str:
    host = (urlsplit(base_url).hostname or "").lower()
    if not host:
        return ""
    parts = [part for part in host.split(".") if part and part not in {"api", "www", "v1"}]
    return _slugify_segment(parts[0] if parts else host, max_len=20)


def generate_profile_id(model: str, base_url: str, existing: Mapping[str, object]) -> str:
    """当用户留空配置名时，按模型名与接口域名生成可读且不冲突的合法 profile ID。"""

    tail = model.rsplit("/", 1)[-1]
    base_slug = _slugify_segment(tail, max_len=56) or _host_label(base_url) or "model"
    candidates: list[str] = [base_slug]
    host = _host_label(base_url)
    if host and not base_slug.startswith(f"{host}-") and host != base_slug:
        prefixed = f"{host}-{base_slug}"[:56].rstrip(".-_")
        if prefixed:
            candidates.append(prefixed)
    for candidate in candidates:
        if _PROFILE_ID_RE.fullmatch(candidate) and candidate not in existing:
            return candidate
    stem = candidates[-1][:54].rstrip(".-_") or "model"
    for suffix in range(2, 1000):
        candidate = f"{stem}-{suffix}"
        if _PROFILE_ID_RE.fullmatch(candidate) and candidate not in existing:
            return candidate
    raise ModelConfigurationError("无法自动生成配置名称，请手动填写")


def resolve_draft_api_key(
    *,
    provider: str,
    base_url: str,
    raw_api_key: str,
    profile_id: str | None,
    database_path: Path | None,
) -> str:
    """解析草稿探测/拉模型时的 API Key；复用旧密钥前严格校验 provider 与 base_url 未被篡改。"""

    cleaned_key = raw_api_key.strip()
    if cleaned_key:
        return validate_api_key(cleaned_key)
    pid = (profile_id or "").strip()
    if not pid:
        raise ModelConfigurationError("请先填写 API Key")
    catalog = load_model_catalog(models_config_path(database_path=database_path))
    saved = catalog.profiles.get(pid)
    if saved is None or not saved.selectable:
        raise ModelConfigurationError("原模型配置不存在或不可编辑，请重新填写 API Key")
    if saved.provider != provider or saved.base_url != base_url:
        raise ModelConfigurationError("更换服务类型或接口地址时必须重新填写 API Key")
    try:
        return load_settings(model_id=pid, catalog=catalog).api_key
    except SettingsError as exc:
        raise ModelConfigurationError("原模型缺少有效 API Key，请重新填写") from exc


def build_draft_model_settings(
    draft: Any,
    *,
    database_path: Path | None = None,
) -> ModelSettings:
    """将表单中尚未保存的模型草稿校验并构造成临时 ModelSettings（不落盘）。"""

    if not isinstance(draft, dict) or set(draft) - {
        "id", "provider", "model", "base_url", "api_key", "model_context_window_tokens",
    }:
        raise ModelConfigurationError("模型测试参数不正确")
    if not all(
        v is None or isinstance(v, str) or (k == "model_context_window_tokens" and isinstance(v, int) and not isinstance(v, bool))
        for k, v in draft.items()
    ):
        raise ModelConfigurationError("模型测试参数必须是文本")
    if "model_context_window_tokens" in draft:
        parse_optional_context_window_tokens(draft.get("model_context_window_tokens"))
    provider = (draft.get("provider") or "").strip().lower()
    model = (draft.get("model") or "").strip()
    base = (draft.get("base_url") or "").strip()
    raw_key = draft.get("api_key") or ""
    profile_id = draft.get("id") or ""
    if not model or len(model) > 200:
        raise ModelConfigurationError("请先填写模型 ID")
    if provider == "chatgpt-plan":
        if base or raw_key.strip():
            raise ModelConfigurationError("订阅模型仅使用官方地址和本机授权")
        return ModelSettings(
            api_key="",
            base_url=CHATGPT_PLAN_BASE_URL,
            provider="chatgpt-plan",
            model_name=model,
            max_turns=2,
        )
    if provider not in {"deepseek", "openai-compatible"}:
        raise ModelConfigurationError("不支持的服务类型")
    validated_base = validate_api_base_url(base)
    api_key = resolve_draft_api_key(
        provider=provider,
        base_url=validated_base,
        raw_api_key=raw_key,
        profile_id=profile_id,
        database_path=database_path,
    )
    return ModelSettings(
        api_key=api_key,
        base_url=validated_base,
        provider=provider,
        model_name=model,
        max_turns=2,
    )


async def discover_provider_models(
    payload: Any,
    *,
    database_path: Path | None = None,
) -> dict[str, object]:
    """向指定 OpenAI 兼容接口或当前 ChatGPT 订阅拉取可用模型 ID 列表。"""

    if not isinstance(payload, dict) or set(payload) - {"provider", "base_url", "api_key", "profile_id"}:
        raise HTTPException(400, "拉取模型参数不正确")
    if not all(v is None or isinstance(v, str) for v in payload.values()):
        raise HTTPException(400, "拉取模型参数必须是文本")
    provider = (payload.get("provider") or "openai-compatible").strip().lower()
    if provider == "chatgpt-plan":
        try:
            manager, _ = resolve_chatgpt_runtime_auth(manager_factory=ChatGPTAuthManager)
            try:
                items = await asyncio.wait_for(manager.list_models(), timeout=_DISCOVERY_TIMEOUT_SECONDS)
            finally:
                await manager.aclose()
        except (ChatGPTAuthError, TimeoutError, OSError) as exc:
            raise HTTPException(502, "无法获取 ChatGPT 订阅模型列表，请检查登录与连接。") from exc
        slugs: list[str] = []
        seen_slugs: dict[str, CapabilityStatus] = {}
        for item in items:
            if not isinstance(item, Mapping):
                continue
            raw_slug = item.get("slug")
            if isinstance(raw_slug, str) and raw_slug.strip():
                slug = raw_slug.strip()
                if slug not in seen_slugs:
                    slugs.append(slug)
                    declared, supported, default = extract_model_reasoning_capabilities_status(item)
                    seen_slugs[slug] = (declared, supported, default, extract_model_context_window(item))
        remember_discovered_capabilities(provider="chatgpt-plan", capabilities_by_model=seen_slugs)
        limited = slugs[:_DISCOVERY_LIMIT]
        model_caps = {
            slug: caps
            for slug in limited
            if (caps := serialize_capabilities(
                seen_slugs[slug][1], seen_slugs[slug][2], context_window_tokens=seen_slugs[slug][3],
            )) is not None
        }
        return {"models": limited, "total": len(slugs), "model_capabilities": model_caps}

    if provider not in {"deepseek", "openai-compatible"}:
        raise HTTPException(400, "不支持的服务类型")
    try:
        base_url = validate_api_base_url(payload.get("base_url") or "")
        api_key = resolve_draft_api_key(
            provider=provider,
            base_url=base_url,
            raw_api_key=payload.get("api_key") or "",
            profile_id=payload.get("profile_id"),
            database_path=database_path,
        )
    except ModelConfigurationError as exc:
        raise HTTPException(400, str(exc)) from exc

    try:
        async with AsyncOpenAI(api_key=api_key, base_url=base_url, max_retries=0) as client:
            async with asyncio.timeout(_DISCOVERY_TIMEOUT_SECONDS):
                page = await client.models.list()
    except TimeoutError as exc:
        raise HTTPException(504, "获取模型列表超时，请检查网络和接口地址。") from exc
    except APIStatusError as exc:
        if exc.status_code in (401, 403):
            raise HTTPException(400, "API Key 无效或无权限，请检查密钥。") from exc
        if exc.status_code == 404:
            raise HTTPException(502, "该接口未提供 /models 列表，可直接手动输入模型 ID。") from exc
        if exc.status_code == 429:
            raise HTTPException(429, "接口请求过于频繁或额度不足，请稍后再试。") from exc
        raise HTTPException(502, f"获取模型列表失败（HTTP {exc.status_code}），可检查地址或手动输入模型 ID。") from exc
    except Exception as exc:
        raise HTTPException(502, "无法连接该接口获取模型列表，请检查接口地址或手动输入模型 ID。") from exc

    raw_items = getattr(page, "data", page)
    seen: dict[str, CapabilityStatus] = {}
    if isinstance(raw_items, (list, tuple)):
        for item in raw_items:
            raw_id = item.get("id") if isinstance(item, Mapping) else getattr(item, "id", None)
            if isinstance(raw_id, str):
                cleaned = raw_id.strip()
                if cleaned and len(cleaned) <= 200 and cleaned not in seen:
                    declared, supported, default = extract_model_reasoning_capabilities_status(item)
                    seen[cleaned] = (declared, supported, default, extract_model_context_window(item))
    remember_discovered_capabilities(
        provider=provider,
        base_url=base_url,
        api_key=api_key,
        capabilities_by_model=seen,
    )
    model_ids = sorted(seen.keys(), key=str.casefold)
    limited = model_ids[:_DISCOVERY_LIMIT]
    model_caps = {
        model_id: caps
        for model_id in limited
        if (caps := serialize_capabilities(
            seen[model_id][1], seen[model_id][2], context_window_tokens=seen[model_id][3],
        )) is not None
    }
    return {"models": limited, "total": len(model_ids), "model_capabilities": model_caps}


def _extract_probe_http_status(exc: BaseException) -> int | None:
    """从原始 APIStatusError 或包装后的 CompletionProviderError 中提取脱敏 HTTP 状态码。"""

    if isinstance(exc, APIStatusError):
        return exc.status_code
    if isinstance(exc, CompletionProviderError):
        observation = exc.completion_observation
        transport = observation.transport if observation is not None else None
        if isinstance(transport, Mapping):
            raw_code = transport.get("status_code")
            if isinstance(raw_code, int) and not isinstance(raw_code, bool):
                return raw_code
    cause = exc.__cause__
    if isinstance(cause, APIStatusError):
        return cause.status_code
    return None


async def probe_model_connection(settings: ModelSettings, *, runtime_cls: type[Any]) -> dict[str, str]:
    """仅发送固定短句探测连通性，严格不带工具或用户上下文，并对上游异常脱敏。"""

    try:
        async with aclosing(runtime_cls(settings=settings)) as runtime:
            async with asyncio.timeout(30):
                reply = await runtime.complete_text_with_observation(
                    "Reply with OK.", json_mode=False, max_tokens_override=128,
                )
    except TimeoutError as exc:
        raise HTTPException(504, "等待模型回复超时，请检查网络和接口地址。") from exc
    except Exception as exc:
        status_code = _extract_probe_http_status(exc)
        if status_code in (401, 403):
            raise HTTPException(502, "认证失败（HTTP 401/403），请检查 API Key 或权限。") from exc
        if status_code == 404:
            raise HTTPException(502, "接口地址或模型 ID 不存在（HTTP 404），请检查配置。") from exc
        if status_code == 429:
            raise HTTPException(502, "接口限流或余额不足（HTTP 429），请检查账户额度。") from exc
        if isinstance(status_code, int) and status_code >= 400:
            raise HTTPException(502, f"连接失败（HTTP {status_code}），请检查模型 ID、接口地址和账户额度。") from exc
        # Provider errors may contain endpoint credentials or response text.
        raise HTTPException(502, "连接失败，请检查模型 ID、接口地址、凭据和账户额度。") from exc
    if not reply.content or not reply.content.strip():
        raise HTTPException(502, "模型返回了空文本，请检查模型配置。")
    return {"model": settings.model_name}


def mount_admin_model_routes(
    router: APIRouter,
    application: TrivaeApplication,
    auth: AdminAuthGate,
) -> None:
    """挂载模型列表发现、连通性测试、保存与删除接口。"""

    from . import admin_models
    from .admin_models import check_web_model, delete_model_profile, project_config, save_models

    db_path = application.store.database_path

    @router.post("/models/discover")
    async def admin_discover_models(request: Request) -> dict[str, object]:
        auth.require(request)
        content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if content_type != "application/json":
            raise HTTPException(415, "需要 JSON 请求")
        raw_body = await request.body()
        try:
            parsed = json.loads(raw_body.decode("utf-8")) if raw_body.strip() else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(400, "请求体必须是合法 JSON") from exc
        return await discover_provider_models(parsed, database_path=db_path)

    @router.post("/models/check")
    async def admin_check_model(request: Request) -> dict[str, str]:
        auth.require(request)
        content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if content_type != "application/json":
            raise HTTPException(415, "需要 JSON 请求")
        raw_body = await request.body()
        profile_id: str | None = None
        draft: dict[str, Any] | None = None
        if raw_body.strip():
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise HTTPException(400, "请求体必须是合法 JSON") from exc
            if not isinstance(parsed, dict):
                raise HTTPException(400, "请求体必须是 JSON 对象")
            raw_pid = parsed.get("profile_id")
            if raw_pid is not None and not isinstance(raw_pid, str):
                raise HTTPException(400, "profile_id 必须是文本")
            profile_id = raw_pid
            raw_draft = parsed.get("draft")
            if raw_draft is not None:
                if not isinstance(raw_draft, dict):
                    raise HTTPException(400, "draft 必须是 JSON 对象")
                draft = raw_draft
        return await check_web_model(
            application.control_store.read_config(),
            profile_id=profile_id,
            draft=draft,
            database_path=db_path,
        )

    @router.post("/models")
    async def admin_save_model(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, object]:
        auth.require(request)
        try:
            current_catalog = load_model_catalog(models_config_path(database_path=db_path))
        except ModelConfigurationError as exc:
            raise HTTPException(400, str(exc)) from exc
        if payload.get("revision") != current_catalog.revision:
            raise HTTPException(409, "模型文件已更新，请刷新后重试")
        try:
            fetched = await resolve_profile_capabilities_for_save(
                payload.get("profile"),
                edit=payload.get("edit") is True,
                database_path=db_path,
                manager_factory=admin_models.ChatGPTAuthManager,
                client_cls=AsyncOpenAI,
            )
        except ModelConfigurationError as exc:
            raise HTTPException(400, str(exc)) from exc
        saved_id = await asyncio.to_thread(
            save_models,
            application.control_store.read_config(),
            payload,
            profile=True,
            database_path=db_path,
            capabilities=fetched,
        )
        application.control_store.record_event(level="info", category="config", message="更新模型目录")
        return {**project_config(application.control_store.read_config(), database_path=db_path), "saved_profile_id": saved_id}

    @router.post("/models/sync")
    async def admin_sync_model_capabilities(
        request: Request,
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, object]:
        auth.require(request)
        revision = payload.get("revision")
        if not isinstance(revision, str) or not revision.strip():
            raise HTTPException(409, "模型文件已更新，请刷新后重试")
        sync_result = await sync_catalog_capabilities(
            revision=revision,
            database_path=db_path,
            manager_factory=admin_models.ChatGPTAuthManager,
            client_cls=AsyncOpenAI,
        )
        if sync_result.get("changed"):
            application.control_store.record_event(level="info", category="config", message="同步模型推理强度能力")
        return {
            **project_config(application.control_store.read_config(), database_path=db_path),
            "sync": sync_result,
        }

    @router.delete("/models/{profile_id}")
    def admin_delete_model(
        profile_id: str,
        request: Request,
        revision: str = Query(...),
    ) -> dict[str, object]:
        auth.require(request)
        delete_model_profile(application.control_store, profile_id=profile_id, revision=revision, database_path=db_path)
        application.control_store.record_event(level="info", category="config", message=f"删除模型配置（{profile_id}）")
        return project_config(application.control_store.read_config(), database_path=db_path)


__all__ = [
    "build_draft_model_settings",
    "discover_provider_models",
    "generate_profile_id",
    "mount_admin_model_routes",
    "resolve_draft_api_key",
    "validate_api_base_url",
    "validate_api_key",
]
