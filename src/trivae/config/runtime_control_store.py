"""运行时控制面 SQLite 持久化（伴生库 ``<db_name>.control.sqlite3``）。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

from trivae.config.runtime_control import (
    RuntimeControlConfig,
    RuntimeControlError,
    default_control_database_path,
    today_date_key,
    validate_model_references,
)
from trivae.data.storage.sqlite_pragmas import configure_sqlite_connection
from trivae.digest.contracts import TIMEZONE

_VALID_EVENT_LEVELS = frozenset({"info", "warning", "error"})
_MAX_SYSTEM_EVENTS = 500

CONTROL_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runtime_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    version INTEGER NOT NULL DEFAULT 1,
    config_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_reply_usage (
    date_key TEXT NOT NULL,
    scope_type TEXT NOT NULL CHECK (scope_type IN ('group', 'user')),
    scope_id TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (date_key, scope_type, scope_id)
);

CREATE TABLE IF NOT EXISTS system_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at_ms INTEGER NOT NULL,
    level TEXT NOT NULL,
    category TEXT NOT NULL,
    message TEXT NOT NULL,
    detail_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_system_events_created ON system_events(created_at_ms DESC, event_id DESC);
CREATE INDEX IF NOT EXISTS idx_daily_reply_usage_date ON daily_reply_usage(date_key, scope_type);
"""


def _now_iso() -> str:
    return datetime.now(TIMEZONE).isoformat(timespec="seconds")


