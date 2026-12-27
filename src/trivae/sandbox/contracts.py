from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

DEFAULT_SANDBOX_IMAGE = "python:3.12-slim"
DEFAULT_SANDBOX_DOCKER_BIN = "docker"
DEFAULT_SANDBOX_TIMEOUT_SECONDS = 10.0
MAX_SANDBOX_TIMEOUT_SECONDS = 60.0
DEFAULT_SANDBOX_MEMORY_MB = 256
MIN_SANDBOX_MEMORY_MB = 64
MAX_SANDBOX_MEMORY_MB = 2048
DEFAULT_SANDBOX_CPUS = 0.5
MAX_SANDBOX_CPUS = 4.0
DEFAULT_SANDBOX_PIDS_LIMIT = 32
MIN_SANDBOX_PIDS_LIMIT = 8
MAX_SANDBOX_PIDS_LIMIT = 256
DEFAULT_SANDBOX_MAX_CONCURRENT = 2
MAX_SANDBOX_MAX_CONCURRENT = 16
DEFAULT_SANDBOX_WARM_POOL_SIZE = 0
MAX_SANDBOX_WARM_POOL_SIZE = 8
DEFAULT_SANDBOX_WARM_IDLE_SECONDS = 600.0
MAX_SANDBOX_WARM_IDLE_SECONDS = 3600.0
DEFAULT_SANDBOX_MAX_SLICE_MESSAGES = 50_000
MAX_SANDBOX_SLICE_MESSAGES = 50_000
MAX_SANDBOX_CODE_CHARS = 16_000
MAX_SANDBOX_STDOUT_CHARS = 24_000
MAX_SANDBOX_STDERR_CHARS = 2_000
MAX_SANDBOX_SUMMARY_STDOUT_CHARS = 1_000
MAX_SANDBOX_VERIFIED_URLS = 100
MAX_SANDBOX_TEXT_CONTAINS_TERMS = 16
MAX_SANDBOX_TEXT_CONTAINS_TERM_CHARS = 128

SandboxExecutionMode = Literal["ephemeral", "cold_start", "warm_pool", "session_reuse"]


def normalize_sandbox_text_contains(raw: object) -> tuple[str, ...] | None:
    if raw is None:
        return None
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise ValueError("text_contains must be a non-empty list of strings")
    if not raw:
        raise ValueError("text_contains must be a non-empty list of strings")
    if len(raw) > MAX_SANDBOX_TEXT_CONTAINS_TERMS:
        raise ValueError(f"text_contains must not exceed {MAX_SANDBOX_TEXT_CONTAINS_TERMS} terms")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("text_contains items must be non-empty strings")
        if "\x00" in item:
            raise ValueError("text_contains items must not contain NUL bytes")
        cleaned = item.strip().casefold()
        if len(cleaned) > MAX_SANDBOX_TEXT_CONTAINS_TERM_CHARS:
            raise ValueError(
                f"text_contains items must not exceed {MAX_SANDBOX_TEXT_CONTAINS_TERM_CHARS} characters"
            )
        if cleaned not in seen:
            seen.add(cleaned)
            normalized.append(cleaned)
    return tuple(normalized)


def has_non_ascii_cased_terms(terms: tuple[str, ...]) -> bool:
    return any(
        ord(ch) > 127 and (ch.lower() != ch or ch.upper() != ch or ch.casefold() != ch)
        for term in terms
        for ch in term
    )

_RUNTIME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_IMAGE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./:@-]{0,255}$")
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off", ""})


class SandboxError(RuntimeError):
    def __init__(self, error_code: str, message: str) -> None:
        self.error_code = error_code
        super().__init__(message)


def _parse_bool_env(name: str, raw: str | None) -> bool:
    if raw is None:
        return False
    lowered = raw.strip().lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    raise SandboxError("SANDBOX_CONFIG_ERROR", f"{name} must be a boolean value")


def _parse_int_env(name: str, raw: str | None, default: int) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise SandboxError("SANDBOX_CONFIG_ERROR", f"{name} must be an integer") from exc


def _parse_float_env(name: str, raw: str | None, default: float) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise SandboxError("SANDBOX_CONFIG_ERROR", f"{name} must be a number") from exc


