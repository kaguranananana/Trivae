from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import tempfile
import uuid
import weakref
from pathlib import Path
from time import perf_counter
from typing import Literal

from trivae.sandbox.contracts import (
    MAX_SANDBOX_STDERR_CHARS,
    MAX_SANDBOX_STDOUT_CHARS,
    SandboxConfig,
    SandboxError,
    SandboxExecutionOutput,
)
from trivae.sandbox.session import RunSandboxSession, SandboxSlot, WarmSandboxPool

_RAW_STDOUT_BYTES_CAP = 131_072
_RAW_STDERR_BYTES_CAP = 16_384
_CLEANUP_TIMEOUT_SECONDS = 5.0


async def _read_bounded(
    stream: asyncio.StreamReader | None,
    max_bytes: int,
    *,
    keep_tail: bool = False,
) -> tuple[bytes, bool]:
    if stream is None:
        return b"", False
    if keep_tail:
        buf = bytearray()
        truncated = False
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_bytes:
                del buf[: len(buf) - max_bytes]
                truncated = True
        return bytes(buf), truncated
    chunks: list[bytes] = []
    collected = 0
    truncated = False
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        if collected < max_bytes:
            remaining = max_bytes - collected
            if len(chunk) <= remaining:
                chunks.append(chunk)
                collected += len(chunk)
            else:
                chunks.append(chunk[:remaining])
                collected += remaining
                truncated = True
        else:
            truncated = True
    return b"".join(chunks), truncated


def _decode_bounded(
    raw: bytes,
    *,
    raw_truncated: bool,
    max_chars: int,
    keep_tail: bool = False,
) -> tuple[str, bool]:
    text = raw.decode("utf-8", errors="replace")
    if keep_tail:
        if len(text) > max_chars:
            cut = text[-max_chars:]
            nl = cut.find("\n")
            if 0 <= nl <= max_chars // 2:
                cut = cut[nl + 1 :]
            return cut, True
        if raw_truncated:
            nl = text.find("\n")
            if 0 <= nl <= len(text) // 2:
                text = text[nl + 1 :]
            return text, True
        return text, False
    if len(text) > max_chars:
        cut = text[:max_chars]
        nl = cut.rfind("\n")
        if nl >= max_chars // 2:
            cut = cut[:nl]
        return cut, True
    if raw_truncated:
        nl = text.rfind("\n")
        if nl >= len(text) // 2:
            text = text[:nl]
        return text, True
    return text, False


def _terminate_process_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None and proc.pid is not None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError):
            proc.kill()


