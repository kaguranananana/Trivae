from __future__ import annotations

import asyncio
import copy
import logging
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from trivae.data.ingestion.onebot import OneBotIngestService
from trivae.data.ingestion.onebot_segments import (
    _MAX_FORWARD_DEPTH,
    normalize_onebot_forward_nodes,
    optional_text,
    parse_cq_string_segments,
)
from trivae.interfaces.onebot_backfill import OneBotWsActionClient, OneBotWsActionError

logger = logging.getLogger(__name__)

DEFAULT_FORWARD_FETCH_TIMEOUT = 10.0
DEFAULT_MAX_FORWARD_CALLS_PER_EVENT = 8
DEFAULT_LIVE_FORWARD_CONCURRENCY = 2
DEFAULT_BACKFILL_DELAY_SECONDS = 0.25


@dataclass(frozen=True)
class ForwardResolveResult:
    event: dict[str, Any]
    api_calls: int
    resolved_forwards: int
    failed_forwards: int
    empty_forwards: int


@dataclass(frozen=True)
class ForwardBackfillSummary:
    candidates: int
    attempted: int
    enriched: int
    unchanged: int
    empty: int
    failed: int
    api_calls: int


def _extract_forward_nodes(response: Mapping[str, Any]) -> list[Any]:
    data = response.get("data")
    if isinstance(data, list):
        return data
    if isinstance(data, Mapping):
        for key in ("messages", "message", "content", "nodes"):
            raw = data.get(key)
            if isinstance(raw, list):
                return raw
    return []


def _extract_segment_list(raw_message: Any, raw_text_fallback: Any) -> list[dict[str, Any]]:
    if isinstance(raw_message, list):
        return [dict(seg) for seg in raw_message if isinstance(seg, Mapping)]
    if isinstance(raw_message, str):
        return parse_cq_string_segments(raw_message)
    if isinstance(raw_text_fallback, str):
        return parse_cq_string_segments(raw_text_fallback)
    return []


def event_has_unresolved_forward(event: Mapping[str, Any]) -> bool:
    if event.get("post_type") not in {"message", "message_sent"}:
        return False
    if event.get("message_type") != "group":
        return False
    segments = _extract_segment_list(event.get("message"), event.get("raw_message"))
    for segment in segments:
        if segment.get("type") != "forward":
            continue
        data = segment.get("data")
        if not isinstance(data, Mapping):
            continue
        if isinstance(data.get("messages"), list) and data["messages"]:
            continue
        if isinstance(data.get("content"), list) and data["content"]:
            continue
        if optional_text(data.get("id")) is not None:
            return True
    return False


def _node_has_forward_id(raw_node: Mapping[str, Any]) -> bool:
    node_data = raw_node.get("data")
    inner: Mapping[str, Any] = (
        node_data if raw_node.get("type") == "node" and isinstance(node_data, Mapping) else raw_node
    )
    return isinstance(inner.get("message"), list) or isinstance(inner.get("content"), list)


def _node_segments_container(node: dict[str, Any]) -> tuple[dict[str, Any], str] | None:
    if node.get("type") == "node" and isinstance(node.get("data"), dict):
        target = node["data"]
    else:
        target = node
    if isinstance(target.get("message"), list):
        return target, "message"
    if isinstance(target.get("content"), list):
        return target, "content"
    return None


