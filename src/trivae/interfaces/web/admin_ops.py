"""后台运维与分群看板操作：分群入库/索引聚合、手动补采、后台向量增量更新与邮件告警检测。"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from trivae.bootstrap.application import TrivaeApplication, create_application
from trivae.config.dotenv import load_environment_file
from trivae.config.runtime_control import (
    DEFAULT_ONEBOT_MONITOR_STATE_PATH,
    ENV_ONEBOT_GROUP_IDS,
    ENV_ONEBOT_REPLY_GROUP_IDS,
    ENV_ONEBOT_REPLY_PRIVATE_USER_IDS,
    ENV_ONEBOT_TOKEN,
    GroupControlRule,
    today_date_key,
)
from trivae.config.runtime_control_store import RuntimeControlStore
from trivae.data.storage.sqlite_pragmas import configure_sqlite_connection
from trivae.digest.contracts import TIMEZONE
from trivae.digest.mail import MailNotSubmittedError, MailSettings, send_digest_mail
from trivae.interfaces.onebot_reply import parse_id_allowlist

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
ENV_ADMIN_DISABLE_MAIL_ENV_FILES = "TRIVAE_ADMIN_DISABLE_MAIL_ENV_FILES"


def _today_start_ms(now: datetime | None = None) -> int:
    current = datetime.now(TIMEZONE) if now is None else now.astimezone(TIMEZONE)
    return int(current.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)


def _safe_parse_env_ids(env_name: str) -> frozenset[str] | None:
    raw = os.environ.get(env_name)
    if not raw or not raw.strip():
        return None
    try:
        return parse_id_allowlist(None, raw, cli_flag="", env_name=env_name, label=env_name)
    except ValueError:
        return None


def _read_per_session_canonical_stats(
    canonical_db_path: Path,
    today_start_ms: int,
) -> dict[str, dict[str, int | None]]:
    """复用 idx_messages_session_time 覆盖索引按会话聚合消息量与时间范围，避免扫 3.9G 正文表。"""

    if not canonical_db_path.is_file():
        return {}
    uri = f"file:{quote(str(canonical_db_path.resolve()), safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    configure_sqlite_connection(conn, readonly=True, cache_kb=4_096, mmap_bytes=0)
    try:
        session_rows = conn.execute("SELECT session_id FROM chat_sessions").fetchall()
        stats: dict[str, dict[str, int | None]] = {}
        for (session_id,) in session_rows:
            sid = str(session_id)
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, MIN(timestamp) AS min_ts, MAX(timestamp) AS max_ts "
                "FROM messages WHERE session_id = ?",
                (sid,),
            ).fetchone()
            today_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM messages WHERE session_id = ? AND timestamp >= ?",
                (sid, today_start_ms),
            ).fetchone()
            stats[sid] = {
                "message_count": 0 if row is None else int(row["cnt"]),
                "earliest_timestamp_ms": None if row is None or row["min_ts"] is None else int(row["min_ts"]),
                "latest_timestamp_ms": None if row is None or row["max_ts"] is None else int(row["max_ts"]),
                "today_message_count": 0 if today_row is None else int(today_row["cnt"]),
            }
        return stats
    finally:
        conn.close()


def _read_per_session_semantic_stats(canonical_db_path: Path) -> dict[str, dict[str, int | None]]:
    semantic_path = canonical_db_path.with_name(f"{canonical_db_path.stem}.semantic.sqlite3")
    if not semantic_path.is_file():
        return {}
    uri = f"file:{quote(str(semantic_path.resolve()), safe='/')}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        configure_sqlite_connection(conn, readonly=True, cache_kb=4_096, mmap_bytes=0)
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'semantic_chunks'"
        ).fetchone()
        if has_table is None:
            return {}
        rows = conn.execute(
            "SELECT session_id, COUNT(*) AS chunk_count, MAX(end_timestamp) AS latest_ts "
            "FROM semantic_chunks GROUP BY session_id"
        ).fetchall()
        return {
            str(row["session_id"]): {
                "semantic_chunk_count": int(row["chunk_count"]),
                "semantic_latest_timestamp_ms": None if row["latest_ts"] is None else int(row["latest_ts"]),
            }
            for row in rows
        }
    except sqlite3.Error:
        return {}
    finally:
        if conn is not None:
            conn.close()


def collect_groups_dashboard(
    application: TrivaeApplication,
    control_store: RuntimeControlStore,
) -> dict[str, object]:
    """汇总全部群聊的入库量、向量同步水位与生效权限规则。"""

    now = datetime.now(TIMEZONE)
    today_start = _today_start_ms(now)
    config = control_store.read_config()
    daily_counts = control_store.daily_reply_counts(today_date_key(now))
    startup_ingest = _safe_parse_env_ids(ENV_ONEBOT_GROUP_IDS)
    startup_reply = _safe_parse_env_ids(ENV_ONEBOT_REPLY_GROUP_IDS)
    startup_private = _safe_parse_env_ids(ENV_ONEBOT_REPLY_PRIVATE_USER_IDS)

    sessions = application.list_sessions()
    canonical_stats = _read_per_session_canonical_stats(application.store.database_path, today_start)
    semantic_stats = _read_per_session_semantic_stats(application.store.database_path)

    known_groups: dict[str, dict[str, object]] = {}
    for session in sessions:
        sid = session.session_id
        gid = session.external_chat_id or (sid.split(":", 1)[1] if ":" in sid else sid)
        c_stat = canonical_stats.get(sid, {})
        s_stat = semantic_stats.get(sid, {})
        known_groups[gid] = {
            "group_id": gid,
            "session_id": sid,
            "name": session.name,
            "platform": session.platform,
            "chat_type": session.chat_type,
            "message_count": c_stat.get("message_count", 0),
            "today_message_count": c_stat.get("today_message_count", 0),
            "earliest_timestamp_ms": c_stat.get("earliest_timestamp_ms"),
            "latest_timestamp_ms": c_stat.get("latest_timestamp_ms"),
            "semantic_chunk_count": s_stat.get("semantic_chunk_count", 0),
            "semantic_latest_timestamp_ms": s_stat.get("semantic_latest_timestamp_ms"),
        }

    for extra_gid in set(config.onebot.groups) | set(startup_ingest or ()) | set(startup_reply or ()):
        if extra_gid not in known_groups:
            known_groups[extra_gid] = {
                "group_id": extra_gid,
                "session_id": f"qq:{extra_gid}",
                "name": extra_gid,
                "platform": "qq",
                "chat_type": "group",
                "message_count": 0,
                "today_message_count": 0,
                "earliest_timestamp_ms": None,
                "latest_timestamp_ms": None,
                "semantic_chunk_count": 0,
                "semantic_latest_timestamp_ms": None,
            }

    items: list[dict[str, object]] = []
    for gid, base in known_groups.items():
        explicit_rule = config.onebot.groups.get(gid)
        default_ingest = startup_ingest is None or gid in startup_ingest
        if explicit_rule is not None:
            resolved_ingest = default_ingest if explicit_rule.ingest_enabled is None else explicit_rule.ingest_enabled
            effective_rule = GroupControlRule(
                ingest_enabled=resolved_ingest,
                reply_mode=explicit_rule.reply_mode,
                reply_allowlist_user_ids=explicit_rule.reply_allowlist_user_ids,
                cooldown_seconds=explicit_rule.cooldown_seconds,
                daily_limit=explicit_rule.daily_limit,
                user_daily_limit=explicit_rule.user_daily_limit,
                model_id=explicit_rule.model_id,
            )
            is_custom = True
        else:
            default_reply_mode = "everyone" if (startup_reply is not None and gid in startup_reply) else "off"
            effective_rule = GroupControlRule(
                ingest_enabled=default_ingest,
                reply_mode=default_reply_mode,  # type: ignore[arg-type]
            )
            is_custom = False
        items.append({
            **base,
            "is_custom_rule": is_custom,
            "rule": effective_rule.to_dict(),
            "today_reply_count": daily_counts["groups"].get(gid, 0),
        })

    items.sort(key=lambda item: (-(int(item.get("today_message_count") or 0)), -(int(item.get("message_count") or 0)), str(item["group_id"])))  # type: ignore[call-overload]
    return {
        "groups": items,
        "startup_defaults": {
            "ingest_group_ids": None if startup_ingest is None else sorted(startup_ingest),
            "reply_group_ids": sorted(startup_reply) if startup_reply else [],
            "private_reply_user_ids": sorted(startup_private) if startup_private else [],
        },
        "today_user_reply_counts": daily_counts["users"],
    }


def trigger_onebot_backfill(
    health_url: str | None,
    *,
    token: str | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict[str, object]]:
    """通过回环地址调用 OneBot 接收端 ``POST /admin/backfill`` 执行一次手动补采。"""

    if not health_url:
        return 404, {"error_code": "ONEBOT_NOT_CONFIGURED", "message": "未配置 TRIVAE_ONEBOT_HEALTH_URL"}
    parsed = urlsplit(health_url)
    if parsed.scheme != "http" or parsed.hostname not in _LOOPBACK_HOSTS:
        return 400, {"error_code": "ONEBOT_INVALID_URL", "message": "OneBot 控制地址仅允许本机回环 HTTP"}
    effective_token = (token if token is not None else os.environ.get(ENV_ONEBOT_TOKEN, "")).strip()
    if not effective_token:
        return 400, {"error_code": "ONEBOT_TOKEN_MISSING", "message": f"未配置 {ENV_ONEBOT_TOKEN}，无法鉴权调用补采"}

    netloc = parsed.netloc
    target_url = f"http://{netloc}/admin/backfill"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        target_url,
        data=b"{}",
        method="POST",
        headers={
            "Authorization": f"Bearer {effective_token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(65_536)
            return int(getattr(resp, "status", 200)), json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            body = json.loads(exc.read(16_384).decode("utf-8"))
            detail = str(body.get("detail") or body)
        except Exception:  # noqa: BLE001
            detail = str(exc.reason)
        return exc.code, {"error_code": f"ONEBOT_HTTP_{exc.code}", "message": detail}
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return 503, {"error_code": "ONEBOT_UNREACHABLE", "message": f"无法连接 OneBot 服务：{type(exc).__name__}"}


class SemanticUpdateRunner:
    """后台异步执行单实例向量增量更新；在工作线程独立构造 Application 保证 SQLite 写事务与线程归属一致。"""

    def __init__(self, database_path: Path, control_store: RuntimeControlStore) -> None:
        self._database_path = database_path
        self._control_store = control_store
        self._lock = threading.RLock()
        self._running = False
        self._last_started_at_ms: int | None = None
        self._last_finished_at_ms: int | None = None
        self._last_result: dict[str, object] | None = None
        self._last_error: str | None = None

    def _status_unlocked(self) -> dict[str, object]:
        return {
            "running": self._running,
            "last_started_at_ms": self._last_started_at_ms,
            "last_finished_at_ms": self._last_finished_at_ms,
            "last_result": self._last_result,
            "last_error": self._last_error,
        }

    def status(self) -> dict[str, object]:
        with self._lock:
            return self._status_unlocked()

    def trigger(self) -> tuple[bool, dict[str, object]]:
        with self._lock:
            if self._running:
                return False, self._status_unlocked()
            self._running = True
            self._last_started_at_ms = int(time.time() * 1000)
            self._last_error = None
            snapshot = self._status_unlocked()

        def _worker() -> None:
            try:
                self._control_store.record_event(
                    level="info", category="semantic", message="后台手动触发向量增量更新"
                )
                with create_application(self._database_path, control_store=self._control_store) as worker_app:
                    stats = worker_app.update_semantic_index()
                result: dict[str, object] = {
                    "status": "completed",
                    "chunk_count": stats.chunk_count,
                    "indexed_message_count": stats.indexed_message_count,
                    "reused_chunks": getattr(stats, "reused_chunks", None),
                    "embedded_chunks": getattr(stats, "embedded_chunks", None),
                }
                with self._lock:
                    self._last_result = result
                    self._last_finished_at_ms = int(time.time() * 1000)
                    self._running = False
                self._control_store.record_event(
                    level="info",
                    category="semantic",
                    message=f"向量增量更新完成（已索引 {stats.indexed_message_count} 条，{stats.chunk_count} 块）",
                    detail=result,
                )
            except Exception as exc:  # noqa: BLE001
                err_msg = f"{type(exc).__name__}: {exc}"
                with self._lock:
                    self._last_error = err_msg
                    self._last_finished_at_ms = int(time.time() * 1000)
                    self._running = False
                self._control_store.record_event(
                    level="error",
                    category="semantic",
                    message=f"向量增量更新失败：{type(exc).__name__}",
                    detail={"error": err_msg},
                )

        threading.Thread(target=_worker, name="trivae-admin-semantic", daemon=True).start()
        return True, snapshot


def _resolve_mail_env_map() -> tuple[dict[str, str], str | None]:
    env_map = dict(os.environ)
    if env_map.get(ENV_ADMIN_DISABLE_MAIL_ENV_FILES, "").strip().lower() in {"1", "true", "yes"}:
        return env_map, None
    for candidate_name in (".env.alert", ".env.digest"):
        candidate = Path.cwd() / candidate_name
        if candidate.is_file():
            try:
                load_environment_file(candidate, environ=env_map)
                return env_map, candidate_name
            except Exception:  # noqa: BLE001
                continue
    return env_map, None


def collect_notifications_status() -> dict[str, object]:
    """读取邮件告警/晚报配置摘要（不暴露任何密码）及最近巡检状态。"""

    env_map, source_file = _resolve_mail_env_map()
    mail_configured = False
    recipient: str | None = None
    smtp_host: str | None = None
    mail_error: str | None = None
    try:
        settings = MailSettings.from_environment(env_map)
        mail_configured = True
        recipient = settings.recipient
        smtp_host = settings.host
    except Exception as exc:  # noqa: BLE001
        mail_error = str(exc)

    monitor_state: dict[str, Any] = {}
    state_path = Path.cwd() / DEFAULT_ONEBOT_MONITOR_STATE_PATH
    if state_path.is_file():
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                monitor_state = raw
        except (OSError, json.JSONDecodeError):
            monitor_state = {}

    return {
        "mail_configured": mail_configured,
        "mail_env_source": source_file,
        "recipient": recipient,
        "smtp_host": smtp_host,
        "mail_error": mail_error,
        "monitor_state": monitor_state,
    }


def send_admin_test_mail(control_store: RuntimeControlStore) -> dict[str, object]:
    """复用 Trivae 正式 SMTP 通道发送一封后台测试邮件。"""

    env_map, _ = _resolve_mail_env_map()
    settings = MailSettings.from_environment(env_map)
    now_str = datetime.now(TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")
    try:
        message_id = send_digest_mail(
            settings=settings,
            subject="【Trivae 后台测试】SMTP 邮件告警通道正常",
            text=f"这是一封由 Trivae 管理后台触发的测试邮件。\n发送时间：{now_str}\nSMTP 服务器：{settings.host}\n",
            document=f"<p>这是一封由 <strong>Trivae 管理后台</strong> 触发的测试邮件。</p><p>发送时间：{now_str}</p>",
        )
    except MailNotSubmittedError as exc:
        control_store.record_event(level="error", category="mail", message=f"测试邮件发送失败：{exc}")
        raise
    control_store.record_event(
        level="info",
        category="mail",
        message=f"已向 {settings.recipient} 发送测试邮件",
        detail={"message_id": message_id},
    )
    return {"status": "sent", "recipient": settings.recipient, "message_id": message_id}


__all__ = [
    "SemanticUpdateRunner",
    "collect_groups_dashboard",
    "collect_notifications_status",
    "send_admin_test_mail",
    "trigger_onebot_backfill",
]
