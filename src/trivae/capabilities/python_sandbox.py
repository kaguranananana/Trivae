from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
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
from trivae.query.evidence.types import MAX_SOURCE_URL_CHARS, extract_urls
from trivae.retrieval.structured import CanonicalReadRepository, RetrievalError, ScopeFilters
from trivae.sandbox.contracts import (
    MAX_SANDBOX_CODE_CHARS,
    MAX_SANDBOX_SLICE_MESSAGES,
    MAX_SANDBOX_VERIFIED_URLS,
    PythonAnalysisResult,
    SandboxError,
)
from trivae.sandbox.runner import DockerSandboxRunner
from trivae.sandbox.slice_export import export_scoped_sqlite_slice

_DOCKER_CLI_EXIT_CODES = frozenset({125, 126, 127})


@dataclass(frozen=True)
class PythonAnalysisInput:
    code: str
    time_range: RelativeTimeRange | Mapping[str, object] | None = None
    start_timestamp: int | None = None
    end_timestamp: int | None = None
    session_ids: tuple[str, ...] | None = None
    max_messages: int | None = None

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


class PythonAnalysisCapability:
    metadata = CapabilityMetadata(
        name="run_python_analysis",
        description=(
            "Run a short Python script inside an isolated, network-disabled, read-only container "
            "against a scoped SQLite slice (/data/messages.sqlite3) for batch extraction, regex cleaning, "
            "deduplication, and quantitative aggregation over large message windows."
        ),
        bounded=True,
        input_fields=("code", "time_range", "start_timestamp", "end_timestamp", "session_ids", "max_messages"),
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

    async def execute_async(self, request: PythonAnalysisInput, scope: ExecutionScope) -> PythonAnalysisResult:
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
                    url_extractor=extract_urls,
                )
            except sqlite3.Error as exc:
                raise SandboxError("SANDBOX_SLICE_ERROR", f"failed to export scoped slice: {exc}") from exc
            output = await self.runner.execute(code=request.code, slice_path=exported.slice_path)

        if output.exit_code != 0:
            detail = (output.stderr or output.stdout).strip()[:1000]
            if output.exit_code in _DOCKER_CLI_EXIT_CODES and "docker" in detail.lower():
                raise SandboxError(
                    "SANDBOX_UNAVAILABLE",
                    f"sandbox container failed to start (exit {output.exit_code}): {detail}",
                )
            raise SandboxError(
                "SANDBOX_SCRIPT_ERROR",
                f"python script exited with code {output.exit_code}" + (f": {detail}" if detail else ""),
            )

        verified_urls = tuple(
            dict.fromkeys(
                url
                for url in extract_urls(output.stdout)
                if url in exported.slice_urls and len(url) <= MAX_SOURCE_URL_CHARS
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
    ) -> ToolEnvelope:
        _ = trace_context
        try:
            result = await self.capability.execute_async(request, scope)
        except CapabilityContractError as exc:
            return ToolEnvelope(
                status="error",
                data=None,
                meta={"truncated": False},
                error=ToolError(code=exc.error_code, message=str(exc)),
            )
        except SandboxError as exc:
            return ToolEnvelope(
                status="error",
                data=None,
                meta={"truncated": False},
                error=ToolError(code=exc.error_code, message=str(exc)),
            )
        except RetrievalError as exc:
            return ToolEnvelope(
                status="error",
                data=None,
                meta={"truncated": False},
                error=ToolError(code="INVALID_QUERY", message=str(exc)),
            )
        return ToolEnvelope(
            status="partial" if result.partial else "ok",
            data=result,
            meta={
                "truncated": result.truncated,
                "runtime": result.runtime,
                "duration_ms": round(result.duration_ms, 1),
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
    registry.register(
        PythonAnalysisTool(
            PythonAnalysisCapability(
                database_path=database_path,
                repository=repository,
                runner=runner,
            )
        )
    )


def is_sandbox_capability_ready(registry: CapabilityRegistry) -> bool:
    tool = registry.get("run_python_analysis")
    capability = getattr(tool, "capability", None)
    runner = getattr(capability, "runner", None)
    if isinstance(runner, DockerSandboxRunner):
        return runner.current_config().enabled
    return False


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
