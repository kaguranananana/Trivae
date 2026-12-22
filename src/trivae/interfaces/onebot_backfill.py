"""OneBot 11 Reverse WS 动作 RPC 与断线重连自动补漏（get_group_msg_history）。"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from trivae.data.ingestion.onebot import OneBotIngestOutcome, OneBotIngestService
from trivae.data.ingestion.onebot_segments import optional_non_negative_int, require_message_id, require_timestamp_ms
from trivae.data.model import RecordValidationError

ENV_ONEBOT_BACKFILL_ENABLED = "TRIVAE_ONEBOT_BACKFILL_ENABLED"
ENV_ONEBOT_BACKFILL_MAX_HOURS = "TRIVAE_ONEBOT_BACKFILL_MAX_HOURS"
ENV_ONEBOT_BACKFILL_MAX_PER_GROUP = "TRIVAE_ONEBOT_BACKFILL_MAX_PER_GROUP"

logger = logging.getLogger(__name__)
SendWsAction = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass(frozen=True)
class OneBotBackfillSettings:
    """重连后自动拉取群历史消息的安全限额。"""

    enabled: bool = True
    initial_delay_seconds: float = 3.0
    initial_delay_jitter_seconds: float = 3.0
    page_size: int = 50
    max_messages_per_group: int = 500
    max_lookback_hours: int = 48
    overlap_seconds: int = 60
    page_delay_seconds: float = 0.6
    group_delay_seconds: float = 1.5
    group_delay_jitter_seconds: float = 1.5
    action_timeout_seconds: float = 15.0

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> OneBotBackfillSettings:
        values = os.environ if environ is None else environ
        raw_enabled = values.get(ENV_ONEBOT_BACKFILL_ENABLED, "1").strip().lower()
        enabled = raw_enabled not in {"0", "false", "no", "off"}
        raw_hours = values.get(ENV_ONEBOT_BACKFILL_MAX_HOURS, "").strip()
        raw_max = values.get(ENV_ONEBOT_BACKFILL_MAX_PER_GROUP, "").strip()
        max_hours = int(raw_hours) if raw_hours else 48
        max_per_group = int(raw_max) if raw_max else 500
        if max_hours <= 0:
            raise ValueError(f"{ENV_ONEBOT_BACKFILL_MAX_HOURS} must be a positive integer")
        if max_per_group <= 0:
            raise ValueError(f"{ENV_ONEBOT_BACKFILL_MAX_PER_GROUP} must be a positive integer")
        return cls(
            enabled=enabled,
            max_lookback_hours=max_hours,
            max_messages_per_group=max_per_group,
        )


@dataclass(frozen=True)
class OneBotBackfillSummary:
    """一次重连自动补漏的汇总结果。"""

    groups_checked: int
    inserted: int
    duplicate: int
    errors: int


class OneBotWsActionError(RuntimeError):
    """通过 Reverse WebSocket 调用 OneBot 动作失败或超时。"""


class OneBotWsActionClient:
    """在单条 Reverse WebSocket 连接上按 `echo` 匹配主动调用响应。"""

    def __init__(self, send_action: SendWsAction) -> None:
        self._send_action = send_action
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}

    async def call_action(
        self,
        action: str,
        params: dict[str, Any],
        *,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        echo = f"trivae-{uuid.uuid4().hex}"
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[echo] = future
        try:
            await self._send_action({"action": action, "params": params, "echo": echo})
            response = await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise OneBotWsActionError(f"OneBot action {action} timed out after {timeout}s") from exc
        finally:
            self._pending.pop(echo, None)

        retcode = response.get("retcode")
        status = response.get("status")
        if status == "failed" or (isinstance(retcode, int) and retcode != 0):
            wording = response.get("wording") or response.get("message") or f"retcode={retcode}"
            raise OneBotWsActionError(f"OneBot action {action} failed: {wording}")
        return response

    def resolve_response(self, payload: Mapping[str, Any]) -> bool:
        """若 payload 的 echo 命中挂起调用则完成 Future 并返回 True。"""

        raw_echo = payload.get("echo")
        if not isinstance(raw_echo, str):
            return False
        future = self._pending.get(raw_echo)
        if future is None or future.done():
            return False
        future.set_result(dict(payload))
        return True

    def cancel_all(self) -> None:
        for future in self._pending.values():
            if not future.done():
                future.cancel()
        self._pending.clear()


def _parse_message_sort_key(message: Mapping[str, Any]) -> tuple[int, int, str]:
    try:
        ts_ms = require_timestamp_ms(message.get("time"))
    except RecordValidationError:
        ts_ms = 0
    seq = optional_non_negative_int(message.get("message_seq")) or 0
    try:
        msg_id = require_message_id(message.get("message_id"))
    except RecordValidationError:
        msg_id = ""
    return (ts_ms, seq, msg_id)


def _normalize_history_event(message: Mapping[str, Any], group_id: str) -> dict[str, Any]:
    normalized = dict(message)
    normalized.setdefault("post_type", "message")
    normalized.setdefault("message_type", "group")
    normalized.setdefault("group_id", group_id)
    return normalized


async def _fetch_group_gap_messages(
    action_client: OneBotWsActionClient,
    *,
    group_id: str,
    cutoff_ms: int,
    max_pages_override: int | None,
    settings: OneBotBackfillSettings,
) -> list[dict[str, Any]]:
    collected: dict[str, dict[str, Any]] = {}
    cursor_message_id: str | None = None
    max_pages = (
        max_pages_override
        if max_pages_override is not None
        else max(1, (settings.max_messages_per_group + settings.page_size - 1) // settings.page_size)
    )

    for page_index in range(max_pages):
        params: dict[str, Any] = {
            "group_id": group_id,
            "count": settings.page_size,
            "parse_mult_msg": True,
        }
        if cursor_message_id is not None:
            # NapCat 的 get_group_msg_history 带游标时 reverse_order=True 才朝更早历史方向翻页。
            params["message_seq"] = cursor_message_id
            params["reverse_order"] = True

        response = await action_client.call_action(
            "get_group_msg_history",
            params,
            timeout=settings.action_timeout_seconds,
        )
        data = response.get("data")
        raw_messages = data.get("messages") if isinstance(data, Mapping) else None
        if not isinstance(raw_messages, list) or not raw_messages:
            break

        page_events: list[tuple[tuple[int, int, str], dict[str, Any]]] = []
        new_in_page = 0
        for item in raw_messages:
            if not isinstance(item, Mapping):
                continue
            event = _normalize_history_event(item, group_id)
            sort_key = _parse_message_sort_key(event)
            msg_id = sort_key[2]
            if not msg_id:
                continue
            page_events.append((sort_key, event))
            if msg_id not in collected:
                collected[msg_id] = event
                new_in_page += 1

        if not page_events or new_in_page == 0:
            break

        page_events.sort(key=lambda pair: pair[0])
        oldest_key = page_events[0][0]
        oldest_ts_ms, _, oldest_msg_id = oldest_key

        if oldest_ts_ms <= cutoff_ms:
            break
        if len(collected) >= settings.max_messages_per_group:
            break
        if not oldest_msg_id or oldest_msg_id == cursor_message_id:
            break
        cursor_message_id = oldest_msg_id

        if page_index + 1 < max_pages and settings.page_delay_seconds > 0:
            await asyncio.sleep(settings.page_delay_seconds)

    ordered = [
        event
        for event in sorted(collected.values(), key=_parse_message_sort_key)
        if _parse_message_sort_key(event)[0] >= cutoff_ms
    ]
    if len(ordered) > settings.max_messages_per_group:
        ordered = ordered[-settings.max_messages_per_group :]
    return ordered


def _delay_with_jitter(base_seconds: float, jitter_seconds: float) -> float:
    if base_seconds <= 0:
        return 0.0
    extra = random.uniform(0.0, jitter_seconds) if jitter_seconds > 0 else 0.0
    return base_seconds + extra


def capture_group_baselines(service: OneBotIngestService) -> dict[str, int | None]:
    """拍下当前白名单各群在库中的最新消息时间戳，防止实时消息抬高补采水位。"""

    groups = service.allowed_group_ids
    if not groups:
        return {}
    return {gid: service.latest_group_timestamp_ms(gid) for gid in groups}


async def backfill_allowed_groups(
    service: OneBotIngestService,
    action_client: OneBotWsActionClient,
    settings: OneBotBackfillSettings,
    *,
    baseline_timestamps: Mapping[str, int | None] | None = None,
    now_ms_fn: Callable[[], int] | None = None,
    on_outcome: Callable[[OneBotIngestOutcome], None] | None = None,
) -> OneBotBackfillSummary:
    """按白名单逐群拉取离线空窗消息并幂等入库。"""

    if not settings.enabled:
        return OneBotBackfillSummary(groups_checked=0, inserted=0, duplicate=0, errors=0)
    allowed_groups = service.allowed_group_ids
    if not allowed_groups:
        return OneBotBackfillSummary(groups_checked=0, inserted=0, duplicate=0, errors=0)

    initial_wait = _delay_with_jitter(settings.initial_delay_seconds, settings.initial_delay_jitter_seconds)
    if initial_wait > 0:
        await asyncio.sleep(initial_wait)

    now_ms = int(time.time() * 1000) if now_ms_fn is None else now_ms_fn()
    lookback_floor_ms = now_ms - settings.max_lookback_hours * 3_600_000
    total_inserted = 0
    total_duplicate = 0
    total_errors = 0

    sorted_groups = sorted(allowed_groups)
    for group_index, group_id in enumerate(sorted_groups):
        if group_index > 0:
            group_wait = _delay_with_jitter(settings.group_delay_seconds, settings.group_delay_jitter_seconds)
            if group_wait > 0:
                await asyncio.sleep(group_wait)
        if baseline_timestamps is not None and group_id in baseline_timestamps:
            latest_ts_ms = baseline_timestamps[group_id]
        else:
            latest_ts_ms = await asyncio.to_thread(service.latest_group_timestamp_ms, group_id)

        if latest_ts_ms is None:
            # 首次无历史记录时只拉最新一页，同时仍严格受 max_lookback_hours 约束。
            cutoff_ms = lookback_floor_ms
            max_pages_override: int | None = 1
        else:
            cutoff_ms = max(lookback_floor_ms, latest_ts_ms - settings.overlap_seconds * 1000)
            max_pages_override = None

        try:
            events = await _fetch_group_gap_messages(
                action_client,
                group_id=group_id,
                cutoff_ms=cutoff_ms,
                max_pages_override=max_pages_override,
                settings=settings,
            )
        except OneBotWsActionError as exc:
            total_errors += 1
            logger.warning("ONEBOT_BACKFILL_FETCH_FAILED group_id=%s error=%s", group_id, exc)
            continue

        group_inserted = 0
        group_duplicate = 0
        group_errors = 0
        for event in events:
            try:
                outcome = await asyncio.to_thread(service.ingest_event, event)
            except Exception as exc:  # noqa: BLE001 - 单条异常不中断其余历史补录
                group_errors += 1
                logger.warning("ONEBOT_BACKFILL_INGEST_ERROR group_id=%s error=%s", group_id, type(exc).__name__)
                continue
            if on_outcome is not None:
                on_outcome(outcome)
            if outcome.status == "inserted":
                group_inserted += 1
            elif outcome.status == "duplicate":
                group_duplicate += 1

        total_inserted += group_inserted
        total_duplicate += group_duplicate
        total_errors += group_errors
        logger.info(
            "ONEBOT_BACKFILL_GROUP_DONE group_id=%s fetched=%d inserted=%d duplicate=%d errors=%d",
            group_id,
            len(events),
            group_inserted,
            group_duplicate,
            group_errors,
        )

    return OneBotBackfillSummary(
        groups_checked=len(allowed_groups),
        inserted=total_inserted,
        duplicate=total_duplicate,
        errors=total_errors,
    )


class OneBotReceiverCounters:
    """OneBot 接收端运行计数、心跳在线态与最近时间戳快照。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {
            "inserted": 0, "duplicate": 0, "conflict": 0, "recalled": 0,
            "ignored": 0, "replied": 0, "errors": 0, "ws_connections": 0,
            "backfill_runs": 0, "backfill_inserted": 0,
        }
        self._timestamps: dict[str, int | None] = {
            "last_connected_at": None, "last_disconnected_at": None,
            "last_backfill_at": None, "last_heartbeat_at": None,
        }
        self._bot_online: bool | None = None

    def record_outcome(self, outcome: OneBotIngestOutcome) -> None:
        with self._lock:
            self._counts[outcome.status] = self._counts.get(outcome.status, 0) + 1

    def record_replied(self) -> None:
        with self._lock:
            self._counts["replied"] += 1

    def record_error(self) -> None:
        with self._lock:
            self._counts["errors"] += 1

    def record_backfill(self, summary: OneBotBackfillSummary) -> None:
        now_ms = int(time.time() * 1000)
        with self._lock:
            self._counts["backfill_runs"] += 1
            self._counts["backfill_inserted"] += summary.inserted
            self._timestamps["last_backfill_at"] = now_ms

    def record_heartbeat(self, online: bool | None) -> bool:
        """记录心跳中的 QQ 在线态；若由离线转为在线则返回 True。"""

        now_ms = int(time.time() * 1000)
        with self._lock:
            was_offline = self._bot_online is False
            self._timestamps["last_heartbeat_at"] = now_ms
            if online is not None:
                self._bot_online = online
            return was_offline and online is True

    def add_ws(self, delta: int) -> None:
        now_ms = int(time.time() * 1000)
        with self._lock:
            self._counts["ws_connections"] = max(0, self._counts["ws_connections"] + delta)
            if delta > 0:
                self._timestamps["last_connected_at"] = now_ms
            elif delta < 0:
                self._timestamps["last_disconnected_at"] = now_ms
                if self._counts["ws_connections"] == 0:
                    self._bot_online = None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {**self._counts, **self._timestamps, "bot_online": self._bot_online}


__all__ = [
    "ENV_ONEBOT_BACKFILL_ENABLED",
    "ENV_ONEBOT_BACKFILL_MAX_HOURS",
    "ENV_ONEBOT_BACKFILL_MAX_PER_GROUP",
    "OneBotBackfillSettings",
    "OneBotBackfillSummary",
    "OneBotReceiverCounters",
    "OneBotWsActionClient",
    "OneBotWsActionError",
    "backfill_allowed_groups",
    "capture_group_baselines",
]