async def resolve_event_forwards(
    event: Mapping[str, Any],
    action_client: OneBotWsActionClient,
    *,
    timeout: float = DEFAULT_FORWARD_FETCH_TIMEOUT,
    max_calls: int = DEFAULT_MAX_FORWARD_CALLS_PER_EVENT,
    max_depth: int = _MAX_FORWARD_DEPTH,
) -> ForwardResolveResult:
    cloned = copy.deepcopy(dict(event))
    segments = _extract_segment_list(cloned.get("message"), cloned.get("raw_message"))
    if not segments:
        return ForwardResolveResult(
            event=cloned, api_calls=0, resolved_forwards=0, failed_forwards=0, empty_forwards=0,
        )

    api_calls = 0
    resolved_forwards = 0
    failed_forwards = 0
    empty_forwards = 0
    seen_ids: set[str] = set()

    async def _fill_segments(segs: list[Any], depth: int) -> None:
        nonlocal api_calls, resolved_forwards, failed_forwards, empty_forwards
        if depth >= max_depth:
            return
        for seg in segs:
            if not isinstance(seg, dict) or seg.get("type") != "forward":
                continue
            data = seg.get("data")
            if not isinstance(data, dict):
                continue
            existing_msgs = data.get("messages")
            if isinstance(existing_msgs, list) and existing_msgs:
                continue
            existing_content = data.get("content")
            if isinstance(existing_content, list) and existing_content:
                continue
            forward_id = optional_text(data.get("id"))
            if forward_id is None or forward_id in seen_ids:
                continue
            if api_calls >= max_calls:
                break
            seen_ids.add(forward_id)
            api_calls += 1
            try:
                response = await action_client.call_action(
                    "get_forward_msg",
                    {"id": forward_id},
                    timeout=timeout,
                )
            except OneBotWsActionError as exc:
                failed_forwards += 1
                logger.warning("ONEBOT_FORWARD_FETCH_FAILED id=%s error=%s", forward_id, exc)
                continue

            raw_nodes = _extract_forward_nodes(response)
            if not raw_nodes:
                empty_forwards += 1
                continue

            node_dicts = [copy.deepcopy(dict(n)) for n in raw_nodes if isinstance(n, Mapping)]
            if depth + 1 < max_depth and api_calls < max_calls:
                for node in node_dicts:
                    if not _node_has_forward_id(node):
                        continue
                    container = _node_segments_container(node)
                    if container is None:
                        continue
                    target, key = container
                    await _fill_segments(target[key], depth + 1)

            normalized_children = normalize_onebot_forward_nodes(node_dicts, depth=depth)
            if not normalized_children:
                empty_forwards += 1
                continue
            data.pop("content", None)
            data["messages"] = normalized_children
            resolved_forwards += 1

    await _fill_segments(segments, 0)
    if resolved_forwards > 0:
        cloned["message"] = segments
    return ForwardResolveResult(
        event=cloned,
        api_calls=api_calls,
        resolved_forwards=resolved_forwards,
        failed_forwards=failed_forwards,
        empty_forwards=empty_forwards,
    )


def list_unresolved_onebot_forwards(
    service: OneBotIngestService,
    *,
    limit: int = 200,
    since_ts_ms: int | None = None,
    group_id: str | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    raw_rows = service.list_unresolved_forward_events(
        limit=limit,
        since_ts_ms=since_ts_ms,
        group_id=group_id,
    )
    return [(msg_id, payload) for msg_id, payload in raw_rows if event_has_unresolved_forward(payload)]


async def backfill_unresolved_forwards(
    service: OneBotIngestService,
    action_client: OneBotWsActionClient,
    *,
    limit: int = 200,
    since_ts_ms: int | None = None,
    group_id: str | None = None,
    delay_seconds: float = DEFAULT_BACKFILL_DELAY_SECONDS,
    timeout: float = DEFAULT_FORWARD_FETCH_TIMEOUT,
    max_calls_per_event: int = DEFAULT_MAX_FORWARD_CALLS_PER_EVENT,
    on_progress: Callable[[str, int, int], None] | None = None,
) -> ForwardBackfillSummary:
    candidates = await asyncio.to_thread(
        list_unresolved_onebot_forwards,
        service,
        limit=limit,
        since_ts_ms=since_ts_ms,
        group_id=group_id,
    )
    attempted = 0
    enriched = 0
    unchanged = 0
    empty = 0
    failed = 0
    api_calls = 0

    for index, (message_id, raw_event) in enumerate(candidates):
        if index > 0 and delay_seconds > 0:
            await asyncio.sleep(delay_seconds)
        attempted += 1
        result = await resolve_event_forwards(
            raw_event,
            action_client,
            timeout=timeout,
            max_calls=max_calls_per_event,
        )
        api_calls += result.api_calls
        if result.resolved_forwards == 0:
            if result.failed_forwards > 0:
                failed += 1
            else:
                empty += 1
            continue
        try:
            outcome = await asyncio.to_thread(service.ingest_event, result.event)
        except (sqlite3.OperationalError, ValueError) as exc:
            failed += 1
            logger.warning("ONEBOT_FORWARD_BACKFILL_INGEST_FAILED id=%s error=%s", message_id, exc)
            continue
        if outcome.enriched or outcome.status == "inserted":
            enriched += 1
        else:
            unchanged += 1
        if on_progress is not None:
            on_progress(message_id, index + 1, len(candidates))

    return ForwardBackfillSummary(
        candidates=len(candidates),
        attempted=attempted,
        enriched=enriched,
        unchanged=unchanged,
        empty=empty,
        failed=failed,
        api_calls=api_calls,
    )
