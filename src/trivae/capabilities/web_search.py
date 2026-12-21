"""web_search / web_fetch Capability 与 Tool：基于 TinyFish + fxtwitter + 本地链接缓存。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from trivae.capabilities.contracts import (
    CapabilityContractError,
    CapabilityMetadata,
    ExecutionScope,
    ToolEnvelope,
    ToolError,
)
from trivae.capabilities.registry import CapabilityRegistry
from trivae.web_search.cache import LinkDigestCache, default_web_cache_path
from trivae.web_search.client import (
    MAX_STORED_FETCH_CHARS,
    WebFetchResult,
    WebSearchClient,
    WebSearchError,
    WebSearchResult,
    validate_public_http_url,
)

DEFAULT_WEB_SEARCH_LIMIT = 5
MAX_WEB_SEARCH_LIMIT = 10
DEFAULT_WEB_FETCH_MAX_CHARS = 10000
MIN_WEB_FETCH_MAX_CHARS = 500
MAX_WEB_FETCH_MAX_CHARS = MAX_STORED_FETCH_CHARS


@dataclass(frozen=True)
class WebSearchInput:
    """联网搜索的显式输入契约。"""

    query: str
    limit: int = DEFAULT_WEB_SEARCH_LIMIT

    def __post_init__(self) -> None:
        if not isinstance(self.query, str) or not self.query.strip():
            raise CapabilityContractError("web_search query must be a non-empty string")
        cleaned = self.query.strip()
        if len(cleaned) > 500:
            raise CapabilityContractError("web_search query must not exceed 500 characters")
        object.__setattr__(self, "query", cleaned)
        if isinstance(self.limit, bool) or not isinstance(self.limit, int) or self.limit <= 0:
            raise CapabilityContractError("web_search limit must be a positive integer")
        if self.limit > MAX_WEB_SEARCH_LIMIT:
            raise CapabilityContractError(f"web_search limit must not exceed {MAX_WEB_SEARCH_LIMIT}")


@dataclass(frozen=True)
class WebFetchInput:
    """抓取指定公开网页或 X 推文正文的输入契约。"""

    url: str
    max_chars: int = DEFAULT_WEB_FETCH_MAX_CHARS

    def __post_init__(self) -> None:
        try:
            safe_url = validate_public_http_url(self.url)
        except WebSearchError as exc:
            raise CapabilityContractError(str(exc)) from exc
        object.__setattr__(self, "url", safe_url)
        if isinstance(self.max_chars, bool) or not isinstance(self.max_chars, int):
            raise CapabilityContractError("web_fetch max_chars must be an integer")
        if self.max_chars < MIN_WEB_FETCH_MAX_CHARS or self.max_chars > MAX_WEB_FETCH_MAX_CHARS:
            raise CapabilityContractError(
                f"web_fetch max_chars must be between {MIN_WEB_FETCH_MAX_CHARS} and {MAX_WEB_FETCH_MAX_CHARS}"
            )


class WebSearchCapability:
    """联网搜索公开网页线索（TinyFish Search）。"""

    metadata = CapabilityMetadata(
        name="web_search",
        description=(
            "Search public web pages (docs, blogs, GitHub, news, X posts via site:x.com) "
            "for up-to-date facts, pricing, release notes, and external context. "
            "Returns ranked titles, URLs, and short snippets with [wN-K] handles."
        ),
        bounded=True,
        input_fields=("query", "limit"),
    )

    def __init__(self, client: WebSearchClient) -> None:
        self.client = client

    async def execute_async(self, request: WebSearchInput, scope: ExecutionScope) -> WebSearchResult:
        if not isinstance(request, WebSearchInput):
            raise CapabilityContractError("web_search received an invalid request type")
        effective_max = min(scope.max_results, MAX_WEB_SEARCH_LIMIT)
        if request.limit > effective_max:
            raise CapabilityContractError(f"requested web_search limit exceeds trusted maximum {effective_max}")
        return await self.client.search(request.query, limit=request.limit)


class WebFetchCapability:
    """读取单个公开网页或 X 推文正文（优先命中本地链接缓存，X 推文走 fxtwitter 快通道）。"""

    metadata = CapabilityMetadata(
        name="web_fetch",
        description=(
            "Fetch full readable text of a specific public URL (article, docs, GitHub page, or X/Twitter status URL). "
            "Uses local link cache to avoid redundant fetches and returns a [wN-K] web handle."
        ),
        bounded=True,
        input_fields=("url", "max_chars"),
    )

    def __init__(self, client: WebSearchClient, cache: LinkDigestCache) -> None:
        self.client = client
        self.cache = cache

    async def execute_async(self, request: WebFetchInput, scope: ExecutionScope) -> WebFetchResult:
        _ = scope
        if not isinstance(request, WebFetchInput):
            raise CapabilityContractError("web_fetch received an invalid request type")
        cached = await asyncio.to_thread(self.cache.get, request.url)
        if cached is not None:
            fetched_at = datetime.fromtimestamp(cached.fetched_at_ms / 1000, tz=timezone.utc).isoformat(
                timespec="seconds"
            )
            truncated = len(cached.text) > request.max_chars
            return WebFetchResult(
                url=request.url,
                final_url=cached.final_url,
                title=cached.title,
                site_name=cached.site_name,
                text=cached.text[: request.max_chars],
                fetched_at=fetched_at,
                from_cache=True,
                truncated=truncated,
                source_kind="cache",
            )
        fetched = await self.client.fetch(request.url, max_chars=MAX_STORED_FETCH_CHARS)
        try:
            await asyncio.to_thread(
                self.cache.put,
                url=request.url,
                final_url=fetched.final_url,
                title=fetched.title,
                site_name=fetched.site_name,
                text=fetched.text,
            )
        except Exception:
            # 缓存写入失败不影响主流程交付。
            pass
        if len(fetched.text) > request.max_chars:
            return replace(fetched, text=fetched.text[: request.max_chars], truncated=True)
        return fetched


class WebSearchTool:
    """CapabilityRegistry 中的 web_search ToolHandler。"""

    name = "web_search"

    def __init__(self, capability: WebSearchCapability) -> None:
        self.capability = capability

    def invoke(self, request: Any, scope: ExecutionScope) -> ToolEnvelope:
        return asyncio.run(self.invoke_async(request, scope))

    async def invoke_async(self, request: Any, scope: ExecutionScope, *, trace_context: object | None = None) -> ToolEnvelope:
        _ = trace_context
        try:
            result = await self.capability.execute_async(request, scope)
        except CapabilityContractError as exc:
            return ToolEnvelope(
                status="error",
                data=None,
                meta={"truncated": False},
                error=ToolError(code=exc.error_code, message=str(exc)),
            )
        except WebSearchError as exc:
            return ToolEnvelope(
                status="error",
                data=None,
                meta={"truncated": False},
                error=ToolError(code=exc.error_code, message=str(exc)),
            )
        return ToolEnvelope(
            status="ok",
            data=result,
            meta={"truncated": False, "provider": result.provider},
            error=None,
        )


class WebFetchTool:
    """CapabilityRegistry 中的 web_fetch ToolHandler。"""

    name = "web_fetch"

    def __init__(self, capability: WebFetchCapability) -> None:
        self.capability = capability

    def invoke(self, request: Any, scope: ExecutionScope) -> ToolEnvelope:
        return asyncio.run(self.invoke_async(request, scope))

    async def invoke_async(self, request: Any, scope: ExecutionScope, *, trace_context: object | None = None) -> ToolEnvelope:
        _ = trace_context
        try:
            result = await self.capability.execute_async(request, scope)
        except CapabilityContractError as exc:
            return ToolEnvelope(
                status="error",
                data=None,
                meta={"truncated": False},
                error=ToolError(code=exc.error_code, message=str(exc)),
            )
        except WebSearchError as exc:
            return ToolEnvelope(
                status="error",
                data=None,
                meta={"truncated": False},
                error=ToolError(code=exc.error_code, message=str(exc)),
            )
        return ToolEnvelope(
            status="ok",
            data=result,
            meta={"truncated": result.truncated, "from_cache": result.from_cache, "source_kind": result.source_kind},
            error=None,
        )


def register_web_tools(
    registry: CapabilityRegistry,
    database_path: Path,
    *,
    client: WebSearchClient | None = None,
    cache_path: Path | None = None,
) -> Path:
    """在 Composition Root 注册 web_search 与 web_fetch；仅注册能力，不主动建缓存库。"""

    resolved_client = client or WebSearchClient()
    resolved_cache_path = cache_path or default_web_cache_path(database_path)
    cache = LinkDigestCache(resolved_cache_path)
    registry.register(WebSearchTool(WebSearchCapability(resolved_client)))
    registry.register(WebFetchTool(WebFetchCapability(resolved_client, cache)))
    return resolved_cache_path


def is_web_capability_ready(registry: CapabilityRegistry) -> bool:
    """判断当前应用注册的联网工具是否已具备可用凭据。"""

    tool = registry.get("web_search")
    capability = getattr(tool, "capability", None)
    client = getattr(capability, "client", None)
    if isinstance(client, WebSearchClient):
        return client.is_configured()
    return False


def register_optional_tools(
    registry: CapabilityRegistry,
    database_path: Path,
    *,
    web_client: WebSearchClient | None = None,
) -> None:
    """在 Composition Root 统一注册记忆与联网可选能力。"""

    from trivae.capabilities.search_memory import register_memory_tool

    register_memory_tool(registry, database_path)
    register_web_tools(registry, database_path, client=web_client)


def with_web_capabilities(request: Any, registry: CapabilityRegistry) -> Any:
    """当请求显式开启 web_search_enabled 且凭据就绪时，追加 web_search 与 web_fetch。"""

    if not getattr(request, "web_search_enabled", False):
        return request
    if not is_web_capability_ready(registry):
        return request
    extra = [
        name
        for name in ("web_search", "web_fetch")
        if registry.get(name) is not None and name not in request.available_capabilities
    ]
    if not extra:
        return request
    return replace(request, available_capabilities=(*request.available_capabilities, *extra))


def with_optional_capabilities(request: Any, registry: CapabilityRegistry) -> Any:
    """按运行态条件为请求附加记忆与联网可选能力。"""

    from trivae.capabilities.search_memory import with_memory_capability

    return with_web_capabilities(with_memory_capability(request, registry), registry)