@dataclass(frozen=True)
class SandboxConfig:
    enabled: bool = False
    image: str = DEFAULT_SANDBOX_IMAGE
    runtime: str | None = None
    docker_bin: str = DEFAULT_SANDBOX_DOCKER_BIN
    timeout_seconds: float = DEFAULT_SANDBOX_TIMEOUT_SECONDS
    memory_mb: int = DEFAULT_SANDBOX_MEMORY_MB
    cpus: float = DEFAULT_SANDBOX_CPUS
    pids_limit: int = DEFAULT_SANDBOX_PIDS_LIMIT
    max_slice_messages: int = DEFAULT_SANDBOX_MAX_SLICE_MESSAGES
    max_concurrent: int = DEFAULT_SANDBOX_MAX_CONCURRENT
    warm_pool_size: int = DEFAULT_SANDBOX_WARM_POOL_SIZE
    warm_idle_seconds: float = DEFAULT_SANDBOX_WARM_IDLE_SECONDS

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise SandboxError("SANDBOX_CONFIG_ERROR", "sandbox enabled must be a boolean")
        if not isinstance(self.image, str) or not _IMAGE_NAME_RE.match(self.image.strip()):
            raise SandboxError("SANDBOX_CONFIG_ERROR", "sandbox image name is invalid")
        object.__setattr__(self, "image", self.image.strip())
        if self.runtime is not None:
            cleaned_runtime = self.runtime.strip()
            if not cleaned_runtime:
                object.__setattr__(self, "runtime", None)
            elif not _RUNTIME_NAME_RE.match(cleaned_runtime):
                raise SandboxError("SANDBOX_CONFIG_ERROR", "sandbox runtime name is invalid")
            else:
                object.__setattr__(self, "runtime", cleaned_runtime)
        if not isinstance(self.docker_bin, str) or not self.docker_bin.strip():
            raise SandboxError("SANDBOX_CONFIG_ERROR", "sandbox docker_bin must be a non-empty string")
        object.__setattr__(self, "docker_bin", self.docker_bin.strip())
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(self.timeout_seconds)
            or self.timeout_seconds <= 0
            or self.timeout_seconds > MAX_SANDBOX_TIMEOUT_SECONDS
        ):
            raise SandboxError(
                "SANDBOX_CONFIG_ERROR",
                f"sandbox timeout_seconds must be in (0, {MAX_SANDBOX_TIMEOUT_SECONDS}]",
            )
        object.__setattr__(self, "timeout_seconds", float(self.timeout_seconds))
        if (
            isinstance(self.memory_mb, bool)
            or not isinstance(self.memory_mb, int)
            or not (MIN_SANDBOX_MEMORY_MB <= self.memory_mb <= MAX_SANDBOX_MEMORY_MB)
        ):
            raise SandboxError(
                "SANDBOX_CONFIG_ERROR",
                f"sandbox memory_mb must be in [{MIN_SANDBOX_MEMORY_MB}, {MAX_SANDBOX_MEMORY_MB}]",
            )
        if (
            isinstance(self.cpus, bool)
            or not isinstance(self.cpus, (int, float))
            or not math.isfinite(self.cpus)
            or self.cpus <= 0
            or self.cpus > MAX_SANDBOX_CPUS
        ):
            raise SandboxError("SANDBOX_CONFIG_ERROR", f"sandbox cpus must be in (0, {MAX_SANDBOX_CPUS}]")
        object.__setattr__(self, "cpus", float(self.cpus))
        if (
            isinstance(self.pids_limit, bool)
            or not isinstance(self.pids_limit, int)
            or not (MIN_SANDBOX_PIDS_LIMIT <= self.pids_limit <= MAX_SANDBOX_PIDS_LIMIT)
        ):
            raise SandboxError(
                "SANDBOX_CONFIG_ERROR",
                f"sandbox pids_limit must be in [{MIN_SANDBOX_PIDS_LIMIT}, {MAX_SANDBOX_PIDS_LIMIT}]",
            )
        if (
            isinstance(self.max_slice_messages, bool)
            or not isinstance(self.max_slice_messages, int)
            or not (1 <= self.max_slice_messages <= MAX_SANDBOX_SLICE_MESSAGES)
        ):
            raise SandboxError(
                "SANDBOX_CONFIG_ERROR",
                f"sandbox max_slice_messages must be in [1, {MAX_SANDBOX_SLICE_MESSAGES}]",
            )
        if (
            isinstance(self.max_concurrent, bool)
            or not isinstance(self.max_concurrent, int)
            or not (1 <= self.max_concurrent <= MAX_SANDBOX_MAX_CONCURRENT)
        ):
            raise SandboxError(
                "SANDBOX_CONFIG_ERROR",
                f"sandbox max_concurrent must be in [1, {MAX_SANDBOX_MAX_CONCURRENT}]",
            )
        if (
            isinstance(self.warm_pool_size, bool)
            or not isinstance(self.warm_pool_size, int)
            or not (0 <= self.warm_pool_size <= MAX_SANDBOX_WARM_POOL_SIZE)
        ):
            raise SandboxError(
                "SANDBOX_CONFIG_ERROR",
                f"sandbox warm_pool_size must be in [0, {MAX_SANDBOX_WARM_POOL_SIZE}]",
            )
        if (
            isinstance(self.warm_idle_seconds, bool)
            or not isinstance(self.warm_idle_seconds, (int, float))
            or not math.isfinite(self.warm_idle_seconds)
            or self.warm_idle_seconds <= 0
            or self.warm_idle_seconds > MAX_SANDBOX_WARM_IDLE_SECONDS
        ):
            raise SandboxError(
                "SANDBOX_CONFIG_ERROR",
                f"sandbox warm_idle_seconds must be in (0, {MAX_SANDBOX_WARM_IDLE_SECONDS}]",
            )
        object.__setattr__(self, "warm_idle_seconds", float(self.warm_idle_seconds))

    @property
    def runtime_label(self) -> str:
        return f"docker:{self.runtime}" if self.runtime else "docker"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> SandboxConfig:
        source = os.environ if env is None else env
        return cls(
            enabled=_parse_bool_env("TRIVAE_SANDBOX_ENABLED", source.get("TRIVAE_SANDBOX_ENABLED")),
            image=(source.get("TRIVAE_SANDBOX_IMAGE") or DEFAULT_SANDBOX_IMAGE).strip(),
            runtime=source.get("TRIVAE_SANDBOX_RUNTIME"),
            docker_bin=(source.get("TRIVAE_SANDBOX_DOCKER_BIN") or DEFAULT_SANDBOX_DOCKER_BIN).strip(),
            timeout_seconds=_parse_float_env(
                "TRIVAE_SANDBOX_TIMEOUT_SECONDS",
                source.get("TRIVAE_SANDBOX_TIMEOUT_SECONDS"),
                DEFAULT_SANDBOX_TIMEOUT_SECONDS,
            ),
            memory_mb=_parse_int_env(
                "TRIVAE_SANDBOX_MEMORY_MB",
                source.get("TRIVAE_SANDBOX_MEMORY_MB"),
                DEFAULT_SANDBOX_MEMORY_MB,
            ),
            cpus=_parse_float_env(
                "TRIVAE_SANDBOX_CPUS",
                source.get("TRIVAE_SANDBOX_CPUS"),
                DEFAULT_SANDBOX_CPUS,
            ),
            pids_limit=_parse_int_env(
                "TRIVAE_SANDBOX_PIDS_LIMIT",
                source.get("TRIVAE_SANDBOX_PIDS_LIMIT"),
                DEFAULT_SANDBOX_PIDS_LIMIT,
            ),
            max_slice_messages=_parse_int_env(
                "TRIVAE_SANDBOX_MAX_SLICE_MESSAGES",
                source.get("TRIVAE_SANDBOX_MAX_SLICE_MESSAGES"),
                DEFAULT_SANDBOX_MAX_SLICE_MESSAGES,
            ),
            max_concurrent=_parse_int_env(
                "TRIVAE_SANDBOX_MAX_CONCURRENT",
                source.get("TRIVAE_SANDBOX_MAX_CONCURRENT"),
                DEFAULT_SANDBOX_MAX_CONCURRENT,
            ),
            warm_pool_size=_parse_int_env(
                "TRIVAE_SANDBOX_WARM_POOL_SIZE",
                source.get("TRIVAE_SANDBOX_WARM_POOL_SIZE"),
                DEFAULT_SANDBOX_WARM_POOL_SIZE,
            ),
            warm_idle_seconds=_parse_float_env(
                "TRIVAE_SANDBOX_WARM_IDLE_SECONDS",
                source.get("TRIVAE_SANDBOX_WARM_IDLE_SECONDS"),
                DEFAULT_SANDBOX_WARM_IDLE_SECONDS,
            ),
        )


