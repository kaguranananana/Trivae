from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect

from trivae.config.dotenv import DotenvError, load_environment_file
from trivae.config.runtime_control import (
    ENV_ONEBOT_GROUP_IDS,
    ENV_ONEBOT_REPLY_GROUP_IDS,
    ENV_ONEBOT_REPLY_PRIVATE_USER_IDS,
    ENV_ONEBOT_TOKEN,
)
from trivae.config.runtime_control_store import RuntimeControlStore
from trivae.data.ingestion.onebot import OneBotIngestService
from trivae.data.model import IngestionError, RecordValidationError
from trivae.interfaces.onebot_backfill import (
    OneBotBackfillSettings,
    OneBotReceiverCounters,
    OneBotWsActionClient,
    backfill_allowed_groups,
    capture_group_baselines,
)
from trivae.interfaces.onebot_directory import (
    DEFAULT_ONEBOT_HOST,
    DEFAULT_ONEBOT_PORT,
    directory_signature,
    fetch_group_list,
)
from trivae.interfaces.onebot_forward_resolver import (
    DEFAULT_BACKFILL_DELAY_SECONDS,
    DEFAULT_LIVE_FORWARD_CONCURRENCY,
    backfill_unresolved_forwards,
    event_has_unresolved_forward,
    resolve_event_forwards,
)
from trivae.interfaces.onebot_group_reply import OneBotGroupReplyHandler
from trivae.interfaces.onebot_monitor import configure_onebot_check_health_parser, run_onebot_check_health
from trivae.interfaces.onebot_reply import OneBotPrivateReplyHandler, parse_id_allowlist

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OneBotServerSettings:
    database_path: Path
    token: str
    host: str = DEFAULT_ONEBOT_HOST
    port: int = DEFAULT_ONEBOT_PORT
    allowed_group_ids: frozenset[str] | None = None
    reply_private_user_ids: frozenset[str] | None = None
    reply_group_ids: frozenset[str] | None = None


def _extract_bearer_token(authorization: str | None) -> str:
    if not authorization:
        return ""
    scheme, _, credential = authorization.strip().partition(" ")
    if scheme.lower() == "bearer":
        return credential.strip()
    return ""


def _token_matches(candidate: str, expected: str) -> bool:
    if not candidate or not expected:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def _verify_http_auth(headers: Mapping[str, str], raw_body: bytes, expected_token: str) -> bool:
    bearer = _extract_bearer_token(headers.get("authorization"))
    if _token_matches(bearer, expected_token):
        return True
    signature = (headers.get("x-signature") or "").strip()
    if signature.lower().startswith("sha1="):
        digest = hmac.new(expected_token.encode("utf-8"), raw_body, hashlib.sha1).hexdigest()
        return hmac.compare_digest(signature[5:].lower(), digest)
    return False


def _verify_ws_auth(websocket: WebSocket, expected_token: str) -> tuple[bool, str]:
    if websocket.headers.get("origin"):
        return False, "browser_origin_refused"
    candidate = (
        websocket.query_params.get("access_token", "").strip()
        or _extract_bearer_token(websocket.headers.get("authorization"))
    )
    if not _token_matches(candidate, expected_token):
        return False, "unauthorized"
    return True, ""


