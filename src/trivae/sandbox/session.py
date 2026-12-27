from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
import uuid
from collections import deque
from pathlib import Path
from time import monotonic, perf_counter
from typing import TYPE_CHECKING, Literal

from trivae.sandbox.contracts import (
    MAX_SANDBOX_STDERR_CHARS,
    MAX_SANDBOX_STDOUT_CHARS,
    SandboxConfig,
    SandboxError,
    SandboxExecutionMode,
    SandboxExecutionOutput,
)
from trivae.sandbox.worker import SANDBOX_WORKER_SOURCE

if TYPE_CHECKING:
    from trivae.sandbox.runner import DockerSandboxRunner

_SLOT_START_MIN_TIMEOUT = 15.0
_PROTOCOL_LINE_LIMIT = 2 * 1024 * 1024
_SlotFingerprint = tuple[str, str | None, str, int, float, int]


def _slot_fingerprint(config: SandboxConfig) -> _SlotFingerprint:
    return (
        config.image,
        config.runtime,
        config.docker_bin,
        config.memory_mb,
        config.cpus,
        config.pids_limit,
    )


def _link_or_copy_readonly(source: Path, dest: Path) -> None:
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        os.link(source, tmp)
    except OSError:
        shutil.copyfile(source, tmp)
        os.chmod(tmp, 0o444)
    os.replace(tmp, dest)


def _trim_decoded(text: str, *, raw_truncated: bool, max_chars: int, keep_tail: bool) -> tuple[str, bool]:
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


