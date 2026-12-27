from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from time import perf_counter
from typing import Any

from trivae.capabilities.contracts import (
    CapabilityContractError,
    CapabilityMetadata,
    CapabilityScopeError,
    ExecutionScope,
    RelativeTimeRange,
    ToolEnvelope,
    ToolError,
    _is_strict_int,
    _normalize_non_empty_strings,
    _require_positive_int,
)
from trivae.capabilities.registry import CapabilityRegistry
from trivae.capabilities.scope import (
    absolute_time_range,
    effective_end,
    effective_sessions,
    effective_start,
    resolve_relative_time_range,
)
from trivae.observability.contracts import FailureInfo
from trivae.query.evidence.types import MAX_SOURCE_URL_CHARS, extract_urls
from trivae.query.evidence.web_evidence import url_match_keys
from trivae.retrieval.structured import CanonicalReadRepository, RetrievalError, ScopeFilters
from trivae.sandbox.contracts import (
    MAX_SANDBOX_CODE_CHARS,
    MAX_SANDBOX_SLICE_MESSAGES,
    MAX_SANDBOX_VERIFIED_URLS,
    PythonAnalysisResult,
    SandboxError,
    normalize_sandbox_text_contains,
)
from trivae.sandbox.runner import DockerSandboxRunner
from trivae.sandbox.session import RunSandboxSession
from trivae.sandbox.slice_cache import SandboxSliceCache
from trivae.sandbox.slice_export import export_scoped_sqlite_slice

_DOCKER_CLI_EXIT_CODES = frozenset({125, 126, 127})
_OOM_EXIT_CODE = 137


@dataclass(frozen=True)
class PythonAnalysisInput:
    code: str
    time_range: RelativeTimeRange | Mapping[str, object] | None = None
    start_timestamp: int | None = None
    end_timestamp: int | None = None
    session_ids: tuple[str, ...] | None = None
    max_messages: int | None = None
    text_contains: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or not self.code.strip():
            raise CapabilityContractError("run_python_analysis code must be a non-empty string")
        if "\x00" in self.code:
            raise CapabilityContractError("run_python_analysis code must not contain NUL bytes")
        if len(self.code) > MAX_SANDBOX_CODE_CHARS:
            raise CapabilityContractError(f"run_python_analysis code must not exceed {MAX_SANDBOX_CODE_CHARS} characters")
        if self.time_range is not None and (self.start_timestamp is not None or self.end_timestamp is not None):
            raise CapabilityContractError("time_range cannot be combined with explicit start_timestamp or end_timestamp")
        if self.time_range is not None:
            object.__setattr__(self, "time_range", RelativeTimeRange.from_value(self.time_range))
        if self.start_timestamp is not None and not _is_strict_int(self.start_timestamp):
            raise CapabilityContractError("start_timestamp must be an integer")
        if self.end_timestamp is not None and not _is_strict_int(self.end_timestamp):
            raise CapabilityContractError("end_timestamp must be an integer")
        if (
            self.start_timestamp is not None
            and self.end_timestamp is not None
            and self.start_timestamp >= self.end_timestamp
        ):
            raise CapabilityContractError("start_timestamp must be less than end_timestamp")
        object.__setattr__(self, "session_ids", _normalize_non_empty_strings("session_ids", self.session_ids))
        if self.max_messages is not None:
            _require_positive_int(self.max_messages, "max_messages must be a positive integer")
            if self.max_messages > MAX_SANDBOX_SLICE_MESSAGES:
                raise CapabilityContractError(f"max_messages must not exceed {MAX_SANDBOX_SLICE_MESSAGES}")
        try:
            object.__setattr__(self, "text_contains", normalize_sandbox_text_contains(self.text_contains))
        except ValueError as exc:
            raise CapabilityContractError(str(exc)) from exc


def _extract_all_urls(text: str) -> tuple[str, ...]:
    return extract_urls(text, maximum=None)


