from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from trivae.capabilities.execute_sql import ExecuteSQLCapability
from trivae.capabilities.find_members import FindMembersCapability
from trivae.capabilities.get_message_context import GetMessageContextCapability
from trivae.capabilities.get_schema import GetSchemaCapability
from trivae.capabilities.hybrid_search import HybridSearchCapability
from trivae.capabilities.python_sandbox import register_sandbox_tool
from trivae.capabilities.recent_messages import RecentMessagesCapability
from trivae.capabilities.registry import CapabilityRegistry
from trivae.capabilities.search_messages import LexicalSearchCapability, SearchMessagesCapability
from trivae.capabilities.semantic_search import SemanticSearchCapability
from trivae.capabilities.tools import (
    ExecuteSQLTool,
    FindMembersTool,
    GetMessageContextTool,
    GetSchemaTool,
    HybridSearchTool,
    LexicalSearchTool,
    RecentMessagesTool,
    SearchMessagesTool,
    SemanticSearchTool,
)
from trivae.capabilities.web_search import register_web_tools
from trivae.config.runtime_control_store import RuntimeControlStore
from trivae.config.settings import ModelSettings
from trivae.conversation import ConversationStore, SQLiteConversationStore
from trivae.data.ingestion.importer import SharedImporter
from trivae.data.storage.sqlite import SQLiteCanonicalStore
from trivae.data.storage.sqlite_read import SQLiteCanonicalReadRepository
from trivae.evaluation import EvaluationContractError, EvaluationStore
from trivae.observability.contracts import TraceStore
from trivae.query.runtime.contracts import AgentRuntime
from trivae.retrieval.hybrid import HybridRetrieval
from trivae.retrieval.lexical import LexicalRetrieval
from trivae.retrieval.semantic.builder import SemanticIndexBuilder
from trivae.retrieval.semantic.contracts import EmbeddingProvider
from trivae.retrieval.semantic.embedding_api import create_embedding_provider
from trivae.retrieval.semantic.index import SQLiteSemanticIndex
from trivae.retrieval.semantic.retrieval import SemanticRetrieval
from trivae.retrieval.structured import StructuredRetrieval

if TYPE_CHECKING:
    from trivae.bootstrap.application import TrivaeApplication


def _reject_frozen_master_write(database_path: Path, manifest_file_field: str, label: str) -> None:
    manifest_path = database_path.parent / "freeze.json"
    if not manifest_path.exists():
        return
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvaluationContractError("cannot inspect freeze manifest before writable Application startup") from exc
    if isinstance(manifest, Mapping) and manifest.get("role") == "master" and manifest.get(manifest_file_field) == database_path.name:
        raise EvaluationContractError(
            f"create_application initializes writable {label} stores and cannot use a frozen master; "
            "create an EvaluationWorkspace first"
        )


def create_application(
    database_path: Path,
    agent_runtime: AgentRuntime | None = None,
    *,
    agent_settings: ModelSettings | None = None,
    trace_store: TraceStore | None = None,
    conversation_store: ConversationStore | None = None,
    evaluation_database_path: Path | None = None,
    evaluation_store: EvaluationStore | None = None,
    semantic_index_path: Path | None = None,
    semantic_index: SQLiteSemanticIndex | None = None,
    semantic_provider: EmbeddingProvider | None = None,
    control_store: RuntimeControlStore | None = None,
    runtime_channel: Literal["web", "onebot"] = "web",
) -> TrivaeApplication:
    from trivae.bootstrap.application import TrivaeApplication

    if agent_runtime is not None and agent_settings is not None:
        raise ValueError("provide either agent_runtime or agent_settings, not both")

    resolved_database_path = database_path.resolve()
    resolved_semantic_path = (semantic_index_path or database_path.with_name(f"{database_path.stem}.semantic.sqlite3")).resolve()
    if resolved_semantic_path == resolved_database_path:
        raise ValueError("semantic index must use a separate database path")
    resolved_semantic_index_path = semantic_index.database_path.resolve() if semantic_index is not None else resolved_semantic_path
    if resolved_semantic_index_path == resolved_database_path:
        raise ValueError("semantic index must use a separate database path")
    _reject_frozen_master_write(resolved_database_path, "canonical_file", "Canonical")
    _reject_frozen_master_write(resolved_semantic_index_path, "semantic_file", "semantic-index")

    store = SQLiteCanonicalStore(database_path)
    importer = SharedImporter(store)
    read_repository = SQLiteCanonicalReadRepository(database_path)
    structured_retrieval = StructuredRetrieval(read_repository)
    lexical_retrieval = LexicalRetrieval(read_repository)
    owned_semantic_provider = semantic_provider or create_embedding_provider()
    owned_semantic_index = semantic_index if semantic_index is not None else SQLiteSemanticIndex(resolved_semantic_path)
    semantic_builder = SemanticIndexBuilder(read_repository, owned_semantic_index, owned_semantic_provider, database_identity=database_path.name)
    semantic_retrieval = SemanticRetrieval(read_repository, owned_semantic_index, owned_semantic_provider, database_identity=database_path.name)

    registry = CapabilityRegistry()
    for tool in (
        SearchMessagesTool(SearchMessagesCapability(lexical_retrieval)),
        LexicalSearchTool(LexicalSearchCapability(lexical_retrieval)),
        SemanticSearchTool(SemanticSearchCapability(semantic_retrieval)),
        HybridSearchTool(HybridSearchCapability(HybridRetrieval(lexical_retrieval, semantic_retrieval))),
        RecentMessagesTool(RecentMessagesCapability(structured_retrieval)),
        GetMessageContextTool(GetMessageContextCapability(read_repository)),
        FindMembersTool(FindMembersCapability(read_repository)),
        GetSchemaTool(GetSchemaCapability(read_repository)),
        ExecuteSQLTool(ExecuteSQLCapability(read_repository)),
    ):
        registry.register(tool)
    register_web_tools(registry, database_path)
    register_sandbox_tool(registry, database_path, read_repository)

    resolved_agent_runtime = agent_runtime
    if agent_settings is not None:
        from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter

        resolved_agent_runtime = OpenAIAgentsRuntimeAdapter(capability_registry=registry, settings=agent_settings)
    return TrivaeApplication(
        store=store, importer=importer, read_repository=read_repository,
        structured_retrieval=structured_retrieval, lexical_retrieval=lexical_retrieval,
        capability_registry=registry, semantic_index=owned_semantic_index,
        semantic_provider=owned_semantic_provider, semantic_retrieval=semantic_retrieval,
        semantic_builder=semantic_builder,
        conversation_store=SQLiteConversationStore(database_path) if conversation_store is None else conversation_store,
        agent_runtime=resolved_agent_runtime, trace_store=trace_store, evaluation_store=evaluation_store,
        evaluation_database_path=evaluation_database_path or database_path.with_name(f"{database_path.stem}.evaluation.sqlite3"),
        control_store=control_store, runtime_channel=runtime_channel,
    )
