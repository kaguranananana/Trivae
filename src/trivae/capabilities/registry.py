from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, TypeAlias, Union

from trivae.capabilities.contracts import (
    CapabilityMetadata,
    ExecuteSQLInput,
    ExecutionScope,
    FindMembersInput,
    GetMessageContextInput,
    GetRecentMessagesInput,
    GetSchemaInput,
    HybridSearchInput,
    SearchMessagesInput,
    SemanticSearchInput,
    ToolEnvelope,
)

if TYPE_CHECKING:
    from trivae.capabilities.python_sandbox import PythonAnalysisInput
    from trivae.capabilities.web_search import WebFetchInput, WebSearchInput

ToolRequest: TypeAlias = Union[
    SearchMessagesInput,
    SemanticSearchInput,
    HybridSearchInput,
    GetRecentMessagesInput,
    GetMessageContextInput,
    FindMembersInput,
    GetSchemaInput,
    ExecuteSQLInput,
    "WebSearchInput",
    "WebFetchInput",
    "PythonAnalysisInput",
]


class ToolHandler(Protocol):
    name: str

    def invoke(self, request: Any, scope: ExecutionScope) -> ToolEnvelope:
        ...


class CapabilityRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolHandler] = {}

    def register(self, tool: ToolHandler) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Tool already registered: {tool.name}")
        self._tools[tool.name] = tool

    def invoke(
        self,
        name: str,
        request: ToolRequest,
        scope: ExecutionScope,
        *,
        trace_context: object | None = None,
    ) -> ToolEnvelope:
        tool = self._tools.get(name)
        if tool is None:
            raise KeyError(f"Unknown tool: {name}")
        traced_invoke = getattr(tool, "invoke_with_trace", None)
        if callable(traced_invoke) and trace_context is not None:
            return traced_invoke(request, scope, trace_context)
        return tool.invoke(request, scope)

    def get(self, name: str) -> ToolHandler | None:
        return self._tools.get(name)

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._tools))

    async def invoke_async(
        self,
        name: str,
        request: ToolRequest,
        scope: ExecutionScope,
        *,
        trace_context: object | None = None,
        **extra: Any,
    ) -> ToolEnvelope:
        tool = self._tools.get(name)
        if tool is None:
            raise KeyError(f"Unknown tool: {name}")
        invoke = getattr(tool, "invoke_async", None)
        if callable(invoke):
            return await invoke(request, scope, trace_context=trace_context, **extra)
        return self.invoke(name, request, scope, trace_context=trace_context)

    def metadata(self) -> tuple[CapabilityMetadata, ...]:
        summaries = []
        for name, tool in sorted(self._tools.items()):
            capability = getattr(tool, "capability", None)
            metadata = getattr(capability, "metadata", None)
            if not isinstance(metadata, CapabilityMetadata) or metadata.name != name:
                raise ValueError(f"registered tool lacks matching capability metadata: {name}")
            summaries.append(metadata)
        return tuple(summaries)
