from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Collection
from dataclasses import replace
from typing import TYPE_CHECKING, cast

from trivae.capabilities.python_sandbox import with_sandbox_capability
from trivae.capabilities.web_search import with_web_capabilities
from trivae.conversation import Conversation, TurnProcessCollector
from trivae.observability.collector import TraceCollector
from trivae.observability.contracts import FailureInfo, TraceStage
from trivae.query.completion import CompletionProviderError
from trivae.query.contracts import QueryContractError, QueryRequest, QueryResult
from trivae.query.evidence import MessageSource, answer_source_summaries, scope_snapshot
from trivae.query.streaming import (
    DEFAULT_THINKING_VISIBILITY_POLICY,
    QueryStreamAdapter,
    QueryStreamEvent,
    QueryStreamEventHandler,
    ThinkingVisibilityPolicy,
)

if TYPE_CHECKING:
    from trivae.bootstrap.application import TrivaeApplication


def resolve_thinking_policy(thinking_visibility_policy: Collection[str] | None) -> ThinkingVisibilityPolicy:
    if thinking_visibility_policy is None:
        return DEFAULT_THINKING_VISIBILITY_POLICY
    values = tuple(thinking_visibility_policy)
    invalid = sorted(set(values) - {"public_summary", "provider_reasoning"})
    if invalid:
        raise QueryContractError(f"unknown thinking visibility values: {invalid}")
    return cast(ThinkingVisibilityPolicy, frozenset(values))


def _conversation_for_request(app: TrivaeApplication, request: QueryRequest) -> Conversation:
    if request.conversation_id is None:
        return app.create_conversation(request.scope)
    conversation = app.read_conversation(request.conversation_id)
    if conversation.scope is None:
        raise QueryContractError("conversation scope metadata is unavailable; start a new conversation")
    if conversation.scope != request.scope:
        raise QueryContractError("conversation scope does not match the current trusted scope")
    return conversation


def _weflow_follow_up(request: QueryRequest, conversation: Conversation) -> QueryRequest:
    """Offer scoped lookups for the latest answer, never a reusable citation."""
    if request.exploration_hint or not request.prior_context or "get_message_context" not in request.available_capabilities:
        return request
    previous = conversation.messages[-1].answer_artifact
    if previous is None:
        return request
    locators: list[tuple[str, str]] = []
    linked = True
    for source in answer_source_summaries(previous)[:10]:
        ref = source.reference
        if not isinstance(ref, MessageSource) or ref.session_id not in (request.scope.allowed_session_ids or ()):
            continue
        locators.append((f"previous-{source.index}", ref.internal_message_id))
        if ref.snapshot is None or not ref.snapshot.source_message_id:
            linked = False
    if not locators:
        return request
    options = ", ".join(f'message_id="{key}"' for key, _ in locators)
    reply_hint = (
        "Use include_replies=true to follow a direct reply in either direction. "
        if linked else "These messages lack platform IDs. Do not request direct replies. "
    )
    hint = (
        "[Previous answer sources in citation order: " + options + "]\n"
        "For a question about these messages, first call get_message_context with the relevant message_id. "
        + reply_hint
        + "Use context_before=0 and context_after=0 to omit unrelated neighbors. "
        "There are no valid citation handles until a tool returns."
    )
    return replace(request, message_locators=tuple(locators), exploration_hint=hint)


