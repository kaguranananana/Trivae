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

_COMMON_SEARCH_FIELDS = (
    "session_ids", "start_timestamp", "end_timestamp", "sender_user_ids", "message_types",
    "limit", "context_before", "context_after",
)
_REQUEST_FIELD_MAP: tuple[tuple[type[Any], tuple[str, ...], bool], ...] = (
    (SearchMessagesInput, ("keyword", *_COMMON_SEARCH_FIELDS), True),
    (SemanticSearchInput, ("query", *_COMMON_SEARCH_FIELDS[:5], "source_message_id", "reply_to_source_message_id", *_COMMON_SEARCH_FIELDS[5:], "dense_top_k"), True),
    (HybridSearchInput, ("query", "keyword", *_COMMON_SEARCH_FIELDS, "dense_top_k"), True),
    (GetMessageContextInput, ("message_id", "context_before", "context_after", "include_replies", "content_offset", "content_limit"), False),
    (FindMembersInput, ("query", "session_ids", "limit"), False),
    (ExecuteSQLInput, ("sql", "max_rows"), False),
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
    envelope: ToolEnvelope = field(init=False)
    origin: Literal["tool", "capability", "retrieval"] | None = None


class _CapabilityTool:
    name: str
    request_type: type[Any]
    trace_stage: Literal["context", "retrieval", "tool"]
    internal_operation_prefix: str
    failure_origin_stage: Literal["context", "retrieval", "tool"] = "tool"
    internal_exception_code: str = "CAPABILITY_EXCEPTION"
    _failure_categories: dict[str, str] = {"context": "context", "retrieval": "structured", "tool": "identity"}

    def __init__(self, capability: Any) -> None:
        self.capability = capability

    def invoke(self, request: ToolInput, scope: ExecutionScope) -> ToolEnvelope:
        envelope, _ = self._invoke_with_origin(request, scope)
        return envelope

    def _invoke_with_origin(
        self, request: ToolInput, scope: ExecutionScope,
    ) -> tuple[ToolEnvelope, Literal["tool", "capability", "retrieval"] | None]:
        if not isinstance(request, self.request_type):
            return _error_envelope("INVALID_ARGUMENT", f"{self.name} received an invalid request type"), "tool"
        try:
            result = self.capability.execute(request, scope)
        except CapabilityContractError as exc:
            return _error_envelope(exc.error_code, str(exc)), "capability"
        except RetrievalError as exc:
            return _error_envelope("EXECUTION_ERROR", str(exc)), "capability"
        return (
            ToolEnvelope(status="partial" if result.partial else "ok", data=result, meta=self._result_meta(result), error=None),
            None,
        )

    def invoke_with_trace(self, request: ToolInput, scope: ExecutionScope, trace_context: object) -> ToolEnvelope:
        with self._trace_invocation(request, trace_context) as invocation:
            invocation.envelope, invocation.origin = self._invoke_with_origin(request, scope)
        return invocation.envelope

    def _internal_start_payload(self, request: Any) -> dict[str, object]:
        return {"tool_name": self.name, "request": self._request_payload(request)}

    def _trace_type_error_subject(self) -> str:
        return self.name

    @contextmanager
    def _trace_invocation(self, request: Any, trace_context: object) -> Iterator[_ToolInvocation]:
        from trivae.observability.collector import TraceOperationContext

        if not isinstance(trace_context, TraceOperationContext):
            raise TypeError(f"{self._trace_type_error_subject()} requires TraceOperationContext")
        started = perf_counter()
        tool_op = trace_context.operation_id
        inner_op = f"{tool_op}:{self.internal_operation_prefix}"
        trace_context.emit(
            stage="tool", operation="tool.call.started", phase="started",
            operation_id=tool_op, parent_operation_id=trace_context.parent_operation_id,
            payload={"tool_name": self.name, "request": self._request_payload(request)},
        )
        inner_started = perf_counter()
        trace_context.emit(
            stage=self.trace_stage, operation=f"{self.internal_operation_prefix}.started", phase="started",
            operation_id=inner_op, parent_operation_id=tool_op, payload=self._internal_start_payload(request),
        )
        try:
            invocation = _ToolInvocation()
            yield invocation
        except Exception as exc:
            exc_name = type(exc).__name__
            trace_context.emit(
                stage=self.trace_stage, operation=f"{self.internal_operation_prefix}.failed", phase="failed",
                operation_id=inner_op, parent_operation_id=tool_op, outcome="error",
                duration_ms=(perf_counter() - inner_started) * 1000, payload={"exception_type": exc_name},
                failure=self._failure(self.internal_exception_code, self.failure_origin_stage, "propagated", inner_op, exc_name),
            )
            trace_context.emit(
                stage="tool", operation="tool.call.failed", phase="failed",
                operation_id=tool_op, parent_operation_id=trace_context.parent_operation_id, outcome="error",
                duration_ms=(perf_counter() - started) * 1000, payload={"tool_name": self.name, "exception_type": exc_name},
                failure=self._failure("TOOL_EXCEPTION", "tool", "propagated", tool_op, exc_name),
            )
            raise

        envelope, origin = invocation.envelope, invocation.origin
        error = envelope.error
        inner_ms = (perf_counter() - inner_started) * 1000
        if error is None:
            trace_context.emit(
                stage=self.trace_stage, operation=f"{self.internal_operation_prefix}.completed", phase="completed",
                operation_id=inner_op, parent_operation_id=tool_op,
                outcome="partial" if envelope.status == "partial" else "ok",
                duration_ms=inner_ms, payload=self._result_payload(envelope.data),
            )
        elif origin == "tool":
            trace_context.emit(
                stage=self.trace_stage, operation=f"{self.internal_operation_prefix}.skipped", phase="skipped",
                operation_id=inner_op, parent_operation_id=tool_op, outcome="error",
                duration_ms=inner_ms, payload={"error_code": error.code}, limitations=("tool_contract_error",),
            )
        else:
            trace_context.emit(
                stage=self.trace_stage, operation=f"{self.internal_operation_prefix}.failed", phase="failed",
                operation_id=inner_op, parent_operation_id=tool_op, outcome="error",
                duration_ms=inner_ms, payload={"error_code": error.code},
                failure=self._failure(error.code, self.failure_origin_stage, "returned_to_agent", inner_op, None),
            )

        trace_context.emit(
            stage="tool", operation="tool.call.failed" if error is not None else "tool.call.completed",
            phase="failed" if error is not None else "completed",
            operation_id=tool_op, parent_operation_id=trace_context.parent_operation_id,
            outcome="error" if error is not None else ("partial" if envelope.status == "partial" else "ok"),
            duration_ms=(perf_counter() - started) * 1000,
            payload={"tool_name": self.name, "status": envelope.status, "error_code": None if error is None else error.code},
            failure=None if error is None else self._failure(
                error.code, "tool" if origin == "tool" else self.failure_origin_stage, "returned_to_agent", tool_op, None,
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
        for cls, fields, has_time_range in _REQUEST_FIELD_MAP:
            if isinstance(request, cls):
                payload: dict[str, object] = {name: getattr(request, name) for name in fields}
                if has_time_range:
                    tr = request.time_range
                    if tr is not None and not isinstance(tr, RelativeTimeRange):
                        raise RuntimeError(f"{cls.__name__} time_range was not normalized")
                    payload["time_range"] = None if tr is None else tr.to_dict()
                return payload
        if isinstance(request, GetRecentMessagesInput):
            cursor = request.cursor
            if cursor is not None and not isinstance(cursor, RecentMessagesCursor):
                raise RuntimeError("GetRecentMessagesInput cursor was not normalized")
            tr = request.time_range
            return {
                "time_range": tr.to_dict() if isinstance(tr, RelativeTimeRange) else None,
                "start_timestamp": request.start_timestamp,
                "end_timestamp": request.end_timestamp,
                "session_ids": request.session_ids,
                "sender_user_ids": request.sender_user_ids,
                "limit": request.limit,
                "cursor": None if cursor is None else cursor.to_dict(),
            }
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
                "context_expansion": {"expanded_count": len(result.expanded_messages), "details": dict(result.metadata.details)},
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
            d = result.metadata.details
            return {
                "tool_name": "get_message_context",
                "message_id": result.message_id,
                "session_id": result.session_id,
                "returned_messages": len(result.messages),
                "candidate_count": d.get("candidate_count"),
                "partial": result.partial,
                "truncated": result.truncated,
                "explicit_deepening": True,
                "automatic_search_context": False,
                "include_replies": d.get("include_replies", False),
                "returned_replies": d.get("returned_replies"),
                "has_more_replies": d.get("has_more_replies"),
                "content_page": d.get("content_page"),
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
            d = result.metadata.details
            return {
                "tool_name": "execute_sql",
                "returned_rows": result.returned_rows,
                "columns": result.columns,
                "partial": result.partial,
                "truncated": result.truncated,
                "coverage": {"status": result.coverage.status, "basis": result.coverage.basis},
                "sql_rewritten": d.get("sql_rewritten"),
                "result_bound": d.get("result_bound"),
                "scope_enforcement": d.get("scope_enforcement"),
            }
        return {"tool_name": self.name}

    @staticmethod
    def _result_meta(result: Any) -> dict[str, object]:
        if isinstance(result, (RetrievalResult, SemanticRetrievalResult, HybridRetrievalResult)):
            return {"truncated": result.truncated, "total_hits": result.total_hits, "returned_messages": result.returned_messages}
        if isinstance(result, MessageContextResult):
            return {"truncated": result.truncated, "returned_messages": len(result.messages), "message_id": result.message_id}
        if isinstance(result, StructuredMessageResult):
            d = result.metadata.details
            return {
                "truncated": result.truncated,
                "returned_messages": result.returned_count,
                "retrieved_count": d.get("retrieved_count", result.returned_count),
                "total_hits": result.total_hits,
                "coverage": result.coverage.to_dict(),
                "has_more": d.get("has_more", result.partial),
                "next_cursor": d.get("next_cursor"),
                "resolved_time_range": d.get("resolved_time_range"),
            }
        if isinstance(result, FindMembersResult):
            return {"truncated": result.truncated, "returned_candidates": len(result.candidates), "total_candidates": result.total_candidates}
        if isinstance(result, SchemaResult):
            return {"truncated": result.truncated, "returned_tables": len(result.tables)}
        return {"truncated": result.truncated, "returned_rows": result.returned_rows, "columns": result.columns}


class SearchMessagesTool(_CapabilityTool):
    name = "search_messages"
    request_type: type[Any] = SearchMessagesInput
    strategy = "lexical"
    trace_stage = "retrieval"
    internal_operation_prefix = "retrieval.search"
    failure_origin_stage = "retrieval"
    internal_exception_code = "RETRIEVAL_EXCEPTION"
    _failure_categories = {"retrieval": "retrieval", "tool": "tool"}

    def _trace_type_error_subject(self) -> str:
        return "SearchMessagesTool"

    def _internal_start_payload(self, request: Any) -> dict[str, object]:
        return {"strategy": self.strategy, "query": self._request_payload(request)}

    def _invoke_with_origin(
        self, request: ToolInput, scope: ExecutionScope,
    ) -> tuple[ToolEnvelope, Literal["tool", "capability", "retrieval"] | None]:
        if not isinstance(request, self.request_type):
            return _error_envelope("INVALID_ARGUMENT", f"{self.name} received an invalid request type"), "tool"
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
            ToolEnvelope(status="partial" if result.partial else "ok", data=result, meta=self._result_meta(result), error=None),
            None,
        )


class LexicalSearchTool(SearchMessagesTool):
    name = "lexical_search"


class SemanticSearchTool(SearchMessagesTool):
    name = "semantic_search"
    strategy = "semantic"
    request_type = SemanticSearchInput


class HybridSearchTool(SearchMessagesTool):
    name = "hybrid_search"
    strategy = "hybrid"
    request_type = HybridSearchInput


class RecentMessagesTool(_CapabilityTool):
    name = "get_recent_messages"
    request_type = GetRecentMessagesInput
    trace_stage = "retrieval"
    internal_operation_prefix = "structured.browse"
    failure_origin_stage = "retrieval"


class GetMessageContextTool(_CapabilityTool):
    name = "get_message_context"
    request_type = GetMessageContextInput
    trace_stage = "context"
    internal_operation_prefix = "context.expansion"
    failure_origin_stage = "context"


class FindMembersTool(_CapabilityTool):
    name = "find_members"
    request_type = FindMembersInput
    trace_stage = "tool"
    internal_operation_prefix = "member.lookup"
    failure_origin_stage = "tool"


class GetSchemaTool(_CapabilityTool):
    name = "get_schema"
    request_type = GetSchemaInput
    trace_stage = "retrieval"
    internal_operation_prefix = "schema.inspect"
    failure_origin_stage = "retrieval"


class ExecuteSQLTool(_CapabilityTool):
    name = "execute_sql"
    request_type = ExecuteSQLInput
    trace_stage = "retrieval"
    internal_operation_prefix = "sql.execute"
    failure_origin_stage = "retrieval"

    async def invoke_async(
        self, request: ExecuteSQLInput, scope: ExecutionScope, *, trace_context: object | None = None,
    ) -> ToolEnvelope:
        if trace_context is None:
            envelope, _ = await asyncio.to_thread(self._invoke_with_origin, request, scope)
            return envelope
        with self._trace_invocation(request, trace_context) as invocation:
            invocation.envelope, invocation.origin = await asyncio.to_thread(self._invoke_with_origin, request, scope)
        return invocation.envelope
