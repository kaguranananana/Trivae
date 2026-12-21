"""将 web_search / web_fetch Capability 接入 OpenAI Agents SDK Function Tool。"""

from __future__ import annotations

from typing import Annotated, Any

from agents import RunContextWrapper, function_tool
from pydantic import Field

from trivae.capabilities.registry import CapabilityRegistry
from trivae.capabilities.web_search import (
    DEFAULT_WEB_FETCH_MAX_CHARS,
    DEFAULT_WEB_SEARCH_LIMIT,
    MAX_WEB_FETCH_MAX_CHARS,
    MAX_WEB_SEARCH_LIMIT,
    MIN_WEB_FETCH_MAX_CHARS,
    WebFetchInput,
    WebSearchInput,
)
from trivae.query.runtime.contracts import RuntimeContext
from trivae.query.runtime.openai_tools import _bounded_limit, _execute_sdk_tool, _patch_schema_bound


class WebSearchSDKToolAdapter:
    """把 web_search 接入统一 Runtime/Evidence 预算链路。"""

    def __init__(self, registry: CapabilityRegistry) -> None:
        self.registry = registry

    def as_sdk_tool(self, *, trusted_max_results: int | None = None) -> Any:
        effective_maximum, default_limit = _bounded_limit(
            trusted_max_results,
            default_limit=DEFAULT_WEB_SEARCH_LIMIT,
            max_limit=MAX_WEB_SEARCH_LIMIT,
        )
        description = (
            "Search public web pages (docs, blogs, GitHub, releases, pricing, or X posts via site:x.com) "
            "for up-to-date external facts. Returns titles, URLs, snippets, and [wN-K] handles. "
            "Follow up with web_fetch on the best 1-2 URLs when full details are needed."
        )
        if trusted_max_results is not None:
            description += f" Max limit={effective_maximum}."

        @function_tool(
            name_override="web_search",
            description_override=description,
            failure_error_function=None,
            strict_mode=False,
        )
        async def web_search(
            context: RunContextWrapper[RuntimeContext],
            query: Annotated[str, Field(strict=True, min_length=1, description="Web search query string.")],
            limit: Annotated[int, Field(strict=True, ge=1)] = default_limit,
        ) -> dict[str, object]:
            return await _execute_sdk_tool(
                context,
                registry=self.registry,
                tool_name="web_search",
                build_request=lambda _: WebSearchInput(query=query, limit=limit),
                invoke_async=True,
            )

        if trusted_max_results is not None:
            _patch_schema_bound(
                web_search, "web_search", "limit", maximum=effective_maximum, default=default_limit
            )
        return web_search


class WebFetchSDKToolAdapter:
    """把 web_fetch 接入统一 Runtime/Evidence 预算链路。"""

    def __init__(self, registry: CapabilityRegistry) -> None:
        self.registry = registry

    def as_sdk_tool(self, *, trusted_max_results: int | None = None) -> Any:
        _ = trusted_max_results
        description = (
            "Fetch full readable text of a specific public http(s) URL (article, official docs, GitHub repo, "
            "or x.com/twitter.com status URL). Always call this when a user shares a link or asks to inspect a page. "
            "Returns a [wN-K] handle."
        )

        @function_tool(
            name_override="web_fetch",
            description_override=description,
            failure_error_function=None,
            strict_mode=False,
        )
        async def web_fetch(
            context: RunContextWrapper[RuntimeContext],
            url: Annotated[str, Field(strict=True, min_length=1, description="Public http(s) URL to read.")],
            max_chars: Annotated[
                int,
                Field(strict=True, ge=MIN_WEB_FETCH_MAX_CHARS, le=MAX_WEB_FETCH_MAX_CHARS),
            ] = DEFAULT_WEB_FETCH_MAX_CHARS,
        ) -> dict[str, object]:
            return await _execute_sdk_tool(
                context,
                registry=self.registry,
                tool_name="web_fetch",
                build_request=lambda _: WebFetchInput(url=url, max_chars=max_chars),
                invoke_async=True,
            )

        return web_fetch


def web_tool_specs() -> tuple[tuple[str, type[Any], bool], ...]:
    """供 Runtime 注册表挂载联网工具适配器的单点入口。"""

    return (
        ("web_search", WebSearchSDKToolAdapter, True),
        ("web_fetch", WebFetchSDKToolAdapter, False),
    )
