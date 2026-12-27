from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from agents import RunContextWrapper

import trivae.query.evidence as _evidence_mod
from trivae.capabilities.contracts import (
    CapabilityContractError,
    ToolEnvelope,
    ToolError,
)
from trivae.capabilities.registry import CapabilityRegistry, ToolRequest
from trivae.config.limits import DEFAULT_CONTEXT_WINDOW
from trivae.observability.contracts import FailureInfo
from trivae.query.evidence import ToolResultProjectionError, build_tool_result_record
from trivae.query.evidence.projection_metrics import serialize_projection
from trivae.query.evidence.transcript import DetailLevel
from trivae.query.runtime.budget import ToolResultBudgetCall, ToolResultBudgetExhausted
from trivae.query.runtime.contracts import SEARCH_TOOL_NAMES, RuntimeContext, RuntimeToolCall
from trivae.retrieval.structured import ScopeFilters

if TYPE_CHECKING:
    from trivae.observability.collector import TraceOperationContext


def _budget_stop_envelope(reason: str = "ToolResultBudgetExhausted") -> ToolEnvelope:
    return ToolEnvelope(
        status="error",
        data=None,
        meta={"truncated": False, "budget_failure_type": reason},
        error=ToolError(
            code="TOOL_RESULT_BUDGET_EXHAUSTED",
            message="Tool Result budget exhausted. Use existing evidence and state this limitation.",
        ),
    )


def minimum_budget_stop_tokens(context: RuntimeContext, name: str, call_id: str) -> int:
    envelope = _budget_stop_envelope()
    record = build_tool_result_record(
        run_id=context.run_id,
        tool_call_id=call_id,
        tool_result_id=f"{call_id}/result",
        tool_name=name,
        envelope=envelope,
        scope=context.scope,
    )
    payload = _evidence_mod.project_tool_result_for_model(
        envelope,
        record,
        token_budget=context.tool_result_budget_policy.config.per_call_ceiling,
    )
    metrics = cast(dict[str, Any], payload["model_projection"])
    return cast(int, metrics["estimated_tokens"])


def reserve_budget_stop_results(context: RuntimeContext, calls: list[tuple[str, str]]) -> None:
    if context.tool_result_budget_policy.config.mode == "fixed":
        return
    required = [
        (call_id, minimum_budget_stop_tokens(context, name, call_id))
        for name, provider_id in calls
        for call_id in (context.resolve_tool_call_id(provider_id),)
    ]
    remaining = context.tool_result_budget_policy.remaining_run_tool_evidence_budget
    total = sum(minimum for _, minimum in required)
    if remaining is not None and total > remaining:
        raise ToolResultBudgetExhausted(
            f"Tool Result batch requires {total} control tokens; available {remaining}"
        )
    for call_id, minimum in required:
        context.budget_stop_reservations[call_id] = context.tool_result_budget_policy.begin_call(
            minimum_budget=minimum, maximum_budget=minimum,
        )
    search_calls = [
        (cid, minimum)
        for (name, _), (cid, minimum) in zip(calls, required, strict=True)
        if name in SEARCH_TOOL_NAMES or name == "get_recent_messages"
    ]
    context.configure_round_search_budget(search_calls, all_search_calls=len(search_calls) == len(calls))