def _commit_successful_turn(
    app: TrivaeApplication,
    *,
    trace: TraceCollector,
    conversation: Conversation,
    query: str,
    result: QueryResult,
    process_collector: TurnProcessCollector,
    mark_terminal: Callable[[], None],
) -> int | None:
    artifact = result.answer_artifact
    if artifact is None:
        raise RuntimeError("successful query is missing its validated answer artifact")
    trace.emit(
        stage="conversation", operation="answer.commit.started", phase="started",
        operation_id="conversation.commit", parent_operation_id="query",
        payload={"conversation_id": conversation.conversation_id},
    )
    assistant_ordinal: int | None = None
    try:
        commit_fast = getattr(app.conversation_store, "commit_turn_fast", None)
        if callable(commit_fast):
            assistant_ordinal = int(commit_fast(
                conversation.conversation_id, query, artifact,
                trace_id=trace.trace_id, process_projection=process_collector.to_projection(),
            ))
        else:
            committed = app.conversation_store.commit_turn(
                conversation.conversation_id, query, artifact,
                trace_id=trace.trace_id, process_projection=process_collector.to_projection(),
            )
            if committed.messages:
                assistant_ordinal = committed.messages[-1].ordinal
    except Exception as exc:
        trace.emit(
            stage="conversation", operation="answer.commit.failed", phase="failed",
            operation_id="conversation.commit", parent_operation_id="query", outcome="error",
            payload={"exception_type": type(exc).__name__},
            failure=FailureInfo(
                error_code="CONVERSATION_COMMIT_FAILED", origin_stage="conversation",
                observed_stage="conversation", category="persistence", handling="propagated",
                cause_operation_id="conversation.commit", diagnostic_reference=type(exc).__name__,
            ),
        )
        trace.emit(
            stage="query", operation="query.failed", phase="failed", operation_id="query", outcome="error",
            payload={"error_code": "CONVERSATION_COMMIT_FAILED", "error_message": "conversation commit failed"},
            failure=FailureInfo(
                error_code="CONVERSATION_COMMIT_FAILED", origin_stage="conversation",
                observed_stage="query", category="persistence", handling="propagated",
                cause_operation_id="conversation.commit",
            ),
        )
        mark_terminal()
        logging.getLogger(__name__).error(
            "QUERY_COMMIT_FAILED trace_id=%s request_id=%s exception_type=%s",
            trace.trace_id, trace.request_id, type(exc).__name__,
        )
        setattr(exc, "trace_id", trace.trace_id)
        raise
    trace.emit(
        stage="conversation", operation="answer.commit.completed", phase="completed",
        operation_id="conversation.commit", parent_operation_id="query", outcome="ok",
        payload={"conversation_id": conversation.conversation_id},
    )
    trace.emit(
        stage="query", operation="query.completed", phase="completed", operation_id="query",
        outcome="partial" if result.is_degraded else "ok",
        payload={
            "conversation_id": conversation.conversation_id,
            "execution_status": result.execution_status,
            "finalization_status": result.finalization_status,
            "finalization_diagnostics": (
                None if result.finalization_diagnostics is None else result.finalization_diagnostics.to_dict()
            ),
        },
    )
    mark_terminal()
    return assistant_ordinal


def _emit_unsuccessful_terminal(trace: TraceCollector, result: QueryResult) -> None:
    is_aborted = result.termination == "aborted"
    if result.finalization_error is not None:
        error_code, error_message, origin_stage = result.finalization_error.code, result.finalization_error.message, "citation"
    elif result.runtime_result.error is not None:
        error_code, error_message, origin_stage = result.runtime_result.error.code, result.runtime_result.error.message, "runtime"
    else:
        error_code, error_message, origin_stage = "QUERY_NOT_COMPLETED", "query did not complete", "runtime"
    typed_origin = cast(TraceStage, origin_stage)
    trace.emit(
        stage="query", operation="query.aborted" if is_aborted else "query.failed",
        phase="aborted" if is_aborted else "failed", operation_id="query",
        outcome="aborted" if is_aborted else "error",
        payload={"termination": result.termination, "error_code": error_code, "error_message": error_message},
        failure=FailureInfo(
            error_code=error_code, origin_stage=typed_origin, observed_stage="query",
            category="cancellation" if is_aborted else "query_terminal", handling="returned_to_caller",
            cause_operation_id="runtime.run" if typed_origin == "runtime" else "answer.finalization",
        ),
    )


def _emit_query_exception(trace: TraceCollector, exc: Exception) -> None:
    safe_error = exc if isinstance(exc, CompletionProviderError) else None
    observation = None if safe_error is None else safe_error.completion_observation
    transport = None if observation is None else observation.transport
    error_code = str(transport.get("error_code", "QUERY_EXCEPTION")) if transport else "QUERY_EXCEPTION"
    failure_payload: dict[str, object] = {
        "exception_type": type(exc).__name__,
        "error_code": error_code,
        "error_message": "query execution failed" if safe_error is None else str(safe_error),
    }
    if observation is not None:
        failure_payload.update({
            "provider": observation.provider, "model": observation.model,
            "provider_observation": transport, "completion_request": observation.request,
        })
    trace.emit(
        stage="query", operation="query.failed", phase="failed", operation_id="query", outcome="error",
        payload=failure_payload,
        failure=FailureInfo(
            error_code=error_code,
            origin_stage="query" if safe_error is None else safe_error.origin_stage or "query",
            observed_stage="query", category="exception", handling="propagated",
            cause_operation_id="query", diagnostic_reference=type(exc).__name__,
        ),
    )


