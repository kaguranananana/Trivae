"""把 lexical/semantic retrieval 映射为独立的 OpenAI Agents SDK Function Tool。"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Annotated, Any, cast

from agents import RunContextWrapper, function_tool
from agents.exceptions import ModelBehaviorError
from agents.tool_context import ToolContext
from pydantic import Field, TypeAdapter, WithJsonSchema

from trivae.capabilities.contracts import (
    CapabilityContractError,
    ExecuteSQLInput,
    FindMembersInput,
    GetMessageContextInput,
    GetRecentMessagesInput,
    GetSchemaInput,
    RelativeTimeRange,
    SearchMessagesInput,
    SemanticSearchInput,
    ToolEnvelope,
    ToolError,
)
from trivae.capabilities.registry import CapabilityRegistry, ToolRequest
from trivae.config.limits import (
    DEFAULT_LEXICAL_RESULT_LIMIT,
    DEFAULT_MEMBER_RESULT_LIMIT,
    DEFAULT_RECENT_MESSAGES_LIMIT,
    DEFAULT_SEMANTIC_RESULT_LIMIT,
    MAX_LEXICAL_RESULT_LIMIT,
    MAX_MEMBER_RESULT_LIMIT,
    MAX_MESSAGE_CONTENT_PAGE_CHARS,
    MAX_RECENT_MESSAGES_LIMIT,
    MAX_SEMANTIC_RESULT_LIMIT,
)
from trivae.observability.contracts import FailureInfo
from trivae.query.evidence import ToolResultProjectionError, build_tool_result_record, project_tool_result_for_model
from trivae.query.runtime.budget import ToolResultBudgetCall, ToolResultBudgetExhausted
from trivae.query.runtime.contracts import RuntimeContext, RuntimeToolCall
from trivae.retrieval.sql import MAX_SQL_RESULT_ROWS, SQL_QUERY_TIMEOUT_SECONDS

if TYPE_CHECKING:
    from trivae.observability.collector import TraceOperationContext


def _budget_stop_envelope(reason: str = "ToolResultBudgetExhausted") -> ToolEnvelope:
    """预算限制是显式工具错误，绝不能伪装成检索零结果。"""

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
    """用真实投影器计算控制结果开销，避免手写一个与协议漂移的 Token 常数。"""

    envelope = _budget_stop_envelope()
    record = build_tool_result_record(
        run_id=context.run_id,
        tool_call_id=call_id,
        tool_result_id=f"{call_id}/result",
        tool_name=name,
        envelope=envelope,
        scope=context.scope,
    )
    payload = project_tool_result_for_model(
        envelope,
        record,
        token_budget=context.tool_result_budget_policy.config.per_call_ceiling,
    )
    metrics = cast(dict[str, Any], payload["model_projection"])
    return cast(int, metrics["estimated_tokens"])


def reserve_budget_stop_results(context: RuntimeContext, calls: list[tuple[str, str]]) -> None:
    """执行同轮任何调用前，为全部调用保留可返回的控制结果。"""

    if context.tool_result_budget_policy.config.mode == "fixed":
        return
    required: list[tuple[str, int]] = []
    for name, provider_id in calls:
        call_id = context.resolve_tool_call_id(provider_id)
        required.append((call_id, minimum_budget_stop_tokens(context, name, call_id)))
    remaining = context.tool_result_budget_policy.remaining_run_tool_evidence_budget
    total = sum(minimum for _, minimum in required)
    if remaining is not None and total > remaining:
        raise ToolResultBudgetExhausted(
            f"Tool Result batch requires {total} control tokens; available {remaining}"
        )
    for call_id, minimum in required:
        context.budget_stop_reservations[call_id] = context.tool_result_budget_policy.begin_call(
            minimum_budget=minimum,
            maximum_budget=minimum,
        )
    if len(calls) > 1 and all(name == "get_recent_messages" for name, _ in calls):
        available = context.tool_result_budget_policy.remaining_run_tool_evidence_budget
        if available is not None:
            per_window = max(1, available // len(calls))
            context.temporal_result_budget_limits.update({call_id: per_window for call_id, _ in required})


def protect_tool_result_budget(tool: Any) -> None:
    """在 SDK 调用边界闭合预算失败；不改变 Capability 的业务职责。"""

    invoke = tool.on_invoke_tool

    async def invoke_with_budget(context: Any, arguments: str) -> object:
        runtime = context.context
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
                stage="runtime",
                operation="runtime.tool.budget_stopped",
                phase="failed",
                operation_id=trace.operation_id,
                parent_operation_id=trace.parent_operation_id,
                outcome="error",
                payload={
                    "tool_name": tool.name,
                    "budget_failure_type": reason,
                    "capability_executed": reason == "ToolResultProjectionError",
                    "remaining_data_budget": policy.remaining_run_tool_evidence_budget,
                },
                failure=FailureInfo(
                    error_code="TOOL_RESULT_BUDGET_EXHAUSTED",
                    origin_stage="runtime",
                    observed_stage="runtime",
                    category="budget",
                    handling="returned_to_agent",
                    cause_operation_id=trace.operation_id,
                ),
            )
        return _append_runtime_tool_result(runtime, tool.name, call_id, _budget_stop_envelope(reason), control)

    tool.on_invoke_tool = invoke_with_budget


def _contract_error_envelope(error: CapabilityContractError) -> ToolEnvelope:
    return ToolEnvelope(
        status="error",
        data=None,
        meta={"truncated": False},
        error=ToolError(code=error.error_code, message=str(error)),
    )


def _clamp_context_window(
    runtime_context: RuntimeContext,
    context_before: int,
    context_after: int,
) -> tuple[int, int]:
    limit = runtime_context.context_window_limit
    if limit is None:
        return context_before, context_after
    return min(context_before, limit), min(context_after, limit)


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
    tool: Any,
    tool_name: str,
    field: str,
    *,
    maximum: int,
    default: int | None = None,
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
    field_schema["minimum"] = 1
    field_schema["maximum"] = maximum
    if default is not None:
        field_schema["default"] = default


def _tool_runtime_context(
    context: RunContextWrapper[RuntimeContext],
    tool_name: str,
) -> tuple[RuntimeContext, str, TraceOperationContext | None, ToolResultBudgetCall]:
    """统一解析 Runtime local context、Trivae Tool ID 和 Trace child。"""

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
    maximum = runtime_context.temporal_result_budget_limits.pop(tool_call_id, None)
    budget_call = runtime_context.tool_result_budget_policy.begin_call(minimum_budget=minimum, maximum_budget=maximum)
    return runtime_context, tool_call_id, trace_context, budget_call


def _append_runtime_tool_result(
    runtime_context: RuntimeContext,
    tool_name: str,
    tool_call_id: str,
    envelope: ToolEnvelope,
    budget_call: ToolResultBudgetCall,
) -> dict[str, object]:
    """把同一 Tool Result 同时写入 Evidence provenance 和 Runtime action projection。"""

    error_code = envelope.error.code if envelope.error is not None else None
    tool_result_id = f"{tool_call_id}/result"
    record = build_tool_result_record(
        run_id=runtime_context.run_id,
        tool_call_id=tool_call_id,
        tool_result_id=tool_result_id,
        tool_name=tool_name,
        envelope=envelope,
        scope=runtime_context.scope,
    )
    try:
        result_payload = project_tool_result_for_model(
            envelope,
            record,
            token_budget=budget_call.effective_per_call_budget,
        )
    except ToolResultProjectionError:
        runtime_context.tool_result_budget_policy.cancel_call(budget_call)
        raise
    (
        estimated_tokens,
        truncated,
        omitted_context,
        omitted_hits,
        projected_messages,
        omitted_messages,
    ) = _model_projection_metrics(result_payload)
    if (
        estimated_tokens is None
        or truncated is None
        or omitted_context is None
        or omitted_hits is None
        or projected_messages is None
        or omitted_messages is None
    ):
        raise RuntimeError("model projection did not expose complete budget metrics")
    runtime_context.temporal_result_budget_limits.pop(tool_call_id, None)
    control = runtime_context.budget_stop_reservations.pop(tool_call_id, None)
    if control is not None and control != budget_call:
        runtime_context.tool_result_budget_policy.cancel_call(control)
    budget_snapshot = runtime_context.tool_result_budget_policy.complete_call(
        budget_call,
        projected_tool_result_tokens=estimated_tokens,
        truncated=truncated,
        omitted_context_messages=omitted_context,
        omitted_hit_messages=omitted_hits,
    )
    runtime_context.tool_results.append(record)
    runtime_context.tool_calls.append(
        RuntimeToolCall(
            tool_name,
            envelope.status,
            error_code,
            tool_call_id=tool_call_id,
            tool_result_id=tool_result_id,
            round=runtime_context.current_tool_round,
            model_result_estimated_tokens=estimated_tokens,
            model_result_truncated=truncated,
            model_result_omitted_context_messages=omitted_context,
            model_result_omitted_hit_messages=omitted_hits,
            model_result_projected_messages=projected_messages,
            model_result_omitted_messages=omitted_messages,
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
) -> dict[str, object]:
    """统一执行参数构造、contract 错误投影、Capability 调用、异常记录与结果投影。"""

    runtime_context, tool_call_id, trace_context, budget_call = _tool_runtime_context(context, tool_name)
    try:
        request = build_request(runtime_context)
    except CapabilityContractError as exc:
        envelope = _contract_error_envelope(exc)
        if trace_context is not None:
            cast(Any, trace_context).emit(
                stage="tool",
                operation="tool.call.failed",
                phase="failed",
                operation_id=trace_context.operation_id,
                parent_operation_id=getattr(trace_context, "parent_operation_id", None),
                outcome="error",
                payload={"tool_name": tool_name, "error_code": exc.error_code},
                failure=FailureInfo(
                    error_code=exc.error_code,
                    origin_stage="tool",
                    observed_stage="tool",
                    category="contract",
                    handling="returned_to_agent",
                    cause_operation_id=trace_context.operation_id,
                ),
            )
    else:
        if runtime_context.capability_registry is not registry:
            raise RuntimeError("SDK local context registry does not match the registered tool adapter")
        try:
            if invoke_async:
                envelope = await runtime_context.capability_registry.invoke_async(
                    tool_name,
                    request,
                    runtime_context.scope,
                    trace_context=trace_context,
                )
            else:
                envelope = runtime_context.capability_registry.invoke(
                    tool_name,
                    request,
                    runtime_context.scope,
                    trace_context=trace_context,
                )
        except Exception:
            runtime_context.tool_calls.append(
                RuntimeToolCall(
                    tool_name,
                    "failed",
                    tool_call_id=tool_call_id,
                    round=runtime_context.current_tool_round,
                )
            )
            raise
    return _append_runtime_tool_result(runtime_context, tool_name, tool_call_id, envelope, budget_call)


class SearchMessagesSDKToolAdapter:
    """只做 typed input 转换与安全 envelope 投影，不实现检索逻辑。"""

    def __init__(self, registry: CapabilityRegistry, *, tool_name: str = "search_messages") -> None:
        self.registry = registry
        self.tool_name = tool_name

    def as_sdk_tool(self, *, trusted_max_results: int | None = None) -> Any:
        """创建 SDK Function Tool；scope 和 registry 只通过 local context 注入。"""

        effective_maximum, default_limit = _bounded_limit(
            trusted_max_results,
            default_limit=DEFAULT_LEXICAL_RESULT_LIMIT,
            max_limit=MAX_LEXICAL_RESULT_LIMIT,
        )
        if self.tool_name == "lexical_search":
            description = (
                "Search Trivae messages with exact lexical matching and a bounded local context window. "
                "Normally call this first for repository names, URLs, code, error messages, nicknames, "
                "exact phrases, or other precise terms. For a paraphrase or conceptual description "
                "without a precise term, normally call semantic_search first instead. Do not call both "
                "just to hedge; do not repeat this tool with the same or nearly identical arguments "
                "after no hits, and do not use translation, synonym, punctuation, or near-duplicate "
                "queries as multi-query expansion. Use the other tool only when the first result is "
                "weak or insufficient. "
                "When filtering by a person, sender_user_ids must contain the canonical user_id from "
                "find_members, never a QQ number/UIN, nickname, group card, or display name. "
                "keyword must be exactly one non-empty string. "
                "Omit optional filters, or use null; do not send empty arrays. "
                "limit must be a positive integer within the current trusted result limit. "
                "For an explicit broad inventory or resource-list question, set limit to the current trusted maximum, not a smaller convenience value. "
                "For an explicit resource inventory, a non-empty github.com result is sufficient for URL-bearing recall: do not call get_recent_messages or execute_sql to enumerate or recount the same resources. "
                "A generic learning-material inventory may add one semantic_search for non-URL materials, but must not prefetch a broad recent window; a discussion question about one recommendation should keep its named anchor and use context instead of this inventory rule. "
                "Do not apply the github.com-first inventory rule merely because a discussion message contains a link. "
                "context_before and context_after must be non-negative integers. "
                "Use the short source_id handle from the current Tool Result for each citation; do not copy full provenance."
            )
        else:
            description = (
                "Legacy compatibility entry point for exact lexical search in Trivae messages, "
                "with a bounded local context window. Prefer lexical_search for the normal Agent surface. "
                "When filtering by a person, sender_user_ids must contain the canonical user_id from "
                "find_members, never a QQ number/UIN, nickname, group card, or display name. "
                "keyword must be exactly one non-empty string. "
                "Omit optional filters, or use null; do not send empty arrays. "
                "limit must be a positive integer within the current trusted result limit. "
                "context_before and context_after must be non-negative integers. "
                "Use the short source_id handle from the current Tool Result for each citation; do not copy full provenance."
            )
        if trusted_max_results is not None:
            description += (
                f" The current lexical result limit is {effective_maximum}. For broad inventory or resource-list"
                f" recall, pass limit={effective_maximum} exactly; do not use a smaller limit such as 20 or 30."
            )

        @function_tool(
            name_override=self.tool_name,
            description_override=description,
            failure_error_function=None,
            strict_mode=False,
        )
        async def search_messages(
            context: RunContextWrapper[RuntimeContext],
            keyword: str,
            session_ids: Annotated[list[str] | None, Field(min_length=1)] = None,
            start_timestamp: int | None = None,
            end_timestamp: int | None = None,
            time_range: dict[str, object] | None = None,
            sender_user_ids: Annotated[list[str] | None, Field(min_length=1)] = None,
            message_types: Annotated[list[str] | None, Field(min_length=1)] = None,
            limit: Annotated[int, Field(strict=True, ge=1)] = default_limit,
            context_before: Annotated[int, Field(strict=True, ge=0)] = 2,
            context_after: Annotated[int, Field(strict=True, ge=0)] = 2,
        ) -> dict[str, object]:
            """只接受 typed 字段；scope、registry 和 call identity 都来自 local context。

            Args:
                keyword: Exactly one non-empty search string, not an array. Whitespace-separated terms use AND matching and need not be adjacent.
                session_ids: Optional non-empty session ID array; use null when unused.
                start_timestamp: Optional integer inclusive lower bound in milliseconds.
                end_timestamp: Optional integer exclusive upper bound in milliseconds.
                time_range: Optional relative range object anchored to archive_latest; Host resolves absolute timestamps.
                sender_user_ids: Optional non-empty canonical user_id array from find_members; use null when unused. Never pass a QQ number/UIN, nickname, group card, or display name.
                message_types: Optional non-empty message type array; use null when unused.
                limit: Positive result count not greater than the trusted result limit.
                context_before: Non-negative number of messages before each hit.
                context_after: Non-negative number of messages after each hit.
            """

            def _build(runtime_context: RuntimeContext) -> SearchMessagesInput:
                clamped_before, clamped_after = _clamp_context_window(runtime_context, context_before, context_after)
                return SearchMessagesInput(
                    keyword=keyword,
                    session_ids=None if session_ids is None else tuple(session_ids),
                    start_timestamp=start_timestamp,
                    end_timestamp=end_timestamp,
                    time_range=time_range,
                    sender_user_ids=None if sender_user_ids is None else tuple(sender_user_ids),
                    message_types=None if message_types is None else tuple(message_types),
                    limit=limit,
                    context_before=clamped_before,
                    context_after=clamped_after,
                )

            return await _execute_sdk_tool(
                context, registry=self.registry, tool_name=self.tool_name, build_request=_build
            )

        if trusted_max_results is not None:
            _patch_schema_bound(
                search_messages, self.tool_name, "limit", maximum=effective_maximum, default=default_limit
            )
        return search_messages


class LexicalSearchSDKToolAdapter(SearchMessagesSDKToolAdapter):
    """canonical lexical_search SDK 名称，共用既有 keyword 输入与 evidence 主链路。"""

    def __init__(self, registry: CapabilityRegistry) -> None:
        super().__init__(registry, tool_name="lexical_search")


class SemanticSearchSDKToolAdapter:
    """把 semantic_search 的 typed input 接到同一 RuntimeContext/Trace/Evidence 主链路。"""

    def __init__(self, registry: CapabilityRegistry) -> None:
        self.registry = registry

    def as_sdk_tool(self, *, trusted_max_results: int | None = None) -> Any:
        """创建独立 semantic tool；模型不能通过参数切换为 lexical。"""

        effective_maximum, default_limit = _bounded_limit(
            trusted_max_results,
            default_limit=DEFAULT_SEMANTIC_RESULT_LIMIT,
            max_limit=MAX_SEMANTIC_RESULT_LIMIT,
        )
        description = (
            "Search Trivae conversation meaning with the local semantic embedding index. "
            "Normally call this first when the user's wording differs from the wording in the chat, "
            "including paraphrases, conceptual descriptions, or vague memories without a precise term. "
            "For exact names, codes, or phrases, normally call lexical_search first instead. Do not call "
            "both just to hedge; do not repeat this tool with the same or nearly identical arguments "
            "after no hits, and do not use translation, synonym, punctuation, or near-duplicate "
            "queries as multi-query expansion. Use the other tool only when the first result is weak "
            "or insufficient. "
            "When filtering by a person, sender_user_ids must contain the canonical user_id from "
            "find_members, never a QQ number/UIN, nickname, group card, or display name. "
            "Omit optional filters, or use null; do not send empty arrays. "
            "The semantic index must be explicitly built and may report partial coverage."
            " For a broad inventory or resource-list question, set limit to the current trusted maximum, not a smaller convenience value."
        )
        if trusted_max_results is not None:
            description += (
                f" The current semantic result limit is {effective_maximum}. For broad inventory or resource-list"
                f" recall, pass limit={effective_maximum} exactly; do not use a smaller limit such as 20 or 30."
            )

        @function_tool(
            name_override="semantic_search",
            description_override=description,
            failure_error_function=None,
            strict_mode=False,
        )
        async def semantic_search(
            context: RunContextWrapper[RuntimeContext],
            query: Annotated[str, Field(
                strict=True, min_length=1, description="One non-empty semantic query string."
            )],
            session_ids: Annotated[list[str] | None, Field(min_length=1)] = None,
            start_timestamp: int | None = None,
            end_timestamp: int | None = None,
            time_range: dict[str, object] | None = None,
            sender_user_ids: Annotated[list[str] | None, Field(min_length=1)] = None,
            message_types: Annotated[list[str] | None, Field(min_length=1)] = None,
            source_message_id: str | None = None,
            reply_to_source_message_id: str | None = None,
            limit: Annotated[int, Field(strict=True, ge=1)] = default_limit,
            context_before: Annotated[int, Field(strict=True, ge=0)] = 2,
            context_after: Annotated[int, Field(strict=True, ge=0)] = 2,
            dense_top_k: Annotated[int, Field(
                strict=True, ge=1, description="Positive integer count of dense candidates before reranking."
            )] = 40,
        ) -> dict[str, object]:
            """将模型字段投影为 SemanticSearchInput，scope 仍由 RuntimeContext 注入。"""

            def _build(runtime_context: RuntimeContext) -> SemanticSearchInput:
                clamped_before, clamped_after = _clamp_context_window(runtime_context, context_before, context_after)
                return SemanticSearchInput(
                    query=query,
                    session_ids=None if session_ids is None else tuple(session_ids),
                    start_timestamp=start_timestamp,
                    end_timestamp=end_timestamp,
                    time_range=time_range,
                    sender_user_ids=None if sender_user_ids is None else tuple(sender_user_ids),
                    message_types=None if message_types is None else tuple(message_types),
                    source_message_id=source_message_id,
                    reply_to_source_message_id=reply_to_source_message_id,
                    limit=limit,
                    context_before=clamped_before,
                    context_after=clamped_after,
                    dense_top_k=dense_top_k,
                )

            return await _execute_sdk_tool(
                context, registry=self.registry, tool_name="semantic_search", build_request=_build
            )

        if trusted_max_results is not None:
            _patch_schema_bound(
                semantic_search, "semantic_search", "limit", maximum=effective_maximum, default=default_limit
            )
        return semantic_search


class GetMessageContextSDKToolAdapter:
    """把 get_message_context 接入现有 Runtime/Trace/Evidence 主链路。"""

    def __init__(self, registry: CapabilityRegistry) -> None:
        self.registry = registry

    def as_sdk_tool(self) -> Any:
        """创建接受 legacy message_id 或当前 Tool Result source_id 的 bounded context tool。"""

        description = (
            "Recover a larger but still bounded same-conversation context around one returned message. "
            "Prefer source_id for a run-local mN-K handle (for example m1-1) from a ToolResult. "
            "Use message_id only for a canonical internal message ID, never for a source handle. "
            "Provide exactly one identity parameter. Call only when the search result's local "
            "context is insufficient, especially when a hit is a question and the user asks about a "
            "reply, later reaction, recommendation, or material that followed. The context_before and "
            "context_after parameters are message counts, not minutes or seconds; a small window cannot "
            "prove that nobody replied. It never crosses the trusted session/time scope and may return "
            "truncated=true."
            " For content_truncated search previews, context_before=0 and context_after=0 recover "
            "the anchor's text page without ordinary neighbors. content_offset is a zero-based character "
            "offset in the original message; use the returned next_content_offset to continue. "
            "content_limit bounds each page, not the whole message. The shared token budget still applies."
            " Set include_replies=true to retrieve explicit direct replies even when they are far outside "
            "the neighbor window; replies take priority within the same total result bound. "
            "With context_before=0 and context_after=0, return only the anchor and its direct replies. "
            "This follows exported reply links, not all possible reactions or recursive reply threads."
        )

        @function_tool(
            name_override="get_message_context",
            description_override=description,
            failure_error_function=None,
            strict_mode=False,
        )
        async def get_message_context(
            context: RunContextWrapper[RuntimeContext],
            source_id: Annotated[str | None, Field(description=(
                "A run-local message source handle in mN-K form, for example m1-1 or m2-3, "
                "copied exactly from a current ToolResult source_id. Prefer this parameter for returned messages. "
                "Provide source_id or message_id, never both."
            ))] = None,
            message_id: Annotated[str | None, Field(description=(
                "Legacy canonical internal message ID, for example qq:1039179741:7670742957499269309. "
                "Do not put a run-local mN-K source handle such as m1-1 here; use source_id for that. "
                "Provide message_id or source_id, never both."
            ))] = None,
            context_before: Annotated[int, Field(strict=True, ge=0, description=(
                "Number of messages before the anchor to include; this is a message count, not a "
                "duration in minutes or seconds. Use 0 when earlier context is unnecessary."
            ))] = 8,
            context_after: Annotated[int, Field(strict=True, ge=0, description=(
                "Number of messages after the anchor to include; this is a message count, not a "
                "duration in minutes or seconds. Increase it when checking later replies or advice; "
                "a small value cannot establish that no reply exists."
            ))] = 8,
            include_replies: Annotated[bool, Field(strict=True, description=(
                "Retrieve explicit direct replies to the anchor in the trusted session/time scope, "
                "regardless of distance. Does not recursively follow replies. Default false."
            ))] = False,
            content_offset: Annotated[int, Field(strict=True, ge=0, description=(
                "Zero-based character offset in the original anchor message. Copy next_content_offset "
                "from the prior projection to continue reading; 0 starts from the beginning."
            ))] = 0,
            content_limit: Annotated[int, Field(strict=True, ge=1, le=MAX_MESSAGE_CONTENT_PAGE_CHARS,
                description="Maximum original characters in this anchor page; defaults to 8000."
            )] = MAX_MESSAGE_CONTENT_PAGE_CHARS,
        ) -> dict[str, object]:
            """恢复由 Search 结果公开的 source handle，兼容旧的 canonical message_id。"""

            def _build(runtime_context: RuntimeContext) -> GetMessageContextInput:
                if message_id is not None and source_id is not None:
                    raise CapabilityContractError("message_id and source_id cannot both be provided")
                resolved_message_id = (
                    runtime_context.resolve_message_source_handle(source_id)
                    if source_id is not None
                    else message_id
                )
                if not isinstance(resolved_message_id, str):
                    raise CapabilityContractError("message_id or source_id is required")
                return GetMessageContextInput(
                    message_id=resolved_message_id,
                    context_before=context_before,
                    context_after=context_after,
                    include_replies=include_replies,
                    content_offset=content_offset,
                    content_limit=content_limit,
                )

            return await _execute_sdk_tool(
                context, registry=self.registry, tool_name="get_message_context", build_request=_build
            )

        return get_message_context


class FindMembersSDKToolAdapter:
    """把 find_members 的候选/歧义结果接入同一 ToolResultRecord。"""

    def __init__(self, registry: CapabilityRegistry) -> None:
        self.registry = registry

    def as_sdk_tool(self, *, trusted_max_results: int | None = None) -> Any:
        """创建 scope-bounded member lookup Function Tool。"""

        effective_maximum, default_limit = _bounded_limit(
            trusted_max_results,
            default_limit=DEFAULT_MEMBER_RESULT_LIMIT,
            max_limit=MAX_MEMBER_RESULT_LIMIT,
        )
        description = (
            "Find candidate members by nickname, group card, username/display name, alias-like "
            "remark, platform user ID, or UIN. Use before filtering retrieval by a person when the "
            "identity is unclear. Return candidates and matching reasons; multiple candidates are "
            "normal, so do not claim a unique person without resolving the ambiguity. Use the "
            "returned candidate's canonical user_id for sender_user_ids; never pass its UIN or display name."
        )
        if trusted_max_results is not None:
            description += f" The current member candidate limit is {effective_maximum}."

        @function_tool(
            name_override="find_members",
            description_override=description,
            failure_error_function=None,
            strict_mode=False,
        )
        async def find_members(
            context: RunContextWrapper[RuntimeContext],
            query: Annotated[str, Field(
                strict=True, min_length=1, description="One non-empty identity query string."
            )],
            session_ids: Annotated[list[str] | None, Field(
                min_length=1, description="Optional non-empty session ID array; omit when unused."
            )] = None,
            limit: Annotated[int, Field(strict=True, ge=1)] = default_limit,
        ) -> dict[str, object]:
            """只将模型身份查询字段转换成 FindMembersInput。"""

            return await _execute_sdk_tool(
                context,
                registry=self.registry,
                tool_name="find_members",
                build_request=lambda _: FindMembersInput(
                    query=query,
                    session_ids=None if session_ids is None else tuple(session_ids),
                    limit=limit,
                ),
            )

        if trusted_max_results is not None:
            _patch_schema_bound(
                find_members, "find_members", "limit", maximum=effective_maximum, default=default_limit
            )
        return find_members


class GetSchemaSDKToolAdapter:
    """把 public Physical SQLite schema inspection 接入同一 Runtime/Evidence 链路。"""

    def __init__(self, registry: CapabilityRegistry) -> None:
        self.registry = registry

    def as_sdk_tool(self) -> Any:
        """创建无模型参数的 schema inspection Function Tool。"""

        description = (
            "Inspect the exposed physical canonical SQLite schema before writing SQL. "
            "Returns public tables, columns, and relationships only; it does not return message rows, "
            "does not change the trusted scope, and does not expose internal ingestion or derived tables. "
            "Call this when the available table or column names are not already known. Accepts no arguments."
        )

        @function_tool(
            name_override="get_schema",
            description_override=description,
            failure_error_function=None,
            strict_mode=True,
        )
        async def get_schema(context: RunContextWrapper[RuntimeContext]) -> dict[str, object]:
            """读取 schema；模型不能通过参数选择未公开的表或列。"""

            return await _execute_sdk_tool(
                context, registry=self.registry, tool_name="get_schema", build_request=lambda _: GetSchemaInput()
            )

        invoke_schema = get_schema.on_invoke_tool

        async def invoke_without_arguments(context: ToolContext[RuntimeContext], arguments: str) -> Any:
            try:
                parsed = json.loads(arguments) if arguments else {}
            except json.JSONDecodeError as exc:
                raise ModelBehaviorError("get_schema accepts no arguments: invalid JSON") from exc
            if parsed != {}:
                raise ModelBehaviorError("get_schema accepts no arguments")
            return await invoke_schema(context, arguments)

        get_schema.on_invoke_tool = invoke_without_arguments
        return get_schema


class ExecuteSQLSDKToolAdapter:
    """把原始 read-only SQL 接入 trusted scope、bounded result 和现有 evidence。"""

    def __init__(self, registry: CapabilityRegistry) -> None:
        self.registry = registry

    def as_sdk_tool(self, *, trusted_max_results: int | None = None) -> Any:
        """创建 provider-facing SQL tool；最终权限仍由 Capability/SQLite adapter enforcement。"""

        validated = _validate_trusted_max_results(trusted_max_results)
        description = (
            "Execute one read-only SQL statement against the exposed canonical SQLite tables for exact "
            "counts, GROUP BY, time-range totals, sender/session aggregation, and other deterministic "
            "structured questions. Call get_schema first when table or column names are uncertain. "
            "The trusted session/time scope is enforced by the tool and cannot be expanded by SQL WHERE. "
            "Do not add a LIMIT just for safety; max_rows is bounded by the tool. Writes, DDL, ATTACH, "
            "PRAGMA, internal tables, and scope escape are rejected. For sender statistics, filter "
            "messages.sender_user_id by canonical users.user_id; a QQ UIN belongs to users.platform_uin "
            "and must be resolved through users rather than compared directly to messages.sender_user_id. "
            "No query rewrite or retrieval fallback is performed. Never use this tool to recount URL/resource retrieval results. If a statement reports an error, do not repeat the same or a near-identical statement; use existing evidence or state the limitation. Respect returned_rows and truncated in the result when citing rows."
        )
        if validated is not None:
            description += f" The current SQL result row limit is {min(validated, MAX_SQL_RESULT_ROWS)}."
        description += f" SQL execution has a {SQL_QUERY_TIMEOUT_SECONDS:g}-second time limit; timeout is an explicit error."

        @function_tool(
            name_override="execute_sql",
            description_override=description,
            failure_error_function=None,
            strict_mode=False,
        )
        async def execute_sql(
            context: RunContextWrapper[RuntimeContext],
            sql: str,
            max_rows: Annotated[int | None, Field(strict=True, ge=1)] = None,
        ) -> dict[str, object]:
            """执行一条模型 SQL；scope 不从 SQL 文本或模型参数读取。"""

            return await _execute_sdk_tool(
                context,
                registry=self.registry,
                tool_name="execute_sql",
                build_request=lambda _: ExecuteSQLInput(sql=sql, max_rows=max_rows),
                invoke_async=True,
            )

        if validated is not None:
            _patch_schema_bound(
                execute_sql, "execute_sql", "max_rows", maximum=min(validated, MAX_SQL_RESULT_ROWS)
            )
        return execute_sql


class GetRecentMessagesSDKToolAdapter:
    """把 get_recent_messages 的 typed temporal browsing 输入接入同一主链路。"""

    def __init__(self, registry: CapabilityRegistry) -> None:
        self.registry = registry

    def as_sdk_tool(self, *, trusted_max_results: int | None = None) -> Any:
        """创建 temporal browsing Function Tool；scope 仍由 RuntimeContext 注入。"""

        effective_maximum, default_limit = _bounded_limit(
            trusted_max_results,
            default_limit=DEFAULT_RECENT_MESSAGES_LIMIT,
            max_limit=MAX_RECENT_MESSAGES_LIMIT,
        )
        description = (
            "Read the most recent messages inside a time range for temporal browsing: use it as the "
            "first call when the candidate set is determined mainly by time and the user asks for an "
            "overview, summary, topic discovery, or what people talked about recently (for example "
            "'最近两天聊了什么', '昨天发生了什么'). For a repository, GitHub-link, Skill, or URL-bearing "
            "resource inventory explicitly requested as a list, even when it says '最近', use lexical_search with keyword 'github.com' as the "
            "first retrieval call instead of prefetching this broad recent window. For a generic learning-material "
            "inventory, use lexical_search for links and semantic_search for non-URL materials; do not use this "
            "tool merely to broaden an inventory after retrieval. For a discussion question about a reply, "
            "recommendation, or material, follow its returned source_id with get_message_context instead of "
            "prefetching a broad recent window. Do NOT guess topics and search "
            "them with lexical_search or semantic_search for this kind of question; read the real "
            "recent window first, then analyze and cite. Calling it without any time argument defaults "
            "to the most recent 2 days anchored at archive_latest (never machine current time). The "
            "tool returns the latest `limit` canonical messages of the resolved window in natural "
            "chronological reading order, plus returned/total counts and truncated. Zero results is a "
            "normal outcome when the window truly has no messages. For time-window overviews, start "
            "with limit=20 to resolve the window and total count. If the remaining messages fit the "
            "evidence budget, continue with the host cursor; otherwise inspect a few disjoint "
            "subwindows across the resolved range with modest limits, reserving room for context. "
            "Decide from the returned count and message sizes, not the duration alone: even one day "
            "can exceed the budget. Distinguish sampling from complete coverage. If has_more is true "
            "and you continue the same window, call this tool with the exact next_cursor returned "
            "by the host; the cursor keeps the original absolute window and session scope, and must not "
            "be edited or combined with a new time range. Do not repeat a cursor already used. The "
            "trusted session/time scope is enforced by the host and cannot be expanded by arguments. "
            "For a question about what one person recently discussed, first use find_members when the "
            "identity is ambiguous, then pass the returned canonical user_id in sender_user_ids; for "
            "a topic-wide recent overview, omit sender_user_ids. Never pass a display name, nickname, "
            "group card, or platform UIN as sender_user_ids. "
            "When the question contains a "
            "precise lexical target such as a URL, repository name, code identifier, error message, "
            "nickname, or exact phrase, use lexical_search instead; for concept paraphrases without "
            "precise wording use semantic_search."
        )

        @function_tool(
            name_override="get_recent_messages",
            description_override=description,
            failure_error_function=None,
            strict_mode=False,
        )
        async def get_recent_messages(
            context: RunContextWrapper[RuntimeContext],
            time_range: Annotated[
                dict[str, object], WithJsonSchema(TypeAdapter(RelativeTimeRange).json_schema())
            ] | None = None,
            start_timestamp: int | None = None,
            end_timestamp: int | None = None,
            session_ids: Annotated[list[str] | None, Field(min_length=1)] = None,
            sender_user_ids: Annotated[list[str] | None, Field(min_length=1)] = None,
            cursor: dict[str, object] | None = None,
            limit: Annotated[int, Field(strict=True, ge=1)] = default_limit,
        ) -> dict[str, object]:
            """只接受 typed 时间窗字段；trusted scope 不从模型参数读取。

            Args:
                time_range: Relative range object anchored to archive_latest, e.g.
                    {"kind":"relative","amount":2,"unit":"day","anchor":"archive_latest"};
                    Host resolves absolute timestamps and records them in Trace.
                start_timestamp: Optional integer inclusive lower bound in milliseconds;
                    cannot be combined with time_range.
                end_timestamp: Optional integer exclusive upper bound in milliseconds;
                    cannot be combined with time_range.
                session_ids: Optional non-empty session ID array; use null when unused.
                sender_user_ids: Optional non-empty canonical user_id array from find_members; use
                    null for a topic-wide query. Never pass a display name, nickname, group card, or UIN.
                cursor: Optional host-issued continuation cursor. When present, pass it back exactly;
                    do not combine it with time_range or edit its scope/position.
                limit: Positive message count no greater than the trusted result bound.
            """

            return await _execute_sdk_tool(
                context,
                registry=self.registry,
                tool_name="get_recent_messages",
                build_request=lambda _: GetRecentMessagesInput(
                    time_range=time_range,
                    start_timestamp=start_timestamp,
                    end_timestamp=end_timestamp,
                    session_ids=None if session_ids is None else tuple(session_ids),
                    sender_user_ids=None if sender_user_ids is None else tuple(sender_user_ids),
                    cursor=cursor,
                    limit=limit,
                ),
            )

        if trusted_max_results is not None:
            _patch_schema_bound(
                get_recent_messages,
                "get_recent_messages",
                "limit",
                maximum=effective_maximum,
                default=default_limit,
            )
        return get_recent_messages