def protect_tool_result_budget(tool: Any) -> None:
    invoke = tool.on_invoke_tool

    async def invoke_with_budget(context: Any, arguments: str) -> object:
        runtime = context.context
        async with runtime.tool_execution_lock:
            call_id = runtime.resolve_tool_call_id(getattr(context, "tool_call_id", None))
            control = runtime.budget_stop_reservations.get(call_id)
            if control is None:
                return await invoke(context, arguments)
            policy = runtime.tool_result_budget_policy
            remaining = policy.remaining_run_tool_evidence_budget
            reason = "ToolResultBudgetExhausted"
            if not runtime.tool_result_budget_exhausted and remaining is not None and remaining >= control.effective_per_call_budget:
                try:
                    return await invoke(context, arguments)
                except (ToolResultProjectionError, ToolResultBudgetExhausted) as exc:
                    reason = type(exc).__name__
                except Exception:
                    policy.cancel_call(control)
                    runtime.budget_stop_reservations.pop(call_id)
                    raise
            runtime.tool_result_budget_exhausted = True
            if runtime.trace_context is not None:
                trace = runtime.trace_context.child(call_id)
                trace.emit(
                    stage="runtime", operation="runtime.tool.budget_stopped", phase="failed",
                    operation_id=trace.operation_id, parent_operation_id=trace.parent_operation_id, outcome="error",
                    payload={
                        "tool_name": tool.name, "budget_failure_type": reason,
                        "capability_executed": reason == "ToolResultProjectionError",
                        "remaining_data_budget": policy.remaining_run_tool_evidence_budget,
                    },
                    failure=FailureInfo(
                        error_code="TOOL_RESULT_BUDGET_EXHAUSTED", origin_stage="runtime", observed_stage="runtime",
                        category="budget", handling="returned_to_agent", cause_operation_id=trace.operation_id,
                    ),
                )
            return _append_runtime_tool_result(runtime, tool.name, call_id, _budget_stop_envelope(reason), control)

    async def send_projection(context: Any, arguments: str) -> str:
        payload = await invoke_with_budget(context, arguments)
        if not isinstance(payload, dict):
            raise TypeError("expected a tool result projection")
        return serialize_projection(payload)

    tool.on_invoke_tool = send_projection


def _contract_error_envelope(error: CapabilityContractError) -> ToolEnvelope:
    return ToolEnvelope(
        status="error", data=None, meta={"truncated": False}, error=ToolError(code=error.error_code, message=str(error)),
    )


def _clamp_context_window(
    runtime_context: RuntimeContext,
    context_before: int | None,
    context_after: int | None,
    discussion: bool = False,
) -> tuple[int, int]:
    if context_before is None and context_after is None:
        before = after = DEFAULT_CONTEXT_WINDOW if discussion else 0
    else:
        before = 0 if context_before is None else context_before
        after = 0 if context_after is None else context_after
    limit = runtime_context.context_window_limit
    return (before, after) if limit is None else (min(before, limit), min(after, limit))


def _int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _model_projection_metrics(
    payload: dict[str, object],
) -> tuple[int | None, bool | None, int | None, int | None, int | None, int | None]:
    metrics = payload.get("model_projection")
    if not isinstance(metrics, dict):
        return None, None, None, None, None, None
    truncated = metrics.get("truncated")
    return (
        _int_or_none(metrics.get("estimated_tokens")),
        truncated if isinstance(truncated, bool) else None,
        _int_or_none(metrics.get("omitted_context_messages")),
        _int_or_none(metrics.get("omitted_hit_messages")),
        _int_or_none(metrics.get("projected_messages")),
        _int_or_none(metrics.get("omitted_messages")),
    )


def _validate_trusted_max_results(trusted_max_results: int | None) -> int | None:
    if trusted_max_results is None:
        return None
    if isinstance(trusted_max_results, bool) or not isinstance(trusted_max_results, int):
        raise TypeError("trusted_max_results must be an integer when provided")
    if trusted_max_results <= 0:
        raise ValueError("trusted_max_results must be positive when provided")
    return trusted_max_results


def _bounded_limit(
    trusted_max_results: int | None, *, default_limit: int, max_limit: int
) -> tuple[int, int]:
    validated = _validate_trusted_max_results(trusted_max_results)
    effective_maximum = max_limit if validated is None else min(validated, max_limit)
    return effective_maximum, min(default_limit, effective_maximum)


