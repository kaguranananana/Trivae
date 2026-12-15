"""search_memory Capability 与 Tool：按群隔离只读检索已沉淀的长期记忆卡片。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from trivae.capabilities.contracts import (
    CapabilityContractError,
    CapabilityMetadata,
    CapabilityScopeError,
    ExecutionScope,
    ToolEnvelope,
    ToolError,
)
from trivae.capabilities.registry import CapabilityRegistry
from trivae.capabilities.scope import effective_sessions
from trivae.memory.contracts import SearchMemoryResult
from trivae.memory.readonly import ensure_separate_memory_database, search_active_readonly

DEFAULT_MEMORY_RESULT_LIMIT = 5
MAX_MEMORY_RESULT_LIMIT = 20


@dataclass(frozen=True)
class SearchMemoryInput:
    """检索长期记忆卡片的显式输入契约。"""

    query: str
    session_ids: tuple[str, ...] | None = None
    limit: int = DEFAULT_MEMORY_RESULT_LIMIT

    def __post_init__(self) -> None:
        if not isinstance(self.query, str) or not self.query.strip():
            raise CapabilityContractError("search_memory query must be a non-empty string")
        object.__setattr__(self, "query", self.query.strip())
        if self.session_ids is not None:
            if not self.session_ids or any(not isinstance(s, str) or not s.strip() for s in self.session_ids):
                raise CapabilityContractError("search_memory session_ids must contain non-empty strings")
            object.__setattr__(self, "session_ids", tuple(s.strip() for s in self.session_ids))
        if isinstance(self.limit, bool) or not isinstance(self.limit, int) or self.limit <= 0:
            raise CapabilityContractError("search_memory limit must be a positive integer")
        if self.limit > MAX_MEMORY_RESULT_LIMIT:
            raise CapabilityContractError(f"search_memory limit must not exceed {MAX_MEMORY_RESULT_LIMIT}")


def _assert_unbounded_time_scope(scope: ExecutionScope) -> None:
    """记忆卡片的 as_of 仅代表最新依据日期，无法证明全部来源落在受限历史时间窗内。"""

    if scope.start_timestamp is not None or scope.end_timestamp is not None:
        raise CapabilityScopeError(
            "search_memory is disabled when execution scope restricts start_timestamp or end_timestamp"
        )


class SearchMemoryCapability:
    """只读查询派生的长期记忆卡片，不修改 Canonical 或记忆库。"""

    metadata = CapabilityMetadata(
        name="search_memory",
        description=(
            "Search distilled long-term group knowledge cards (consensus, practical experience, "
            "recent dynamic findings, group slang/glossary, and rules). Each card carries as_of, "
            "stale flag, and source_message_ids for follow-up inspection."
        ),
        bounded=True,
        input_fields=("query", "session_ids", "limit"),
    )

    def __init__(self, memory_database: Path) -> None:
        self.memory_database = memory_database

    def execute(self, request: SearchMemoryInput, scope: ExecutionScope) -> SearchMemoryResult:
        if not isinstance(request, SearchMemoryInput):
            raise CapabilityContractError("search_memory received an invalid request type")
        _assert_unbounded_time_scope(scope)
        effective_max = min(scope.max_results, MAX_MEMORY_RESULT_LIMIT)
        if request.limit > effective_max:
            raise CapabilityContractError(f"requested memory limit exceeds trusted maximum {effective_max}")
        sessions = effective_sessions(request, scope)
        if not self.memory_database.is_file():
            return SearchMemoryResult(
                query=request.query,
                session_ids=sessions,
                memories=(),
                memory_available=False,
            )
        entries = search_active_readonly(
            self.memory_database,
            request.query,
            session_ids=sessions,
            limit=request.limit,
        )
        return SearchMemoryResult(
            query=request.query,
            session_ids=sessions,
            memories=entries,
            memory_available=True,
        )


class SearchMemoryTool:
    """CapabilityRegistry 中的 search_memory ToolHandler 包装。"""

    name = "search_memory"

    def __init__(self, capability: SearchMemoryCapability) -> None:
        self.capability = capability

    def invoke(self, request: Any, scope: ExecutionScope) -> ToolEnvelope:
        try:
            result = self.capability.execute(request, scope)
        except CapabilityContractError as exc:
            return ToolEnvelope(
                status="error",
                data=None,
                meta={"truncated": False},
                error=ToolError(code=exc.error_code, message=str(exc)),
            )
        return ToolEnvelope(
            status="ok",
            data=result,
            meta={"truncated": False, "memory_available": result.memory_available},
            error=None,
        )


def default_memory_database_path(database_path: Path) -> Path:
    return database_path.with_name(f"{database_path.stem}.memory.sqlite3")


def register_memory_tool(
    registry: CapabilityRegistry,
    database_path: Path,
    memory_database_path: Path | None = None,
) -> Path:
    """在 Composition Root 注册 search_memory 工具，拒绝指向 Canonical 且不主动建库。"""

    candidate = memory_database_path or default_memory_database_path(database_path)
    path = ensure_separate_memory_database(database_path, candidate)
    registry.register(SearchMemoryTool(SearchMemoryCapability(path)))
    return path


def with_memory_capability(request: Any, registry: CapabilityRegistry) -> Any:
    """仅当记忆库已存在、使用默认工具面且无受限时间范围时自动追加 search_memory。"""

    from trivae.query.contracts import DEFAULT_AVAILABLE_CAPABILITIES

    if request.available_capabilities != DEFAULT_AVAILABLE_CAPABILITIES:
        return request
    if request.scope.start_timestamp is not None or request.scope.end_timestamp is not None:
        return request
    tool = registry.get("search_memory")
    capability = getattr(tool, "capability", None)
    memory_db = getattr(capability, "memory_database", None)
    if isinstance(memory_db, Path) and memory_db.is_file():
        return replace(request, available_capabilities=(*request.available_capabilities, "search_memory"))
    return request