async def execute_query_turn(
    app: TrivaeApplication,
    request: QueryRequest,
    *,
    on_event: QueryStreamEventHandler | None = None,
    abort_event: object | None = None,
    thinking_visibility_policy: Collection[str] | None = None,
    provisional_answer_streaming: bool = False,
    model_group_id: str | None = None,
) -> QueryResult:
    app.validate_query_scope(request.scope)
    if app.weflow_mode:
        tools = tuple(name for name in request.available_capabilities if app.capability_registry.get(name))
        if not tools:
            raise QueryContractError("微信问答需要启用本地消息检索工具。")
        request = replace(request, available_capabilities=tools, web_search_enabled=False, sandbox_enabled=False)
    request_id = request.request_id or f"request-{uuid.uuid4().hex}"
    trace_id = f"trace-{uuid.uuid4().hex}"
    traced_request = with_sandbox_capability(
        with_web_capabilities(replace(request, request_id=request_id), app.capability_registry),
        app.capability_registry,
    )
    process_collector = TurnProcessCollector()

    def dispatch_stream_event(event: QueryStreamEvent) -> None:
        process_collector.handle(event)
        if on_event is not None:
            on_event(event)

    stream_adapter = QueryStreamAdapter(
        dispatch_stream_event,
        thinking_visibility_policy=resolve_thinking_policy(thinking_visibility_policy),
        provisional_answer_streaming=provisional_answer_streaming,
    )
    trace = TraceCollector(
        app._trace_store, trace_id=trace_id, request_id=request_id,
        profile=request.trace_profile, event_observer=stream_adapter.handle_normalized_event,
    )
    trace.emit(
        stage="query", operation="query.received", phase="started", operation_id="query",
        payload={
            "query": request.query, "conversation_id": request.conversation_id,
            "trace_profile": request.trace_profile, "scope": scope_snapshot(traced_request.scope),
            "execution_override": traced_request.execution_override.to_dict(),
        },
    )
    terminal_emitted = False

    def mark_terminal() -> None:
        nonlocal terminal_emitted
        terminal_emitted = True

    try:
        conversation = _conversation_for_request(app, traced_request)
        effective_request = traced_request
        if traced_request.conversation_id is not None:
            if traced_request.prior_context:
                raise QueryContractError("prior_context cannot be combined with a persisted conversation_id")
            effective_request = replace(traced_request, prior_context=conversation.to_model_context())
            if app.weflow_mode:
                effective_request = _weflow_follow_up(effective_request, conversation)
        trace.emit(
            stage="context", operation="context.prepared", phase="completed",
            operation_id="context", parent_operation_id="query", outcome="ok",
            payload={
                "conversation_id": conversation.conversation_id,
                "prior_context_count": len(effective_request.prior_context),
            },
        )
        async with app._runtime_manager.lease_runtime_and_orchestrator(
            group_id=model_group_id,
            model_profile_id=traced_request.model_profile_id,
            reasoning_effort=traced_request.reasoning_effort,
        ) as (runtime, orchestrator):
            safe_configuration = getattr(runtime, "safe_configuration", None)
            if callable(safe_configuration):
                trace.emit(
                    stage="runtime", operation="runtime.configuration", phase="completed",
                    operation_id="runtime-configuration", parent_operation_id="query",
                    outcome="ok", payload=safe_configuration(),
                )
            result = await orchestrator.run(
                effective_request, trace=trace,
                runtime_event_observer=stream_adapter.handle_runtime_event, abort_event=abort_event,
            )
        assistant_ordinal: int | None = None
        if result.is_successful:
            assistant_ordinal = _commit_successful_turn(
                app, trace=trace, conversation=conversation, query=request.query,
                result=result, process_collector=process_collector, mark_terminal=mark_terminal,
            )
        else:
            _emit_unsuccessful_terminal(trace, result)
            mark_terminal()
        return replace(
            result, conversation_id=conversation.conversation_id,
            trace_id=trace.trace_id, assistant_message_ordinal=assistant_ordinal,
        )
    except Exception as exc:
        if not terminal_emitted:
            _emit_query_exception(trace, exc)
        setattr(exc, "trace_id", trace.trace_id)
        raise