class RuntimeControlStore:
    """伴生控制面 SQLite 存储：动态配置、每日回复配额与系统运行事件。"""

    def __init__(self, database_path: Path) -> None:
        database_path.parent.mkdir(parents=True, exist_ok=True)
        self.database_path = database_path
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(str(database_path), check_same_thread=False)
        configure_sqlite_connection(self._connection, readonly=False, cache_kb=4_096, mmap_bytes=0)
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._connection.executescript(CONTROL_SCHEMA_SQL)
        self._connection.commit()
        self._cached_data_version: int | None = None
        self._cached_config: RuntimeControlConfig | None = None
        self._closed = False

    @classmethod
    def for_canonical_database(cls, canonical_database_path: Path) -> RuntimeControlStore:
        return cls(default_control_database_path(canonical_database_path))

    def read_config(self) -> RuntimeControlConfig:
        """基于 SQLite data_version 缓存读取最新配置，跨进程写入后自动刷新。"""

        with self._lock:
            self._ensure_open()
            data_version = int(self._connection.execute("PRAGMA data_version").fetchone()[0])
            if self._cached_config is not None and self._cached_data_version == data_version:
                return self._cached_config
            row = self._connection.execute(
                "SELECT version, config_json, updated_at FROM runtime_config WHERE id = 1"
            ).fetchone()
            if row is None:
                config = RuntimeControlConfig()
            else:
                raw = json.loads(str(row["config_json"]))
                config = RuntimeControlConfig.from_dict(
                    raw,
                    version=int(row["version"]),
                    updated_at=str(row["updated_at"]),
                )
            self._cached_data_version = data_version
            self._cached_config = config
            return config

    def save_config(
        self,
        config: RuntimeControlConfig,
        *,
        validate_models: bool = True,
        environ: Mapping[str, str] | None = None,
    ) -> RuntimeControlConfig:
        """原子保存控制面配置并递增版本号。"""

        if validate_models:
            validate_model_references(config, environ=environ)
        payload = json.dumps(
            {"models": config.models.to_dict(), "onebot": config.onebot.to_dict()},
            ensure_ascii=False,
            sort_keys=True,
        )
        now = _now_iso()
        with self._lock:
            self._ensure_open()
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                row = self._connection.execute("SELECT version FROM runtime_config WHERE id = 1").fetchone()
                next_version = 1 if row is None else int(row["version"]) + 1
                self._connection.execute(
                    """
                    INSERT INTO runtime_config(id, version, config_json, updated_at)
                    VALUES (1, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        version = excluded.version,
                        config_json = excluded.config_json,
                        updated_at = excluded.updated_at
                    """,
                    (next_version, payload, now),
                )
                self._connection.commit()
            except Exception:
                self._connection.rollback()
                raise
            saved = RuntimeControlConfig(
                models=config.models,
                onebot=config.onebot,
                version=next_version,
                updated_at=now,
            )
            # 提交后失效缓存而非采样提交后的 data_version，避免并发提交窗口缓存旧快照。
            self._cached_data_version = None
            self._cached_config = None
            return saved

    def update_config(
        self,
        patch: Mapping[str, Any],
        *,
        validate_models: bool = True,
        environ: Mapping[str, str] | None = None,
    ) -> RuntimeControlConfig:
        """在同一 BEGIN IMMEDIATE 写事务内读取、合并、校验并提交控制面配置，防止并发更新丢失。"""

        if not isinstance(patch, Mapping):
            raise RuntimeControlError("config patch must be an object")
        with self._lock:
            self._ensure_open()
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                row = self._connection.execute(
                    "SELECT version, config_json, updated_at FROM runtime_config WHERE id = 1"
                ).fetchone()
                if row is None:
                    current = RuntimeControlConfig()
                    next_version = 1
                else:
                    raw = json.loads(str(row["config_json"]))
                    current = RuntimeControlConfig.from_dict(
                        raw,
                        version=int(row["version"]),
                        updated_at=str(row["updated_at"]),
                    )
                    next_version = int(row["version"]) + 1

                models_dict: dict[str, Any] = dict(current.models.to_dict())
                if "models" in patch:
                    raw_models = patch["models"]
                    if not isinstance(raw_models, Mapping):
                        raise RuntimeControlError("models patch must be an object")
                    models_dict.update(raw_models)

                onebot_dict: dict[str, Any] = dict(current.onebot.to_dict())
                existing_groups: dict[str, Any] = dict(cast(Mapping[str, Any], onebot_dict.get("groups") or {}))
                if "onebot" in patch:
                    raw_onebot = patch["onebot"]
                    if not isinstance(raw_onebot, Mapping):
                        raise RuntimeControlError("onebot patch must be an object")
                    for key, value in raw_onebot.items():
                        if key == "groups":
                            if not isinstance(value, Mapping):
                                raise RuntimeControlError("onebot.groups patch must be an object")
                            for raw_gid, raw_rule in value.items():
                                gid = str(raw_gid).strip()
                                if raw_rule is None:
                                    existing_groups.pop(gid, None)
                                elif isinstance(raw_rule, Mapping):
                                    merged_rule = dict(existing_groups.get(gid) or {})
                                    merged_rule.update(raw_rule)
                                    existing_groups[gid] = merged_rule
                                else:
                                    raise RuntimeControlError(f"groups[{gid}] patch must be an object or null")
                        else:
                            onebot_dict[key] = value
                onebot_dict["groups"] = existing_groups

                next_config = RuntimeControlConfig.from_dict({"models": models_dict, "onebot": onebot_dict})
                if validate_models:
                    validate_model_references(next_config, environ=environ)

                payload = json.dumps(
                    {"models": next_config.models.to_dict(), "onebot": next_config.onebot.to_dict()},
                    ensure_ascii=False,
                    sort_keys=True,
                )
                now = _now_iso()
                self._connection.execute(
                    """
                    INSERT INTO runtime_config(id, version, config_json, updated_at)
                    VALUES (1, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        version = excluded.version,
                        config_json = excluded.config_json,
                        updated_at = excluded.updated_at
                    """,
                    (next_version, payload, now),
                )
                self._connection.commit()
            except Exception:
                self._connection.rollback()
                raise
            saved = RuntimeControlConfig(
                models=next_config.models,
                onebot=next_config.onebot,
                version=next_version,
                updated_at=now,
            )
            self._cached_data_version = None
            self._cached_config = None
            return saved

    def check_and_record_daily_reply(
        self,
        *,
        group_id: str | None,
        user_id: str,
        group_limit: int | None,
        user_limit: int | None,
        date_key: str | None = None,
    ) -> tuple[bool, str | None]:
        """原子校验并累加单日群/用户回复次数，超限时返回拒绝原因。"""

        day = date_key or today_date_key()
        now = _now_iso()
        with self._lock:
            self._ensure_open()
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                if group_id is not None and group_limit is not None:
                    if self._read_usage_count(day, "group", group_id) >= group_limit:
                        self._connection.rollback()
                        return False, "group_daily_limit"
                if user_limit is not None:
                    if self._read_usage_count(day, "user", user_id) >= user_limit:
                        self._connection.rollback()
                        return False, "user_daily_limit"
                if group_id is not None:
                    self._increment_usage_count(day, "group", group_id, now)
                self._increment_usage_count(day, "user", user_id, now)
                self._connection.commit()
                return True, None
            except Exception:
                self._connection.rollback()
                raise

    def _read_usage_count(self, date_key: str, scope_type: str, scope_id: str) -> int:
        row = self._connection.execute(
            "SELECT count FROM daily_reply_usage WHERE date_key = ? AND scope_type = ? AND scope_id = ?",
            (date_key, scope_type, scope_id),
        ).fetchone()
        return 0 if row is None else int(row["count"])

    def _increment_usage_count(self, date_key: str, scope_type: str, scope_id: str, now: str) -> None:
        self._connection.execute(
            """
            INSERT INTO daily_reply_usage(date_key, scope_type, scope_id, count, updated_at)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(date_key, scope_type, scope_id) DO UPDATE SET
                count = count + 1,
                updated_at = excluded.updated_at
            """,
            (date_key, scope_type, scope_id, now),
        )

    def daily_reply_counts(self, date_key: str | None = None) -> dict[str, dict[str, int]]:
        day = date_key or today_date_key()
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                "SELECT scope_type, scope_id, count FROM daily_reply_usage WHERE date_key = ?",
                (day,),
            ).fetchall()
        groups: dict[str, int] = {}
        users: dict[str, int] = {}
        for row in rows:
            target = groups if row["scope_type"] == "group" else users
            target[str(row["scope_id"])] = int(row["count"])
        return {"groups": groups, "users": users}

    def daily_reply_history(self, *, days: int = 7) -> list[dict[str, object]]:
        bounded = max(1, min(days, 30))
        cutoff = (datetime.now(TIMEZONE).date() - timedelta(days=bounded - 1)).strftime("%Y-%m-%d")
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                """
                SELECT date_key, scope_type, scope_id, count
                FROM daily_reply_usage
                WHERE date_key >= ?
                ORDER BY date_key DESC, count DESC
                """,
                (cutoff,),
            ).fetchall()
        return [
            {
                "date": str(row["date_key"]),
                "scope_type": str(row["scope_type"]),
                "scope_id": str(row["scope_id"]),
                "count": int(row["count"]),
            }
            for row in rows
        ]

    def record_event(
        self,
        *,
        level: Literal["info", "warning", "error"],
        category: str,
        message: str,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        """记录精简系统运行事件，自动裁剪超出上限的历史条目。"""

        safe_level = level if level in _VALID_EVENT_LEVELS else "info"
        now_ms = int(time.time() * 1000)
        detail_json = None if detail is None else json.dumps(detail, ensure_ascii=False, sort_keys=True)
        with self._lock:
            self._ensure_open()
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                self._connection.execute(
                    """
                    INSERT INTO system_events(created_at_ms, level, category, message, detail_json)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (now_ms, safe_level, category.strip() or "system", message.strip(), detail_json),
                )
                self._connection.execute(
                    """
                    DELETE FROM system_events
                    WHERE event_id NOT IN (
                        SELECT event_id FROM system_events ORDER BY event_id DESC LIMIT ?
                    )
                    """,
                    (_MAX_SYSTEM_EVENTS,),
                )
                self._connection.commit()
            except Exception:
                self._connection.rollback()
                raise

    def list_events(
        self,
        *,
        limit: int = 50,
        category: str | None = None,
        level: str | None = None,
    ) -> list[dict[str, object]]:
        bounded = max(1, min(limit, 200))
        clauses: list[str] = []
        params: list[object] = []
        if category:
            clauses.append("category = ?")
            params.append(category.strip())
        if level:
            clauses.append("level = ?")
            params.append(level.strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(bounded)
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                f"""
                SELECT event_id, created_at_ms, level, category, message, detail_json
                FROM system_events
                {where}
                ORDER BY created_at_ms DESC, event_id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        result: list[dict[str, object]] = []
        for row in rows:
            detail_val: object = None
            if row["detail_json"]:
                try:
                    detail_val = json.loads(str(row["detail_json"]))
                except json.JSONDecodeError:
                    detail_val = None
            result.append({
                "event_id": int(row["event_id"]),
                "created_at_ms": int(row["created_at_ms"]),
                "level": str(row["level"]),
                "category": str(row["category"]),
                "message": str(row["message"]),
                "detail": detail_val,
            })
        return result

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._connection.close()

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeControlError("runtime control store is closed")


__all__ = ["CONTROL_SCHEMA_SQL", "RuntimeControlStore"]