def create_onebot_app(
    service: OneBotIngestService,
    *,
    token: str,
    private_reply_handler: OneBotPrivateReplyHandler | None = None,
    group_reply_handler: OneBotGroupReplyHandler | None = None,
    backfill_settings: OneBotBackfillSettings | None = None,
    control_store: RuntimeControlStore | None = None,
) -> FastAPI:
    expected_token = token.strip()
    if not expected_token:
        raise ValueError("OneBot access token must be a non-empty string")

    counters = OneBotReceiverCounters()
    resolved_backfill = (
        backfill_settings
        if backfill_settings is not None
        else OneBotBackfillSettings.from_environment()
    )
    backfill_lock = asyncio.Lock()
    forward_backfill_lock = asyncio.Lock()
    live_forward_sem = asyncio.Semaphore(DEFAULT_LIVE_FORWARD_CONCURRENCY)
    active_action_clients: list[OneBotWsActionClient] = []

    def _record_control_event(level: str, message: str, detail: dict[str, Any] | None = None) -> None:
        if control_store is not None:
            try:
                control_store.record_event(
                    level="error" if level == "error" else "warning" if level == "warning" else "info",
                    category="onebot",
                    message=message,
                    detail=detail,
                )
            except Exception as exc:  # noqa: BLE001
                logging.getLogger(__name__).warning("onebot control event write failed: %s", exc)

    app = FastAPI(title="Trivae OneBot 11 Receiver", docs_url=None, redoc_url=None)

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        payload: dict[str, Any] = {"status": "ok", **counters.snapshot()}
        if control_store is not None:
            cfg = control_store.read_config()
            payload["config_version"] = cfg.version
            payload["reply_paused"] = cfg.onebot.reply_paused
        return payload

    @app.post("/admin/groups")
    async def list_groups(request: Request) -> dict[str, Any]:
        stamp = request.headers.get("x-trivae-time", "")
        signature = request.headers.get("x-trivae-groups", "")
        if not (len(stamp) == 10 and stamp.isdecimal() and abs(time.time() - int(stamp)) <= 30
                and _token_matches(signature, directory_signature(expected_token, stamp))):
            raise HTTPException(status_code=401, detail="Unauthorized OneBot request")
        if not active_action_clients or counters.snapshot()["bot_online"] is False:
            raise HTTPException(status_code=409, detail="QQ 未连接，请检查 NapCat 登录状态")
        try:
            groups = await fetch_group_list(active_action_clients[-1])
        except (WebSocketDisconnect, RuntimeError, OSError) as exc:
            raise HTTPException(status_code=503, detail="获取 QQ 群列表失败，请稍后重试") from exc
        return {"groups": groups, "startup_defaults": {
            "ingest_group_ids": sorted(service.startup_group_ids),
            "reply_group_ids": sorted(group_reply_handler.allowed_group_ids) if group_reply_handler else [],
            "private_reply_user_ids": sorted(private_reply_handler.allowed_user_ids) if private_reply_handler else [],
        }}

    @app.post("/admin/backfill")
    async def trigger_manual_backfill(request: Request) -> dict[str, Any]:
        raw_body = await request.body()
        if not _verify_http_auth(request.headers, raw_body, expected_token):
            raise HTTPException(status_code=401, detail="Unauthorized OneBot request")
        if not active_action_clients:
            raise HTTPException(status_code=409, detail="NapCat WebSocket is not connected")
        if not service.allowed_group_ids:
            raise HTTPException(status_code=409, detail="No active ingest groups configured for backfill")
        if backfill_lock.locked():
            raise HTTPException(status_code=409, detail="Backfill is already running")
        action_client = active_action_clients[-1]
        async with backfill_lock:
            baselines = await asyncio.to_thread(capture_group_baselines, service)
            summary = await backfill_allowed_groups(
                service, action_client, resolved_backfill,
                baseline_timestamps=baselines, on_outcome=counters.record_outcome,
            )
            counters.record_backfill(summary)
            _record_control_event(
                "info",
                f"手动补采完成：检查 {summary.groups_checked} 群，新增 {summary.inserted} 条",
                {"groups": summary.groups_checked, "inserted": summary.inserted, "duplicate": summary.duplicate, "errors": summary.errors},
            )
            return {
                "status": "ok",
                "groups_checked": summary.groups_checked,
                "inserted": summary.inserted,
                "duplicate": summary.duplicate,
                "errors": summary.errors,
            }

    @app.post("/admin/backfill-forwards")
    async def trigger_forward_backfill(request: Request) -> dict[str, Any]:
        raw_body = await request.body()
        if not _verify_http_auth(request.headers, raw_body, expected_token):
            raise HTTPException(status_code=401, detail="Unauthorized OneBot request")
        if not active_action_clients:
            raise HTTPException(status_code=409, detail="NapCat WebSocket is not connected")
        if forward_backfill_lock.locked():
            raise HTTPException(status_code=409, detail="Forward backfill is already running")
        body: dict[str, Any] = {}
        if raw_body.strip():
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc}") from exc
            if not isinstance(parsed, dict):
                raise HTTPException(status_code=400, detail="Payload must be a JSON object")
            body = parsed
        limit = int(body.get("limit", 200))
        since_ts_ms = int(body["since_ts_ms"]) if body.get("since_ts_ms") is not None else None
        group_id = str(body["group_id"]).strip() if body.get("group_id") is not None else None
        delay_seconds = float(body.get("delay_seconds", DEFAULT_BACKFILL_DELAY_SECONDS))
        if limit <= 0 or delay_seconds < 0:
            raise HTTPException(status_code=400, detail="Invalid limit or delay_seconds")
        action_client = active_action_clients[-1]
        async with forward_backfill_lock:
            summary = await backfill_unresolved_forwards(
                service,
                action_client,
                limit=limit,
                since_ts_ms=since_ts_ms,
                group_id=group_id,
                delay_seconds=delay_seconds,
            )
            _record_control_event(
                "info",
                f"合并转发补采完成：候选 {summary.candidates} 条，拆解 {summary.enriched} 条，空 {summary.empty} 条，失败 {summary.failed} 条",
                {
                    "candidates": summary.candidates,
                    "attempted": summary.attempted,
                    "enriched": summary.enriched,
                    "unchanged": summary.unchanged,
                    "empty": summary.empty,
                    "failed": summary.failed,
                    "api_calls": summary.api_calls,
                },
            )
            return {
                "status": "ok",
                "candidates": summary.candidates,
                "attempted": summary.attempted,
                "enriched": summary.enriched,
                "unchanged": summary.unchanged,
                "empty": summary.empty,
                "failed": summary.failed,
                "api_calls": summary.api_calls,
            }

    @app.post("/onebot/v11/events")
    async def receive_http_event(request: Request) -> dict[str, Any]:
        raw_body = await request.body()
        if not _verify_http_auth(request.headers, raw_body, expected_token):
            raise HTTPException(status_code=401, detail="Unauthorized OneBot request")
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            counters.record_error()
            raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc}") from exc
        if not isinstance(payload, dict):
            counters.record_error()
            raise HTTPException(status_code=400, detail="OneBot event payload must be a JSON object")
        try:
            outcome = await asyncio.to_thread(service.ingest_event, payload)
        except RecordValidationError as exc:
            counters.record_error()
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except sqlite3.OperationalError as exc:
            counters.record_error()
            logger.warning("ONEBOT_HTTP_STORAGE_BUSY error=%s", exc)
            raise HTTPException(status_code=503, detail="Storage temporarily busy; retry event") from exc
        counters.record_outcome(outcome)
        return {
            "status": "ok",
            "result": outcome.status,
            "reason": outcome.reason,
            "session_id": outcome.session_id,
            "internal_message_id": outcome.internal_message_id,
            "lexical_synced": outcome.lexical_synced,
        }

    @app.websocket("/onebot/v11/ws")
    async def receive_ws_events(websocket: WebSocket) -> None:
        ok, reason = _verify_ws_auth(websocket, expected_token)
        if not ok:
            logger.warning("ONEBOT_WS_REJECTED reason=%s", reason)
            await websocket.close(code=4001, reason=reason)
            return

        await websocket.accept()
        counters.add_ws(1)
        ws_send_lock = asyncio.Lock()

        async def _send_ws_action(action_payload: dict[str, Any]) -> None:
            async with ws_send_lock:
                await websocket.send_text(json.dumps(action_payload, ensure_ascii=False))

        action_client = OneBotWsActionClient(_send_ws_action)
        active_action_clients.append(action_client)
        _record_control_event("info", "NapCat WebSocket 已建立连接")

        async def _run_reconnect_backfill(baselines: dict[str, int | None]) -> None:
            if backfill_lock.locked():
                return
            async with backfill_lock:
                try:
                    summary = await backfill_allowed_groups(
                        service, action_client, resolved_backfill,
                        baseline_timestamps=baselines, on_outcome=counters.record_outcome,
                    )
                    if summary.groups_checked > 0:
                        counters.record_backfill(summary)
                        _record_control_event(
                            "info",
                            f"自动补采完成：检查 {summary.groups_checked} 群，新增 {summary.inserted} 条",
                            {"groups": summary.groups_checked, "inserted": summary.inserted, "errors": summary.errors},
                        )
                        logger.info(
                            "ONEBOT_BACKFILL_DONE groups=%d inserted=%d duplicate=%d errors=%d",
                            summary.groups_checked, summary.inserted, summary.duplicate, summary.errors,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 补漏异常不得断开实时 WS
                    counters.record_error()
                    _record_control_event("warning", f"自动补采失败：{type(exc).__name__}")
                    logger.warning("ONEBOT_BACKFILL_FAILED error=%s", type(exc).__name__)

        backfill_task: asyncio.Task[None] | None = None
        forward_tasks: set[asyncio.Task[None]] = set()
        offline_baselines: dict[str, int | None] | None = None
        if resolved_backfill.enabled and service.allowed_group_ids:
            initial_baselines = await asyncio.to_thread(capture_group_baselines, service)
            backfill_task = asyncio.create_task(_run_reconnect_backfill(initial_baselines))

        async def _enrich_live_forward(event_payload: dict[str, Any], message_id: str | None) -> None:
            try:
                async with live_forward_sem:
                    resolved = await resolve_event_forwards(event_payload, action_client)
                    if resolved.resolved_forwards == 0:
                        return
                    enriched_outcome = await asyncio.to_thread(service.ingest_event, resolved.event)
                    logger.info(
                        "ONEBOT_FORWARD_ENRICHED id=%s resolved=%d api_calls=%d enriched=%s lexical_synced=%s",
                        message_id,
                        resolved.resolved_forwards,
                        resolved.api_calls,
                        enriched_outcome.enriched,
                        enriched_outcome.lexical_synced,
                    )
            except asyncio.CancelledError:
                raise
            except (sqlite3.OperationalError, RecordValidationError, ValueError) as exc:
                logger.warning("ONEBOT_FORWARD_ENRICH_FAILED id=%s error=%s", message_id, exc)

        logger.info("ONEBOT_WS_CONNECTED")
        try:
            while True:
                raw_text = await websocket.receive_text()
                try:
                    payload = json.loads(raw_text)
                except json.JSONDecodeError:
                    counters.record_error()
                    logger.warning("ONEBOT_WS_INVALID_JSON")
                    continue
                if not isinstance(payload, dict):
                    counters.record_error()
                    logger.warning("ONEBOT_WS_INVALID_SHAPE")
                    continue
                if "echo" in payload and "post_type" not in payload:
                    if action_client.resolve_response(payload):
                        await asyncio.sleep(0)
                    continue
                if payload.get("post_type") == "meta_event" and payload.get("meta_event_type") == "heartbeat":
                    status_obj = payload.get("status")
                    hb_online = status_obj.get("online") if isinstance(status_obj, dict) else None
                    parsed_online = hb_online if isinstance(hb_online, bool) else None
                    if parsed_online is False and offline_baselines is None and resolved_backfill.enabled and service.allowed_group_ids:
                        offline_baselines = await asyncio.to_thread(capture_group_baselines, service)
                    if counters.record_heartbeat(parsed_online) and resolved_backfill.enabled and service.allowed_group_ids:
                        hb_baselines = offline_baselines if offline_baselines is not None else await asyncio.to_thread(capture_group_baselines, service)
                        offline_baselines = None
                        if backfill_task is None or backfill_task.done():
                            backfill_task = asyncio.create_task(_run_reconnect_backfill(hb_baselines))
                if private_reply_handler is not None and private_reply_handler.schedule_reply(
                    payload,
                    action_client,
                    on_replied=counters.record_replied,
                    on_error=counters.record_error,
                ):
                    continue
                try:
                    outcome = await asyncio.to_thread(service.ingest_event, payload)
                except RecordValidationError as exc:
                    counters.record_error()
                    logger.warning("ONEBOT_EVENT_INVALID error=%s", exc)
                    continue
                except sqlite3.OperationalError as exc:
                    counters.record_error()
                    logger.warning("ONEBOT_WS_STORAGE_BUSY error=%s", exc)
                    continue
                counters.record_outcome(outcome)
                if outcome.status in {"inserted", "conflict", "recalled"}:
                    logger.info(
                        "ONEBOT_EVENT status=%s session_id=%s lexical_synced=%s",
                        outcome.status,
                        outcome.session_id,
                        outcome.lexical_synced,
                    )
                if outcome.status == "inserted" and event_has_unresolved_forward(payload):
                    ftask = asyncio.create_task(_enrich_live_forward(payload, outcome.internal_message_id))
                    forward_tasks.add(ftask)
                    ftask.add_done_callback(forward_tasks.discard)
                if group_reply_handler is not None and outcome.status != "duplicate":
                    group_reply_handler.schedule_reply(
                        payload,
                        action_client,
                        on_replied=counters.record_replied,
                        on_error=counters.record_error,
                    )
        except WebSocketDisconnect:
            logger.info("ONEBOT_WS_DISCONNECTED")
        finally:
            if action_client in active_action_clients:
                active_action_clients.remove(action_client)
            if private_reply_handler is not None:
                private_reply_handler.cancel_for_client(action_client)
            if group_reply_handler is not None:
                group_reply_handler.cancel_for_client(action_client)
            action_client.cancel_all()
            if backfill_task is not None and not backfill_task.done():
                backfill_task.cancel()
            for ftask in list(forward_tasks):
                if not ftask.done():
                    ftask.cancel()
            forward_tasks.clear()
            counters.add_ws(-1)
            _record_control_event("warning", "NapCat WebSocket 已断开连接")

    return app


def configure_onebot_parser(subparsers: Any) -> None:
    onebot_parser = subparsers.add_parser("onebot", help="Receive real-time QQ group messages via OneBot 11")
    sub = onebot_parser.add_subparsers(dest="onebot_command", required=True)
    serve = sub.add_parser("serve", help="Run the OneBot 11 Reverse WS and HTTP POST ingest receiver")
    serve.add_argument("--database", type=Path, default=Path("data/trivae.sqlite3"), help="SQLite Canonical Store path")
    serve.add_argument("--host", default=DEFAULT_ONEBOT_HOST, help="Bind host (use 0.0.0.0 for Docker NapCat)")
    serve.add_argument("--port", type=int, default=DEFAULT_ONEBOT_PORT, help="Bind port (default: 8711)")
    serve.add_argument("--token", default=None, help=f"Required OneBot access token (falls back to {ENV_ONEBOT_TOKEN})")
    serve.add_argument(
        "--group-id",
        action="append",
        default=None,
        help=f"QQ group IDs to collect (default: none); repeat or comma-separate (falls back to {ENV_ONEBOT_GROUP_IDS})",
    )
    serve.add_argument(
        "--reply-private-user-id",
        action="append",
        default=None,
        help=f"Optional QQ user ID allowlist for private-chat replies (falls back to {ENV_ONEBOT_REPLY_PRIVATE_USER_IDS})",
    )
    serve.add_argument(
        "--reply-group-id",
        action="append",
        default=None,
        help=f"Optional QQ group ID allowlist for @bot merged-forward replies (falls back to {ENV_ONEBOT_REPLY_GROUP_IDS})",
    )
    serve.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional dotenv path; defaults to .env in the current directory when present",
    )
    configure_onebot_check_health_parser(sub)