class SandboxSlot:
    def __init__(self, runner: DockerSandboxRunner, config: SandboxConfig) -> None:
        self._runner = runner
        self.config = config
        self.fingerprint = _slot_fingerprint(config)
        self.container_name = f"trivae-sbx-pool-{uuid.uuid4().hex[:14]}"
        self.created_at = monotonic()
        self._root_dir: Path | None = None
        self._data_dir: Path | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._staged_inode: tuple[int, int] | None = None
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None

    @property
    def is_alive(self) -> bool:
        return not self._closed and self._proc is not None and self._proc.returncode is None

    def is_expired(self, idle_seconds: float) -> bool:
        return (monotonic() - self.created_at) > idle_seconds

    async def start(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="trivae-sbx-slot-"))
        os.chmod(root, 0o711)
        data_dir = root / "data"
        data_dir.mkdir(mode=0o711)
        os.chmod(data_dir, 0o711)
        worker_path = root / "worker.py"
        worker_path.write_text(SANDBOX_WORKER_SOURCE, encoding="utf-8")
        os.chmod(worker_path, 0o444)
        self._root_dir = root
        self._data_dir = data_dir

        cmd = self._runner.build_worker_command(
            container_name=self.container_name,
            data_dir=data_dir,
            worker_path=worker_path,
            config=self.config,
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_PROTOCOL_LINE_LIMIT,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            self._remove_root_dir()
            raise SandboxError("SANDBOX_UNAVAILABLE", f"docker binary not found: {self.config.docker_bin}") from exc
        except OSError as exc:
            self._remove_root_dir()
            raise SandboxError("SANDBOX_UNAVAILABLE", f"failed to launch sandbox slot: {exc}") from exc

        self._proc = proc
        assert proc.stdout is not None
        start_timeout = max(self.config.timeout_seconds, _SLOT_START_MIN_TIMEOUT)
        try:
            ready_line = await asyncio.wait_for(proc.stdout.readline(), timeout=start_timeout)
        except TimeoutError as exc:
            await self.aclose()
            raise SandboxError("SANDBOX_UNAVAILABLE", "sandbox worker failed to become ready in time") from exc
        except ValueError as exc:
            await self.aclose()
            raise SandboxError("SANDBOX_UNAVAILABLE", f"sandbox worker emitted oversized ready frame: {exc}") from exc
        except asyncio.CancelledError:
            await self.aclose()
            raise

        if not ready_line:
            stderr_tail = await self._drain_stderr_short()
            rc = proc.returncode if proc.returncode is not None else await self._wait_short()
            await self.aclose()
            raise SandboxError(
                "SANDBOX_UNAVAILABLE",
                f"sandbox worker exited during startup (exit {rc}): {stderr_tail or 'no output'}",
            )
        try:
            parsed = json.loads(ready_line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            await self.aclose()
            raise SandboxError("SANDBOX_UNAVAILABLE", f"sandbox worker emitted invalid ready frame: {exc}") from exc
        if not isinstance(parsed, dict) or parsed.get("ready") is not True:
            await self.aclose()
            raise SandboxError("SANDBOX_UNAVAILABLE", "sandbox worker did not signal ready")

    def stage_slice(self, slice_path: Path) -> tuple[str, bool]:
        if self._data_dir is None or self._closed:
            raise SandboxError("SANDBOX_UNAVAILABLE", "sandbox slot is not active")
        st = slice_path.stat()
        inode = (st.st_dev, st.st_ino)
        target = self._data_dir / "messages.sqlite3"
        prev_inode = self._staged_inode
        changed = prev_inode is not None and prev_inode != inode
        if prev_inode != inode or not target.is_file():
            _link_or_copy_readonly(slice_path, target)
            self._staged_inode = inode
        return "/data/messages.sqlite3", changed

    async def execute(
        self,
        *,
        code: str,
        slice_path: Path,
        timeout_seconds: float,
        execution_mode: SandboxExecutionMode,
        max_stdout_bytes: int,
        max_stderr_bytes: int,
    ) -> SandboxExecutionOutput:
        if not self.is_alive or self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise SandboxError("SANDBOX_UNAVAILABLE", "sandbox slot is no longer running")

        started = perf_counter()
        db_path, slice_changed = self.stage_slice(slice_path)
        payload = json.dumps(
            {
                "code": code,
                "db_path": db_path,
                "slice_changed": slice_changed,
                "max_stdout_bytes": max_stdout_bytes,
                "max_stderr_bytes": max_stderr_bytes,
            },
            ensure_ascii=False,
        ) + "\n"
        try:
            self._proc.stdin.write(payload.encode("utf-8"))
            await asyncio.wait_for(self._proc.stdin.drain(), timeout=timeout_seconds)
            raw_line = await asyncio.wait_for(self._proc.stdout.readline(), timeout=timeout_seconds)
        except TimeoutError as exc:
            await self.aclose()
            raise SandboxError(
                "SANDBOX_TIMEOUT",
                f"python sandbox timed out after {timeout_seconds:g}s",
            ) from exc
        except ValueError as exc:
            await self.aclose()
            raise SandboxError("SANDBOX_UNAVAILABLE", f"sandbox worker response exceeded frame limit: {exc}") from exc
        except asyncio.CancelledError:
            await self.aclose()
            raise
        except (BrokenPipeError, ConnectionResetError, OSError):
            raw_line = b""

        if not raw_line:
            rc = await self._wait_short()
            stderr_tail = await self._drain_stderr_short()
            await self.aclose()
            duration_ms = (perf_counter() - started) * 1000.0
            exit_code = rc if rc is not None and rc != 0 else 137
            return SandboxExecutionOutput(
                stdout="",
                stderr=stderr_tail,
                exit_code=exit_code,
                stdout_truncated=False,
                stderr_truncated=False,
                duration_ms=duration_ms,
                runtime=self.config.runtime_label,
                execution_mode=execution_mode,
            )

        try:
            frame = json.loads(raw_line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            await self.aclose()
            raise SandboxError("SANDBOX_UNAVAILABLE", f"sandbox worker returned corrupt response: {exc}") from exc
        if not isinstance(frame, dict):
            await self.aclose()
            raise SandboxError("SANDBOX_UNAVAILABLE", "sandbox worker returned non-object response frame")

        duration_ms = (perf_counter() - started) * 1000.0
        stdout, stdout_truncated = _trim_decoded(
            str(frame.get("stdout", "")),
            raw_truncated=bool(frame.get("stdout_truncated", False)),
            max_chars=MAX_SANDBOX_STDOUT_CHARS,
            keep_tail=False,
        )
        stderr, stderr_truncated = _trim_decoded(
            str(frame.get("stderr", "")),
            raw_truncated=bool(frame.get("stderr_truncated", False)),
            max_chars=MAX_SANDBOX_STDERR_CHARS,
            keep_tail=True,
        )
        return SandboxExecutionOutput(
            stdout=stdout,
            stderr=stderr,
            exit_code=int(frame.get("exit_code", 1)),
            stdout_truncated=stdout_truncated,
            stderr_truncated=stderr_truncated,
            duration_ms=duration_ms,
            runtime=self.config.runtime_label,
            execution_mode=execution_mode,
        )

    async def _wait_short(self) -> int | None:
        if self._proc is None:
            return None
        if self._proc.returncode is not None:
            return self._proc.returncode
        try:
            return await asyncio.wait_for(self._proc.wait(), timeout=2.0)
        except Exception as exc:
            logging.getLogger(__name__).warning("sandbox slot wait failed for %s: %s", self.container_name, exc)
            return self._proc.returncode

    async def _drain_stderr_short(self) -> str:
        if self._proc is None or self._proc.stderr is None:
            return ""
        try:
            raw = await asyncio.wait_for(self._proc.stderr.read(4096), timeout=0.5)
            return raw.decode("utf-8", errors="replace").strip()
        except Exception as exc:
            logging.getLogger(__name__).debug("sandbox slot stderr read failed: %s", exc)
            return ""

    async def _do_close(self) -> None:
        self._closed = True
        proc = self._proc
        self._proc = None
        if proc is not None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                proc.stdin.close()
            await self._runner._cleanup_after_abort(proc, self.config.docker_bin, self.container_name)
        self._remove_root_dir()

    async def aclose(self) -> None:
        self._closed = True
        if self._close_task is None:
            self._close_task = asyncio.ensure_future(self._do_close())
        while not self._close_task.done():
            try:
                await asyncio.shield(self._close_task)
            except asyncio.CancelledError:
                continue

    async def aclose_cross_loop(self) -> None:
        self._closed = True
        proc = self._proc
        self._proc = None
        if proc is not None:
            from trivae.sandbox.runner import _terminate_process_group

            _terminate_process_group(proc)
        await self._runner._force_remove_container(self.config.docker_bin, self.container_name)
        self._remove_root_dir()

    def _remove_root_dir(self) -> None:
        root = self._root_dir
        self._root_dir = None
        self._data_dir = None
        if root is None or not root.exists():
            return
        try:
            shutil.rmtree(root)
        except OSError as exc:
            logging.getLogger(__name__).warning("failed to remove sandbox slot dir %s: %s", root, exc)


class WarmSandboxPool:
    def __init__(self, runner: DockerSandboxRunner, loop: asyncio.AbstractEventLoop | None = None) -> None:
        self._runner = runner
        self.loop = loop
        self._idle: deque[SandboxSlot] = deque()
        self._inflight_slots: set[SandboxSlot] = set()
        self._refill_tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    def schedule_refill(self, config: SandboxConfig) -> None:
        if self._closed or not config.enabled or config.warm_pool_size <= 0:
            return
        pending = len(self._idle) + len(self._refill_tasks)
        needed = config.warm_pool_size - pending
        for _ in range(max(0, needed)):
            task = asyncio.create_task(self._warm_one(config))
            self._refill_tasks.add(task)
            task.add_done_callback(self._refill_tasks.discard)

    async def _warm_one(self, config: SandboxConfig) -> None:
        slot = SandboxSlot(self._runner, config)
        self._inflight_slots.add(slot)
        try:
            await slot.start()
        except asyncio.CancelledError:
            await slot.aclose()
            raise
        except Exception as exc:
            logging.getLogger(__name__).warning("sandbox warm slot creation failed: %s", exc)
            await slot.aclose()
            return
        finally:
            self._inflight_slots.discard(slot)
        if self._closed or len(self._idle) >= config.warm_pool_size:
            await slot.aclose()
            return
        self._idle.append(slot)

    async def acquire(self, config: SandboxConfig) -> tuple[SandboxSlot, Literal["warm_pool", "cold_start"]]:
        if self._closed:
            raise SandboxError("SANDBOX_UNAVAILABLE", "sandbox pool is closed")
        expected = _slot_fingerprint(config)
        while self._idle:
            candidate = self._idle.popleft()
            if (
                candidate.is_alive
                and candidate.fingerprint == expected
                and not candidate.is_expired(config.warm_idle_seconds)
            ):
                self.schedule_refill(config)
                return candidate, "warm_pool"
            await candidate.aclose()

        slot = SandboxSlot(self._runner, config)
        await slot.start()
        self.schedule_refill(config)
        return slot, "cold_start"

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        tasks = list(self._refill_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        slots = list(self._idle) + list(self._inflight_slots)
        self._idle.clear()
        self._inflight_slots.clear()
        for slot in slots:
            await slot.aclose()

    async def aclose_cross_loop(self) -> None:
        self._closed = True
        slots = list(self._idle) + list(self._inflight_slots)
        self._idle.clear()
        self._inflight_slots.clear()
        self._refill_tasks.clear()
        for slot in slots:
            await slot.aclose_cross_loop()


class RunSandboxSession:
    def __init__(self) -> None:
        self._slot: SandboxSlot | None = None
        self._lock = asyncio.Lock()
        self._closed = False

    async def execute(
        self,
        runner: DockerSandboxRunner,
        *,
        code: str,
        slice_path: Path,
        config: SandboxConfig,
        max_stdout_bytes: int,
        max_stderr_bytes: int,
    ) -> SandboxExecutionOutput:
        async with self._lock:
            if self._closed:
                raise SandboxError("SANDBOX_UNAVAILABLE", "sandbox session is closed")
            expected = _slot_fingerprint(config)
            mode: SandboxExecutionMode
            if self._slot is not None and self._slot.is_alive and self._slot.fingerprint == expected:
                slot = self._slot
                mode = "session_reuse"
            else:
                if self._slot is not None:
                    await self._slot.aclose()
                    self._slot = None
                slot, mode = await runner._acquire_slot(config)
                if self._closed:
                    await slot.aclose()
                    raise SandboxError("SANDBOX_UNAVAILABLE", "sandbox session is closed")
                self._slot = slot
            try:
                output = await slot.execute(
                    code=code,
                    slice_path=slice_path,
                    timeout_seconds=config.timeout_seconds,
                    execution_mode=mode,
                    max_stdout_bytes=max_stdout_bytes,
                    max_stderr_bytes=max_stderr_bytes,
                )
            except BaseException:
                if not slot.is_alive:
                    self._slot = None
                raise
            if not slot.is_alive:
                self._slot = None
            return output

    async def aclose(self) -> None:
        self._closed = True
        slot = self._slot
        self._slot = None
        if slot is not None:
            await slot.aclose()
