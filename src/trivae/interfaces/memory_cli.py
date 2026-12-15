"""长期记忆 CLI：离线蒸馏、查询列表、按天过期清理与版本回滚。"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Literal, cast

from trivae.config.dotenv import load_environment_file
from trivae.config.runtime_control import (
    ENV_ONEBOT_GROUP_IDS,
    RuntimeControlConfig,
    default_control_database_path,
    effective_ingest_group_ids,
)
from trivae.config.settings import load_settings
from trivae.memory.contracts import (
    BEIJING_TZ,
    DEFAULT_DYNAMIC_TTL_DAYS,
    DEFAULT_PRACTICE_TTL_DAYS,
    DistillConfig,
    MemoryStatus,
)
from trivae.memory.distiller import MemoryDistiller
from trivae.memory.episodes import cap_episodes, read_session_messages, segment_episodes
from trivae.memory.store import SQLiteMemoryStore, ensure_separate_memory_database, list_entries_readonly
from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter


def configure_memory_parser(subparsers: Any) -> None:
    """注册 `trivae memory` 子命令，不加载模型或初始化数据库。"""

    parser = subparsers.add_parser("memory", help="Distill, inspect, expire, and roll back long-term group memories")
    commands = parser.add_subparsers(dest="memory_command", required=True)

    distill = commands.add_parser("distill", help="Distill recent group discussions into structured memory entries")
    distill.add_argument("--database", type=Path, default=Path("data/trivae.sqlite3"), help="Read-only Canonical Store")
    distill.add_argument("--memory-database", type=Path, default=None, help="Derived memory SQLite path")
    distill.add_argument("--session-id", required=True, help="Target group session_id (e.g. qq:337574945)")
    distill.add_argument("--days", type=int, default=7, help="Lookback days anchored to latest message in session")
    distill.add_argument("--max-episodes", type=int, default=10, help="Hard cap on episodes sent to LLM per run")
    distill.add_argument("--model", default=None, help="Named model profile; defaults to web profile (deepseek-flash)")
    distill.add_argument("--initial-status", choices=("active", "draft"), default="active")
    distill.add_argument("--dynamic-ttl-days", type=int, default=DEFAULT_DYNAMIC_TTL_DAYS)
    distill.add_argument("--practice-ttl-days", type=int, default=DEFAULT_PRACTICE_TTL_DAYS)
    distill.add_argument("--dry-run", action="store_true", help="Run segmentation/distillation without writing memory DB")
    distill.add_argument("--env-file", type=Path, default=None)

    distill_all = commands.add_parser(
        "distill-all", help="Distill recent discussions across active/enabled groups (suitable for daily systemd timer)"
    )
    distill_all.add_argument("--database", type=Path, default=Path("data/trivae.sqlite3"))
    distill_all.add_argument("--memory-database", type=Path, default=None)
    distill_all.add_argument("--days", type=int, default=2, help="Lookback days from current Beijing time")
    distill_all.add_argument("--max-episodes", type=int, default=6, help="Hard cap on episodes per group")
    distill_all.add_argument("--model", default=None, help="Named model profile; defaults to web profile")
    distill_all.add_argument("--initial-status", choices=("active", "draft"), default="active")
    distill_all.add_argument("--dynamic-ttl-days", type=int, default=DEFAULT_DYNAMIC_TTL_DAYS)
    distill_all.add_argument("--practice-ttl-days", type=int, default=DEFAULT_PRACTICE_TTL_DAYS)
    distill_all.add_argument("--expire", action="store_true", help="Also expire stale active entries after distillation")
    distill_all.add_argument("--dry-run", action="store_true")
    distill_all.add_argument("--env-file", type=Path, default=None)

    listing = commands.add_parser("list", help="List persisted memory entries")
    listing.add_argument("--database", type=Path, default=Path("data/trivae.sqlite3"))
    listing.add_argument("--memory-database", type=Path, default=None)
    listing.add_argument("--session-id", default=None)
    listing.add_argument("--status", choices=("draft", "active", "superseded", "expired", "archived"), default=None)
    listing.add_argument("--limit", type=int, default=30)

    expire = commands.add_parser("expire", help="Mark stale active memory entries past their TTL as expired")
    expire.add_argument("--database", type=Path, default=Path("data/trivae.sqlite3"))
    expire.add_argument("--memory-database", type=Path, default=None)
    expire.add_argument("--today", type=date.fromisoformat, default=None, help="Reference YYYY-MM-DD (Beijing)")

    rollback = commands.add_parser("rollback", help="Roll back a memory entry to before a specific revision")
    rollback.add_argument("--database", type=Path, default=Path("data/trivae.sqlite3"))
    rollback.add_argument("--memory-database", type=Path, default=None)
    rollback.add_argument("--revision-id", type=int, required=True)


def _resolve_memory_db(database: Path, memory_database: Path | None) -> Path:
    candidate = memory_database if memory_database is not None else database.with_name(database.stem + ".memory.sqlite3")
    return ensure_separate_memory_database(database, candidate)


def _session_latest_timestamp(database: Path, session_id: str) -> int:
    uri = database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        row = connection.execute(
            "SELECT MAX(timestamp) FROM messages WHERE session_id = ? AND recalled = 0 AND system = 0",
            (session_id,),
        ).fetchone()
        if row is None or row[0] is None:
            raise ValueError(f"no messages found for session_id: {session_id}")
        return int(row[0])


async def _run_distill(args: argparse.Namespace, memory_db: Path) -> dict[str, object]:
    if args.days <= 0:
        raise ValueError("--days must be positive")
    latest_ts = _session_latest_timestamp(args.database, args.session_id)
    end_ts = latest_ts + 1
    start_ts = int((datetime.fromtimestamp(latest_ts / 1000, BEIJING_TZ) - timedelta(days=args.days)).timestamp() * 1000)

    session_name, messages = read_session_messages(
        args.database,
        session_id=args.session_id,
        start_timestamp=start_ts,
        end_timestamp=end_ts,
    )
    config = DistillConfig(
        max_episodes_per_run=args.max_episodes,
        initial_status=cast(Literal["active", "draft"], args.initial_status),
        dynamic_ttl_days=args.dynamic_ttl_days,
        practice_ttl_days=args.practice_ttl_days,
    )
    all_candidates = segment_episodes(args.session_id, session_name, messages, config=config)
    selected = cap_episodes(all_candidates, max_episodes=config.max_episodes_per_run)

    runtime: OpenAIAgentsRuntimeAdapter | None = None

    async def completion(prompt: str) -> Any:
        nonlocal runtime
        if runtime is None:
            settings = load_settings(model_id=args.model, role="web")
            runtime = OpenAIAgentsRuntimeAdapter(settings=settings)
        return await runtime.complete_text_with_observation(prompt, max_tokens_override=6144, json_mode=True)

    try:
        if args.dry_run:
            summary = await MemoryDistiller(completion, config=config).distill_episodes(
                None,
                session_id=args.session_id,
                start_timestamp=start_ts,
                end_timestamp=end_ts,
                scanned_messages=len(messages),
                episodes=selected,
                total_candidate_episodes=len(all_candidates),
                dry_run=True,
                readonly_memory_db=memory_db,
            )
            entries = list_entries_readonly(memory_db, session_id=args.session_id, limit=50)
        else:
            with _memory_lock(memory_db), SQLiteMemoryStore(memory_db) as store:
                summary = await MemoryDistiller(completion, config=config).distill_episodes(
                    store,
                    session_id=args.session_id,
                    start_timestamp=start_ts,
                    end_timestamp=end_ts,
                    scanned_messages=len(messages),
                    episodes=selected,
                    total_candidate_episodes=len(all_candidates),
                    dry_run=False,
                )
                entries = store.list_entries(session_id=args.session_id, limit=50)
    finally:
        if runtime is not None:
            await runtime.aclose()

    return {
        "session_name": session_name,
        "memory_database": str(memory_db.resolve()),
        "summary": summary.to_dict(),
        "active_entries": [e.to_dict() for e in entries if e.status == "active"],
    }


@contextmanager
def _memory_lock(memory_db: Path) -> Iterator[None]:
    """独立文件锁防止定时任务与手工命令并发蒸馏写入。"""

    memory_db.parent.mkdir(parents=True, exist_ok=True)
    with memory_db.with_suffix(".lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("另一项长期记忆蒸馏任务正在运行") from exc
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def _read_control_config_readonly(control_db: Path) -> RuntimeControlConfig | None:
    """以只读 URI 解码控制库配置，绝不触发 WAL/DDL 写入（兼容 --dry-run 与只读挂载）。"""

    if not control_db.is_file():
        return None
    with closing(sqlite3.connect(control_db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'runtime_config'"
        ).fetchone()
        if table is None:
            return None
        row = conn.execute(
            "SELECT version, config_json, updated_at FROM runtime_config WHERE id = 1"
        ).fetchone()
        if row is None:
            return RuntimeControlConfig()
        return RuntimeControlConfig.from_dict(
            json.loads(str(row["config_json"])),
            version=int(row["version"]),
            updated_at=str(row["updated_at"]),
        )


class _ReadonlyControlReader:
    def __init__(self, config: RuntimeControlConfig) -> None:
        self._config = config

    def read_config(self) -> RuntimeControlConfig:
        return self._config


def _parse_startup_group_ids() -> frozenset[str] | None:
    raw = os.environ.get(ENV_ONEBOT_GROUP_IDS, "").strip()
    if not raw:
        return None
    ids = frozenset(part.strip() for part in raw.split(",") if part.strip())
    return ids or None


def _discover_active_sessions(database: Path, *, start_ts: int, end_ts: int) -> tuple[str, ...]:
    """复用 effective_ingest_group_ids 过滤已授权群聊，并限定 chat_type='group' 排除私聊。"""

    control_config = _read_control_config_readonly(default_control_database_path(database))
    startup_ids = _parse_startup_group_ids()
    has_explicit_policy = startup_ids is not None or (control_config is not None and bool(control_config.onebot.groups))
    allowed_sessions: frozenset[str] | None = None
    if has_explicit_policy:
        reader = None if control_config is None else _ReadonlyControlReader(control_config)
        allowed_gids = effective_ingest_group_ids(
            control_store=cast(Any, reader),
            startup_allowed_group_ids=startup_ids,
        )
        allowed_sessions = frozenset(f"qq:{gid}" for gid in allowed_gids)
        if not allowed_sessions:
            # 所有群均已明确关闭采集时，严禁回退扫描全部会话。
            return ()

    uri = database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        rows = conn.execute(
            "SELECT m.session_id, COUNT(*) AS cnt "
            "FROM messages AS m JOIN chat_sessions AS s USING(session_id) "
            "WHERE m.timestamp >= ? AND m.timestamp < ? AND m.recalled = 0 AND m.system = 0 AND s.chat_type = 'group' "
            "GROUP BY m.session_id ORDER BY cnt DESC",
            (start_ts, end_ts),
        ).fetchall()
    active = [str(row[0]) for row in rows]
    if allowed_sessions is not None:
        active = [sid for sid in active if sid in allowed_sessions]
    return tuple(active)


async def _run_distill_all(args: argparse.Namespace, memory_db: Path) -> dict[str, object]:
    if args.days <= 0:
        raise ValueError("--days must be positive")
    now = datetime.now(BEIJING_TZ)
    end_ts = int(now.timestamp() * 1000) + 1
    start_ts = int((now - timedelta(days=args.days)).timestamp() * 1000)
    session_ids = _discover_active_sessions(args.database, start_ts=start_ts, end_ts=end_ts)
    config = DistillConfig(
        max_episodes_per_run=args.max_episodes,
        initial_status=cast(Literal["active", "draft"], args.initial_status),
        dynamic_ttl_days=args.dynamic_ttl_days,
        practice_ttl_days=args.practice_ttl_days,
    )

    runtime: OpenAIAgentsRuntimeAdapter | None = None

    async def completion(prompt: str) -> Any:
        nonlocal runtime
        if runtime is None:
            settings = load_settings(model_id=args.model, role="web")
            runtime = OpenAIAgentsRuntimeAdapter(settings=settings)
        return await runtime.complete_text_with_observation(prompt, max_tokens_override=6144, json_mode=True)

    runs: list[dict[str, object]] = []
    expired_count = 0
    try:
        distiller = MemoryDistiller(completion, config=config)
        if args.dry_run:
            for sid in session_ids:
                name, messages = read_session_messages(args.database, session_id=sid, start_timestamp=start_ts, end_timestamp=end_ts)
                all_cands = segment_episodes(sid, name, messages, config=config)
                selected = cap_episodes(all_cands, max_episodes=config.max_episodes_per_run)
                if not selected:
                    continue
                summary = await distiller.distill_episodes(
                    None, session_id=sid, start_timestamp=start_ts, end_timestamp=end_ts,
                    scanned_messages=len(messages), episodes=selected,
                    total_candidate_episodes=len(all_cands), dry_run=True, readonly_memory_db=memory_db,
                )
                runs.append({"session_name": name, **summary.to_dict()})
        elif session_ids or memory_db.is_file():
            with _memory_lock(memory_db), SQLiteMemoryStore(memory_db) as store:
                for sid in session_ids:
                    name, messages = read_session_messages(args.database, session_id=sid, start_timestamp=start_ts, end_timestamp=end_ts)
                    all_cands = segment_episodes(sid, name, messages, config=config)
                    selected = cap_episodes(all_cands, max_episodes=config.max_episodes_per_run)
                    if not selected:
                        continue
                    summary = await distiller.distill_episodes(
                        store, session_id=sid, start_timestamp=start_ts, end_timestamp=end_ts,
                        scanned_messages=len(messages), episodes=selected,
                        total_candidate_episodes=len(all_cands), dry_run=False,
                    )
                    runs.append({"session_name": name, **summary.to_dict()})
                if args.expire:
                    expired_count = store.expire_stale_entries()
    finally:
        if runtime is not None:
            await runtime.aclose()

    return {
        "memory_database": str(memory_db.resolve()),
        "sessions_considered": len(session_ids),
        "sessions_distilled": len(runs),
        "expired": expired_count,
        "runs": runs,
    }


def run_memory_command(args: argparse.Namespace) -> int:
    """执行 `trivae memory` 子命令。"""

    memory_db = _resolve_memory_db(args.database, args.memory_database)
    if args.memory_command == "list":
        if not memory_db.is_file():
            print(json.dumps({"status": "not_initialized", "entries": []}, ensure_ascii=False, indent=2))
            return 0
        status = cast(MemoryStatus | None, args.status)
        entries = list_entries_readonly(memory_db, session_id=args.session_id, status=status, limit=args.limit)
        print(
            json.dumps(
                {"count": len(entries), "entries": [e.to_dict() for e in entries]},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.memory_command == "expire":
        if not memory_db.is_file():
            print(json.dumps({"status": "not_initialized", "expired": 0}, ensure_ascii=False, indent=2))
            return 0
        with SQLiteMemoryStore(memory_db) as store:
            count = store.expire_stale_entries(today=args.today)
            print(json.dumps({"status": "ok", "expired": count}, ensure_ascii=False, indent=2))
        return 0

    if args.memory_command == "rollback":
        with SQLiteMemoryStore(memory_db) as store:
            restored = store.rollback_revision(args.revision_id)
            print(
                json.dumps(
                    {"status": "rolled_back", "entry": None if restored is None else restored.to_dict()},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        return 0

    if args.memory_command == "distill":
        load_environment_file(args.env_file)
        result = asyncio.run(_run_distill(args, memory_db))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.memory_command == "distill-all":
        load_environment_file(args.env_file)
        result = asyncio.run(_run_distill_all(args, memory_db))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    raise ValueError(f"unsupported memory command: {args.memory_command}")