def _patch_schema_bound(
    tool: Any, tool_name: str, field: str, *, maximum: int, default: int | None = None,
) -> None:
    schema = getattr(tool, "params_json_schema", None)
    if not isinstance(schema, dict):
        raise TypeError("SDK Function Tool did not expose params_json_schema")
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        raise TypeError("SDK Function Tool schema did not expose properties")
    field_schema = properties.get(field)
    if not isinstance(field_schema, dict):
        raise TypeError(f"{tool_name} schema did not expose {field}")
    any_of = field_schema.get("anyOf")
    if isinstance(any_of, list):
        for branch in any_of:
            if isinstance(branch, dict) and branch.get("type") == "integer":
                branch["minimum"] = 1
                branch["maximum"] = maximum
    field_schema["minimum"] = 1
    field_schema["maximum"] = maximum
    if default is not None:
        field_schema["default"] = default


def _tool_runtime_context(
    context: RunContextWrapper[RuntimeContext], tool_name: str,
) -> tuple[RuntimeContext, str, TraceOperationContext | None, ToolResultBudgetCall]:
    runtime_context = context.context
    provider_tool_call_id = getattr(context, "tool_call_id", None)
    if not isinstance(provider_tool_call_id, str):
        provider_tool_call_id = None
    tool_call_id = runtime_context.resolve_tool_call_id(provider_tool_call_id)
    trace_context = runtime_context.trace_context
    if trace_context is not None:
        child = getattr(trace_context, "child", None)
        if not callable(child):
            raise TypeError("runtime trace_context must provide child()")
        trace_context = child(tool_call_id)
    if tool_name not in runtime_context.available_capabilities:
        raise RuntimeError(f"{tool_name} was invoked outside the allowed capability set")
    minimum = minimum_budget_stop_tokens(runtime_context, tool_name, tool_call_id)
    maximum = runtime_context.search_call_budget_limit(tool_call_id, minimum)
    budget_call = runtime_context.tool_result_budget_policy.begin_call(minimum_budget=minimum, maximum_budget=maximum)
    return runtime_context, tool_call_id, trace_context, budget_call


def _lookup_reply_counts(
    runtime_context: RuntimeContext, tool_name: str, record: Any, detail: DetailLevel,
) -> dict[str, int] | None:
    if detail != "index" or not record.message_items:
        return None
    tool = runtime_context.capability_registry.get(tool_name)
    retrieval = getattr(getattr(tool, "capability", None), "retrieval", None)
    repo = getattr(retrieval, "repository", None)
    counter = getattr(repo, "count_direct_replies_for_messages", None)
    if not callable(counter):
        return None
    scope = ScopeFilters(
        session_ids=runtime_context.scope.allowed_session_ids,
        start_timestamp=runtime_context.scope.start_timestamp,
        end_timestamp=runtime_context.scope.end_timestamp,
    )
    return cast(dict[str, int], counter([item.message for item in record.message_items], scope))


