"""管理后台每日日报运维接口（/api/admin/digests/*）：异步触发预览/正式晚报、断点续跑、补发邮件与运行态追踪。"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Body, HTTPException, Request

from trivae.bootstrap.application import TrivaeApplication
from trivae.bootstrap.digest import (
    deliver_existing_report,
    generate_report,
    probe_digest_lock_busy,
    resume_and_deliver_report,
    run_daily_digest,
)
from trivae.config.models import ModelConfigurationError, load_model_catalog, models_config_path
from trivae.config.runtime_control_store import RuntimeControlStore
from trivae.data.storage.sqlite_digest import SENDABLE_STATUSES, non_resumable_reason
from trivae.digest.contracts import TIMEZONE
from trivae.digest.mail import MailSettings

from .admin_auth import AdminAuthGate
from .admin_models import project_config, require_selectable
from .admin_ops import resolve_mail_settings
from .digest_routes import _report_day

DigestAction = Literal["preview", "run", "resume", "send"]
_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,96}$")


def digest_state_path(database_path: Path) -> Path:
    return database_path.with_name(f"{database_path.stem}.digest.sqlite3")


def digest_output_dir(database_path: Path) -> Path:
    return database_path.parent / "digests"


def _parse_optional_iso_date(raw: Any, *, field_name: str) -> date | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise HTTPException(400, detail={"error_code": "INVALID_DATE", "message": f"{field_name} 必须是 YYYY-MM-DD 日期文本"})
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise HTTPException(400, detail={"error_code": "INVALID_DATE", "message": f"日期格式无效：{raw!r}，应为 YYYY-MM-DD"}) from exc


def _validate_optional_model_id(raw: Any) -> str | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise HTTPException(400, detail={"error_code": "INVALID_MODEL_ID", "message": "model_id 必须是非空文本"})
    profile_id = raw.strip()
    try:
        require_selectable(load_model_catalog(models_config_path()), profile_id)
    except (ModelConfigurationError, ValueError) as exc:
        raise HTTPException(400, detail={"error_code": "INVALID_MODEL_ID", "message": str(exc)}) from exc
    return profile_id


def _validate_run_id(run_id: str) -> str:
    cleaned = run_id.strip()
    if not _SAFE_RUN_ID_RE.fullmatch(cleaned):
        raise HTTPException(400, detail={"error_code": "INVALID_RUN_ID", "message": f"非法的日报运行 ID：{run_id!r}"})
    return cleaned


def _query_digest_state(state_path: Path, sql: str, params: tuple[object, ...]) -> list[dict[str, Any]]:
    if not state_path.is_file():
        return []
    try:
        with closing(sqlite3.connect(state_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            has_table = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'digest_runs'").fetchone()
            if has_table is None:
                return []
            return [dict(row) for row in conn.execute(sql, params).fetchall()]
    except sqlite3.Error:
        return []


def _report_summary(report_dir: Path) -> tuple[bool, int | None, int | None, str | None]:
    report_path = report_dir / "report.json"
    if not report_path.is_file():
        return False, None, None, None
    try:
        parsed = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, None, None, None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("items"), list):
        return False, None, None, None
    return True, len(parsed["items"]), int(parsed.get("root_message_count") or 0), _report_day(parsed)


def list_admin_digest_runs(database_path: Path, *, busy: bool, limit: int = 20) -> list[dict[str, object]]:
    """合并正式运行状态表与近期预览样稿，暴露失败原因与可恢复动作。"""

    all_state_rows = _query_digest_state(
        digest_state_path(database_path),
        "SELECT run_id, day, status, through_revision, report_directory, created_at, sent_at, last_error "
        "FROM digest_runs ORDER BY created_at DESC, run_id DESC",
        (),
    )
    runs: list[dict[str, object]] = []
    seen_ids: set[str] = set()

    for row in all_state_rows[:limit]:
        run_id = str(row.get("run_id") or "")
        if not run_id or run_id in seen_ids:
            continue
        seen_ids.add(run_id)
        status = str(row.get("status") or "unknown")
        has_report, item_count, message_count, _ = _report_summary(Path(str(row.get("report_directory") or "")))
        runs.append({
            "run_id": run_id,
            "kind": "formal",
            "day": str(row.get("day") or ""),
            "status": status,
            "created_at": str(row.get("created_at") or ""),
            "sent_at": None if row.get("sent_at") is None else str(row["sent_at"]),
            "last_error": None if row.get("last_error") is None else str(row["last_error"]),
            "has_report": has_report,
            "item_count": item_count,
            "root_message_count": message_count,
            "can_resume": (not busy) and non_resumable_reason(row, all_state_rows) is None,
            "can_send": (not busy) and has_report and status in SENDABLE_STATUSES,
        })

    output_dir = digest_output_dir(database_path)
    if output_dir.is_dir():
        preview_dirs = sorted(
            (p for p in output_dir.iterdir() if p.is_dir() and p.name.startswith("preview-") and _SAFE_RUN_ID_RE.fullmatch(p.name)),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for folder in preview_dirs[:10]:
            if folder.name in seen_ids:
                continue
            has_report, item_count, message_count, report_day = _report_summary(folder)
            if not has_report:
                continue
            seen_ids.add(folder.name)
            created_iso = datetime.fromtimestamp(folder.stat().st_mtime, tz=TIMEZONE).isoformat(timespec="seconds")
            runs.append({
                "run_id": folder.name,
                "kind": "preview",
                "day": report_day or created_iso[:10],
                "status": "preview",
                "created_at": created_iso,
                "sent_at": None,
                "last_error": None,
                "has_report": True,
                "item_count": item_count,
                "root_message_count": message_count,
                "can_resume": False,
                "can_send": False,
            })

    runs.sort(key=lambda item: str(item["created_at"]), reverse=True)
    return runs[:limit]


class DigestJobRunner:
    """单实例后台日报任务执行器（预览、正式生成发信、断点续跑、补发邮件）。"""

    def __init__(self, database_path: Path, control_store: RuntimeControlStore) -> None:
        self._database_path = database_path
        self._state_path = digest_state_path(database_path)
        self._output_dir = digest_output_dir(database_path)
        self._control_store = control_store
        self._lock = threading.RLock()
        self._running = False
        self._action: DigestAction | None = None
        self._run_id: str | None = None
        self._started_at_ms: int | None = None
        self._finished_at_ms: int | None = None
        self._last_result: dict[str, object] | None = None
        self._last_error: str | None = None

    def status(self) -> dict[str, object]:
        with self._lock:
            return {
                "running": self._running,
                "external_running": (not self._running) and probe_digest_lock_busy(self._state_path),
                "action": self._action,
                "run_id": self._run_id,
                "started_at_ms": self._started_at_ms,
                "finished_at_ms": self._finished_at_ms,
                "last_result": self._last_result,
                "last_error": self._last_error,
            }

    def _start_job(
        self,
        *,
        action: DigestAction,
        initial_run_id: str | None,
        start_event: str,
        fn: Any,
        check_formal_lock: bool = True,
    ) -> dict[str, object]:
        with self._lock:
            if self._running or (check_formal_lock and probe_digest_lock_busy(self._state_path)):
                raise HTTPException(
                    409,
                    detail={"error_code": "DIGEST_ALREADY_RUNNING", "message": "已有日报任务正在运行，请等待完成后再试"},
                )
            self._running = True
            self._action = action
            self._run_id = initial_run_id
            self._started_at_ms = int(time.time() * 1000)
            self._last_error = None
            snapshot = self.status()

        def _worker() -> None:
            try:
                self._control_store.record_event(level="info", category="digest", message=start_event)
                result = fn()
                resolved_run_id = result.get("run_id") if isinstance(result, dict) else initial_run_id
                with self._lock:
                    self._run_id = str(resolved_run_id) if resolved_run_id else self._run_id
                    self._last_result = result if isinstance(result, dict) else {"result": result}
                    self._finished_at_ms = int(time.time() * 1000)
                    self._running = False
                self._control_store.record_event(
                    level="info",
                    category="digest",
                    message=f"日报任务完成（{action}：{result.get('status', 'ok')}）",
                    detail=result if isinstance(result, dict) else None,
                )
            except Exception as exc:  # noqa: BLE001
                err_msg = f"{type(exc).__name__}: {exc}"
                with self._lock:
                    self._last_error = err_msg
                    self._finished_at_ms = int(time.time() * 1000)
                    self._running = False
                self._control_store.record_event(
                    level="error",
                    category="digest",
                    message=f"日报任务失败（{action}）：{type(exc).__name__}",
                    detail={"error": err_msg},
                )

        threading.Thread(target=_worker, name=f"trivae-admin-digest-{action}", daemon=True).start()
        return snapshot

    def trigger_preview(self, *, target_date: date | None = None, model_id: str | None = None) -> dict[str, object]:
        current = datetime.now(TIMEZONE)
        if target_date is None:
            start, end, label = current - timedelta(days=1), current, "近 24 小时"
        else:
            start = datetime.combine(target_date, dt_time.min, TIMEZONE)
            end, label = start + timedelta(days=1), target_date.isoformat()
        run_id = "preview-" + current.strftime("%Y%m%d-%H%M%S-%f")
        directory = self._output_dir / run_id

        def _exec() -> dict[str, object]:
            # 预览使用独立目录且不碰正式交付状态表，不占用正式日报锁，避免阻塞 22:00 定时晚报。
            report = asyncio.run(
                generate_report(
                    self._database_path,
                    directory,
                    run_id=run_id,
                    start=int(start.timestamp() * 1000),
                    end=int(end.timestamp() * 1000),
                    model_id=model_id,
                )
            )
            return {
                "status": "preview",
                "run_id": run_id,
                "items": len(report["items"]),
                "messages": report["root_message_count"],
                "batches": report["batch_count"],
            }

        return self._start_job(
            action="preview",
            initial_run_id=run_id,
            start_event=f"后台手动触发日报预览（{label}）",
            fn=_exec,
            check_formal_lock=False,
        )

    def trigger_run(
        self, *, settings: MailSettings, delivery_day: date | None = None, model_id: str | None = None,
    ) -> dict[str, object]:
        day_label = delivery_day.isoformat() if delivery_day is not None else "今日增量"

        def _exec() -> dict[str, object]:
            return asyncio.run(
                run_daily_digest(
                    self._database_path, self._state_path, self._output_dir, settings,
                    delivery_day=delivery_day, model_id=model_id,
                )
            )

        return self._start_job(action="run", initial_run_id=None, start_event=f"后台手动触发正式日报生成并发送（{day_label}）", fn=_exec)

    def trigger_resume(self, *, run_id: str, settings: MailSettings, model_id: str | None = None) -> dict[str, object]:
        all_rows = _query_digest_state(
            self._state_path,
            "SELECT * FROM digest_runs ORDER BY created_at DESC, run_id DESC",
            (),
        )
        target = next((row for row in all_rows if row.get("run_id") == run_id), None)
        if target is None:
            raise HTTPException(404, detail={"error_code": "DIGEST_RUN_NOT_FOUND", "message": f"未找到日报运行记录：{run_id}"})
        reason = non_resumable_reason(target, all_rows)
        if reason is not None:
            raise HTTPException(409, detail={"error_code": "DIGEST_NOT_RESUMABLE", "message": reason})

        def _exec() -> dict[str, object]:
            return asyncio.run(resume_and_deliver_report(self._database_path, self._state_path, run_id, settings, model_id=model_id))

        return self._start_job(action="resume", initial_run_id=run_id, start_event=f"后台手动续跑日报（{run_id}）", fn=_exec)

    def trigger_send(self, *, run_id: str, settings: MailSettings) -> dict[str, object]:
        rows = _query_digest_state(self._state_path, "SELECT * FROM digest_runs WHERE run_id = ?", (run_id,))
        if not rows:
            raise HTTPException(404, detail={"error_code": "DIGEST_RUN_NOT_FOUND", "message": f"未找到日报运行记录：{run_id}"})
        row = rows[0]
        if row["status"] == "sent":
            raise HTTPException(409, detail={"error_code": "DIGEST_ALREADY_SENT", "message": "该期日报已发送，无需重复投递"})
        if row["status"] not in SENDABLE_STATUSES:
            raise HTTPException(409, detail={"error_code": "DIGEST_NOT_SENDABLE", "message": f"当前状态（{row['status']}）尚未成稿，请先续跑生成"})
        has_report, _, _, _ = _report_summary(Path(str(row.get("report_directory") or "")))
        if not has_report:
            raise HTTPException(409, detail={"error_code": "DIGEST_REPORT_MISSING", "message": "未找到已落盘的日报正文文件"})

        def _exec() -> dict[str, object]:
            return deliver_existing_report(self._state_path, run_id, settings)

        return self._start_job(action="send", initial_run_id=run_id, start_event=f"后台手动补发日报邮件（{run_id}）", fn=_exec)


def _require_digest_mail_settings() -> MailSettings:
    try:
        # 日报发件严格隔离，仅读取 .env.digest 或进程环境变量，绝不回落到 .env.alert 告警收件人。
        return resolve_mail_settings(env_files=(".env.digest",))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, detail={"error_code": "MAIL_NOT_CONFIGURED", "message": f"日报邮件发件配置不可用：{exc}"}) from exc


def digest_overview_summary(application: TrivaeApplication, runner: DigestJobRunner) -> dict[str, object]:
    """供总览页与日报管理页共用的轻量状态快照。"""

    job = runner.status()
    busy = bool(job["running"] or job["external_running"])
    config = application.control_store.read_config()
    runs = list_admin_digest_runs(application.store.database_path, busy=busy, limit=1)
    return {"schedule_paused": config.digest.schedule_paused, "job": job, "latest_run": runs[0] if runs else None}


def mount_admin_digest_routes(router: APIRouter, application: TrivaeApplication, auth: AdminAuthGate) -> DigestJobRunner:
    """挂载 /api/admin/digests/* 路由并返回单实例 runner 供总览页复用。"""

    runner = DigestJobRunner(application.store.database_path, application.control_store)

    @router.get("/digests/status")
    async def admin_digest_status(request: Request) -> dict[str, object]:
        auth.require(request)
        job = runner.status()
        busy = bool(job["running"] or job["external_running"])
        config = application.control_store.read_config()
        effective = project_config(config).get("effective_models", {})
        digest_model = effective.get("digest") if isinstance(effective, dict) else None

        mail_configured, recipient, mail_error = False, None, None
        try:
            mail_settings = await asyncio.to_thread(resolve_mail_settings, env_files=(".env.digest",))
            mail_configured, recipient = True, mail_settings.recipient
        except Exception as exc:  # noqa: BLE001
            mail_error = str(exc)

        runs = await asyncio.to_thread(list_admin_digest_runs, application.store.database_path, busy=busy, limit=25)
        return {
            "job": job,
            "schedule_paused": config.digest.schedule_paused,
            "effective_model": digest_model,
            "mail_configured": mail_configured,
            "recipient": recipient,
            "mail_error": mail_error,
            "runs": runs,
        }

    @router.post("/digests/preview", status_code=202)
    def admin_trigger_digest_preview(request: Request, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, object]:
        auth.require(request)
        job = runner.trigger_preview(
            target_date=_parse_optional_iso_date(payload.get("date"), field_name="date"),
            model_id=_validate_optional_model_id(payload.get("model_id")),
        )
        return {"started": True, "job": job}

    @router.post("/digests/run", status_code=202)
    def admin_trigger_digest_run(request: Request, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, object]:
        auth.require(request)
        job = runner.trigger_run(
            settings=_require_digest_mail_settings(),
            delivery_day=_parse_optional_iso_date(payload.get("delivery_day"), field_name="delivery_day"),
            model_id=_validate_optional_model_id(payload.get("model_id")),
        )
        return {"started": True, "job": job}

    @router.post("/digests/{run_id}/resume", status_code=202)
    def admin_resume_digest_run(run_id: str, request: Request, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, object]:
        auth.require(request)
        job = runner.trigger_resume(
            run_id=_validate_run_id(run_id),
            settings=_require_digest_mail_settings(),
            model_id=_validate_optional_model_id(payload.get("model_id")),
        )
        return {"started": True, "job": job}

    @router.post("/digests/{run_id}/send", status_code=202)
    def admin_send_digest_run(run_id: str, request: Request) -> dict[str, object]:
        auth.require(request)
        job = runner.trigger_send(run_id=_validate_run_id(run_id), settings=_require_digest_mail_settings())
        return {"started": True, "job": job}

    return runner


__all__ = ["DigestJobRunner", "digest_overview_summary", "mount_admin_digest_routes"]