def _tail_excerpt(text: str, limit: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    tail = cleaned[-limit:]
    nl = tail.find("\n")
    if 0 <= nl <= limit // 3:
        tail = tail[nl + 1 :]
    return "…" + tail


class PythonAnalysisCapability:
    metadata = CapabilityMetadata(
        name="run_python_analysis",
        description=(
            "Run a short Python script inside an isolated, network-disabled, read-only container "
            "against a scoped SQLite slice (/data/messages.sqlite3) for batch extraction, regex cleaning, "
            "deduplication, and quantitative aggregation over large message windows."
        ),
        bounded=True,
        input_fields=(
            "code", "time_range", "start_timestamp", "end_timestamp", "session_ids", "max_messages", "text_contains",
        ),
    )

    def __init__(
        self,
        database_path: Path,
        repository: CanonicalReadRepository,
        runner: DockerSandboxRunner | None = None,
    ) -> None:
        self.database_path = database_path
        self.repository = repository
        self.runner = runner or DockerSandboxRunner()

    def _resolve_scope(
        self,
        request: PythonAnalysisInput,
        scope: ExecutionScope,
    ) -> tuple[ScopeFilters, dict[str, object] | None]:
        sessions = effective_sessions(request, scope)
        if request.time_range is None:
            start = effective_start(request, scope)
            end = effective_end(request, scope)
            explicit = request.start_timestamp is not None or request.end_timestamp is not None
            window = absolute_time_range(start, end) if explicit else None
        else:
            anchor_scope = ScopeFilters(
                session_ids=sessions,
                start_timestamp=scope.start_timestamp,
                end_timestamp=scope.end_timestamp,
            )
            resolved = resolve_relative_time_range(
                request,
                scope,
                latest_timestamp=self.repository.latest_message_timestamp(anchor_scope),
            )
            if resolved is None:
                raise CapabilityContractError("relative time range did not resolve")
            start, end, window = resolved.start_timestamp, resolved.end_timestamp, resolved.to_dict()
        if start is not None and end is not None and start >= end:
            raise CapabilityScopeError("requested time range is empty or outside trusted scope")
        return ScopeFilters(session_ids=sessions, start_timestamp=start, end_timestamp=end), window

    async def execute_async(
        self,
        request: PythonAnalysisInput,
        scope: ExecutionScope,
        *,
        slice_cache: SandboxSliceCache | None = None,
        sandbox_session: RunSandboxSession | None = None,
    ) -> PythonAnalysisResult:
        if not isinstance(request, PythonAnalysisInput):
            raise CapabilityContractError("run_python_analysis received an invalid request type")
        config = self.runner.current_config()
        if not config.enabled:
            raise SandboxError("SANDBOX_DISABLED", "python sandbox is disabled (set TRIVAE_SANDBOX_ENABLED=true)")

        filters, resolved_window = await asyncio.to_thread(self._resolve_scope, request, scope)
        effective_max = (
            config.max_slice_messages
            if request.max_messages is None
            else min(request.max_messages, config.max_slice_messages)
        )

        async def _run_code(path: Path) -> Any:
            if sandbox_session is not None:
                return await self.runner.execute_in_session(sandbox_session, code=request.code, slice_path=path)
            return await self.runner.execute(code=request.code, slice_path=path)

        slice_cache_hit = False
        if slice_cache is not None:
            try:
                exported, slice_cache_hit = await slice_cache.get_or_export(
                    self.database_path,
                    filters,
                    max_messages=effective_max,
                    text_contains=request.text_contains,
                    url_extractor=_extract_all_urls,
                )
            except sqlite3.Error as exc:
                raise SandboxError("SANDBOX_SLICE_ERROR", f"failed to export scoped slice: {exc}") from exc
            output = await _run_code(exported.slice_path)
        else:
            with tempfile.TemporaryDirectory(prefix="trivae-sbx-data-") as data_dir:
                os.chmod(data_dir, 0o711)
                slice_path = Path(data_dir) / "messages.sqlite3"
                try:
                    exported = await asyncio.to_thread(
                        export_scoped_sqlite_slice,
                        self.database_path,
                        slice_path,
                        filters,
                        max_messages=effective_max,
                        text_contains=request.text_contains,
                        url_extractor=_extract_all_urls,
                    )
                except sqlite3.Error as exc:
                    raise SandboxError("SANDBOX_SLICE_ERROR", f"failed to export scoped slice: {exc}") from exc
                output = await _run_code(exported.slice_path)

        if output.exit_code != 0:
            raw_detail = (output.stderr or output.stdout).strip()
            detail = _tail_excerpt(raw_detail, 1000)
            if output.exit_code in _DOCKER_CLI_EXIT_CODES and "docker" in raw_detail.lower():
                raise SandboxError(
                    "SANDBOX_UNAVAILABLE",
                    f"sandbox container failed to start (exit {output.exit_code}): {detail}",
                )
            if output.exit_code == _OOM_EXIT_CODE and "traceback (most recent call last)" not in raw_detail.lower():
                raise SandboxError(
                    "SANDBOX_OOM",
                    f"python sandbox exceeded its memory limit ({config.memory_mb}MB, exit 137); "
                    "aggregate in SQL or stream rows instead of loading all messages into memory",
                )
            raise SandboxError(
                "SANDBOX_SCRIPT_ERROR",
                f"python script exited with code {output.exit_code}" + (f": {detail}" if detail else ""),
            )

        slice_url_keys = {key for raw in exported.slice_urls for key in url_match_keys(raw)}
        verified_urls = tuple(
            dict.fromkeys(
                url
                for url in extract_urls(output.stdout, maximum=None)
                if len(url) <= MAX_SOURCE_URL_CHARS and any(key in slice_url_keys for key in url_match_keys(url))
            )
        )[:MAX_SANDBOX_VERIFIED_URLS]

        return PythonAnalysisResult(
            stdout=output.stdout,
            stderr=output.stderr,
            exit_code=output.exit_code,
            stdout_truncated=output.stdout_truncated,
            duration_ms=output.duration_ms,
            runtime=output.runtime,
            exported_messages=exported.exported_messages,
            total_matching_messages=exported.total_matching_messages,
            exported_forwarded_messages=exported.exported_forwarded_messages,
            total_matching_forwarded_messages=exported.total_matching_forwarded_messages,
            slice_truncated=exported.slice_truncated,
            scope_filters=filters.scope_dict(),
            resolved_time_range=resolved_window,
            verified_urls=verified_urls,
            slice_limit=effective_max,
            exported_start_beijing=exported.exported_start_beijing,
            exported_end_beijing=exported.exported_end_beijing,
            slice_export_ms=0.0 if slice_cache_hit else exported.export_duration_ms,
            slice_cache_hit=slice_cache_hit,
            execution_mode=output.execution_mode,
            session_reused=output.execution_mode == "session_reuse",
            text_contains=request.text_contains,
        )


def _trace_request_summary(request: Any) -> dict[str, object]:
    if not isinstance(request, PythonAnalysisInput):
        return {"invalid_request_type": type(request).__name__}
    tr = request.time_range
    time_range_payload = tr.to_dict() if isinstance(tr, RelativeTimeRange) else (dict(tr) if tr is not None else None)
    return {
        "code_chars": len(request.code),
        "time_range": time_range_payload,
        "start_timestamp": request.start_timestamp,
        "end_timestamp": request.end_timestamp,
        "session_ids": None if request.session_ids is None else list(request.session_ids),
        "max_messages": request.max_messages,
        "text_contains": None if request.text_contains is None else list(request.text_contains),
    }


def _emit_trace(trace_context: object | None, **kwargs: Any) -> None:
    if trace_context is None:
        return
    emit = getattr(trace_context, "emit", None)
    if not callable(emit):
        return
    emit(
        operation_id=getattr(trace_context, "operation_id", "run_python_analysis"),
        parent_operation_id=getattr(trace_context, "parent_operation_id", None),
        **kwargs,
    )


class PythonAnalysisTool:
    name = "run_python_analysis"

    def __init__(self, capability: PythonAnalysisCapability) -> None:
        self.capability = capability

    def invoke(self, request: Any, scope: ExecutionScope) -> ToolEnvelope:
        return asyncio.run(self.invoke_async(request, scope))

    async def invoke_async(
        self,
        request: Any,
        scope: ExecutionScope,
        *,
        trace_context: object | None = None,
        slice_cache: SandboxSliceCache | None = None,
        sandbox_session: RunSandboxSession | None = None,
    ) -> ToolEnvelope:
        started = perf_counter()
        _emit_trace(
            trace_context,
            stage="tool",
            operation="tool.call.started",
            phase="started",
            payload={"tool_name": self.name, "request": _trace_request_summary(request)},
        )
        error_code: str | None = None
        error_message: str | None = None
        failure_category = "sandbox"
        try:
            result = await self.capability.execute_async(
                request, scope, slice_cache=slice_cache, sandbox_session=sandbox_session
            )
        except CapabilityContractError as exc:
            error_code, error_message, failure_category = exc.error_code, str(exc), "contract"
        except SandboxError as exc:
            error_code, error_message, failure_category = exc.error_code, str(exc), "sandbox"
        except RetrievalError as exc:
            error_code, error_message, failure_category = "INVALID_QUERY", str(exc), "sandbox"
        except Exception as exc:
            elapsed_ms = (perf_counter() - started) * 1000.0
            op_id = getattr(trace_context, "operation_id", None) if trace_context is not None else None
            _emit_trace(
                trace_context,
                stage="tool",
                operation="tool.call.failed",
                phase="failed",
                outcome="error",
                duration_ms=elapsed_ms,
                payload={
                    "tool_name": self.name,
                    "error_code": "TOOL_EXCEPTION",
                    "error_message": _tail_excerpt(f"{type(exc).__name__}: {exc}", 500),
                },
                failure=FailureInfo(
                    error_code="TOOL_EXCEPTION",
                    origin_stage="tool",
                    observed_stage="tool",
                    category="sandbox",
                    handling="propagated",
                    cause_operation_id=op_id if isinstance(op_id, str) and op_id.strip() else None,
                ),
            )
            raise

        elapsed_ms = (perf_counter() - started) * 1000.0
        if error_code is not None:
            assert error_message is not None
            op_id = getattr(trace_context, "operation_id", None) if trace_context is not None else None
            _emit_trace(
                trace_context,
                stage="tool",
                operation="tool.call.failed",
                phase="failed",
                outcome="error",
                duration_ms=elapsed_ms,
                payload={
                    "tool_name": self.name,
                    "error_code": error_code,
                    "error_message": _tail_excerpt(error_message, 500),
                },
                failure=FailureInfo(
                    error_code=error_code,
                    origin_stage="tool",
                    observed_stage="tool",
                    category=failure_category,
                    handling="returned_to_agent",
                    cause_operation_id=op_id if isinstance(op_id, str) and op_id.strip() else None,
                ),
            )
            return ToolEnvelope(
                status="error",
                data=None,
                meta={"truncated": False},
                error=ToolError(code=error_code, message=error_message),
            )

        status: str = "partial" if result.partial else "ok"
        _emit_trace(
            trace_context,
            stage="tool",
            operation="tool.call.completed",
            phase="completed",
            outcome="partial" if result.partial else "ok",
            duration_ms=elapsed_ms,
            payload={
                "tool_name": self.name,
                "status": status,
                "error_code": None,
                "runtime": result.runtime,
                "execution_mode": result.execution_mode,
                "session_reused": result.session_reused,
                "container_exec_ms": round(result.duration_ms, 1),
                "slice_export_ms": round(result.slice_export_ms, 1),
                "slice_cache_hit": result.slice_cache_hit,
                "exported_messages": result.exported_messages,
                "total_matching_messages": result.total_matching_messages,
                "slice_limit": result.slice_limit,
                "slice_truncated": result.slice_truncated,
                "stdout_truncated": result.stdout_truncated,
                "verified_url_count": len(result.verified_urls),
                "exit_code": result.exit_code,
            },
        )
        return ToolEnvelope(
            status="partial" if result.partial else "ok",
            data=result,
            meta={
                "truncated": result.truncated,
                "runtime": result.runtime,
                "execution_mode": result.execution_mode,
                "session_reused": result.session_reused,
                "duration_ms": round(result.duration_ms, 1),
                "slice_export_ms": round(result.slice_export_ms, 1),
                "slice_cache_hit": result.slice_cache_hit,
            },
            error=None,
        )


def register_sandbox_tool(
    registry: CapabilityRegistry,
    database_path: Path,
    repository: CanonicalReadRepository,
    *,
    runner: DockerSandboxRunner | None = None,
) -> None:
    registry.register(PythonAnalysisTool(PythonAnalysisCapability(database_path, repository, runner=runner)))


def _sandbox_runner(registry: CapabilityRegistry) -> DockerSandboxRunner | None:
    tool = registry.get("run_python_analysis")
    runner = getattr(getattr(tool, "capability", None), "runner", None)
    return runner if isinstance(runner, DockerSandboxRunner) else None


def is_sandbox_capability_ready(registry: CapabilityRegistry) -> bool:
    runner = _sandbox_runner(registry)
    return runner.current_config().enabled if runner is not None else False


def warmup_sandbox_tool(registry: CapabilityRegistry) -> None:
    runner = _sandbox_runner(registry)
    if runner is not None:
        runner.start_warmup()


async def aclose_sandbox_tool(registry: CapabilityRegistry) -> None:
    runner = _sandbox_runner(registry)
    if runner is not None:
        await runner.aclose()


def with_sandbox_capability(request: Any, registry: CapabilityRegistry) -> Any:
    if not getattr(request, "sandbox_enabled", False):
        return request
    if not is_sandbox_capability_ready(registry):
        return request
    if "execute_sql" not in request.available_capabilities:
        return request
    if "run_python_analysis" in request.available_capabilities:
        return request
    if registry.get("run_python_analysis") is None:
        return request
    return replace(request, available_capabilities=(*request.available_capabilities, "run_python_analysis"))
