"""Query Orchestrator：把 route/plan 编译成一次统一 Runtime 执行。"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from time import perf_counter
from typing import TYPE_CHECKING, Iterable, Literal

from trivae.observability.contracts import FailureInfo
from trivae.query.contracts import QueryContext, QueryDiagnostic, QueryRequest, QueryResult
from trivae.query.evidence import MAX_CONTENT_BLOCKS, FinalizationErrorInfo, finalize_answer_gracefully
from trivae.query.json_repair import repair_unescaped_json_quotes
from trivae.query.planner import Plan, Planner, PlannerResult, render_plan_guidance
from trivae.query.router import RouteDecision, Router
from trivae.query.runtime.contracts import AgentRunRequest, AgentRuntime, RuntimeEvent, RuntimeResult

if TYPE_CHECKING:
    from trivae.observability.collector import TraceCollector


class QueryOrchestrator:
    """拥有 application-level query flow，但不实现 SDK/tool loop。"""

    def __init__(
        self,
        runtime: AgentRuntime,
        router: Router,
        planner: Planner,
        *,
        capability_names: Iterable[str] | None = None,
    ) -> None:
        self.runtime = runtime
        self.router = router
        self.planner = planner
        self._capability_names = None if capability_names is None else tuple(capability_names)

    @staticmethod
    def _answer_candidate_observation(output: str | None) -> dict[str, object]:
        """提取不含正文的 candidate 形状指标，供 Trace 定位答案深度层级。"""

        if not isinstance(output, str) or not output.strip():
            return {}
        try:
            decoded = json.loads(output)
        except (TypeError, ValueError):
            repaired = repair_unescaped_json_quotes(output)
            if repaired is None:
                return {}
            decoded = json.loads(repaired[0])
        if not isinstance(decoded, Mapping) or not isinstance(decoded.get("claims"), list):
            return {}
        claims = decoded["claims"]
        bounded_claims = claims[:MAX_CONTENT_BLOCKS]
        text_lengths = tuple(
            len(item["text"]) if isinstance(item, Mapping) and isinstance(item.get("text"), str) else None
            for item in bounded_claims
        )
        return {"candidate_claim_count": len(claims), "candidate_claim_text_lengths": text_lengths}

    @staticmethod
    async def _run_with_abort(
        runtime: AgentRuntime,
        runtime_request: AgentRunRequest,
        abort_event: object,
    ) -> RuntimeResult:
        """无 Trace 时仍以 stream + abort_event 消费 Runtime，保持取消语义一致。"""

        stream = getattr(runtime, "stream", None)
        if not callable(stream):
            raise ValueError("graceful abort requires a streaming runtime")
        terminal = None
        stream_iterator = stream(runtime_request, abort_event)
        try:
            async for event in stream_iterator:
                if not isinstance(event, RuntimeEvent):
                    raise TypeError("runtime stream must yield RuntimeEvent values")
                if event.type in {"completed", "failed", "aborted"} and event.result is not None:
                    terminal = event.result
        finally:
            close = getattr(stream_iterator, "aclose", None)
            if callable(close):
                await close()
        if terminal is None:
            raise RuntimeError("runtime stream ended without a terminal result")
        return terminal

    async def run(
        self,
        request: QueryRequest,
        *,
        trace: TraceCollector | None = None,
        runtime_event_observer: Callable[[RuntimeEvent], None] | None = None,
        abort_event: object | None = None,
    ) -> QueryResult:
        """路由、可选规划后调用一次同一 Runtime；Planner 失败不阻塞主链路。"""

        if runtime_event_observer is not None and trace is None:
            raise ValueError("runtime_event_observer requires the query TraceCollector")
        if self._capability_names is not None:
            unknown = set(request.available_capabilities) - set(self._capability_names)
            if unknown:
                raise ValueError(f"requested capability is not registered: {sorted(unknown)!r}")

        context = request.to_context()
        diagnostics: list[QueryDiagnostic] = []
        decision = await self._run_router(request, context, diagnostics, trace)
        plan, plan_guidance = await self._run_planner(decision, context, diagnostics, trace)
        runtime_result = await self._run_runtime(
            request, plan_guidance, trace, runtime_event_observer, abort_event
        )
        return self._finalize_result(request, decision, plan, diagnostics, runtime_result, trace)

    async def _run_router(
        self,
        request: QueryRequest,
        context: QueryContext,
        diagnostics: list[QueryDiagnostic],
        trace: TraceCollector | None,
    ) -> RouteDecision:
        forced_route = request.execution_override.forced_route
        router_started = perf_counter()
        if forced_route is not None:
            decision = RouteDecision(
                route=forced_route,
                confidence=1.0,
                source="evaluation_override",
                reason=f"explicit evaluation override: {forced_route}",
            )
            if trace is not None:
                trace.emit(
                    stage="router",
                    operation="router.bypassed",
                    phase="skipped",
                    operation_id="router",
                    parent_operation_id="query",
                    outcome="ok",
                    payload={
                        "execution_override": request.execution_override.to_dict(),
                        "route": forced_route,
                    },
                )
        else:
            if trace is not None:
                trace.emit(
                    stage="router",
                    operation="router.started",
                    phase="started",
                    operation_id="router",
                    parent_operation_id="query",
                    payload={"available_capabilities": request.available_capabilities},
                )
            try:
                decision = await self.router.route(context)
            except Exception as exc:
                if trace is not None:
                    trace.emit(
                        stage="router",
                        operation="router.failed",
                        phase="failed",
                        operation_id="router",
                        parent_operation_id="query",
                        outcome="error",
                        duration_ms=(perf_counter() - router_started) * 1000,
                        payload={"exception_type": type(exc).__name__},
                        failure=FailureInfo(
                            error_code="ROUTER_EXCEPTION",
                            origin_stage="router",
                            observed_stage="router",
                            category="exception",
                            handling="propagated",
                            cause_operation_id="router",
                            diagnostic_reference=type(exc).__name__,
                        ),
                    )
                raise

        if trace is not None:
            decision_payload: dict[str, object] = {
                "route": decision.route,
                "confidence": decision.confidence,
                "source": decision.source,
                "reason": decision.reason,
                "degraded": decision.degraded,
                "degradation_code": decision.degradation_code,
                "usage": None if decision.usage is None else dict(decision.usage),
                "probabilities": None if decision.probabilities is None else dict(decision.probabilities),
                "provider": decision.provider,
                "model": decision.model,
                "provider_error_type": decision.provider_error_type,
                "primary_latency_ms": decision.primary_latency_ms,
                "shadow_latency_ms": None if decision.shadow is None else decision.shadow.latency_ms,
                "execution_override": request.execution_override.to_dict(),
            }
            if decision.provider_transport is not None:
                decision_payload["provider_observation"] = dict(decision.provider_transport)
            trace.emit(
                stage="router",
                operation="router.decision",
                phase="completed",
                operation_id="router",
                parent_operation_id="query",
                outcome="partial" if decision.degraded else "ok",
                duration_ms=None if forced_route is not None else (perf_counter() - router_started) * 1000,
                payload=decision_payload,
            )

        if decision.shadow is not None:
            shadow = decision.shadow
            if shadow.degraded:
                diagnostics.append(
                    QueryDiagnostic(
                        stage="router",
                        code=shadow.degradation_code or "JEV_ROUTER_PROVIDER_ERROR",
                        message="shadow Jev decision was unavailable; primary route was retained",
                    )
                )
            if trace is not None:
                shadow_payload: dict[str, object] = {
                    "provider": shadow.provider or "openrouter",
                    "model": shadow.model,
                    "route": shadow.route,
                    "confidence": shadow.confidence,
                    "probabilities": None if shadow.probabilities is None else dict(shadow.probabilities),
                    "usage": None if shadow.usage is None else dict(shadow.usage),
                    "latency_ms": shadow.latency_ms,
                    "degraded": shadow.degraded,
                    "provider_error_type": shadow.provider_error_type,
                }
                if shadow.degraded:
                    shadow_payload["degradation_code"] = shadow.degradation_code
                trace.emit(
                    stage="router",
                    operation="router.shadow_decision",
                    phase="degraded" if shadow.degraded else "completed",
                    operation_id="router.shadow",
                    parent_operation_id="query",
                    outcome="partial" if shadow.degraded else "ok",
                    duration_ms=shadow.latency_ms,
                    payload=shadow_payload,
                    limitations=("shadow_only", "primary_route_retained"),
                    failure=(
                        FailureInfo(
                            error_code=shadow.degradation_code or "JEV_ROUTER_PROVIDER_ERROR",
                            origin_stage="router",
                            observed_stage="router",
                            category="degradation",
                            handling="shadow_only",
                            cause_operation_id="router.shadow",
                        )
                        if shadow.degraded
                        else None
                    ),
                )

        if decision.degraded:
            diagnostics.append(
                QueryDiagnostic(
                    stage="router",
                    code=decision.degradation_code or "ROUTER_DEGRADED",
                    message="router optional decision provider was not used successfully",
                )
            )
            if trace is not None:
                trace.emit(
                    stage="router",
                    operation="router.degraded",
                    phase="degraded",
                    operation_id="router",
                    parent_operation_id="query",
                    outcome="partial",
                    payload={"degradation_code": decision.degradation_code},
                    limitations=("static_route_retained",),
                    failure=FailureInfo(
                        error_code=decision.degradation_code or "ROUTER_DEGRADED",
                        origin_stage="router",
                        observed_stage="router",
                        category="degradation",
                        handling="static_route_retained",
                        cause_operation_id="router",
                    ),
                )
        return decision

    async def _run_planner(
        self,
        decision: RouteDecision,
        context: QueryContext,
        diagnostics: list[QueryDiagnostic],
        trace: TraceCollector | None,
    ) -> tuple[Plan | None, str | None]:
        if decision.route != "planned_execution":
            return None, None
        planner_started = perf_counter()
        if trace is not None:
            trace.emit(
                stage="planner",
                operation="planner.started",
                phase="started",
                operation_id="planner",
                parent_operation_id="query",
                payload={"route": decision.route, **self._planner_request_payload()},
            )
        try:
            planner_result = await self.planner.plan(context)
        except Exception as exc:
            if trace is not None:
                trace.emit(
                    stage="planner",
                    operation="planner.failed",
                    phase="failed",
                    operation_id="planner",
                    parent_operation_id="query",
                    outcome="error",
                    duration_ms=(perf_counter() - planner_started) * 1000,
                    payload={"exception_type": type(exc).__name__},
                    failure=FailureInfo(
                        error_code="PLANNER_EXCEPTION",
                        origin_stage="planner",
                        observed_stage="planner",
                        category="exception",
                        handling="propagated",
                        cause_operation_id="planner",
                        diagnostic_reference=type(exc).__name__,
                    ),
                )
            raise

        plan = planner_result.plan
        if plan is not None:
            plan_guidance = render_plan_guidance(plan)
            if trace is not None:
                trace.emit(
                    stage="planner",
                    operation="planner.completed",
                    phase="completed",
                    operation_id="planner",
                    parent_operation_id="query",
                    outcome="ok",
                    duration_ms=(perf_counter() - planner_started) * 1000,
                    payload={
                        "version": plan.version,
                        "title": plan.title,
                        "intent": plan.intent,
                        "step_count": len(plan.steps),
                        "criterion_count": len(plan.success_criteria),
                        "success_criteria": plan.success_criteria,
                        "steps": [
                            {
                                "goal": step.goal,
                                "suggested_tools": step.suggested_tools,
                                "evidence_needed": step.evidence_needed,
                            }
                            for step in plan.steps
                        ],
                        **self._planner_observation_payload(planner_result, trace),
                    },
                )
            return plan, plan_guidance

        diagnostics.append(self._planner_diagnostic(planner_result))
        if trace is not None:
            planner_failure = planner_result.failure
            error_code = "PLANNER_EMPTY" if planner_failure is None else f"PLANNER_{planner_failure.code.upper()}"
            trace.emit(
                stage="planner",
                operation="planner.failed",
                phase="failed",
                operation_id="planner",
                parent_operation_id="query",
                outcome="partial",
                duration_ms=(perf_counter() - planner_started) * 1000,
                payload={
                    "error_code": error_code,
                    "failure_category": None if planner_failure is None else planner_failure.code,
                    **self._planner_observation_payload(planner_result, trace),
                    **self._planner_failure_payload(planner_failure),
                },
                limitations=("executed_without_plan",),
                failure=FailureInfo(
                    error_code=error_code,
                    origin_stage="planner",
                    observed_stage="planner",
                    category="planner_failure",
                    handling="executed_without_plan",
                    cause_operation_id="planner",
                    diagnostic_reference=None if planner_failure is None else planner_failure.detail_code,
                ),
            )
            trace.emit(
                stage="planner",
                operation="planner.skipped",
                phase="skipped",
                operation_id="planner",
                parent_operation_id="query",
                outcome="partial",
                payload={"reason": "planner_failure"},
                limitations=("executed_without_plan",),
            )
        return None, None

    async def _run_runtime(
        self,
        request: QueryRequest,
        plan_guidance: str | None,
        trace: TraceCollector | None,
        runtime_event_observer: Callable[[RuntimeEvent], None] | None,
        abort_event: object | None,
    ) -> RuntimeResult:
        runtime_request = request.to_runtime_request(
            plan_guidance,
            trace_context=None if trace is None else trace.operation_context("query"),
        )
        if trace is None and abort_event is None:
            return await self.runtime.run(runtime_request)
        if trace is None:
            return await self._run_with_abort(self.runtime, runtime_request, abort_event)
        from trivae.observability.collector import TraceableAgentRuntime

        runtime = TraceableAgentRuntime(
            self.runtime,
            trace,
            runtime_event_observer=runtime_event_observer,
            abort_event=abort_event,
        )
        return await runtime.run(runtime_request)

    def _finalize_result(
        self,
        request: QueryRequest,
        decision: RouteDecision,
        plan: Plan | None,
        diagnostics: list[QueryDiagnostic],
        runtime_result: RuntimeResult,
        trace: TraceCollector | None,
    ) -> QueryResult:
        if runtime_result.termination != "completed":
            if trace is not None:
                trace.emit(
                    stage="answer",
                    operation="answer.finalization.skipped",
                    phase="skipped",
                    operation_id="answer.finalization",
                    parent_operation_id="query",
                    outcome="aborted" if runtime_result.termination == "aborted" else "error",
                    payload={"termination": runtime_result.termination},
                    limitations=("runtime_not_completed",),
                )
            return QueryResult(
                runtime_result=runtime_result,
                route_decision=decision,
                plan=plan,
                diagnostics=tuple(diagnostics),
            )

        if trace is not None:
            trace.emit(
                stage="evidence",
                operation="evidence.prepare.started",
                phase="started",
                operation_id="evidence.prepare",
                parent_operation_id="query",
                payload={
                    "tool_result_count": len(runtime_result.tool_results),
                    "tool_call_count": len(runtime_result.tool_calls),
                },
            )
            trace.emit(
                stage="citation",
                operation="citation.validation.started",
                phase="started",
                operation_id="citation.validation",
                parent_operation_id="evidence.prepare",
                payload={"run_id": runtime_result.run_id},
            )
            trace.emit(
                stage="answer",
                operation="answer.finalization.started",
                phase="started",
                operation_id="answer.finalization",
                parent_operation_id="query",
                payload={"run_id": runtime_result.run_id},
            )

        finalization = finalize_answer_gracefully(
            runtime_result.final_answer or "",
            run_id=runtime_result.run_id,
            tool_results=runtime_result.tool_results,
            scope=request.scope,
            accepted_run_ids=() if request.request_id is None else (request.request_id,),
        )
        if finalization.error is not None:
            error = finalization.error
            if trace is not None:
                failure = FailureInfo(
                    error_code=error.code,
                    origin_stage="citation",
                    observed_stage="answer",
                    category="validation",
                    handling="returned_to_caller",
                    cause_operation_id="citation.validation",
                    diagnostic_reference=error.path,
                )
                fail_payload = {
                    "finalization_status": "failed",
                    "error_code": error.code,
                    "path": error.path,
                    **finalization.diagnostics.to_dict(),
                }
                trace.emit(
                    stage="citation",
                    operation="citation.validation.failed",
                    phase="failed",
                    operation_id="citation.validation",
                    parent_operation_id="evidence.prepare",
                    outcome="error",
                    payload=fail_payload,
                    failure=failure,
                )
                trace.emit(
                    stage="answer",
                    operation="answer.finalization.failed",
                    phase="failed",
                    operation_id="answer.finalization",
                    parent_operation_id="query",
                    outcome="error",
                    payload=fail_payload,
                    failure=failure,
                )
            return QueryResult(
                runtime_result=runtime_result,
                route_decision=decision,
                plan=plan,
                diagnostics=tuple(diagnostics),
                finalization_error=FinalizationErrorInfo(error.code, error.message, error.path),
                finalization_status="failed",
                finalization_diagnostics=finalization.diagnostics,
            )

        answer_artifact = finalization.artifact
        if answer_artifact is None:
            raise RuntimeError("successful finalization is missing its answer artifact")
        finalization_diagnostics = finalization.diagnostics
        finalization_outcome: Literal["ok", "partial"] = (
            "partial" if finalization_diagnostics.status == "degraded" else "ok"
        )
        if trace is not None:
            selected_sources = [
                locator
                for evidence_item in answer_artifact.evidence_items
                for evidence_source in evidence_item.sources
                if isinstance(
                    (
                        locator := getattr(evidence_source.reference, "internal_message_id", None)
                        or getattr(evidence_source.reference, "locator", None)
                    ),
                    str,
                )
            ]
            trace.emit(
                stage="evidence",
                operation="evidence.prepare.completed",
                phase="completed",
                operation_id="evidence.prepare",
                parent_operation_id="query",
                outcome=finalization_outcome,
                payload={
                    "evidence_count": len(answer_artifact.evidence_items),
                    "selected_source_count": len(selected_sources),
                    "selected_source_ids": selected_sources,
                    "limitations": answer_artifact.limitations,
                    "resolved_time_range": answer_artifact.resolved_time_range,
                    "retrieval_coverage": answer_artifact.retrieval_coverage,
                    "retrieval_windows": [window.to_dict() for window in answer_artifact.retrieval_windows],
                    "finalization_status": finalization_diagnostics.status,
                    "user_answer_preserved": finalization_diagnostics.user_answer_preserved,
                    "dropped_field_count": finalization_diagnostics.dropped_field_count,
                    "dropped_citation_count": finalization_diagnostics.dropped_citation_count,
                    "normalization_count": finalization_diagnostics.normalization_count,
                },
            )
            trace.emit(
                stage="citation",
                operation="citation.validation.completed",
                phase="completed",
                operation_id="citation.validation",
                parent_operation_id="evidence.prepare",
                outcome=finalization_outcome,
                payload={
                    "binding_count": len(answer_artifact.citation_bindings),
                    "unresolved_count": finalization_diagnostics.dropped_citation_count,
                    "validated_citation_count": finalization_diagnostics.validated_citation_count,
                    "finalization_status": finalization_diagnostics.status,
                },
            )
            trace.emit(
                stage="answer",
                operation="answer.finalization.completed",
                phase="completed",
                operation_id="answer.finalization",
                parent_operation_id="query",
                outcome=finalization_outcome,
                payload={
                    "answer_length": len(answer_artifact.answer_text),
                    "answer_text": answer_artifact.answer_text,
                    "answer_shape": {
                        **self._answer_candidate_observation(runtime_result.final_answer),
                        "content_block_count": len(answer_artifact.content_blocks),
                        "content_block_text_lengths": tuple(
                            len(block.text) for block in answer_artifact.content_blocks
                        ),
                    },
                    "limitation_count": len(answer_artifact.limitations),
                    "finalization_status": finalization_diagnostics.status,
                    "user_answer_preserved": finalization_diagnostics.user_answer_preserved,
                    "error_code": finalization_diagnostics.error_code,
                    "error_path": finalization_diagnostics.error_path,
                    "degradation_codes": finalization_diagnostics.degradation_codes,
                    "dropped_field_count": finalization_diagnostics.dropped_field_count,
                    "dropped_field_paths": finalization_diagnostics.dropped_field_paths,
                    "dropped_citation_count": finalization_diagnostics.dropped_citation_count,
                    "normalization_count": finalization_diagnostics.normalization_count,
                    "validated_citation_count": finalization_diagnostics.validated_citation_count,
                    "resolved_time_range": answer_artifact.resolved_time_range,
                    "retrieval_coverage": answer_artifact.retrieval_coverage,
                },
            )
        return QueryResult(
            runtime_result=runtime_result,
            route_decision=decision,
            plan=plan,
            diagnostics=tuple(diagnostics),
            answer_artifact=answer_artifact,
            finalization_status=finalization_diagnostics.status,
            finalization_diagnostics=finalization_diagnostics,
        )

    def _planner_diagnostic(self, result: PlannerResult) -> QueryDiagnostic:
        failure = result.failure
        if failure is None:
            return QueryDiagnostic(stage="planner", code="PLANNER_EMPTY", message="planner returned no plan")
        return QueryDiagnostic(stage="planner", code=f"PLANNER_{failure.code.upper()}", message=failure.message)

    def _planner_request_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {}
        timeout = getattr(self.planner, "completion_timeout_seconds", None)
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
            payload["completion_timeout_seconds"] = timeout
        request = getattr(self.planner, "completion_request", None)
        if isinstance(request, dict) and request:
            payload["completion_request"] = dict(request)
        return payload

    @staticmethod
    def _planner_observation_payload(result: PlannerResult, trace: TraceCollector | None) -> dict[str, object]:
        observation = result.observation
        if observation is None:
            return {}
        payload: dict[str, object] = {
            "provider": observation.provider,
            "model": observation.model,
            "completion_request": dict(observation.request),
            "planner_latency_ms": observation.latency_ms,
            "provider_latency_ms": observation.provider_latency_ms,
            "finish_reason": observation.finish_reason,
            "usage": None if observation.usage is None else dict(observation.usage),
            "response_length": None if observation.response_content is None else len(observation.response_content),
            "parse_stage": observation.parse_stage,
        }
        if observation.provider_transport is not None:
            payload["provider_observation"] = dict(observation.provider_transport)
        if observation.usage is not None:
            for key in ("output_tokens", "completion_tokens"):
                value = observation.usage.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    payload["output_tokens"] = value
                    break
        if trace is not None and trace.profile == "debug":
            payload["prompt"] = observation.prompt
            if observation.response_content is not None:
                payload["response_content"] = observation.response_content
        return payload

    @staticmethod
    def _planner_failure_payload(failure: object) -> dict[str, object]:
        if failure is None:
            return {}
        payload: dict[str, object] = {
            "failure_detail_code": getattr(failure, "detail_code", None),
            "parse_stage": getattr(failure, "parse_stage", None),
        }
        for key in ("diagnostic", "exception_type"):
            val = getattr(failure, key, None)
            if isinstance(val, str) and val:
                payload[key] = val
        return payload