def run_onebot_server(settings: OneBotServerSettings) -> int:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    group_summary = sorted(settings.allowed_group_ids or ())
    reply_users = sorted(settings.reply_private_user_ids) if settings.reply_private_user_ids else "disabled"
    reply_groups = sorted(settings.reply_group_ids) if settings.reply_group_ids else "disabled"
    logger.info(
        "ONEBOT_SERVER_STARTING host=%s port=%s db=%s groups=%s reply_private_users=%s reply_groups=%s",
        settings.host, settings.port, settings.database_path, group_summary, reply_users, reply_groups,
    )
    control_store = RuntimeControlStore.for_canonical_database(settings.database_path)
    reply_handler = OneBotPrivateReplyHandler(
        allowed_user_ids=settings.reply_private_user_ids,
        database_path=settings.database_path,
        control_store=control_store,
    )
    group_reply_handler = OneBotGroupReplyHandler(
        allowed_group_ids=settings.reply_group_ids,
        database_path=settings.database_path,
        control_store=control_store,
    )
    try:
        with OneBotIngestService(
            settings.database_path,
            allowed_group_ids=settings.allowed_group_ids,
            control_store=control_store,
        ) as service:
            app = create_onebot_app(
                service,
                token=settings.token,
                private_reply_handler=reply_handler,
                group_reply_handler=group_reply_handler,
                control_store=control_store,
            )
            uvicorn.run(app, host=settings.host, port=settings.port, log_level="warning")
    finally:
        reply_handler.close()
        group_reply_handler.close()
        control_store.close()
    return 0


