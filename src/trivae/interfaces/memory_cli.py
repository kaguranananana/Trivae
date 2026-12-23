"""长期记忆 CLI：离线蒸馏、查询列表、按天过期清理与版本回滚。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

from trivae.config.dotenv import load_environment_file
from trivae.config.models import models_config_path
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
from trivae.memory.scheduler import memory_distill_lock as _memory_lock
from trivae.memory.scheduler import run_distill_all_incremental
from trivae.memory.store import SQLiteMemoryStore, ensure_separate_memory_database, list_entries_readonly
from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter

__all__ = ["_memory_lock", "configure_memory_parser", "run_memory_command"]


def configure_memory_parser(subparsers: Any) -> None:
    """注册 `trivae memory` 子命令，不加载模型或初始化数据库。"""

    parser = subparsers.add_parser("memory", help="Distill, inspect, expire, and roll back long-term group memories")
    commands = parser.add_subparsers(dest="memory_command", required=True)

    distill = commands.add_parser("distill", help="Distill recent group discussions into structured memory entries")
    distill.add_argument("--database", type=Path, default=Path("data/trivae.sqlite3"), help="Read-only Canonical Store")
    distill.add_argument("--memory-database", type=Path, default=None, help="Derived memory SQLite path")
    distill.add_argument("--session-id", required=True, help="Target group session_id (e.g. qq:337574945)")
    distill.add_argument("--days", type=int, default=7, help="Lookback days anchored to latest message in session")
    distill.add_argument("--max-episodes", type=int, default=0, help="Optional cap on episodes (0 = pack all by char budget)")
    distill.add_argument("--max-batch-chars", type=int, default=18000, help="Max rendered chars packed into one LLM call")
    distill.add_argument("--model", default=None, help="Named model profile; defaults to web profile (deepseek-flash)")
    distill.add_argument("--initial-status", choices=("active", "draft"), default="active")
    distill.add_argument("--dynamic-ttl-days", type=int, default=DEFAULT_DYNAMIC_TTL_DAYS)
    distill.add_argument("--practice-ttl-days", type=int, default=DEFAULT_PRACTICE_TTL_DAYS)
    distill.add_argument("--dry-run", action="store_true", help="Run segmentation/distillation without writing memory DB")
    distill.add_argument("--env-file", type=Path, default=None)

    distill_all = commands.add_parser(
        "distill-all", help="Incrementally distill enabled groups by watermark & char-packed batches"
    )
    distill_all.add_argument("--database", type=Path, default=Path("data/trivae.sqlite3"))
    distill_all.add_argument("--memory-database", type=Path, default=None)
    distill_all.add_argument("--days", type=int, default=1, help="Bootstrap lookback days when a group has no watermark yet")
    distill_all.add_argument("--max-batches", type=int, default=10, help="Global cap on LLM batch calls across all groups")
    distill_all.add_argument("--max-batch-chars", type=int, default=18000, help="Max rendered chars packed into one LLM call")
    distill_all.add_argument("--settle-minutes", type=int, default=15, help="Exclude last N minutes of unsettled chats")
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
        args.database, session_id=args.session_id, start_timestamp=start_ts, end_timestamp=end_ts
    )
    config = DistillConfig(
        max_episodes_per_run=args.max_episodes,
        max_batch_chars=args.max_batch_chars,
        initial_status=cast(Literal["active", "draft"], args.initial_status),
        dynamic_ttl_days=args.dynamic_ttl_days,
        practice_ttl_days=args.practice_ttl_days,
    )
    all_candidates = segment_episodes(args.session_id, session_name, messages, config=config)
    selected = cap_episodes(all_candidates, max_episodes=args.max_episodes) if args.max_episodes > 0 else all_candidates

    runtime: OpenAIAgentsRuntimeAdapter | None = None

    async def completion(prompt: str) -> Any:
        nonlocal runtime
        if runtime is None:
            settings = load_settings(
                model_id=args.model,
                role="web",
                config_path=models_config_path(database_path=args.database),
            )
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


async def _run_distill_all(args: argparse.Namespace, memory_db: Path) -> dict[str, object]:
    config = DistillConfig(
        max_batch_chars=args.max_batch_chars,
        initial_status=cast(Literal["active", "draft"], args.initial_status),
        dynamic_ttl_days=args.dynamic_ttl_days,
        practice_ttl_days=args.practice_ttl_days,
    )
    runtime: OpenAIAgentsRuntimeAdapter | None = None

    async def completion(prompt: str) -> Any:
        nonlocal runtime
        if runtime is None:
            settings = load_settings(
                model_id=args.model,
                role="web",
                config_path=models_config_path(database_path=args.database),
            )
            runtime = OpenAIAgentsRuntimeAdapter(settings=settings)
        return await runtime.complete_text_with_observation(prompt, max_tokens_override=6144, json_mode=True)

    try:
        return await run_distill_all_incremental(
            database=args.database,
            memory_db=memory_db,
            completion=completion,
            config=config,
            bootstrap_days=args.days,
            max_batches=args.max_batches,
            settle_minutes=args.settle_minutes,
            expire=args.expire,
            dry_run=args.dry_run,
        )
    finally:
        if runtime is not None:
            await runtime.aclose()


def run_memory_command(args: argparse.Namespace) -> int:
    """执行 `trivae memory` 子命令。"""

    memory_db = _resolve_memory_db(args.database, args.memory_database)
    if args.memory_command == "list":
        if not memory_db.is_file():
            print(json.dumps({"status": "not_initialized", "entries": []}, ensure_ascii=False, indent=2))
            return 0
        status = cast(MemoryStatus | None, args.status)
        entries = list_entries_readonly(memory_db, session_id=args.session_id, status=status, limit=args.limit)
        print(json.dumps({"count": len(entries), "entries": [e.to_dict() for e in entries]}, ensure_ascii=False, indent=2))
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
        print(json.dumps(asyncio.run(_run_distill(args, memory_db)), ensure_ascii=False, indent=2))
        return 0

    if args.memory_command == "distill-all":
        load_environment_file(args.env_file)
        print(json.dumps(asyncio.run(_run_distill_all(args, memory_db)), ensure_ascii=False, indent=2))
        return 0

    raise ValueError(f"unsupported memory command: {args.memory_command}")
