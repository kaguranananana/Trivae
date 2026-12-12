"""Query Orchestrator：将 QueryRequest 编译为一次统一 Runtime 执行、校验与可选校准。"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Iterable, Literal

from trivae.observability.contracts import FailureInfo
from trivae.query import json_repair
from trivae.query.calibration import AnswerCalibrator, execute_orchestrator_calibration
from trivae.query.contracts import QueryDiagnostic, QueryRequest, QueryResult
from trivae.query.evidence import MAX_CONTENT_BLOCKS, FinalizationErrorInfo, finalize_answer_gracefully
from trivae.query.runtime.contracts import AgentRunRequest, AgentRuntime, RuntimeEvent, RuntimeResult

if TYPE_CHECKING:
    from trivae.observability.collector import TraceCollector


class QueryOrchestrator:
    """拥有 application-level query flow，但不实现 SDK/tool loop。"""

    def __init__(
        self,
        runtime: AgentRuntime,
        *,
        capability_names: Iterable[str] | None = None,
        calibrator: AnswerCalibrator | None = None,
    ) -> None:
        self.runtime = runtime
        self._capability_names = None if capability_names is None else tuple(capability_names)
        self._calibrator = calibrator

    @staticmethod
    def _answer_candidate_observation(output: str | None) -> dict[str, object]:
        """提取不含正文的 candidate 形状指标，供 Trace 定位答案深度层级。"""

        if not isinstance(output, str) or not output.lstrip().startswith("{"):
            return {}
        try:
            decoded = json.loads(output)
        except (TypeError, ValueError):
            repaired = json_repair.repair_unescaped_json_quotes(output)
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
        """校验能力白名单后直接调用统一 Runtime，再执行确定性 Finalization 与可选校准。"""

        if runtime_event_observer is not None and trace is None:
            raise ValueError("runtime_event_observer requires the query TraceCollector")
        if self._capability_names is not None:
            unknown = set(request.available_capabilities) - set(self._capability_names)
            if unknown:
                raise ValueError(f"requested capability is not registered: {sorted(unknown)!r}")

        diagnostics: list[QueryDiagnostic] = []
        runtime_result = await self._run_runtime(request, trace, runtime_event_observer, abort_event)
        return await self._finalize_result(
            request, diagnostics, runtime_result, trace, abort_event=abort_event
        )

    async def _run_runtime(
        self,
        request: QueryRequest,
        trace: TraceCollector | None,
        runtime_event_observer: Callable[[RuntimeEvent], None] | None,
        abort_event: object | None,
    ) -> RuntimeResult:
        runtime_request = request.to_runtime_request(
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

    async def _finalize_result(
        self,
        request: QueryRequest,
        diagnostics: list[QueryDiagnostic],
        runtime_result: RuntimeResult,
        trace: TraceCollector | None,
        *,
        abort_event: object | None = None,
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
                diagnostics=tuple(diagnostics),
                finalization_error=FinalizationErrorInfo(error.code, error.message, error.path),
                finalization_status="failed",
                finalization_diagnostics=finalization.diagnostics,
            )

        if self._calibrator is not None and finalization.artifact is not None:
            finalization, runtime_result, aborted = await execute_orchestrator_calibration(
                self._calibrator,
                request=request,
                draft_finalization=finalization,
                runtime_result=runtime_result,
                trace=trace,
                abort_event=abort_event,
            )
            if aborted:
                return QueryResult(
                    runtime_result=runtime_result,
                    diagnostics=tuple(diagnostics),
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
                        "content_block_newline_counts": tuple(
                            block.text.count("\n") for block in answer_artifact.content_blocks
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
            diagnostics=tuple(diagnostics),
            answer_artifact=answer_artifact,
            finalization_status=finalization_diagnostics.status,
            finalization_diagnostics=finalization_diagnostics,
        )
