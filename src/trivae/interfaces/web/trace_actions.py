from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from trivae.bootstrap.application import TrivaeApplication
from trivae.observability.sqlite import TraceStoreError
from trivae.observability.text import TraceTextLogError


class TraceRevealError(Exception):
    def __init__(self, error_code: str, message: str) -> None:
        self.error_code = error_code
        self.message = message
        super().__init__(message)


def resolve_trace_log_path(application: TrivaeApplication, trace_id: str) -> Path:
    if not isinstance(trace_id, str) or not trace_id.strip():
        raise TraceRevealError("TRACE_ID_INVALID", "trace_id must be a non-empty string")
    normalized = trace_id.strip()
    try:
        application.read_trace(normalized)
    except TraceStoreError as exc:
        raise TraceRevealError("TRACE_NOT_FOUND", f"trace is unavailable: {exc}") from exc

    writer = application._trace_log_writer
    try:
        path = writer.log_path(normalized)
    except TraceTextLogError as exc:
        raise TraceRevealError("TRACE_ID_INVALID", str(exc)) from exc
    if not path.exists():
        try:
            path = application.export_trace_log(normalized)
        except (TraceStoreError, TraceTextLogError) as exc:
            raise TraceRevealError("TRACE_FILE_NOT_FOUND", f"trace log is unavailable: {exc}") from exc
    resolved = path.resolve()
    if resolved.parent != writer.directory.resolve():
        raise TraceRevealError("TRACE_PATH_OUTSIDE_ALLOWED_DIRECTORY", "trace path is outside the allowed directory")
    return resolved


def reveal_trace_in_finder(application: TrivaeApplication, trace_id: str) -> dict[str, object]:
    path = resolve_trace_log_path(application, trace_id)
    if sys.platform != "darwin":
        raise TraceRevealError("REVEAL_UNSUPPORTED_PLATFORM", "reveal is only supported on macOS")
    try:
        subprocess.run(
            ["open", "-R", str(path)],
            check=True,
            timeout=10,
            shell=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise TraceRevealError("REVEAL_FAILED", f"finder reveal failed: {exc}") from exc
    return {"status": "revealed", "trace_id": trace_id.strip(), "path": str(path)}


def trace_log_path_payload(application: TrivaeApplication, trace_id: str) -> dict[str, object]:
    path = resolve_trace_log_path(application, trace_id)
    return {"trace_id": trace_id.strip(), "path": str(path)}
