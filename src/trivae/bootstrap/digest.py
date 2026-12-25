from __future__ import annotations

import fcntl
import json
import logging
import traceback
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

from trivae.config.models import models_config_path
from trivae.config.runtime_control import (
    RuntimeControlConfig,
    default_control_database_path,
    excluded_digest_session_ids,
    priority_digest_session_ids,
    resolve_effective_model_settings,
)
from trivae.config.runtime_control_store import read_control_config_readonly
from trivae.config.settings import ModelSettings, load_settings
from trivae.data.storage.sqlite_digest import (
    SQLiteDigestState,
    non_resumable_reason,
    read_digest_snapshot,
    read_saved_inventory_bounds,
)
from trivae.digest.contracts import TIMEZONE
from trivae.digest.generator import DigestGenerator, DigestProgressCallback
from trivae.digest.mail import MailNotSubmittedError, MailSettings, send_digest_mail
from trivae.digest.render import write_digest_files
from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter

logger = logging.getLogger(__name__)


def probe_digest_lock_busy(state_path: Path) -> bool:
    lock_path = state_path.with_suffix(".lock")
    if not lock_path.is_file():
        return False
    try:
        with lock_path.open("r+") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(stream, fcntl.LOCK_UN)
            return False
    except OSError:
        return False


@contextmanager
def digest_lock(state_path: Path) -> Iterator[None]:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with state_path.with_suffix(".lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("另一项日报任务正在运行") from exc
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def _resolve_digest_settings(
    control_config: RuntimeControlConfig | None,
    *,
    model_id: str | None = None,
    database_path: Path | None = None,
) -> ModelSettings:
    if model_id is not None:
        return load_settings(model_id=model_id, config_path=models_config_path(database_path=database_path))
    return resolve_effective_model_settings(
        control_config or RuntimeControlConfig(),
        channel="digest",
        database_path=database_path,
    )


async def generate_report(database: Path, directory: Path, *, run_id: str, start: int, end: int,
                          after_revision: int | None = None, resume: bool = False,
                          model_id: str | None = None,
                          on_progress: DigestProgressCallback | None = None) -> dict[str, Any]:
    if on_progress is not None:
        on_progress({"phase": "loading", "completed": 0, "total": 0, "message": "正在读取群聊消息快照…"})
    control_config = read_control_config_readonly(default_control_database_path(database))
    excluded_sessions = excluded_digest_session_ids(control_config)
    priority_sessions = priority_digest_session_ids(control_config)
    preferences = "" if control_config is None else control_config.digest.preferences
    saved_bounds = read_saved_inventory_bounds(directory) if resume else None
    saved_revision = None if saved_bounds is None else saved_bounds[0]
    snapshot = read_digest_snapshot(
        database,
        start_timestamp=start,
        end_timestamp=end,
        after_revision=after_revision,
        through_revision=saved_revision,
        excluded_session_ids=excluded_sessions,
    )
    runtime: OpenAIAgentsRuntimeAdapter | None = None

    def get_runtime() -> OpenAIAgentsRuntimeAdapter:
        nonlocal runtime
        if runtime is None:
            runtime = OpenAIAgentsRuntimeAdapter(
                settings=_resolve_digest_settings(control_config, model_id=model_id, database_path=database)
            )
        return runtime

    async def batch_completion(prompt: str) -> Any:
        active = get_runtime()
        return await active.complete_text_with_observation(
            prompt,
            reasoning_effort_override=active.fast_completion_reasoning_effort(),
            max_tokens_override="omit",
        )

    async def synthesis_completion(prompt: str) -> Any:
        active = get_runtime()
        return await active.complete_text_with_observation(
            prompt,
            max_tokens_override="omit",
        )

    try:
        report = await DigestGenerator(
            batch_completion,
            synthesis_completion=synthesis_completion,
        ).generate(
            snapshot,
            directory,
            run_id=run_id,
            resume=resume,
            priority_session_ids=priority_sessions,
            preferences=preferences,
            on_progress=on_progress,
        )
        write_digest_files(report, directory)
        return report
    except Exception:
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "error.log").open("a", encoding="utf-8") as stream:
            stream.write(traceback.format_exc() + "\n")
        raise
    finally:
        if runtime is not None:
            await runtime.aclose()


def deliver_report(
    state: SQLiteDigestState,
    run_id: str,
    settings: MailSettings,
    *,
    on_progress: DigestProgressCallback | None = None,
) -> dict[str, Any]:
    run = state.get(run_id)
    if run["status"] == "sent":
        return {"status": "already_sent", "run_id": run_id}
    if on_progress is not None:
        on_progress({"phase": "sending", "completed": 1, "total": 1, "message": "正文已就绪，正在推送邮件…"})
    directory = Path(run["report_directory"])
    report = json.loads((directory / "report.json").read_text(encoding="utf-8"))
    subject, text, document = write_digest_files(report, directory)
    state.update(run_id, "sending")
    try:
        message_id = send_digest_mail(settings, subject=subject, text=text, document=document)
    except Exception as exc:
        failure_status = "send_not_submitted" if isinstance(exc, MailNotSubmittedError) else "send_failed"
        state.update(run_id, failure_status, error=f"{type(exc).__name__}: {exc}")
        with (directory / "mail-error.log").open("a", encoding="utf-8") as stream:
            stream.write(traceback.format_exc() + "\n")
        raise
    state.update(run_id, "sent", sent_at=datetime.now(TIMEZONE).isoformat())
    return {"status": "sent", "run_id": run_id, "recipient": settings.recipient,
            "message_id": message_id, "report_directory": str(directory)}


