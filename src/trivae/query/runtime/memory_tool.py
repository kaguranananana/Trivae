"""将 search_memory Capability 接入 OpenAI Agents SDK Function Tool。"""

from __future__ import annotations

from typing import Annotated, Any

from agents import RunContextWrapper, function_tool
from pydantic import Field

from trivae.capabilities.registry import CapabilityRegistry
from trivae.capabilities.search_memory import (
    DEFAULT_MEMORY_RESULT_LIMIT,
    MAX_MEMORY_RESULT_LIMIT,
    SearchMemoryInput,
)
from trivae.query.runtime.contracts import RuntimeContext
from trivae.query.runtime.openai_tools import _bounded_limit, _execute_sdk_tool, _patch_schema_bound


class SearchMemorySDKToolAdapter:
    """把 search_memory 的长期记忆卡片接入同一 Runtime/Evidence 预算链路。"""

    def __init__(self, registry: CapabilityRegistry) -> None:
        self.registry = registry

    def as_sdk_tool(self, *, trusted_max_results: int | None = None) -> Any:
        effective_maximum, default_limit = _bounded_limit(
            trusted_max_results,
            default_limit=DEFAULT_MEMORY_RESULT_LIMIT,
            max_limit=MAX_MEMORY_RESULT_LIMIT,
        )
        description = (
            "Search distilled long-term group knowledge cards (consensus, practical experience, "
            "recent dynamic notes, group slang/glossary, and rules). Check as_of/stale fields; "
            "for latest updates or verbatim quotes, follow up with hybrid_search or get_message_context "
            "using source_message_ids."
        )
        if trusted_max_results is not None:
            description += f" Max limit={effective_maximum}."

        @function_tool(
            name_override="search_memory",
            description_override=description,
            failure_error_function=None,
            strict_mode=False,
        )
        async def search_memory(
            context: RunContextWrapper[RuntimeContext],
            query: Annotated[str, Field(strict=True, min_length=1, description="Topic or slang query string.")],
            session_ids: Annotated[
                list[str] | None,
                Field(min_length=1, description="Optional non-empty session ID array; omit when unused."),
            ] = None,
            limit: Annotated[int, Field(strict=True, ge=1)] = default_limit,
        ) -> dict[str, object]:
            return await _execute_sdk_tool(
                context,
                registry=self.registry,
                tool_name="search_memory",
                build_request=lambda _: SearchMemoryInput(
                    query=query,
                    session_ids=None if session_ids is None else tuple(session_ids),
                    limit=limit,
                ),
            )

        if trusted_max_results is not None:
            _patch_schema_bound(
                search_memory, "search_memory", "limit", maximum=effective_maximum, default=default_limit
            )
        return search_memory
