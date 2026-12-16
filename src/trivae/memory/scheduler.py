"""长期记忆增量调度器：分群授权过滤、水位线增量读取、静默边界保护、按字数合批与跨群轮询总预算控制。"""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, cast

from trivae.config.runtime_control import (
    ENV_ONEBOT_GROUP_IDS,
    RuntimeControlConfig,
    default_control_database_path,
    effective_ingest_group_ids,
)
from trivae.memory.contracts import (
    BEIJING_TZ,
    DistillConfig,
    DistillRunSummary,
    EpisodeBatch,
    MessageCursor,
)
from trivae.memory.distiller import MemoryDistiller
from trivae.memory.episodes import (
    pack_episode_batches,
    read_session_messages_window,
    segment_episodes,
)
from trivae.memory.readonly import list_completed_batches_readonly, list_watermarks_readonly
from trivae.memory.store import SQLiteMemoryStore
from trivae.query.completion import CompletionCallback
from trivae.retrieval.structured import MessageProjection


@contextmanager
def memory_distill_lock(memory_db: Path) -> Iterator[None]:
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


def resolve_allowed_group_sessions(database: Path) -> frozenset[str] | None:
    """统一读取已授权采集群集合；空集合表示明确全关，None 表示未配置显式策略。"""

    control_config = _read_control_config_readonly(default_control_database_path(database))
    startup_ids = _parse_startup_group_ids()
    has_explicit_policy = startup_ids is not None or (control_config is not None and bool(control_config.onebot.groups))
    if not has_explicit_policy:
        return None
    reader = None if control_config is None else _ReadonlyControlReader(control_config)
    allowed_gids = effective_ingest_group_ids(
        control_store=cast(Any, reader),
        startup_allowed_group_ids=startup_ids,
    )
    return frozenset(f"qq:{gid}" for gid in allowed_gids)


def discover_enabled_group_sessions(database: Path) -> tuple[str, ...]:
    """返回所有已授权的群聊会话（排除私聊，供水位线增量扫描，避免因时间窗漏掉积压群）。"""

    allowed_sessions = resolve_allowed_group_sessions(database)
    if allowed_sessions is not None and not allowed_sessions:
        return ()
    uri = database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        rows = conn.execute("SELECT session_id FROM chat_sessions WHERE chat_type = 'group' ORDER BY session_id").fetchall()
    groups = [str(row[0]) for row in rows]
    if allowed_sessions is not None:
        groups = [sid for sid in groups if sid in allowed_sessions]
    return tuple(groups)


def _filter_settled_messages(
    messages: tuple[MessageProjection, ...],
    root_cursors: dict[str, MessageCursor],
    *,
    settle_end_ts: int,
    gap_ms: int,
    settle_minutes: int,
) -> tuple[tuple[MessageProjection, ...], MessageCursor | None]:
    """保留跨静默边界仍在进行的尾部讨论整段等待下轮，避免把未讲完的话误判成灌水跳过。"""

    if not messages:
        return (), None
    if settle_minutes <= 0:
        last_cursor = max(root_cursors[m.internal_message_id] for m in messages)
        return messages, last_cursor

    unsettled_timestamps = [
        m.timestamp
        for m in messages
        if m.timestamp >= settle_end_ts or root_cursors[m.internal_message_id][0] >= settle_end_ts
    ]
    if not unsettled_timestamps:
        last_cursor = max(root_cursors[m.internal_message_id] for m in messages)
        return messages, last_cursor

    # 从静默边界内最早活跃消息向前追溯 gap_ms 连通簇，整簇留待下轮处理。
    unsettled_start_ts = min(unsettled_timestamps)
    for msg in reversed(messages):
        if msg.timestamp >= unsettled_start_ts:
            continue
        if unsettled_start_ts - msg.timestamp <= gap_ms:
            unsettled_start_ts = msg.timestamp
        else:
            break

    unsettled_cursors = {
        root_cursors[m.internal_message_id]
        for m in messages
        if m.timestamp >= unsettled_start_ts or root_cursors[m.internal_message_id][0] >= settle_end_ts
    }
    cutoff_cursor = min(unsettled_cursors)
    settled = tuple(m for m in messages if root_cursors[m.internal_message_id] < cutoff_cursor)
    if not settled:
        return (), None
    settled_last_cursor = max(root_cursors[m.internal_message_id] for m in settled)
    return settled, settled_last_cursor


@dataclass(frozen=True)
class _PlannedBatchItem:
    batch: EpisodeBatch
    advance_cursor: MessageCursor | None
    mark_completed: bool
    clear_completed: bool