async def run_daily_digest(database: Path, state_path: Path, output: Path, settings: MailSettings,
                           *, now: datetime | None = None, delivery_day: date | None = None,
                           model_id: str | None = None, scheduled: bool = False,
                           on_progress: DigestProgressCallback | None = None) -> dict[str, Any]:
    if scheduled:
        control_config = read_control_config_readonly(default_control_database_path(database))
        if control_config is not None and control_config.digest.schedule_paused:
            return {"status": "schedule_paused"}

    current = datetime.now(TIMEZONE) if now is None else now.astimezone(TIMEZONE)
    day = (delivery_day or current.date()).isoformat()
    with digest_lock(state_path):
        state = SQLiteDigestState(state_path)
        try:
            existing = state.latest(day)
            if existing is not None and existing["status"] == "sent":
                return {"status": "already_sent", "run_id": existing["run_id"]}
            pending = state.pending_delivery()
            if pending is not None:
                if pending["status"] not in ("ready", "send_not_submitted"):
                    raise RuntimeError(f"已有待确认的日报 {pending['run_id']}，请查看 digest status 并显式使用 digest send")
                recovered = deliver_report(state, pending["run_id"], settings, on_progress=on_progress)
                if pending["day"] == day:
                    return recovered
            previous = state.last_sent()
            end = int(current.timestamp() * 1000)
            start = int((current - timedelta(days=1)).timestamp() * 1000) if previous is None else previous["end_timestamp"]
            first_start = state.first_window_start()
            if previous is None and first_start is not None:
                start = min(start, first_start)
            after_revision = None if previous is None else previous["through_revision"]
            run_id = current.strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:8]
            directory = output / run_id
            state.create(run_id, day, start, end, directory, current.isoformat())
            try:
                extra_kwargs: dict[str, Any] = {}
                if model_id is not None:
                    extra_kwargs["model_id"] = model_id
                if on_progress is not None:
                    extra_kwargs["on_progress"] = on_progress
                report = await generate_report(database, directory, run_id=run_id, start=start, end=end,
                                               after_revision=after_revision, **extra_kwargs)
            except Exception as exc:
                state.update(run_id, "generation_failed", error=f"{type(exc).__name__}: {exc}")
                raise
            report["delivery_day"] = day
            (directory / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            state.update(run_id, "ready", revision=report["revision"])
            return deliver_report(state, run_id, settings, on_progress=on_progress)
        finally:
            state.close()


async def resume_and_deliver_report(
    database: Path,
    state_path: Path,
    run_id: str,
    settings: MailSettings,
    *,
    model_id: str | None = None,
    on_progress: DigestProgressCallback | None = None,
) -> dict[str, Any]:
    with digest_lock(state_path):
        state = SQLiteDigestState(state_path)
        try:
            run = state.get(run_id)
            if run["status"] != "sent":
                reason = non_resumable_reason(run, state.all_runs())
                if reason is not None:
                    raise ValueError(reason)
                previous = state.last_sent()
                state.update(run_id, "generating")
                extra_kwargs: dict[str, Any] = {}
                if model_id is not None:
                    extra_kwargs["model_id"] = model_id
                if on_progress is not None:
                    extra_kwargs["on_progress"] = on_progress
                try:
                    report = await generate_report(
                        database,
                        Path(run["report_directory"]),
                        run_id=run_id,
                        start=run["start_timestamp"],
                        end=run["end_timestamp"],
                        after_revision=None if previous is None else previous["through_revision"],
                        resume=True,
                        **extra_kwargs,
                    )
                except Exception as exc:
                    state.update(run_id, "generation_failed", error=f"{type(exc).__name__}: {exc}")
                    raise
                report["delivery_day"] = run["day"]
                (Path(run["report_directory"]) / "report.json").write_text(
                    json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                state.update(run_id, "ready", revision=report["revision"])
            return deliver_report(state, run_id, settings, on_progress=on_progress)
        finally:
            state.close()


def deliver_existing_report(
    state_path: Path,
    run_id: str,
    settings: MailSettings,
    *,
    on_progress: DigestProgressCallback | None = None,
) -> dict[str, Any]:
    with digest_lock(state_path):
        state = SQLiteDigestState(state_path)
        try:
            return deliver_report(state, run_id, settings, on_progress=on_progress)
        finally:
            state.close()