def _append_runtime_tool_result(
    runtime_context: RuntimeContext,
    tool_name: str,
    tool_call_id: str,
    envelope: ToolEnvelope,
    budget_call: ToolResultBudgetCall,
    *,
    detail: DetailLevel = "full",
) -> dict[str, object]:
    error_code = envelope.error.code if envelope.error is not None else None
    tool_result_id = f"{tool_call_id}/result"
    record = build_tool_result_record(
        run_id=runtime_context.run_id, tool_call_id=tool_call_id, tool_result_id=tool_result_id,
        tool_name=tool_name, envelope=envelope, scope=runtime_context.scope,
    )
    projected_handles: set[str] = set()
    full_handles: set[str] = set()
    try:
        result_payload = _evidence_mod.project_tool_result_for_model(
            envelope, record, token_budget=budget_call.effective_per_call_budget, detail=detail,
            seen_messages=runtime_context.seen_projected_messages,
            reply_counts=_lookup_reply_counts(runtime_context, tool_name, record, detail),
            projected_message_handles=projected_handles, full_message_handles=full_handles,
        )
    except ToolResultProjectionError:
        runtime_context.tool_result_budget_policy.cancel_call(budget_call)
        raise
    estimated_tokens, truncated, omitted_context, omitted_hits, projected_messages, omitted_messages = (
        _model_projection_metrics(result_payload)
    )
    if any(v is None for v in (estimated_tokens, truncated, omitted_context, omitted_hits, projected_messages, omitted_messages)):
        raise RuntimeError("model projection did not expose complete budget metrics")
    assert estimated_tokens is not None and truncated is not None and omitted_context is not None and omitted_hits is not None
    runtime_context.consume_search_call_budget(tool_call_id, estimated_tokens)
    control = runtime_context.budget_stop_reservations.pop(tool_call_id, None)
    if control is not None and control != budget_call:
        runtime_context.tool_result_budget_policy.cancel_call(control)
    budget_snapshot = runtime_context.tool_result_budget_policy.complete_call(
        budget_call, projected_tool_result_tokens=estimated_tokens, truncated=truncated,
        omitted_context_messages=omitted_context, omitted_hit_messages=omitted_hits,
    )
    runtime_context.tool_results.append(replace(
        record, projected_message_handles=frozenset(projected_handles), full_message_handles=frozenset(full_handles),
    ))
    runtime_context.tool_calls.append(
        RuntimeToolCall(
            tool_name, envelope.status, error_code,
            tool_call_id=tool_call_id, tool_result_id=tool_result_id, round=runtime_context.current_tool_round,
            model_result_estimated_tokens=estimated_tokens, model_result_truncated=truncated,
            model_result_omitted_context_messages=omitted_context, model_result_omitted_hit_messages=omitted_hits,
            model_result_projected_messages=projected_messages, model_result_omitted_messages=omitted_messages,
            tool_result_budget=budget_snapshot,
        )
    )
    return result_payload


async def _execute_sdk_tool(
    context: RunContextWrapper[RuntimeContext],
    *,
    registry: CapabilityRegistry,
    tool_name: str,
    build_request: Callable[[RuntimeContext], ToolRequest],
    invoke_async: bool = False,
    detail: DetailLevel = "full",
    invoke_kwargs: Callable[[RuntimeContext], Mapping[str, Any]] | None = None,
) -> dict[str, object]:
    runtime_context, tool_call_id, trace_context, budget_call = _tool_runtime_context(context, tool_name)
    try:
        request = build_request(runtime_context)
    except CapabilityContractError as exc:
        envelope = _contract_error_envelope(exc)
        if trace_context is not None:
            cast(Any, trace_context).emit(
                stage="tool", operation="tool.call.failed", phase="failed",
                operation_id=trace_context.operation_id,
                parent_operation_id=getattr(trace_context, "parent_operation_id", None),
                outcome="error", payload={"tool_name": tool_name, "error_code": exc.error_code},
                failure=FailureInfo(
                    error_code=exc.error_code, origin_stage="tool", observed_stage="tool",
                    category="contract", handling="returned_to_agent", cause_operation_id=trace_context.operation_id,
                ),
            )
    else:
        if runtime_context.capability_registry is not registry:
            raise RuntimeError("SDK local context registry does not match the registered tool adapter")
        try:
            if invoke_async:
                extra = dict(invoke_kwargs(runtime_context)) if invoke_kwargs is not None else {}
                envelope = await runtime_context.capability_registry.invoke_async(
                    tool_name, request, runtime_context.scope, trace_context=trace_context, **extra,
                )
            else:
                def _invoke_sync() -> ToolEnvelope:
                    abort_event = runtime_context.abort_event
                    is_set = getattr(abort_event, "is_set", None)
                    if callable(is_set) and bool(is_set()):
                        raise asyncio.CancelledError()
                    return runtime_context.capability_registry.invoke(
                        tool_name, request, runtime_context.scope, trace_context=trace_context,
                    )

                envelope = await asyncio.to_thread(_invoke_sync)
        except Exception:
            runtime_context.tool_calls.append(
                RuntimeToolCall(tool_name, "failed", tool_call_id=tool_call_id, round=runtime_context.current_tool_round)
            )
            raise
    return _append_runtime_tool_result(
        runtime_context, tool_name, tool_call_id, envelope, budget_call, detail=detail
    )
