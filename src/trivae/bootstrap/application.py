from __future__ import annotations

import inspect
import logging
import sqlite3
import threading
from collections.abc import Callable, Collection, Sequence
from contextlib import AbstractContextManager
from dataclasses import replace
from pathlib import Path
from typing import Literal

from trivae.bootstrap.factory import create_application
from trivae.bootstrap.query_lifecycle import execute_query_turn
from trivae.bootstrap.runtime_manager import DynamicRuntimeManager
from trivae.bootstrap.status import ApplicationReadiness
from trivae.capabilities.contracts import ExecutionScope, ToolEnvelope
from trivae.capabilities.python_sandbox import aclose_sandbox_tool
from trivae.capabilities.registry import CapabilityRegistry, ToolRequest
from trivae.capabilities.scope import scope_filters
from trivae.config.runtime_control import default_control_database_path
from trivae.config.runtime_control_store import RuntimeControlStore
from trivae.conversation import (
    Conversation,
    ConversationScopeSelector,
    ConversationStore,
    ConversationSummary,
)
from trivae.data.ingestion.importer import SharedImporter
from trivae.data.model import ChatSession, ImportRunSummary
from trivae.data.storage.sqlite import SQLiteCanonicalStore
from trivae.data.storage.sqlite_lexical import LexicalIndexStats, SQLiteLexicalIndex
from trivae.data.storage.sqlite_read import SQLiteCanonicalReadRepository
from trivae.data.storage.sqlite_weflow import SQLiteWeFlowQueryStore, WeFlowTargetError
from trivae.evaluation import (
    ControlledVariant,
    DatasetSnapshot,
    EvaluationCaseBundle,
    EvaluationRun,
    EvaluationRunner,
    EvaluationStore,
    EvaluationSuite,
    PairedComparison,
    SQLiteEvaluationStore,
    create_paired_comparison,
)
from trivae.observability.contracts import ImportDiagnosticsProjection, TraceProjection, TraceStore
from trivae.observability.projection import project_trace
from trivae.observability.sqlite import SQLiteImportDiagnosticsReader, SQLiteTraceStore, TraceStoreError
from trivae.observability.text import TraceTextLogError, TraceTextLogWriter, TraceTextView
from trivae.observability.transcript import TranscriptContextMode
from trivae.query.contracts import QueryContractError, QueryRequest, QueryResult
from trivae.query.evidence import MessageSource, SourceInspectionError
from trivae.query.runtime.contracts import AgentRunRequest, AgentRuntime, RuntimeResult
from trivae.query.streaming import QueryStreamEventHandler
from trivae.retrieval.lexical import LexicalRetrieval
from trivae.retrieval.semantic.builder import SemanticIndexBuilder
from trivae.retrieval.semantic.contracts import (
    EmbeddingProvider,
    SemanticBuildStats,
    SemanticError,
    SemanticIndexIntegrityReport,
    SemanticIndexStale,
    SemanticIndexStatusReport,
)
from trivae.retrieval.semantic.index import SQLiteSemanticIndex
from trivae.retrieval.semantic.retrieval import SemanticRetrieval
from trivae.retrieval.structured import MessageProjection, MessageQuery, RetrievalError, StructuredRetrieval