def run_onebot_command(args: argparse.Namespace) -> int:
    if args.onebot_command == "check-health":
        return run_onebot_check_health(args)
    if args.onebot_command != "serve":
        print(f"Error: unsupported onebot command: {args.onebot_command}")
        return 1
    try:
        load_environment_file(args.env_file)
        token = (args.token if args.token is not None else os.environ.get(ENV_ONEBOT_TOKEN, "")).strip()
        if not token:
            print(f"Error: OneBot access token is required (--token or {ENV_ONEBOT_TOKEN}).")
            return 1
        allowed_group_ids = parse_id_allowlist(
            args.group_id,
            os.environ.get(ENV_ONEBOT_GROUP_IDS),
            cli_flag="--group-id",
            env_name=ENV_ONEBOT_GROUP_IDS,
            label="QQ group IDs",
        )
        reply_private_user_ids = parse_id_allowlist(
            args.reply_private_user_id,
            os.environ.get(ENV_ONEBOT_REPLY_PRIVATE_USER_IDS),
            cli_flag="--reply-private-user-id",
            env_name=ENV_ONEBOT_REPLY_PRIVATE_USER_IDS,
            label="QQ user IDs",
        )
        reply_group_ids = parse_id_allowlist(
            args.reply_group_id,
            os.environ.get(ENV_ONEBOT_REPLY_GROUP_IDS),
            cli_flag="--reply-group-id",
            env_name=ENV_ONEBOT_REPLY_GROUP_IDS,
            label="QQ group IDs",
        )
        return run_onebot_server(
            OneBotServerSettings(
                database_path=args.database,
                token=token,
                host=args.host,
                port=args.port,
                allowed_group_ids=allowed_group_ids,
                reply_private_user_ids=reply_private_user_ids,
                reply_group_ids=reply_group_ids,
            )
        )
    except KeyboardInterrupt:
        print("OneBot receiver stopped.")
        return 0
    except (DotenvError, IngestionError, ValueError) as exc:
        print(f"Error: {exc}")
        return 1