def _plan_safe_batch_cursors(
    batches: tuple[EpisodeBatch, ...],
    settled_last_cursor: MessageCursor | None,
) -> tuple[_PlannedBatchItem, ...]:
    """确保水位只跨过已完整处理的转发树与讨论单元；跨批拆分时记录已完成子批次供固定预算续跑。"""

    planned: list[_PlannedBatchItem] = []
    for idx, batch in enumerate(batches):
        if idx == len(batches) - 1:
            planned.append(_PlannedBatchItem(batch, settled_last_cursor, mark_completed=False, clear_completed=True))
            continue
        future_cursors = {c for later in batches[idx + 1 :] for c in later.root_cursors}
        future_units = {u for later in batches[idx + 1 :] for u in later.unit_ids}
        held_cursors = set(future_cursors)
        for earlier in batches[: idx + 1]:
            for ep in earlier.episodes:
                if ep.unit_id in future_units:
                    held_cursors.update(ep.root_cursors)
        if not held_cursors:
            planned.append(_PlannedBatchItem(batch, batch.end_cursor, mark_completed=False, clear_completed=True))
            continue
        min_held = min(held_cursors)
        safe_done = [c for c in batch.root_cursors if c < min_held]
        advance_cursor = max(safe_done) if safe_done else None
        shares_future = any(c in future_cursors for c in batch.root_cursors) or any(
            u in future_units for u in batch.unit_ids
        )
        mark_completed = shares_future or advance_cursor is None
        planned.append(
            _PlannedBatchItem(
                batch,
                advance_cursor,
                mark_completed=mark_completed,
                clear_completed=not mark_completed,
            )
        )
    return tuple(planned)


@dataclass
class _GroupBatchQueue:
    session_id: str
    session_name: str
    start_timestamp: int
    end_timestamp: int
    scanned_messages: int
    candidate_episodes: int
    items: tuple[_PlannedBatchItem, ...]
    total_score: float


@dataclass
class _GroupRunAccumulator:
    queue: _GroupBatchQueue
    processed_batches: int = 0
    processed_episodes: int = 0
    last_batch_end_timestamp: int = 0
    created: int = 0
    updated: int = 0
    superseded: int = 0
    skipped: int = 0
    rejected: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    rejected_reasons: list[str] | None = None

    def __post_init__(self) -> None:
        if self.rejected_reasons is None:
            self.rejected_reasons = []
        self.last_batch_end_timestamp = self.queue.end_timestamp

    def to_summary(self) -> DistillRunSummary:
        return DistillRunSummary(
            run_id=f"mdistill_{uuid.uuid4().hex[:10]}",
            session_id=self.queue.session_id,
            start_timestamp=self.queue.start_timestamp,
            end_timestamp=self.last_batch_end_timestamp,
            scanned_messages=self.queue.scanned_messages,
            candidate_episodes=self.queue.candidate_episodes,
            processed_episodes=self.processed_episodes,
            processed_batches=self.processed_batches,
            created=self.created,
            updated=self.updated,
            superseded=self.superseded,
            skipped=self.skipped,
            rejected=self.rejected,
            rejected_reasons=tuple(self.rejected_reasons or ()),
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
        )