class TrivaeApplication:
    def __init__(
        self,
        store: SQLiteCanonicalStore,
        importer: SharedImporter,
        read_repository: SQLiteCanonicalReadRepository,
        structured_retrieval: StructuredRetrieval,
        lexical_retrieval: LexicalRetrieval,
        capability_registry: CapabilityRegistry,
        lexical_index: SQLiteLexicalIndex | None = None,
        semantic_index: SQLiteSemanticIndex | None = None,
        semantic_provider: EmbeddingProvider | None = None,
        semantic_retrieval: SemanticRetrieval | None = None,
        semantic_builder: SemanticIndexBuilder | None = None,
        agent_runtime: AgentRuntime | None = None,
        conversation_store: ConversationStore | None = None,
        trace_store: TraceStore | None = None,
        import_diagnostics_reader: SQLiteImportDiagnosticsReader | None = None,
        evaluation_store: EvaluationStore | None = None,
        evaluation_database_path: Path | None = None,
        evaluation_runner: EvaluationRunner | None = None,
        control_store: RuntimeControlStore | None = None,
        runtime_channel: Literal["web", "onebot"] = "web",
    ) -> None:
        if conversation_store is None:
            raise ValueError("conversation_store is required")
        self.store = store
        self.weflow_mode = isinstance(store, SQLiteWeFlowQueryStore)
        self.importer = importer
        self.read_repository = read_repository
        self.structured_retrieval = structured_retrieval
        self.lexical_retrieval = lexical_retrieval
        self.capability_registry = capability_registry
        self.semantic_provider = semantic_provider
        self.semantic_retrieval = semantic_retrieval
        self._semantic_builder = semantic_builder
        self.conversation_store = conversation_store
        state_path = store.state_path if isinstance(store, SQLiteWeFlowQueryStore) else store.database_path
        self._trace_store = SQLiteTraceStore.for_canonical_database(state_path) if trace_store is None else trace_store
        self._trace_log_writer = TraceTextLogWriter(state_path.parent / "traces")
        self._import_diagnostics_reader = import_diagnostics_reader or SQLiteImportDiagnosticsReader(store.database_path)
        self._evaluation_database_path = (
            evaluation_database_path or store.database_path.with_name(f"{store.database_path.stem}.evaluation.sqlite3")
        )
        self._evaluation_store = evaluation_store
        self._lexical_index = lexical_index
        self._semantic_index = semantic_index
        self._control_database_path = default_control_database_path(state_path)
        self._control_store = control_store
        self._owns_control_store = control_store is None
        self._runtime_manager = DynamicRuntimeManager(
            capability_registry=capability_registry, control_store_getter=self._peek_control_store,
            channel=runtime_channel, pinned_runtime=agent_runtime, database_path=store.database_path,
        )
        self._evaluation_runner_instance: EvaluationRunner | None = evaluation_runner
        self._warmup_started = False
        self._warmup_lock = threading.Lock()
        self._closed = False

    @property
    def _agent_runtime(self) -> AgentRuntime | None:
        return self._runtime_manager.pinned_runtime

    @_agent_runtime.setter
    def _agent_runtime(self, runtime: AgentRuntime | None) -> None:
        self._runtime_manager.pinned_runtime = runtime

    @property
    def control_store(self) -> RuntimeControlStore:
        if self._control_store is None:
            self._control_store = RuntimeControlStore(self._control_database_path)
        return self._control_store

    def _peek_control_store(self) -> RuntimeControlStore | None:
        if self._control_store is None and self._control_database_path.is_file():
            self._control_store = RuntimeControlStore(self._control_database_path)
        return self._control_store

    @property
    def evaluation_store(self) -> EvaluationStore:
        if self._evaluation_store is None:
            self._evaluation_store = SQLiteEvaluationStore(self._evaluation_database_path)
        return self._evaluation_store

    @property
    def _evaluation_runner(self) -> EvaluationRunner:
        if self._evaluation_runner_instance is None:
            self._evaluation_runner_instance = EvaluationRunner(
                query_executor=self.query, trace_reader=self.read_trace,
                store=self.evaluation_store, database_path=self.store.database_path,
            )
        return self._evaluation_runner_instance

    def warmup_background(self) -> None:
        with self._warmup_lock:
            if self._warmup_started or self._closed:
                return
            self._warmup_started = True

        def _run() -> None:
            logger = logging.getLogger(__name__)
            if not self._closed:
                try:
                    self._get_agent_runtime()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("runtime warmup skipped: %s", exc)
            warmup_fn = getattr(self.semantic_provider, "warmup", None)
            if not self._closed and callable(warmup_fn) and self._semantic_index is not None:
                try:
                    state = self._semantic_index.state()
                    if state is not None and state.status == "completed":
                        warmup_fn()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("semantic warmup skipped: %s", exc)

        threading.Thread(target=_run, name="trivae-warmup", daemon=True).start()

    def import_directory(self, raw_directory: Path) -> ImportRunSummary:
        return self.importer.import_directory(raw_directory)

    def list_sessions(self) -> tuple[ChatSession, ...]:
        self._ensure_open()
        return self.read_repository.list_sessions()

    def readiness(self) -> ApplicationReadiness:
        self._ensure_open()
        database_status: Literal["ready", "unavailable"] = "ready"
        session_count = message_count = None
        database_error_code = database_message = None
        try:
            session_count = len(self.list_sessions())
            message_count = self.read_repository.count_messages(MessageQuery(limit=1))
        except (sqlite3.Error, RetrievalError) as exc:
            database_status = "unavailable"
            database_error_code = type(exc).__name__
            database_message = "canonical database status is unavailable"

        semantic: SemanticIndexStatusReport | None = None
        semantic_error_code = semantic_message = None
        if not self.weflow_mode:
            try:
                semantic = self.semantic_index_status()
            except (SemanticError, RuntimeError) as exc:
                semantic_error_code = getattr(exc, "error_code", type(exc).__name__)
                semantic_message = str(exc)

        return ApplicationReadiness(
            database_status=database_status, session_count=session_count, message_count=message_count,
            database_error_code=database_error_code, database_message=database_message,
            semantic=semantic, semantic_error_code=semantic_error_code, semantic_message=semantic_message,
            provider=self._runtime_manager.resolve_provider_readiness(),
        )

    def rebuild_lexical_index(self) -> LexicalIndexStats:
        if self.weflow_mode:
            raise WeFlowTargetError("微信问答只读，请用 import-weflow 重放原文件来补建索引。")
        if self._lexical_index is None:
            self._lexical_index = SQLiteLexicalIndex(self.store.database_path)
        return self._lexical_index.rebuild()

    def _require_semantic_builder(self) -> SemanticIndexBuilder:
        self._ensure_open()
        if self._semantic_builder is None:
            raise RuntimeError("semantic index builder is not configured")
        return self._semantic_builder

    def rebuild_semantic_index(self, *, resume: bool = False) -> SemanticBuildStats:
        return self._require_semantic_builder().rebuild(resume=resume)

    def read_snapshot(self) -> AbstractContextManager[None]:
        self._ensure_open()
        return self.read_repository.read_snapshot()

    def update_semantic_index(self) -> SemanticBuildStats:
        return self._require_semantic_builder().update()

    def scheduled_semantic_update(self) -> tuple[SemanticBuildStats, dict[str, object]]:
        if self._semantic_index is None:
            raise RuntimeError("semantic index is not configured")
        with self.read_snapshot():
            return self._semantic_index.scheduled_update(self.update_semantic_index, self.validate_semantic_index)

    def semantic_index_status(self) -> SemanticIndexStatusReport:
        self._ensure_open()
        if self._semantic_builder is None or self._semantic_index is None:
            raise RuntimeError("semantic index status is not configured")
        return SemanticIndexStatusReport.from_state(
            self._semantic_builder.identity, self._semantic_index.state(),
            self.read_repository.count_messages(MessageQuery(limit=1)),
            self.read_repository.canonical_revision(),
        )

    def validate_semantic_index(self, *, sample_size: int = 16) -> SemanticIndexIntegrityReport:
        self._ensure_open()
        if self._semantic_builder is None or self._semantic_index is None:
            raise RuntimeError("semantic index validation is not configured")
        identity = self._semantic_builder.identity
        state = self._semantic_index.state()
        if state is not None and state.canonical_revision != self.read_repository.canonical_revision():
            raise SemanticIndexStale("canonical messages changed; rebuild semantic index before validation")
        report = self._semantic_index.integrity_report(identity, sample_size=sample_size)
        ranges = self._semantic_index.sample_ranges(identity, sample_size=sample_size)
        recovered = sum(
            1 for item in ranges
            if (msgs := self.read_repository.read_message_range(
                item.session_id, item.start_message_id, item.end_message_id, item.message_count
            ))
            and len(msgs) == item.message_count
            and all(m.session_id == item.session_id for m in msgs)
            and msgs[0].internal_message_id == item.start_message_id
            and msgs[-1].internal_message_id == item.end_message_id
        )
        invalid = len(ranges) - recovered
        status: Literal["valid", "invalid"] = "valid" if report.status == "valid" and invalid == 0 else "invalid"
        return replace(
            report, status=status, sampled_range_count=len(ranges),
            recovered_range_count=recovered, invalid_range_count=invalid,
        )

    def materialize_evaluation_snapshot(self) -> DatasetSnapshot:
        self._ensure_open()
        return DatasetSnapshot.from_database(self.store.database_path)

    def validate_query_scope(self, scope: ExecutionScope | None) -> None:
        if not self.weflow_mode:
            return
        ids = scope.allowed_session_ids if scope else None
        if not ids or len(ids) != 1 or not any(s.session_id == ids[0] for s in self.list_sessions()):
            raise QueryContractError("微信问答需要明确选择一个已导入的微信群。")

    def invoke_tool(self, name: str, request: ToolRequest, scope: ExecutionScope) -> ToolEnvelope:
        self.validate_query_scope(scope)
        return self.capability_registry.invoke(name, request, scope)

    def create_conversation(self, scope: ExecutionScope | None = None) -> Conversation:
        self._ensure_open()
        self.validate_query_scope(scope)
        return self.conversation_store.create_conversation(scope)

    def read_conversation(self, conversation_id: str) -> Conversation:
        self._ensure_open()
        return self.conversation_store.get_conversation(conversation_id)

    def list_conversations(
        self, limit: int = 20, selector: ConversationScopeSelector | None = None,
        *, query: str = "", offset: int = 0, archived: bool = False,
    ) -> tuple[ConversationSummary, ...]:
        self._ensure_open()
        return self.conversation_store.list_summaries(
            limit, selector=selector, query=query, offset=offset, archived=archived
        )

    def rename_conversation(self, conversation_id: str, title: str) -> Conversation:
        self._ensure_open()
        return self.conversation_store.rename_conversation(conversation_id, title)

    def set_conversation_archived(self, conversation_id: str, archived: bool) -> Conversation:
        self._ensure_open()
        return self.conversation_store.set_archived(conversation_id, archived)

    def delete_conversation(self, conversation_id: str) -> None:
        self._ensure_open()
        self.conversation_store.delete_conversation(conversation_id)

    def inspect_message_source(
        self, source: MessageSource, scope: ExecutionScope, *, before: int = 2, after: int = 2,
    ) -> tuple[MessageProjection, ...]:
        self._ensure_open()
        self.validate_query_scope(scope)
        if not isinstance(source, MessageSource):
            raise SourceInspectionError("source inspection requires a message source")
        if source.snapshot is None:
            raise SourceInspectionError("message source has no trusted display snapshot")
        if scope.allowed_session_ids is not None and source.session_id not in scope.allowed_session_ids:
            raise SourceInspectionError("message source is outside the current scope")
        try:
            messages = self.read_repository.read_message_context_scoped(
                source.session_id, source.internal_message_id, before, after, scope_filters(scope),
            )
        except RetrievalError as exc:
            raise SourceInspectionError("canonical source context is unavailable") from exc
        if not messages or not any(m.internal_message_id == source.internal_message_id for m in messages):
            raise SourceInspectionError("canonical source context does not contain the cited message")
        if any(m.session_id != source.session_id for m in messages):
            raise SourceInspectionError("canonical source context crossed the conversation boundary")
        return messages

    def read_trace(self, trace_id: str) -> TraceProjection:
        self._ensure_open()
        return project_trace(self._trace_store.read_trace(trace_id))

    def export_trace_log(
        self, trace_id: str, *, output_path: Path | None = None,
        view: TraceTextView = "transcript", context_mode: TranscriptContextMode = "delta",
    ) -> Path:
        self._ensure_open()
        stored_trace = self._trace_store.read_trace(trace_id)
        try:
            return self._trace_log_writer.export(
                stored_trace, output_path=output_path, view=view, context_mode=context_mode,
            )
        except TraceTextLogError as exc:
            raise TraceStoreError("trace text log export failed") from exc

    async def evaluate_case(
        self, case: EvaluationCaseBundle, variant: ControlledVariant, *, repetitions: int = 1,
    ) -> tuple[EvaluationRun, ...]:
        self._ensure_open()
        return await self._evaluation_runner.run_case(case, variant, repetitions=repetitions)

    async def evaluate_suite(
        self, suite: EvaluationSuite, cases: dict[str, EvaluationCaseBundle], variant: ControlledVariant,
        *, repetitions: int = 1, selected_cases: Sequence[str] | None = None,
    ) -> tuple[EvaluationRun, ...]:
        self._ensure_open()
        return await self._evaluation_runner.run_suite(
            suite, cases, variant, repetitions=repetitions, selected_cases=selected_cases,
        )

    def _get_eval_run_reader(self) -> Callable[[str], EvaluationRun]:
        get_run = getattr(self.evaluation_store, "get_run", None)
        if not callable(get_run):
            raise RuntimeError("configured evaluation store cannot read runs")
        return get_run

    def read_evaluation_run(self, run_id: str) -> EvaluationRun:
        self._ensure_open()
        return self._get_eval_run_reader()(run_id)

    def compare_evaluation_runs(
        self, case: EvaluationCaseBundle, baseline_variant: ControlledVariant, candidate_variant: ControlledVariant,
        baseline_run_ids: tuple[str, ...], candidate_run_ids: tuple[str, ...], *, randomization_seed: str | None = None,
    ) -> PairedComparison:
        self._ensure_open()
        get_run = self._get_eval_run_reader()
        comparison = create_paired_comparison(
            case=case, baseline_variant=baseline_variant, candidate_variant=candidate_variant,
            baseline_runs=tuple(get_run(rid) for rid in baseline_run_ids),
            candidate_runs=tuple(get_run(rid) for rid in candidate_run_ids),
            randomization_seed=randomization_seed,
        )
        self.evaluation_store.save_comparison(comparison)
        return comparison

    def read_import_diagnostics(
        self, *, source_file: str | None = None, batch_id: str | None = None,
    ) -> ImportDiagnosticsProjection:
        self._ensure_open()
        return self._import_diagnostics_reader.read(source_file=source_file, batch_id=batch_id)

    async def run_agent(self, request: AgentRunRequest) -> RuntimeResult:
        self._ensure_open()
        self.validate_query_scope(request.scope)
        return await self._get_agent_runtime().run(request)

    async def query(
        self, request: QueryRequest, *, on_event: QueryStreamEventHandler | None = None,
        abort_event: object | None = None, thinking_visibility_policy: Collection[str] | None = None,
        provisional_answer_streaming: bool = False, model_group_id: str | None = None,
    ) -> QueryResult:
        self._ensure_open()
        return await execute_query_turn(
            self, request, on_event=on_event, abort_event=abort_event,
            thinking_visibility_policy=thinking_visibility_policy,
            provisional_answer_streaming=provisional_answer_streaming, model_group_id=model_group_id,
        )

    def _get_agent_runtime(self) -> AgentRuntime:
        return self._runtime_manager.get_runtime()

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("application is closed")

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        closers: list[Callable[[], object]] = [
            self._runtime_manager.aclose,
            lambda: aclose_sandbox_tool(self.capability_registry),
        ] + [
            fn for target in (
                self._lexical_index, self._semantic_index, self.conversation_store,
                self.read_repository, self._import_diagnostics_reader, self._trace_store,
                self._control_store if self._owns_control_store else None,
                self._evaluation_store, self.store,
            ) if callable(fn := getattr(target, "close", None))
        ]
        errors: list[BaseException] = []
        try:
            for closer in closers:
                try:
                    result = closer()
                    if inspect.isawaitable(result):
                        await result
                except BaseException as exc:
                    errors.append(exc)
        finally:
            self._control_store = None
        if errors:
            raise errors[0]

    def close(self) -> None:
        import asyncio

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(self.aclose())
            return
        raise RuntimeError("application.close() cannot run inside an event loop; use await aclose()")

    def __enter__(self) -> TrivaeApplication:
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()

    async def __aenter__(self) -> TrivaeApplication:
        self._ensure_open()
        return self

    async def __aexit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        await self.aclose()


__all__ = ["TrivaeApplication", "create_application"]
