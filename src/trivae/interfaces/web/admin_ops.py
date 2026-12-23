"""后台运维与分群看板操作：分群入库/索引聚合、手动补采、后台向量增量更新与邮件告警检测。"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlsplit

import httpx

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
from trivae.data.storage.sqlite_pragmas import configure_sqlite_connection, read_snapshot
from trivae.digest.contracts import TIMEZONE
from trivae.digest.mail import MailNotSubmittedError, MailSettings, send_digest_mail
from trivae.interfaces.onebot_directory import DEFAULT_ONEBOT_HEALTH_URL, directory_signature
from trivae.interfaces.onebot_reply import coerce_positive_id, parse_id_allowlist
from trivae.retrieval.semantic.builder import probe_semantic_lock_busy

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
ENV_ADMIN_DISABLE_MAIL_ENV_FILES = "TRIVAE_ADMIN_DISABLE_MAIL_ENV_FILES"


def _today_start_ms(now: datetime | None = None) -> int:
    current = datetime.now(TIMEZONE) if now is None else now.astimezone(TIMEZONE)
    return int(current.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)


def _parse_env_ids(env_name: str) -> frozenset[str] | None:
    raw = os.environ.get(env_name)
    return parse_id_allowlist(None, raw, cli_flag="", env_name=env_name, label=env_name)


def _read_synced_session_counts(conn: sqlite3.Connection) -> dict[str, int] | None:
    """仅当分群计数表与 canonical_revision 同快照对齐时启用 O(1) 读取，否则回退实时统计。"""

    try:
        meta = dict(
            conn.execute(
                "SELECT key, value FROM trivae_derived_meta "
                "WHERE key IN ('canonical_revision', 'session_message_counts_revision')"
            ).fetchall()
        )
        if "canonical_revision" not in meta or meta.get("session_message_counts_revision") != meta["canonical_revision"]:
            return None
        rows = conn.execute("SELECT session_id, message_count FROM session_message_counts").fetchall()
        return {str(row["session_id"]): int(row["message_count"]) for row in rows}
    except sqlite3.OperationalError:
        return None


def _read_per_session_canonical_stats(
    canonical_db_path: Path,
    today_start_ms: int,
) -> dict[str, dict[str, int | None]]:
    """优先复用 O(1) 分群计数表 + 独立 MIN/MAX B-Tree 端点定位 + 今日增量范围扫描，避免冷盘全索引 COUNT(*)。"""

    if not canonical_db_path.is_file():
        return {}
    uri = f"file:{quote(str(canonical_db_path.resolve()), safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    configure_sqlite_connection(conn, readonly=True, cache_kb=4_096, mmap_bytes=0)
    try:
        with read_snapshot(conn):
            session_rows = conn.execute("SELECT session_id FROM chat_sessions").fetchall()
            synced_counts = _read_synced_session_counts(conn)
            stats: dict[str, dict[str, int | None]] = {}
            for (session_id,) in session_rows:
                sid = str(session_id)
                if synced_counts is not None:
                    message_count = synced_counts.get(sid, 0)
                    if message_count == 0:
                        stats[sid] = {
                            "message_count": 0,
                            "earliest_timestamp_ms": None,
                            "latest_timestamp_ms": None,
                            "today_message_count": 0,
                        }
                        continue
                    min_row = conn.execute("SELECT MIN(timestamp) AS ts FROM messages WHERE session_id = ?", (sid,)).fetchone()
                    max_row = conn.execute("SELECT MAX(timestamp) AS ts FROM messages WHERE session_id = ?", (sid,)).fetchone()
                    today_row = conn.execute(
                        "SELECT COUNT(*) AS cnt FROM messages WHERE session_id = ? AND timestamp >= ?",
                        (sid, today_start_ms),
                    ).fetchone()
                    stats[sid] = {
                        "message_count": message_count,
                        "earliest_timestamp_ms": None if min_row is None or min_row["ts"] is None else int(min_row["ts"]),
                        "latest_timestamp_ms": None if max_row is None or max_row["ts"] is None else int(max_row["ts"]),
                        "today_message_count": 0 if today_row is None else int(today_row["cnt"]),
                    }
                    continue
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
    finally:
        if conn is not None:
            conn.close()


def collect_group_stats(path: Path) -> dict[str, dict[str, int | None]]:
    stats = _read_per_session_canonical_stats(path, _today_start_ms())
    semantic = _read_per_session_semantic_stats(path)
    for sid, item in stats.items():
        item.update(semantic.get(sid, {"semantic_chunk_count": 0, "semantic_latest_timestamp_ms": None}))
    return stats


def collect_groups_dashboard(
    application: TrivaeApplication,
    control_store: RuntimeControlStore,
    *,
    include_stats: bool = True,
    directory: dict[str, Any] | None = None,
) -> dict[str, object]:
    """目录只读会话元数据与策略，实时目录成功时以接收端的启动参数为准。"""
    config = control_store.read_config()
    daily_counts = control_store.daily_reply_counts(today_date_key())
    if directory is None:
        ingest = _parse_env_ids(ENV_ONEBOT_GROUP_IDS)
        defaults = {
            "ingest_group_ids": sorted(ingest or ()),
            "reply_group_ids": sorted(_parse_env_ids(ENV_ONEBOT_REPLY_GROUP_IDS) or ()),
            "private_reply_user_ids": sorted(_parse_env_ids(ENV_ONEBOT_REPLY_PRIVATE_USER_IDS) or ()),
        }
        live: dict[str, str] = {}
    else:
        defaults = directory["startup_defaults"]
        live = {row["group_id"]: row["name"] for row in directory["groups"]}
    startup_ingest = defaults["ingest_group_ids"]
    startup_reply = set(defaults["reply_group_ids"] or ())
    sessions = {
        s.external_chat_id: s for s in application.list_sessions()
        if s.platform == "qq" and s.chat_type == "group" and coerce_positive_id(s.external_chat_id)
    }
    known = set(sessions) | set(config.onebot.groups) | set(startup_ingest or ()) | startup_reply | set(live)
    stats = collect_group_stats(application.store.database_path) if include_stats else {}
    items: list[dict[str, Any]] = []
    for gid in known:
        session = sessions.get(gid)
        sid = session.session_id if session else f"qq:{gid}"
        rule = config.onebot.groups.get(gid, GroupControlRule())
        item: dict[str, Any] = {
            "group_id": gid,
            "session_id": sid,
            "name": live.get(gid) or (session.name if session else gid),
            "platform": "qq",
            "chat_type": "group",
            "in_qq": gid in live if directory is not None else None,
            "has_session": session is not None,
            "is_custom_rule": gid in config.onebot.groups,
            "rule": {
                **rule.to_dict(),
                "ingest_enabled": rule.should_ingest(gid, startup_ingest),
                "digest_enabled": rule.should_digest(),
                "digest_priority": rule.effective_digest_priority(),
                "reply_mode": rule.effective_reply_mode(gid, startup_reply),
            },
            "today_reply_count": daily_counts["groups"].get(gid, 0),
        }
        if include_stats:
            item.update(stats.get(sid, {
                "message_count": 0, "today_message_count": 0, "earliest_timestamp_ms": None,
                "latest_timestamp_ms": None, "semantic_chunk_count": 0, "semantic_latest_timestamp_ms": None,
            }))
        items.append(item)
    items.sort(key=lambda item: (
        item["in_qq"] is False, -item.get("today_message_count", 0), -item.get("message_count", 0),
        item["name"], item["group_id"],
    ))
    return {
        "groups": items, "startup_defaults": defaults, "today_user_reply_counts": daily_counts["users"],
        "onebot": config.onebot.to_dict(),
    }


def onebot_admin_action(
    health_url: str | None, action: Literal["backfill", "groups"],
) -> tuple[int, dict[str, Any]]:
    """仅向配置的本机接收服务发送凭证，禁用代理及重定向。"""
    token = os.environ.get(ENV_ONEBOT_TOKEN, "").strip()
    if not health_url and action == "groups" and token:
        health_url = DEFAULT_ONEBOT_HEALTH_URL
    if not health_url:
        return 404, {"error_code": "ONEBOT_NOT_CONFIGURED", "message": "尚未连接 QQ 接收服务"}
    parsed = urlsplit(health_url)
    if parsed.scheme != "http" or parsed.hostname not in _LOOPBACK_HOSTS or parsed.username is not None:
        return 400, {"error_code": "ONEBOT_INVALID_URL", "message": "OneBot 控制地址仅允许本机回环 HTTP"}
    if not token:
        return 400, {"error_code": "ONEBOT_TOKEN_MISSING", "message": f"未配置 {ENV_ONEBOT_TOKEN}"}
    headers = {"Authorization": f"Bearer {token}"}
    if action == "groups":
        stamp = str(int(time.time()))
        headers = {"x-trivae-time": stamp, "x-trivae-groups": directory_signature(token, stamp)}
    try:
        resp = httpx.post(
            f"http://{parsed.netloc}/admin/{action}", headers=headers,
            json={}, timeout=4 if action == "groups" else 30, trust_env=False, follow_redirects=False,
        )
        if not resp.is_success:
            message = {
                401: "OneBot 令牌不匹配", 404: "请更新并重启 OneBot 接收服务",
                409: "QQ 未连接，请检查 NapCat 登录状态" if action == "groups" else "请检查 QQ 连接、采集范围或补采任务",
            }.get(resp.status_code, "OneBot 服务暂时无法完成请求")
            return max(400, resp.status_code), {"error_code": f"ONEBOT_HTTP_{resp.status_code}", "message": message}
        body = resp.json()
        if not isinstance(body, dict) or (action == "groups" and (
            not isinstance(body.get("groups"), list) or not isinstance(body.get("startup_defaults"), dict)
        )):
            raise ValueError("invalid OneBot result")
        return resp.status_code, body
    except (httpx.HTTPError, ValueError, OSError) as exc:
        return 503, {"error_code": "ONEBOT_UNREACHABLE", "message": f"无法连接 OneBot 服务：{type(exc).__name__}"}


SemanticJobMode = Literal["update", "rebuild", "resume"]
VALID_SEMANTIC_MODES = frozenset({"update", "rebuild", "resume"})
_SEMANTIC_MODE_LABELS: dict[str, str] = {
    "update": "增量更新",
    "rebuild": "全量重建",
    "resume": "断点续建",
}


class SemanticUpdateRunner:
    """后台异步执行单实例向量索引任务（增量更新 / 断点续建 / 全量重建）。"""

    def __init__(self, database_path: Path, control_store: RuntimeControlStore) -> None:
        self._database_path = database_path
        self._semantic_path = database_path.with_name(f"{database_path.stem}.semantic.sqlite3")
        self._control_store = control_store
        self._lock = threading.RLock()
        self._running = False
        self._mode: SemanticJobMode | None = None
        self._last_started_at_ms: int | None = None
        self._last_finished_at_ms: int | None = None
        self._last_result: dict[str, object] | None = None
        self._last_error: str | None = None

    def _status_unlocked(self) -> dict[str, object]:
        return {
            "running": self._running,
            "external_running": (not self._running) and probe_semantic_lock_busy(self._semantic_path),
            "mode": self._mode,
            "last_started_at_ms": self._last_started_at_ms,
            "last_finished_at_ms": self._last_finished_at_ms,
            "last_result": self._last_result,
            "last_error": self._last_error,
        }

    def status(self) -> dict[str, object]:
        with self._lock:
            return self._status_unlocked()

    def trigger(self, *, mode: SemanticJobMode = "update") -> tuple[bool, dict[str, object]]:
        if mode not in VALID_SEMANTIC_MODES:
            raise ValueError(f"unsupported semantic mode: {mode!r}")
        label = _SEMANTIC_MODE_LABELS[mode]
        with self._lock:
            if self._running or probe_semantic_lock_busy(self._semantic_path):
                return False, self._status_unlocked()
            self._running = True
            self._mode = mode
            self._last_started_at_ms = int(time.time() * 1000)
            self._last_error = None
            snapshot = self._status_unlocked()

        def _worker() -> None:
            try:
                self._control_store.record_event(
                    level="info", category="semantic", message=f"后台手动触发向量索引{label}"
                )
                with create_application(self._database_path, control_store=self._control_store) as worker_app:
                    with worker_app.read_snapshot():
                        if mode == "update":
                            stats = worker_app.update_semantic_index()
                        else:
                            stats = worker_app.rebuild_semantic_index(resume=(mode == "resume"))
                        integrity = worker_app.validate_semantic_index()
                integrity_status = getattr(integrity, "status", "valid")
                result: dict[str, object] = {
                    "status": "completed" if integrity_status == "valid" else str(integrity_status),
                    "mode": mode,
                    "chunk_count": stats.chunk_count,
                    "indexed_message_count": stats.indexed_message_count,
                    "reused_chunks": stats.reused_chunk_count,
                    "embedded_chunks": stats.embedding_count,
                    "integrity_status": integrity_status,
                }
                err_msg = None if integrity_status == "valid" else f"索引完整性校验未通过：{integrity_status}"
                with self._lock:
                    self._last_result = result
                    self._last_error = err_msg
                    self._last_finished_at_ms = int(time.time() * 1000)
                    self._running = False
                self._control_store.record_event(
                    level="warning" if err_msg else "info",
                    category="semantic",
                    message=(
                        f"向量索引{label}完成但校验异常（{integrity_status}）"
                        if err_msg
                        else f"向量索引{label}完成（已索引 {stats.indexed_message_count} 条，{stats.chunk_count} 块）"
                    ),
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
                    message=f"向量索引{label}失败：{type(exc).__name__}",
                    detail={"error": err_msg, "mode": mode},
                )

        threading.Thread(target=_worker, name=f"trivae-admin-semantic-{mode}", daemon=True).start()
        return True, snapshot


def _resolve_mail_env_map(
    *, env_files: tuple[str, ...] = (".env.alert", ".env.digest")
) -> tuple[dict[str, str], str | None]:
    env_map = dict(os.environ)
    if env_map.get(ENV_ADMIN_DISABLE_MAIL_ENV_FILES, "").strip().lower() in {"1", "true", "yes"}:
        return env_map, None
    for candidate_name in env_files:
        candidate = Path.cwd() / candidate_name
        if candidate.is_file():
            # 配置文件存在但语法损坏时必须显式报错，绝不静默退化到另一用途的发件配置。
            load_environment_file(candidate, environ=env_map)
            return env_map, candidate_name
    return env_map, None


def resolve_mail_settings(*, env_files: tuple[str, ...] = (".env.alert", ".env.digest")) -> MailSettings:
    """解析邮件 SMTP 配置；日报与告警按各自隔离的文件列表加载，不串用收件人。"""

    env_map, _ = _resolve_mail_env_map(env_files=env_files)
    return MailSettings.from_environment(env_map)


def collect_notifications_status() -> dict[str, object]:
    """读取邮件告警/晚报配置摘要（不暴露任何密码）及最近巡检状态。"""

    mail_configured = False
    source_file: str | None = None
    recipient: str | None = None
    smtp_host: str | None = None
    mail_error: str | None = None
    try:
        env_map, source_file = _resolve_mail_env_map()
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
    "SemanticJobMode",
    "SemanticUpdateRunner",
    "VALID_SEMANTIC_MODES",
    "collect_groups_dashboard",
    "collect_notifications_status",
    "resolve_mail_settings",
    "send_admin_test_mail",
    "onebot_admin_action",
]