async def run_distill_all_incremental(
    *,
    database: Path,
    memory_db: Path,
    completion: CompletionCallback,
    config: DistillConfig,
    bootstrap_days: int = 1,
    max_batches: int = 10,
    settle_minutes: int = 15,
    expire: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, object]:
    """按分群水位线增量扫描 + 静默边界保护 + 按字数合批 + 跨群轮询总预算调度执行记忆蒸馏。"""

    if bootstrap_days <= 0:
        raise ValueError("--days must be positive")
    if max_batches <= 0:
        raise ValueError("--max-batches must be positive")
    if settle_minutes < 0:
        raise ValueError("--settle-minutes must be non-negative")

    current = datetime.now(BEIJING_TZ) if now is None else now.astimezone(BEIJING_TZ)
    now_ts = int(current.timestamp() * 1000)
    settle_end_ts = int((current - timedelta(minutes=settle_minutes)).timestamp() * 1000)
    bootstrap_start_ts = int((current - timedelta(days=bootstrap_days)).timestamp() * 1000)
    gap_ms = config.gap_minutes * 60 * 1000
    session_ids = discover_enabled_group_sessions(database)
    distiller = MemoryDistiller(completion, config=config)

    async def _execute(store: SQLiteMemoryStore | None) -> dict[str, object]:
        watermarks = list_watermarks_readonly(memory_db) if store is None else store.list_watermarks()
        queues: list[_GroupBatchQueue] = []
        noise_only_advanced = 0
        for sid in session_ids:
            wm = watermarks.get(sid)
            if wm is None and not dry_run and store is not None:
                # 首次发现无水位群时先锚定起始扫描边界，确保失败、预算顺延或静默等待后次日不丢失积压。
                anchor: MessageCursor = (max(0, bootstrap_start_ts - 1), 0, "")
                wm = store.advance_watermark(sid, anchor)
            name, raw_messages, _, root_cursors = read_session_messages_window(
                database,
                session_id=sid,
                start_timestamp=bootstrap_start_ts,
                end_timestamp=now_ts + 1,
                after_cursor=None if wm is None else wm.cursor,
            )
            if not raw_messages:
                continue
            settled_messages, settled_last_cursor = _filter_settled_messages(
                raw_messages,
                root_cursors,
                settle_end_ts=settle_end_ts,
                gap_ms=gap_ms,
                settle_minutes=settle_minutes,
            )
            if not settled_messages:
                continue
            episodes = segment_episodes(sid, name, settled_messages, config=config, root_cursors=root_cursors)
            batches = pack_episode_batches(
                episodes,
                max_batch_chars=config.max_batch_chars,
                max_episodes_per_batch=config.max_episodes_per_batch,
                root_cursors=root_cursors,
            )
            if not batches:
                if not dry_run and store is not None and settled_last_cursor is not None:
                    store.record_batch_progress(sid, advance_cursor=settled_last_cursor, clear_completed=True)
                noise_only_advanced += 1
                continue
            completed_batches = (
                list_completed_batches_readonly(memory_db, sid) if store is None else store.list_completed_batches(sid)
            )
            planned_items = _plan_safe_batch_cursors(batches, settled_last_cursor)
            items = tuple(item for item in planned_items if item.batch.batch_id not in completed_batches)
            if not items:
                if not dry_run and store is not None and settled_last_cursor is not None:
                    store.record_batch_progress(sid, advance_cursor=settled_last_cursor, clear_completed=True)
                continue
            queues.append(
                _GroupBatchQueue(
                    session_id=sid,
                    session_name=name,
                    start_timestamp=wm.last_timestamp if wm is not None else bootstrap_start_ts,
                    end_timestamp=settle_end_ts if settle_minutes > 0 else now_ts,
                    scanned_messages=len(settled_messages),
                    candidate_episodes=len(episodes),
                    items=items,
                    total_score=sum(item.batch.score for item in items),
                )
            )

        queues.sort(key=lambda q: q.total_score, reverse=True)
        accumulators: dict[str, _GroupRunAccumulator] = {}
        halted_sessions: set[str] = set()
        batches_executed = 0
        max_rounds = max((len(q.items) for q in queues), default=0)
        expired_count = 0

        try:
            for round_idx in range(max_rounds):
                if batches_executed >= max_batches:
                    break
                for queue in queues:
                    if batches_executed >= max_batches:
                        break
                    if queue.session_id in halted_sessions or round_idx >= len(queue.items):
                        continue
                    planned_item = queue.items[round_idx]
                    outcome = await distiller.distill_batch(
                        store,
                        batch=planned_item.batch,
                        advance_cursor=planned_item.advance_cursor,
                        mark_completed=planned_item.mark_completed,
                        clear_completed=planned_item.clear_completed,
                        dry_run=dry_run,
                        readonly_memory_db=memory_db,
                    )
                    batches_executed += 1
                    acc = accumulators.setdefault(queue.session_id, _GroupRunAccumulator(queue))
                    acc.processed_batches += 1
                    acc.processed_episodes += outcome.episodes_count
                    acc.last_batch_end_timestamp = planned_item.batch.end_timestamp
                    acc.created += outcome.created
                    acc.updated += outcome.updated
                    acc.superseded += outcome.superseded
                    acc.skipped += outcome.skipped
                    acc.rejected += outcome.rejected
                    acc.input_tokens += outcome.input_tokens
                    acc.output_tokens += outcome.output_tokens
                    if acc.rejected_reasons is not None:
                        acc.rejected_reasons.extend(outcome.rejected_reasons)
                    if not outcome.succeeded:
                        halted_sessions.add(queue.session_id)
        finally:
            runs: list[dict[str, object]] = []
            for acc in accumulators.values():
                summary = acc.to_summary()
                if not dry_run and store is not None:
                    store.record_run(summary)
                runs.append({"session_name": acc.queue.session_name, **summary.to_dict()})
            if expire and not dry_run and store is not None:
                expired_count = store.expire_stale_entries()

        pending_batches = sum(len(q.items) for q in queues)
        return {
            "memory_database": str(memory_db.resolve()),
            "sessions_considered": len(session_ids),
            "sessions_distilled": len(runs),
            "noise_only_sessions_advanced": noise_only_advanced,
            "pending_batches": pending_batches,
            "batches_executed": batches_executed,
            "batches_deferred": max(0, pending_batches - batches_executed),
            "expired": expired_count,
            "runs": runs,
        }

    if dry_run:
        return await _execute(None)
    if session_ids or memory_db.is_file():
        with memory_distill_lock(memory_db), SQLiteMemoryStore(memory_db) as store:
            return await _execute(store)
    return {
        "memory_database": str(memory_db.resolve()),
        "sessions_considered": 0,
        "sessions_distilled": 0,
        "noise_only_sessions_advanced": 0,
        "pending_batches": 0,
        "batches_executed": 0,
        "batches_deferred": 0,
        "expired": 0,
        "runs": [],
    }