@dataclass(frozen=True)
class SandboxExecutionOutput:
    stdout: str
    stderr: str
    exit_code: int
    stdout_truncated: bool
    stderr_truncated: bool
    duration_ms: float
    runtime: str
    execution_mode: SandboxExecutionMode = "ephemeral"


@dataclass(frozen=True)
class PythonAnalysisResult:
    stdout: str
    stderr: str
    exit_code: int
    stdout_truncated: bool
    duration_ms: float
    runtime: str
    exported_messages: int
    total_matching_messages: int
    exported_forwarded_messages: int
    total_matching_forwarded_messages: int
    slice_truncated: bool
    scope_filters: Mapping[str, object]
    resolved_time_range: Mapping[str, object] | None = None
    verified_urls: tuple[str, ...] = ()
    slice_limit: int = DEFAULT_SANDBOX_MAX_SLICE_MESSAGES
    exported_start_beijing: str | None = None
    exported_end_beijing: str | None = None
    slice_export_ms: float = 0.0
    slice_cache_hit: bool = False
    execution_mode: SandboxExecutionMode = "ephemeral"
    session_reused: bool = False
    text_contains: tuple[str, ...] | None = None

    @property
    def partial(self) -> bool:
        return self.slice_truncated or self.stdout_truncated

    @property
    def truncated(self) -> bool:
        return self.slice_truncated or self.stdout_truncated

    def structured_summary(self) -> dict[str, object]:
        summary: dict[str, object] = {
            "stdout_excerpt": self.stdout[:MAX_SANDBOX_SUMMARY_STDOUT_CHARS],
            "stdout_truncated": self.stdout_truncated,
            "exit_code": self.exit_code,
            "duration_ms": round(self.duration_ms, 1),
            "runtime": self.runtime,
            "execution_mode": self.execution_mode,
            "session_reused": self.session_reused,
            "exported_messages": self.exported_messages,
            "total_matching_messages": self.total_matching_messages,
            "exported_forwarded_messages": self.exported_forwarded_messages,
            "total_matching_forwarded_messages": self.total_matching_forwarded_messages,
            "slice_limit": self.slice_limit,
            "slice_truncated": self.slice_truncated,
            "slice_cache_hit": self.slice_cache_hit,
        }
        if self.exported_start_beijing is not None and self.exported_end_beijing is not None:
            summary["exported_time_span_beijing"] = [self.exported_start_beijing, self.exported_end_beijing]
        if self.text_contains:
            summary["text_contains"] = list(self.text_contains)
        return summary

    def query_snapshot(self) -> dict[str, object]:
        snapshot: dict[str, object] = {
            "runtime": self.runtime,
            "execution_mode": self.execution_mode,
            "session_reused": self.session_reused,
            "exported_messages": self.exported_messages,
            "total_matching_messages": self.total_matching_messages,
            "exported_forwarded_messages": self.exported_forwarded_messages,
            "total_matching_forwarded_messages": self.total_matching_forwarded_messages,
            "slice_limit": self.slice_limit,
            "slice_truncated": self.slice_truncated,
            "slice_cache_hit": self.slice_cache_hit,
            "scope": dict(self.scope_filters),
        }
        if self.exported_start_beijing is not None and self.exported_end_beijing is not None:
            snapshot["exported_time_span_beijing"] = [self.exported_start_beijing, self.exported_end_beijing]
        if self.resolved_time_range is not None:
            snapshot["resolved_time_range"] = dict(self.resolved_time_range)
        if self.verified_urls:
            snapshot["page_urls"] = list(self.verified_urls)
        if self.text_contains:
            snapshot["text_contains"] = list(self.text_contains)
        return snapshot

    def to_dict(self) -> dict[str, object]:
        entry: dict[str, object] = {
            "stdout": self.stdout,
            "stdout_truncated": self.stdout_truncated,
            "exit_code": self.exit_code,
            "duration_ms": round(self.duration_ms, 1),
            "runtime": self.runtime,
            "execution_mode": self.execution_mode,
            "session_reused": self.session_reused,
            "exported_messages": self.exported_messages,
            "total_matching_messages": self.total_matching_messages,
            "exported_forwarded_messages": self.exported_forwarded_messages,
            "total_matching_forwarded_messages": self.total_matching_forwarded_messages,
            "slice_limit": self.slice_limit,
            "slice_truncated": self.slice_truncated,
        }
        if self.exported_start_beijing is not None and self.exported_end_beijing is not None:
            entry["exported_time_span_beijing"] = [self.exported_start_beijing, self.exported_end_beijing]
        if self.text_contains:
            entry["text_contains"] = list(self.text_contains)
        if self.stderr:
            entry["stderr"] = self.stderr
        return {
            "strategy": "python_sandbox",
            "analysis": [entry],
            "scope": dict(self.scope_filters),
            "resolved_time_range": None if self.resolved_time_range is None else dict(self.resolved_time_range),
        }
