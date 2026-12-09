"""证据驱动的独立答案核验与认知校准执行器、取消控制与编排接入辅助。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from time import perf_counter
from typing import TYPE_CHECKING, Literal, Protocol, TypeVar

from trivae.observability.contracts import FailureInfo
from trivae.query.calibration_evidence import (
    build_calibration_evidence_pack,
    build_calibration_prompt,
    build_empty_output_recovery_prompt,
)
from trivae.query.calibration_patch import (
    apply_calibration_patch,
    build_static_risk_flags,
)
from trivae.query.completion import (
    CompletionCallback,
    CompletionProviderError,
    CompletionResult,
    invoke_completion,
)
from trivae.query.contracts import QueryRequest
from trivae.query.evidence import (
    FinalizationResult,
    ToolResultRecord,
    finalize_answer_gracefully,
)
from trivae.query.runtime.contracts import RuntimeErrorInfo, RuntimeResult
from trivae.query.runtime.usage import aggregate_usage

if TYPE_CHECKING:
    from trivae.observability.collector import TraceCollector

_DEFAULT_CALIBRATION_TIMEOUT_SECONDS = 25.0
CalibrationStatus = Literal["applied", "retained_draft", "skipped", "failed", "aborted"]
_T = TypeVar("_T")

__all__ = [
    "AnswerCalibrator", "CalibrationAborted", "CalibrationOutcome", "EvidenceAnswerCalibrator",
    "apply_calibration_to_runtime_result", "await_with_abort_and_timeout", "build_calibration_evidence_pack",
    "build_calibration_prompt", "build_empty_output_recovery_prompt", "execute_orchestrator_calibration",
    "extract_provider_error_details", "merge_calibration_usage", "recover_empty_final_output",
]


class CalibrationAborted(Exception):
    """校准或空白恢复等待期间收到用户取消信号。"""


def _abort_is_set(abort_event: object | None) -> bool:
    if abort_event is None:
        return False
    is_set = getattr(abort_event, "is_set", None)
    if not callable(is_set):
        raise TypeError("abort_event must provide is_set() and wait()")
    return bool(is_set())


async def await_with_abort_and_timeout(
    coro: Awaitable[_T],
    *,
    timeout: float,
    abort_event: object | None = None,
) -> _T:
    """在支持超时与外部 abort_event 即时取消的前提下等待异步调用。"""
    if _abort_is_set(abort_event):
        close = getattr(coro, "close", None)
        if callable(close):
            close()
        raise CalibrationAborted("cancelled before execution")
    if abort_event is None:
        return await asyncio.wait_for(coro, timeout=timeout)
    wait_fn = getattr(abort_event, "wait", None)
    if not callable(wait_fn):
        raise TypeError("abort_event must provide is_set() and wait()")
    work_task: asyncio.Task[_T] = asyncio.ensure_future(coro)
    abort_task: asyncio.Task[object] = asyncio.ensure_future(wait_fn())
    try:
        done, _ = await asyncio.wait({work_task, abort_task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if abort_task in done or _abort_is_set(abort_event):
            raise CalibrationAborted("cancelled during execution")
        if work_task in done:
            return work_task.result()
        raise asyncio.TimeoutError()
    finally:
        # 外层 task.cancel()（如 Web 断连）、abort 或超时退出时，必须同步取消并回收仍在运行的 Provider 任务。
        pending = [task for task in (work_task, abort_task) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.shield(asyncio.gather(*pending, return_exceptions=True))


@dataclass(frozen=True)
class CalibrationOutcome:
    """一次证据核验校准的可观测结果，供 Orchestrator 记录 Trace 与合并用量。"""

    status: CalibrationStatus
    finalization: FinalizationResult
    reason: str
    latency_ms: float = 0.0
    provider: str | None = None
    model: str | None = None
    usage: Mapping[str, int | float] | None = None
    finish_reason: str | None = None
    draft_claim_count: int = 0
    calibrated_claim_count: int | None = None
    evidence_messages_included: int = 0
    evidence_structured_included: int = 0
    calibrated_raw_output: str | None = None
    stops_inference: bool = False
    provider_error_code: str | None = None
    provider_transport: Mapping[str, object] | None = None


def extract_provider_error_details(exc: BaseException) -> tuple[str | None, Mapping[str, object] | None]:
    """从脱敏 Provider 异常中提取准确错误码与传输观测，不把 401/403 误标成额度耗尽。"""
    code = getattr(exc, "code", None)
    obs = getattr(exc, "completion_observation", None)
    transport = None if obs is None else getattr(obs, "transport", None)
    safe_transport = dict(transport) if isinstance(transport, Mapping) else None
    if not isinstance(code, str) or not code:
        if safe_transport is not None:
            raw_code = safe_transport.get("error_code") or safe_transport.get("error_type")
            status_code = safe_transport.get("status_code")
            if isinstance(raw_code, str) and raw_code:
                code = raw_code.upper()
            elif isinstance(status_code, int) and not isinstance(status_code, bool):
                code = f"PROVIDER_HTTP_{status_code}"
    return (code if isinstance(code, str) and code else None), safe_transport


class AnswerCalibrator(Protocol):
    """Provider-neutral 答案核验校准器接口。"""

    async def calibrate(
        self,
        *,
        request: QueryRequest,
        draft_finalization: FinalizationResult,
        run_id: str | None,
        tool_results: tuple[ToolResultRecord, ...],
        abort_event: object | None = None,
    ) -> CalibrationOutcome:
        """基于本轮真实工具证据核验并校准初版回答。"""


class EvidenceAnswerCalibrator:
    """以独立上下文证据包执行 Surgical JSON Patch 核验校准，兼容全量响应，失败安全保底初版。"""

    def __init__(
        self,
        completion: CompletionCallback | None = None,
        *,
        timeout_seconds: float = _DEFAULT_CALIBRATION_TIMEOUT_SECONDS,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("calibration timeout_seconds must be positive")
        self._completion = completion
        self._timeout_seconds = timeout_seconds

    async def calibrate(
        self,
        *,
        request: QueryRequest,
        draft_finalization: FinalizationResult,
        run_id: str | None,
        tool_results: tuple[ToolResultRecord, ...],
        abort_event: object | None = None,
    ) -> CalibrationOutcome:
        draft_artifact = draft_finalization.artifact
        if self._completion is None:
            return CalibrationOutcome("skipped", draft_finalization, "calibrator_unconfigured")
        if draft_artifact is None or not tool_results or not draft_artifact.evidence_items:
            return CalibrationOutcome("skipped", draft_finalization, "no_tool_backed_claims")
        draft_claim_count = len(draft_artifact.content_blocks)
        if _abort_is_set(abort_event):
            return CalibrationOutcome("aborted", draft_finalization, "aborted_before_calibration", draft_claim_count=draft_claim_count)

        evidence_pack, draft_payload, msg_count, struct_count, cited_complete = build_calibration_evidence_pack(
            draft_artifact, tool_results, prior_context=request.prior_context
        )
        if msg_count == 0 and struct_count == 0:
            return CalibrationOutcome("skipped", draft_finalization, "empty_evidence_pack", draft_claim_count=draft_claim_count)
        if not cited_complete:
            return CalibrationOutcome(
                "skipped", draft_finalization, "cited_evidence_exceeds_budget",
                draft_claim_count=draft_claim_count,
                evidence_messages_included=msg_count,
                evidence_structured_included=struct_count,
            )
        risk_flags = build_static_risk_flags(draft_payload, tool_results)
        prompt = build_calibration_prompt(request, evidence_pack, draft_payload, risk_flags=risk_flags)
        started = perf_counter()

        def _fallback(
            status: CalibrationStatus,
            reason: str,
            *,
            latency_ms: float,
            provider: str | None = None,
            model: str | None = None,
            usage: Mapping[str, int | float] | None = None,
            finish_reason: str | None = None,
            stops_inference: bool = False,
            provider_error_code: str | None = None,
            provider_transport: Mapping[str, object] | None = None,
        ) -> CalibrationOutcome:
            return CalibrationOutcome(
                status, draft_finalization, reason, latency_ms=latency_ms, provider=provider, model=model,
                usage=usage, finish_reason=finish_reason, draft_claim_count=draft_claim_count,
                evidence_messages_included=msg_count, evidence_structured_included=struct_count,
                stops_inference=stops_inference, provider_error_code=provider_error_code,
                provider_transport=provider_transport,
            )

        try:
            completion_result: CompletionResult = await await_with_abort_and_timeout(
                invoke_completion(self._completion, prompt),
                timeout=self._timeout_seconds,
                abort_event=abort_event,
            )
        except CalibrationAborted:
            return _fallback("aborted", "aborted_during_calibration", latency_ms=(perf_counter() - started) * 1000)
        except asyncio.TimeoutError:
            return _fallback("failed", "calibration_timeout", latency_ms=(perf_counter() - started) * 1000)
        except Exception as exc:
            # 即使遇到 401/403/429 Provider 停止错误，也保留已通过严格校验的初版，并如实记录脱敏错误码与传输观测。
            stops = isinstance(exc, CompletionProviderError) and exc.stops_inference
            obs_err = exc.completion_observation if isinstance(exc, CompletionProviderError) else None
            err_code, transport = extract_provider_error_details(exc)
            return _fallback(
                "failed", f"provider_error:{err_code or type(exc).__name__}", latency_ms=(perf_counter() - started) * 1000,
                provider=None if obs_err is None else obs_err.provider,
                model=None if obs_err is None else obs_err.model,
                usage=None if obs_err is None else obs_err.usage,
                stops_inference=stops,
                provider_error_code=err_code,
                provider_transport=transport,
            )

        latency_ms = (perf_counter() - started) * 1000
        obs = completion_result.observation
        provider, model = (None, None) if obs is None else (obs.provider, obs.model)
        usage, finish_reason = (None, None) if obs is None else (obs.usage, obs.finish_reason)
        raw = completion_result.content
        if finish_reason == "length" or not isinstance(raw, str) or not raw.strip():
            return _fallback(
                "retained_draft", "provider_length" if finish_reason == "length" else "empty_response",
                latency_ms=latency_ms, provider=provider, model=model, usage=usage, finish_reason=finish_reason,
            )

        patch_kind, candidate_json, _ = apply_calibration_patch(raw, draft_payload)
        if patch_kind == "unchanged":
            return CalibrationOutcome(
                "applied", draft_finalization, "calibrated_unchanged",
                latency_ms=latency_ms, provider=provider, model=model, usage=usage, finish_reason=finish_reason,
                draft_claim_count=draft_claim_count, calibrated_claim_count=draft_claim_count,
                evidence_messages_included=msg_count, evidence_structured_included=struct_count,
            )
        if patch_kind == "invalid" or candidate_json is None:
            return _fallback(
                "retained_draft", "invalid_calibration_patch",
                latency_ms=latency_ms, provider=provider, model=model, usage=usage, finish_reason=finish_reason,
            )

        calibrated = finalize_answer_gracefully(
            candidate_json, run_id=run_id, tool_results=tool_results, scope=request.scope,
            accepted_run_ids=() if request.request_id is None else (request.request_id,),
        )
        degraded_vs_valid = draft_finalization.diagnostics.status == "valid" and calibrated.diagnostics.status != "valid"
        if calibrated.error is not None or calibrated.artifact is None or not calibrated.artifact.evidence_items or degraded_vs_valid:
            reason = (
                f"finalization_error:{calibrated.error.code}" if calibrated.error is not None
                else "calibration_degraded_vs_valid_draft" if degraded_vs_valid else "missing_evidence_items"
            )
            return _fallback(
                "retained_draft", reason, latency_ms=latency_ms, provider=provider,
                model=model, usage=usage, finish_reason=finish_reason,
            )

        return CalibrationOutcome(
            "applied", calibrated, "calibrated_patch" if patch_kind == "patched" else "calibrated",
            latency_ms=latency_ms, provider=provider, model=model, usage=usage, finish_reason=finish_reason,
            draft_claim_count=draft_claim_count, calibrated_claim_count=len(calibrated.artifact.content_blocks),
            evidence_messages_included=msg_count, evidence_structured_included=struct_count,
            calibrated_raw_output=candidate_json,
        )


def merge_calibration_usage(
    base_usage: Mapping[str, int | float] | None,
    calibration_usage: Mapping[str, int | float] | None,
) -> dict[str, int | float] | None:
    """将校准阶段真实 Token 用量合并进 Runtime 总用量，保持未知字段安全语义。"""
    if calibration_usage is None:
        return None if base_usage is None else dict(base_usage)
    if base_usage is None:
        return dict(calibration_usage)
    return aggregate_usage([base_usage, calibration_usage])


def apply_calibration_to_runtime_result(runtime_result: RuntimeResult, outcome: CalibrationOutcome) -> RuntimeResult:
    """仅当校准实际调用过模型时更新 RuntimeResult 的 usage 与 final_answer。"""
    if outcome.usage is None and outcome.status != "applied":
        return runtime_result
    merged_usage = merge_calibration_usage(runtime_result.usage, outcome.usage)
    if outcome.status == "applied" and outcome.calibrated_raw_output is not None:
        return replace(runtime_result, usage=merged_usage, final_answer=outcome.calibrated_raw_output)
    return replace(runtime_result, usage=merged_usage)


async def recover_empty_final_output(
    *,
    query: str,
    prior_context: tuple[object, ...],
    tool_results: tuple[ToolResultRecord, ...],
    complete_fn: Callable[[str], Awaitable[CompletionResult]],
    usage: dict[str, int | float] | None,
    abort_event: object | None,
    timeout: float = _DEFAULT_CALIBRATION_TIMEOUT_SECONDS,
    transport_observer: Callable[[Mapping[str, object]], None] | None = None,
) -> tuple[str | None, dict[str, int | float] | None]:
    """当 Provider 在无工具终态返回纯空白文本时，执行一次性可取消的确定性合成恢复。"""
    prompt = build_empty_output_recovery_prompt(query, prior_context, tool_results)
    try:
        recovered = await await_with_abort_and_timeout(complete_fn(prompt), timeout=timeout, abort_event=abort_event)
    except CalibrationAborted:
        raise
    except CompletionProviderError as exc:
        _, transport = extract_provider_error_details(exc)
        if transport is not None and transport_observer is not None:
            transport_observer(transport)
        # 保留 Provider 显式 HTTP/授权/额度错误根因，不将其吞成 INVALID_FINAL_OUTPUT。
        raise
    except Exception:
        return None, usage
    if recovered.observation is not None:
        if recovered.observation.transport is not None and transport_observer is not None:
            transport_observer(recovered.observation.transport)
        if recovered.observation.usage is not None:
            usage = aggregate_usage([usage, recovered.observation.usage] if usage is not None else [recovered.observation.usage])
    if isinstance(recovered.content, str) and recovered.content.strip():
        return recovered.content, usage
    return None, usage


async def execute_orchestrator_calibration(
    calibrator: AnswerCalibrator,
    *,
    request: QueryRequest,
    draft_finalization: FinalizationResult,
    runtime_result: RuntimeResult,
    trace: TraceCollector | None,
    abort_event: object | None,
) -> tuple[FinalizationResult, RuntimeResult, bool]:
    """执行 Orchestrator 校准步骤并记录标准化 Trace；返回 (finalization, runtime_result, aborted)。"""
    assert draft_finalization.artifact is not None
    if trace is not None:
        trace.emit(
            stage="answer",
            operation="answer.calibration.started",
            phase="started",
            operation_id="answer.calibration",
            parent_operation_id="answer.finalization",
            payload={"draft_claim_count": len(draft_finalization.artifact.content_blocks)},
        )
    outcome = await calibrator.calibrate(
        request=request,
        draft_finalization=draft_finalization,
        run_id=runtime_result.run_id,
        tool_results=runtime_result.tool_results,
        abort_event=abort_event,
    )
    if outcome.status == "aborted":
        if trace is not None:
            trace.emit(
                stage="answer",
                operation="answer.calibration.aborted",
                phase="aborted",
                operation_id="answer.calibration",
                parent_operation_id="answer.finalization",
                outcome="aborted",
                duration_ms=outcome.latency_ms,
                payload={"status": "aborted", "reason": outcome.reason},
            )
            trace.emit(
                stage="answer",
                operation="answer.finalization.skipped",
                phase="skipped",
                operation_id="answer.finalization",
                parent_operation_id="query",
                outcome="aborted",
                payload={"termination": "aborted"},
                limitations=("calibration_aborted",),
            )
        aborted_runtime = replace(
            runtime_result,
            final_answer=None,
            termination="aborted",
            error=RuntimeErrorInfo(
                code="RUN_ABORTED",
                message="agent run was cancelled",
                category="cancellation",
                diagnostic_type="abort_event",
            ),
        )
        return draft_finalization, aborted_runtime, True

    updated_runtime = apply_calibration_to_runtime_result(runtime_result, outcome)
    if trace is not None:
        cal_phase: Literal["completed", "skipped", "failed"] = (
            "skipped" if outcome.status == "skipped" else "failed" if outcome.status == "failed" else "completed"
        )
        cal_outcome: Literal["ok", "partial", "error"] = "ok" if outcome.status in {"applied", "skipped"} else "partial"
        cal_failure = (
            FailureInfo(
                error_code=outcome.provider_error_code or "CALIBRATION_FAILED",
                origin_stage="answer",
                observed_stage="answer",
                category="provider" if (outcome.stops_inference or outcome.provider_error_code) else "degradation",
                handling="draft_retained",
                cause_operation_id="answer.calibration",
                diagnostic_reference=outcome.reason,
            )
            if outcome.status == "failed"
            else None
        )
        cal_payload: dict[str, object] = {
            "status": outcome.status,
            "reason": outcome.reason,
            "stops_inference": outcome.stops_inference,
            "provider_error_code": outcome.provider_error_code,
            "provider": outcome.provider,
            "model": outcome.model,
            "finish_reason": outcome.finish_reason,
            "usage": None if outcome.usage is None else dict(outcome.usage),
            "draft_claim_count": outcome.draft_claim_count,
            "calibrated_claim_count": outcome.calibrated_claim_count,
            "evidence_messages_included": outcome.evidence_messages_included,
            "evidence_structured_included": outcome.evidence_structured_included,
        }
        if outcome.provider_transport is not None:
            cal_payload["provider_observation"] = dict(outcome.provider_transport)
        trace.emit(
            stage="answer",
            operation=f"answer.calibration.{cal_phase}",
            phase=cal_phase,
            operation_id="answer.calibration",
            parent_operation_id="answer.finalization",
            outcome=cal_outcome,
            duration_ms=outcome.latency_ms,
            payload=cal_payload,
            failure=cal_failure,
        )
    return outcome.finalization, updated_runtime, False