class DockerSandboxRunner:
    def __init__(self, config: SandboxConfig | None = None) -> None:
        self._explicit_config = config
        self._semaphores: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]] = (
            weakref.WeakKeyDictionary()
        )
        self._pools: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, WarmSandboxPool] = (
            weakref.WeakKeyDictionary()
        )
        self._all_pools: set[WarmSandboxPool] = set()

    def _semaphore_for_current_loop(self, max_concurrent: int) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        cached = self._semaphores.get(loop)
        if cached is not None and cached[0] == max_concurrent:
            return cached[1]
        sem = asyncio.Semaphore(max_concurrent)
        self._semaphores[loop] = (max_concurrent, sem)
        return sem

    def _pool_for_current_loop(self) -> WarmSandboxPool:
        loop = asyncio.get_running_loop()
        pool = self._pools.get(loop)
        if pool is None:
            pool = WarmSandboxPool(self, loop=loop)
            self._pools[loop] = pool
            self._all_pools.add(pool)
        return pool

    def start_warmup(self) -> None:
        config = self.current_config()
        if not config.enabled or config.warm_pool_size <= 0:
            return
        self._pool_for_current_loop().schedule_refill(config)

    async def _acquire_slot(self, config: SandboxConfig) -> tuple[SandboxSlot, Literal["warm_pool", "cold_start"]]:
        return await self._pool_for_current_loop().acquire(config)

    async def aclose(self) -> None:
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        pools = list(self._all_pools)
        self._all_pools.clear()
        self._pools.clear()
        for pool in pools:
            if current_loop is not None and pool.loop is current_loop and not current_loop.is_closed():
                await pool.aclose()
            else:
                await pool.aclose_cross_loop()

    def current_config(self) -> SandboxConfig:
        return self._explicit_config if self._explicit_config is not None else SandboxConfig.from_env()

    @staticmethod
    def _base_docker_flags(*, container_name: str, config: SandboxConfig, interactive: bool = False) -> list[str]:
        cmd = [config.docker_bin, "run"]
        if interactive:
            cmd.append("-i")
        cmd.extend(["--rm", "--name", container_name])
        if config.runtime:
            cmd.extend(["--runtime", config.runtime])
        cmd.extend(
            [
                "--network",
                "none",
                "--read-only",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,size=64m",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges:true",
                "--user",
                "65534:65534",
                "--cpus",
                str(config.cpus),
                "--memory",
                f"{config.memory_mb}m",
                "--memory-swap",
                f"{config.memory_mb}m",
                "--pids-limit",
                str(config.pids_limit),
                "--workdir",
                "/tmp",
                "-e",
                "HOME=/tmp",
                "-e",
                "PYTHONDONTWRITEBYTECODE=1",
                "-e",
                "PYTHONUNBUFFERED=1",
                "-e",
                "TRIVAE_DB_PATH=/data/messages.sqlite3",
            ]
        )
        return cmd

    def build_command(
        self,
        *,
        container_name: str,
        slice_path: Path,
        script_path: Path,
        config: SandboxConfig,
    ) -> list[str]:
        return [
            *self._base_docker_flags(container_name=container_name, config=config, interactive=False),
            "-v",
            f"{slice_path}:/data/messages.sqlite3:ro",
            "-v",
            f"{script_path}:/sandbox/script.py:ro",
            config.image,
            "python3",
            "-I",
            "/sandbox/script.py",
        ]

    def build_worker_command(
        self,
        *,
        container_name: str,
        data_dir: Path,
        worker_path: Path,
        config: SandboxConfig,
    ) -> list[str]:
        return [
            *self._base_docker_flags(container_name=container_name, config=config, interactive=True),
            "-v",
            f"{data_dir}:/data:ro",
            "-v",
            f"{worker_path}:/sandbox/worker.py:ro",
            config.image,
            "python3",
            "-I",
            "-u",
            "/sandbox/worker.py",
        ]

    async def _force_remove_container(self, docker_bin: str, container_name: str) -> None:
        try:
            killer = await asyncio.create_subprocess_exec(
                docker_bin,
                "rm",
                "-f",
                container_name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=_CLEANUP_TIMEOUT_SECONDS)
        except Exception as exc:
            logging.getLogger(__name__).warning("sandbox container cleanup failed for %s: %s", container_name, exc)
            return

    async def _cleanup_after_abort(
        self,
        proc: asyncio.subprocess.Process,
        docker_bin: str,
        container_name: str,
    ) -> None:
        _terminate_process_group(proc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except Exception as exc:
            logging.getLogger(__name__).warning("sandbox process wait failed for %s: %s", container_name, exc)
        await self._force_remove_container(docker_bin, container_name)

    async def execute(self, *, code: str, slice_path: Path) -> SandboxExecutionOutput:
        config = self.current_config()
        if not config.enabled:
            raise SandboxError("SANDBOX_DISABLED", "python sandbox is disabled (set TRIVAE_SANDBOX_ENABLED=true)")

        semaphore = self._semaphore_for_current_loop(config.max_concurrent)
        async with semaphore:
            return await self._execute_locked(code=code, slice_path=slice_path, config=config)

    async def execute_in_session(
        self,
        session: RunSandboxSession,
        *,
        code: str,
        slice_path: Path,
    ) -> SandboxExecutionOutput:
        config = self.current_config()
        if not config.enabled:
            raise SandboxError("SANDBOX_DISABLED", "python sandbox is disabled (set TRIVAE_SANDBOX_ENABLED=true)")

        semaphore = self._semaphore_for_current_loop(config.max_concurrent)
        async with semaphore:
            return await session.execute(
                self,
                code=code,
                slice_path=slice_path,
                config=config,
                max_stdout_bytes=_RAW_STDOUT_BYTES_CAP,
                max_stderr_bytes=_RAW_STDERR_BYTES_CAP,
            )

    async def _execute_locked(
        self,
        *,
        code: str,
        slice_path: Path,
        config: SandboxConfig,
    ) -> SandboxExecutionOutput:
        container_name = f"trivae-sbx-{uuid.uuid4().hex[:16]}"
        started = perf_counter()

        with tempfile.TemporaryDirectory(prefix="trivae-sbx-script-") as script_dir:
            os.chmod(script_dir, 0o711)
            script_path = Path(script_dir) / "script.py"
            script_path.write_text(code, encoding="utf-8")
            os.chmod(script_path, 0o444)

            cmd = self.build_command(
                container_name=container_name,
                slice_path=slice_path,
                script_path=script_path,
                config=config,
            )
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                )
            except FileNotFoundError as exc:
                raise SandboxError(
                    "SANDBOX_UNAVAILABLE",
                    f"docker binary not found: {config.docker_bin}",
                ) from exc
            except OSError as exc:
                raise SandboxError("SANDBOX_UNAVAILABLE", f"failed to launch sandbox: {exc}") from exc

            async def _collect() -> tuple[bytes, bool, bytes, bool, int]:
                (out_raw, out_trunc), (err_raw, err_trunc) = await asyncio.gather(
                    _read_bounded(proc.stdout, _RAW_STDOUT_BYTES_CAP),
                    _read_bounded(proc.stderr, _RAW_STDERR_BYTES_CAP, keep_tail=True),
                )
                rc = await proc.wait()
                return out_raw, out_trunc, err_raw, err_trunc, rc

            try:
                out_raw, out_trunc, err_raw, err_trunc, exit_code = await asyncio.wait_for(
                    _collect(),
                    timeout=config.timeout_seconds,
                )
            except TimeoutError as exc:
                await asyncio.shield(self._cleanup_after_abort(proc, config.docker_bin, container_name))
                raise SandboxError(
                    "SANDBOX_TIMEOUT",
                    f"python sandbox timed out after {config.timeout_seconds:g}s",
                ) from exc
            except asyncio.CancelledError:
                cleanup_task = asyncio.ensure_future(
                    self._cleanup_after_abort(proc, config.docker_bin, container_name)
                )
                while not cleanup_task.done():
                    try:
                        await asyncio.shield(cleanup_task)
                    except asyncio.CancelledError:
                        continue
                raise

        duration_ms = (perf_counter() - started) * 1000.0
        stdout, stdout_truncated = _decode_bounded(
            out_raw,
            raw_truncated=out_trunc,
            max_chars=MAX_SANDBOX_STDOUT_CHARS,
        )
        stderr, stderr_truncated = _decode_bounded(
            err_raw,
            raw_truncated=err_trunc,
            max_chars=MAX_SANDBOX_STDERR_CHARS,
            keep_tail=True,
        )
        return SandboxExecutionOutput(
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
            stdout_truncated=stdout_truncated,
            stderr_truncated=stderr_truncated,
            duration_ms=duration_ms,
            runtime=config.runtime_label,
        )
