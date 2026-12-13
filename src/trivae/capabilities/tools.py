"""Retrieval-facing Tool wrapper。"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any, Literal

from trivae.capabilities.contracts import (
    CapabilityContractError,
    ExecuteSQLInput,
    ExecutionScope,
    FindMembersInput,
    GetMessageContextInput,
    GetRecentMessagesInput,
    GetSchemaInput,
    HybridSearchInput,
    RelativeTimeRange,
    SearchMessagesInput,
    SemanticSearchInput,
    ToolEnvelope,
    ToolError,
)
from trivae.capabilities.hybrid_search import HybridSearchCapability
from trivae.capabilities.semantic_search import SemanticSearchCapability
from trivae.observability.contracts import FailureInfo
from trivae.retrieval.context import MessageContextResult
from trivae.retrieval.hybrid import HybridRetrievalResult
from trivae.retrieval.identity import FindMembersResult
from trivae.retrieval.semantic.contracts import SemanticError, SemanticQueryError, SemanticRetrievalResult
from trivae.retrieval.sql import SchemaResult, SQLQueryResult
from trivae.retrieval.structured import (
    InvalidRetrievalQuery,
    LexicalIndexError,
    RecentMessagesCursor,
    RetrievalError,
    RetrievalResult,
    StructuredMessageResult,
)

ToolInput = (
    SearchMessagesInput
    | SemanticSearchInput
    | HybridSearchInput
    | GetRecentMessagesInput
    | GetMessageContextInput
    | FindMembersInput
    | GetSchemaInput
    | ExecuteSQLInput
)


def _error_envelope(code: str, message: str, **extra_meta: object) -> ToolEnvelope:
    return ToolEnvelope(
        status="error",
        data=None,
        meta={"truncated": False, **extra_meta},
        error=ToolError(code=code, message=message),
    )


@dataclass
class _ToolInvocation:
    """把同步或异步计算结果交回同一调用线程上的 Trace 生命周期。"""

    envelope: ToolEnvelope = field(init=False)
    origin: Literal["tool", "capability", "retrieval"] | None = None


class _CapabilityTool:
    """所有 Retrieval/Context/Identity/SQL Tool 共用的 envelope/trace 边界。"""

    name: str
    trace_stage: Literal["context", "retrieval", "tool"]
    internal_operation_prefix: str
    failure_origin_stage: Literal["context", "retrieval", "tool"] = "tool"
    internal_exception_code: str = "CAPABILITY_EXCEPTION"
    _failure_categories: dict[str, str] = {
        "context": "context",
        "retrieval": "structured",
        "tool": "identity",
    }

    def __init__(self, capability: Any, request_type: type[Any]) -> None:
        self.capability = capability
        self.request_type = request_type

    def invoke(self, request: ToolInput, scope: ExecutionScope) -> ToolEnvelope:
        """把已分类的 contract/retrieval 错误投影为统一状态，未知异常继续暴露。"""

        envelope, _ = self._invoke_with_origin(request, scope)
        return envelope

    def _invoke_with_origin(
        self,
        request: ToolInput,
        scope: ExecutionScope,
    ) -> tuple[ToolEnvelope, Literal["tool", "capability", "retrieval"] | None]:
        if not isinstance(request, self.request_type):
            return (
                _error_envelope("INVALID_ARGUMENT", f"{self.name} received an invalid request type"),
                "tool",
            )
        try:
            result = self.capability.execute(request, scope)
        except CapabilityContractError as exc:
            return _error_envelope(exc.error_code, str(exc)), "capability"
        except RetrievalError as exc:
            return _error_envelope("EXECUTION_ERROR", str(exc)), "capability"

        return (
            ToolEnvelope(
                status="partial" if result.partial else "ok",
                data=result,
                meta=self._result_meta(result),
                error=None,
            ),
            None,
        )

    def invoke_with_trace(
        self,
        request: ToolInput,
        scope: ExecutionScope,
        trace_context: object,
    ) -> ToolEnvelope:
        """记录 Tool 与下层 capability/retrieval 的公开因果链。"""

        with self._trace_invocation(request, trace_context) as invocation:
            invocation.envelope, invocation.origin = self._invoke_with_origin(request, scope)
        return invocation.envelope

    def _internal_start_payload(self, request: Any) -> dict[str, object]:
        return {"tool_name": self.name, "request": self._request_payload(request)}

    def _trace_type_error_subject(self) -> str:
        return self.name

    @contextmanager
    def _trace_invocation(self, request: Any, trace_context: object) -> Iterator[_ToolInvocation]:
        """仅在调用线程写 Trace；计算可以让出事件循环，事件身份与错误归属保持一致。"""

        from trivae.observability.collector import TraceOperationContext

        if not isinstance(trace_context, TraceOperationContext):
            raise TypeError(f"{self._trace_type_error_subject()} requires TraceOperationContext")
        started = perf_counter()
        tool_operation = trace_context.operation_id
        internal_operation = f"{tool_operation}:{self.internal_operation_prefix}"
        trace_context.emit(
            stage="tool",
            operation="tool.call.started",
            phase="started",
            operation_id=tool_operation,
            parent_operation_id=trace_context.parent_operation_id,
            payload={"tool_name": self.name, "request": self._request_payload(request)},
        )
        internal_started = perf_counter()
        trace_context.emit(
            stage=self.trace_stage,
            operation=f"{self.internal_operation_prefix}.started",
            phase="started",
            operation_id=internal_operation,
            parent_operation_id=tool_operation,
            payload=self._internal_start_payload(request),
        )
        try:
            invocation = _ToolInvocation()
            yield invocation
        except Exception as exc:
            exc_name = type(exc).__name__
            trace_context.emit(
                stage=self.trace_stage,
                operation=f"{self.internal_operation_prefix}.failed",
                phase="failed",
                operation_id=internal_operation,
                parent_operation_id=tool_operation,
                outcome="error",
                duration_ms=(perf_counter() - internal_started) * 1000,
                payload={"exception_type": exc_name},
                failure=self._failure(
                    self.internal_exception_code,
                    self.failure_origin_stage,
                    "propagated",
                    internal_operation,
                    exc_name,
                ),
            )
            trace_context.emit(
                stage="tool",
                operation="tool.call.failed",
                phase="failed",
                operation_id=tool_operation,
                parent_operation_id=trace_context.parent_operation_id,
                outcome="error",
                duration_ms=(perf_counter() - started) * 1000,
                payload={"tool_name": self.name, "exception_type": exc_name},
                failure=self._failure("TOOL_EXCEPTION", "tool", "propagated", tool_operation, exc_name),
            )
            raise

        envelope, origin = invocation.envelope, invocation.origin
        error = envelope.error
        if error is None:
            trace_context.emit(
                stage=self.trace_stage,
                operation=f"{self.internal_operation_prefix}.completed",
                phase="completed",
                operation_id=internal_operation,
                parent_operation_id=tool_operation,
                outcome="partial" if envelope.status == "partial" else "ok",
                duration_ms=(perf_counter() - internal_started) * 1000,
                payload=self._result_payload(envelope.data),
            )
        elif origin == "tool":
            trace_context.emit(
                stage=self.trace_stage,
                operation=f"{self.internal_operation_prefix}.skipped",
                phase="skipped",
                operation_id=internal_operation,
                parent_operation_id=tool_operation,
                outcome="error",
                duration_ms=(perf_counter() - internal_started) * 1000,
                payload={"error_code": error.code},
                limitations=("tool_contract_error",),
            )
        else:
            trace_context.emit(
                stage=self.trace_stage,
                operation=f"{self.internal_operation_prefix}.failed",
                phase="failed",
                operation_id=internal_operation,
                parent_operation_id=tool_operation,
                outcome="error",
                duration_ms=(perf_counter() - internal_started) * 1000,
                payload={"error_code": error.code},
                failure=self._failure(
                    error.code,
                    self.failure_origin_stage,
                    "returned_to_agent",
                    internal_operation,
                    None,
                ),
            )

        trace_context.emit(
            stage="tool",
            operation="tool.call.failed" if error is not None else "tool.call.completed",
            phase="failed" if error is not None else "completed",
            operation_id=tool_operation,
            parent_operation_id=trace_context.parent_operation_id,
            outcome="error" if error is not None else ("partial" if envelope.status == "partial" else "ok"),
            duration_ms=(perf_counter() - started) * 1000,
            payload={
                "tool_name": self.name,
                "status": envelope.status,
                "error_code": None if error is None else error.code,
            },
            failure=None
            if error is None
            else self._failure(
                error.code,
                "tool" if origin == "tool" else self.failure_origin_stage,
                "returned_to_agent",
                tool_operation,
                None,
            ),
        )

    def _failure(
        self,
        error_code: str,
        origin_stage: Literal["context", "retrieval", "tool"],
        handling: str,
        operation_id: str,
        diagnostic_reference: str | None,
    ) -> FailureInfo:
        return FailureInfo(
            error_code=error_code,
            origin_stage=origin_stage,
            observed_stage="tool",
            category=self._failure_categories[origin_stage],
            handling=handling,
            cause_operation_id=operation_id,
            diagnostic_reference=diagnostic_reference,
        )

    @staticmethod
    def _request_payload(request: object) -> dict[str, object]:
        if isinstance(request, SearchMessagesInput):
            if request.time_range is not None and not isinstance(request.time_range, RelativeTimeRange):
                raise RuntimeError("SearchMessagesInput time_range was not normalized")
            return {
                "keyword": request.keyword,
                "session_ids": request.session_ids,
                "start_timestamp": request.start_timestamp,
                "end_timestamp": request.end_timestamp,
                "sender_user_ids": request.sender_user_ids,
                "message_types": request.message_types,
                "limit": request.limit,
                "context_before": request.context_before,
                "context_after": request.context_after,
                "time_range": None if request.time_range is None else request.time_range.to_dict(),
            }
        if isinstance(request, SemanticSearchInput):
            if request.time_range is not None and not isinstance(request.time_range, RelativeTimeRange):
                raise RuntimeError("SemanticSearchInput time_range was not normalized")
            return {
                "query": request.query,
                "session_ids": request.session_ids,
                "start_timestamp": request.start_timestamp,
                "end_timestamp": request.end_timestamp,
                "sender_user_ids": request.sender_user_ids,
                "message_types": request.message_types,
                "source_message_id": request.source_message_id,
                "reply_to_source_message_id": request.reply_to_source_message_id,
                "limit": request.limit,
                "context_before": request.context_before,
                "context_after": request.context_after,
                "dense_top_k": request.dense_top_k,
                "time_range": None if request.time_range is None else request.time_range.to_dict(),
            }
        if isinstance(request, HybridSearchInput):
            if request.time_range is not None and not isinstance(request.time_range, RelativeTimeRange):
                raise RuntimeError("HybridSearchInput time_range was not normalized")
            return {
                "query": request.query, "keyword": request.keyword, "session_ids": request.session_ids,
                "start_timestamp": request.start_timestamp, "end_timestamp": request.end_timestamp,
                "sender_user_ids": request.sender_user_ids, "message_types": request.message_types,
                "limit": request.limit, "context_before": request.context_before,
                "context_after": request.context_after, "dense_top_k": request.dense_top_k,
                "time_range": None if request.time_range is None else request.time_range.to_dict(),
            }
        if isinstance(request, GetMessageContextInput):
            return {
                "message_id": request.message_id,
                "context_before": request.context_before,
                "context_after": request.context_after,
                "include_replies": request.include_replies,
                "content_offset": request.content_offset,
                "content_limit": request.content_limit,
            }
        if isinstance(request, GetRecentMessagesInput):
            cursor = request.cursor
            if cursor is not None and not isinstance(cursor, RecentMessagesCursor):
                raise RuntimeError("GetRecentMessagesInput cursor was not normalized")
            time_range = request.time_range
            return {
                "time_range": time_range.to_dict() if isinstance(time_range, RelativeTimeRange) else None,
                "start_timestamp": request.start_timestamp,
                "end_timestamp": request.end_timestamp,
                "session_ids": request.session_ids,
                "sender_user_ids": request.sender_user_ids,
                "limit": request.limit,
                "cursor": None if cursor is None else cursor.to_dict(),
            }
        if isinstance(request, FindMembersInput):
            return {"query": request.query, "session_ids": request.session_ids, "limit": request.limit}
        if isinstance(request, ExecuteSQLInput):
            return {"sql": request.sql, "max_rows": request.max_rows}
        return {}

    def _result_payload(self, result: object) -> dict[str, object]:
        if isinstance(result, (RetrievalResult, SemanticRetrievalResult, HybridRetrievalResult)):
            payload: dict[str, object] = {
                "strategy": result.strategy,
                "query": result.query.to_dict(),
                "filters": dict(result.filters),
                "candidate_count": len(result.hits),
                "candidate_scores": [hit.score for hit in result.hits],
                "total_hits": result.total_hits,
                "returned_messages": result.returned_messages,
                "coverage": {"status": result.coverage.status, "basis": result.coverage.basis},
                "partial": result.partial,
                "truncated": result.truncated,
                "context_expansion": {
                    "expanded_count": len(result.expanded_messages),
                    "details": dict(result.metadata.details),
                },
                "latency_ms": result.metadata.latency_ms,
            }
            if isinstance(result, HybridRetrievalResult):
                payload["stage_timings_ms"] = dict(result.metadata.stage_timings_ms)
            if isinstance(result, (RetrievalResult, HybridRetrievalResult)):
                payload["candidate_ids"] = [hit.message.internal_message_id for hit in result.hits]
            else:
                payload["candidate_ids"] = [hit.chunk_id for hit in result.hits]
                payload["candidate_parent_ids"] = [hit.parent_id for hit in result.hits]
                payload["candidate_score_type"] = [hit.score_type for hit in result.hits]
                payload["index_identity"] = [hit.index_identity for hit in result.hits]
            return payload
        if isinstance(result, StructuredMessageResult):
            details = result.metadata.details
            return {
                "tool_name": self.name,
                "returned_messages": result.returned_count,
                "retrieved_count": details.get("retrieved_count", result.returned_count),
                "total_hits": result.total_hits,
                "selection": details.get("selection"),
                "partial": result.partial,
                "truncated": result.truncated,
                "has_more": details.get("has_more", result.partial),
                "next_cursor": details.get("next_cursor"),
                "coverage": result.coverage.to_dict(),
                "resolved_time_range": details.get("resolved_time_range"),
                "latency_ms": result.metadata.latency_ms,
            }
        if isinstance(result, MessageContextResult):
            return {
                "tool_name": "get_message_context",
                "message_id": result.message_id,
                "session_id": result.session_id,
                "returned_messages": len(result.messages),
                "candidate_count": result.metadata.details.get("candidate_count"),
                "partial": result.partial,
                "truncated": result.truncated,
                "explicit_deepening": True,
                "automatic_search_context": False,
                "include_replies": result.metadata.details.get("include_replies", False),
                "returned_replies": result.metadata.details.get("returned_replies"),
                "has_more_replies": result.metadata.details.get("has_more_replies"),
                "content_page": result.metadata.details.get("content_page"),
            }
        if isinstance(result, FindMembersResult):
            return {
                "tool_name": "find_members",
                "returned_candidates": len(result.candidates),
                "total_candidates": result.total_candidates,
                "ambiguous": len(result.candidates) > 1,
                "partial": result.partial,
                "truncated": result.truncated,
            }
        if isinstance(result, SchemaResult):
            return {
                "tool_name": "get_schema",
                "returned_tables": len(result.tables),
                "table_names": [table.name for table in result.tables],
                "partial": result.partial,
                "truncated": result.truncated,
            }
        if isinstance(result, SQLQueryResult):
            return {
                "tool_name": "execute_sql",
                "returned_rows": result.returned_rows,
                "columns": result.columns,
                "partial": result.partial,
                "truncated": result.truncated,
                "coverage": {"status": result.coverage.status, "basis": result.coverage.basis},
                "sql_rewritten": result.metadata.details.get("sql_rewritten"),
                "result_bound": result.metadata.details.get("result_bound"),
                "scope_enforcement": result.metadata.details.get("scope_enforcement"),
            }
        return {"tool_name": self.name}

    @staticmethod
    def _result_meta(result: Any) -> dict[str, object]:
        if isinstance(result, (RetrievalResult, SemanticRetrievalResult, HybridRetrievalResult)):
            return {
                "truncated": result.truncated,
                "total_hits": result.total_hits,
                "returned_messages": result.returned_messages,
            }
        if isinstance(result, MessageContextResult):
            return {
                "truncated": result.truncated,
                "returned_messages": len(result.messages),
                "message_id": result.message_id,
            }
        if isinstance(result, StructuredMessageResult):
            details = result.metadata.details
            return {
                "truncated": result.truncated,
                "returned_messages": result.returned_count,
                "retrieved_count": details.get("retrieved_count", result.returned_count),
                "total_hits": result.total_hits,
                "coverage": result.coverage.to_dict(),
                "has_more": details.get("has_more", result.partial),
                "next_cursor": details.get("next_cursor"),
                "resolved_time_range": details.get("resolved_time_range"),
            }
        if isinstance(result, FindMembersResult):
            return {
                "truncated": result.truncated,
                "returned_candidates": len(result.candidates),
                "total_candidates": result.total_candidates,
            }
        if isinstance(result, SchemaResult):
            return {
                "truncated": result.truncated,
                "returned_tables": len(result.tables),
            }
        return {
            "truncated": result.truncated,
            "returned_rows": result.returned_rows,
            "columns": result.columns,
        }


class SearchMessagesTool(_CapabilityTool):
    """只负责 Tool envelope；SQL/FTS/context/order 全部留在 Retrieval Core。"""

    name = "search_messages"
    strategy = "lexical"
    trace_stage = "retrieval"
    internal_operation_prefix = "retrieval.search"
    failure_origin_stage = "retrieval"
    internal_exception_code = "RETRIEVAL_EXCEPTION"
    _failure_categories = {"retrieval": "retrieval", "tool": "tool"}

    def __init__(self, capability: Any) -> None:
        expected = {"semantic": SemanticSearchInput, "hybrid": HybridSearchInput}.get(self.strategy, SearchMessagesInput)
        super().__init__(capability, expected)

    def _trace_type_error_subject(self) -> str:
        return "SearchMessagesTool"

    def _internal_start_payload(self, request: Any) -> dict[str, object]:
        return {"strategy": self.strategy, "query": self._request_payload(request)}

    def _invoke_with_origin(
        self,
        request: ToolInput,
        scope: ExecutionScope,
    ) -> tuple[ToolEnvelope, Literal["tool", "capability", "retrieval"] | None]:
        if not isinstance(request, self.request_type):
            return (
                _error_envelope("INVALID_ARGUMENT", f"{self.name} received an invalid request type"),
                "tool",
            )
        try:
            result = self.capability.execute(request, scope)
        except CapabilityContractError as exc:
            return _error_envelope(exc.error_code, str(exc)), "tool"
        except (InvalidRetrievalQuery, SemanticQueryError) as exc:
            return _error_envelope("INVALID_ARGUMENT", str(exc)), "retrieval"
        except LexicalIndexError as exc:
            return _error_envelope("CAPABILITY_UNAVAILABLE", str(exc)), "retrieval"
        except RetrievalError as exc:
            return _error_envelope("EXECUTION_ERROR", str(exc)), "retrieval"
        except SemanticError as exc:
            return _error_envelope(exc.error_code, str(exc), origin_error_code=exc.error_code), "retrieval"

        return (
            ToolEnvelope(
                status="partial" if result.partial else "ok",
                data=result,
                meta=self._result_meta(result),
                error=None,
            ),
            None,
        )


class LexicalSearchTool(SearchMessagesTool):
    """canonical lexical_search 名称，共用既有 lexical Retrieval 链路。"""

    name = "lexical_search"


class SemanticSearchTool(SearchMessagesTool):
    """semantic_search 的 Tool envelope/Trace wrapper，不复制 Retrieval 逻辑。"""

    name = "semantic_search"
    strategy = "semantic"

    def __init__(self, capability: SemanticSearchCapability) -> None:
        super().__init__(capability)


class HybridSearchTool(SearchMessagesTool):
    """hybrid_search 的 Tool envelope/Trace wrapper。"""

    name = "hybrid_search"
    strategy = "hybrid"

    def __init__(self, capability: HybridSearchCapability) -> None:
        super().__init__(capability)


class RecentMessagesTool(_CapabilityTool):
    name = "get_recent_messages"
    trace_stage = "retrieval"
    internal_operation_prefix = "structured.browse"
    failure_origin_stage = "retrieval"

    def __init__(self, capability: Any) -> None:
        super().__init__(capability, GetRecentMessagesInput)


class GetMessageContextTool(_CapabilityTool):
    name = "get_message_context"
    trace_stage = "context"
    internal_operation_prefix = "context.expansion"
    failure_origin_stage = "context"

    def __init__(self, capability: Any) -> None:
        super().__init__(capability, GetMessageContextInput)


class FindMembersTool(_CapabilityTool):
    name = "find_members"
    trace_stage = "tool"
    internal_operation_prefix = "member.lookup"
    failure_origin_stage = "tool"

    def __init__(self, capability: Any) -> None:
        super().__init__(capability, FindMembersInput)


class GetSchemaTool(_CapabilityTool):
    name = "get_schema"
    trace_stage = "retrieval"
    internal_operation_prefix = "schema.inspect"
    failure_origin_stage = "retrieval"

    def __init__(self, capability: Any) -> None:
        super().__init__(capability, GetSchemaInput)


class ExecuteSQLTool(_CapabilityTool):
    name = "execute_sql"
    trace_stage = "retrieval"
    internal_operation_prefix = "sql.execute"
    failure_origin_stage = "retrieval"

    def __init__(self, capability: Any) -> None:
        super().__init__(capability, ExecuteSQLInput)

    async def invoke_async(
        self,
        request: ExecuteSQLInput,
        scope: ExecutionScope,
        *,
        trace_context: object | None = None,
    ) -> ToolEnvelope:
        """SQL 在独立工作线程计算；其连接由现有 SQL adapter 在该线程创建并关闭。"""

        if trace_context is None:
            envelope, _ = await asyncio.to_thread(self._invoke_with_origin, request, scope)
            return envelope
        with self._trace_invocation(request, trace_context) as invocation:
            invocation.envelope, invocation.origin = await asyncio.to_thread(
                self._invoke_with_origin, request, scope
            )
        return invocation.envelope
