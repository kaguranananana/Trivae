"""OneBot 11 实时接收端（Reverse WebSocket + HTTP POST）与 ``trivae onebot serve`` CLI。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect

from trivae.config.dotenv import DotenvError, load_environment_file
from trivae.data.ingestion.onebot import OneBotIngestOutcome, OneBotIngestService
from trivae.data.model import IngestionError, RecordValidationError
from trivae.interfaces.onebot_backfill import (
    OneBotBackfillSettings,
    OneBotBackfillSummary,
    OneBotWsActionClient,
    backfill_allowed_groups,
    capture_group_baselines,
)
from trivae.interfaces.onebot_group_reply import OneBotGroupReplyHandler
from trivae.interfaces.onebot_monitor import configure_onebot_check_health_parser, run_onebot_check_health
from trivae.interfaces.onebot_reply import OneBotPrivateReplyHandler, parse_id_allowlist

DEFAULT_ONEBOT_HOST = "127.0.0.1"
DEFAULT_ONEBOT_PORT = 8711
ENV_ONEBOT_TOKEN = "TRIVAE_ONEBOT_TOKEN"
ENV_ONEBOT_GROUP_IDS = "TRIVAE_ONEBOT_GROUP_IDS"
ENV_ONEBOT_REPLY_PRIVATE_USER_IDS = "TRIVAE_ONEBOT_REPLY_PRIVATE_USER_IDS"
ENV_ONEBOT_REPLY_GROUP_IDS = "TRIVAE_ONEBOT_REPLY_GROUP_IDS"

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OneBotServerSettings:
    """``trivae onebot serve`` 启动配置。"""

    database_path: Path
    token: str
    host: str = DEFAULT_ONEBOT_HOST
    port: int = DEFAULT_ONEBOT_PORT
    allowed_group_ids: frozenset[str] | None = None
    reply_private_user_ids: frozenset[str] | None = None
    reply_group_ids: frozenset[str] | None = None


class _ReceiverCounters:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {
            "inserted": 0,
            "duplicate": 0,
            "conflict": 0,
            "recalled": 0,
            "ignored": 0,
            "replied": 0,
            "errors": 0,
            "ws_connections": 0,
            "backfill_runs": 0,
            "backfill_inserted": 0,
        }
        self._timestamps: dict[str, int | None] = {
            "last_connected_at": None,
            "last_disconnected_at": None,
            "last_backfill_at": None,
            "last_heartbeat_at": None,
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
) -> FastAPI:
    """构造 OneBot 11 接收端 FastAPI app（支持 Reverse WS 与 HTTP POST）。"""

    expected_token = token.strip()
    if not expected_token:
        raise ValueError("OneBot access token must be a non-empty string")

    counters = _ReceiverCounters()
    resolved_backfill = (
        backfill_settings
        if backfill_settings is not None
        else OneBotBackfillSettings.from_environment()
    )
    backfill_lock = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield

    app = FastAPI(title="Trivae OneBot 11 Receiver", docs_url=None, redoc_url=None, lifespan=lifespan)

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"status": "ok", **counters.snapshot()}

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
                        logger.info(
                            "ONEBOT_BACKFILL_DONE groups=%d inserted=%d duplicate=%d errors=%d",
                            summary.groups_checked, summary.inserted, summary.duplicate, summary.errors,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 补漏异常不得断开实时 WS
                    counters.record_error()
                    logger.warning("ONEBOT_BACKFILL_FAILED error=%s", type(exc).__name__)

        backfill_task: asyncio.Task[None] | None = None
        offline_baselines: dict[str, int | None] | None = None
        if resolved_backfill.enabled and service.allowed_group_ids:
            # 在消费首条实时消息前拍下各群基线水位，避免新消息抬高水位跳过离线缺口。
            initial_baselines = await asyncio.to_thread(capture_group_baselines, service)
            backfill_task = asyncio.create_task(_run_reconnect_backfill(initial_baselines))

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
            if private_reply_handler is not None:
                private_reply_handler.cancel_for_client(action_client)
            if group_reply_handler is not None:
                group_reply_handler.cancel_for_client(action_client)
            action_client.cancel_all()
            if backfill_task is not None and not backfill_task.done():
                backfill_task.cancel()
            counters.add_ws(-1)

    return app


def configure_onebot_parser(subparsers: Any) -> None:
    """声明 ``trivae onebot`` 子命令参数。"""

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
        help=f"Optional QQ group ID allowlist; repeat or comma-separate (falls back to {ENV_ONEBOT_GROUP_IDS})",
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
    """运行 OneBot 11 实时入库接收端。"""

    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    group_summary = sorted(settings.allowed_group_ids) if settings.allowed_group_ids else "all"
    reply_users = sorted(settings.reply_private_user_ids) if settings.reply_private_user_ids else "disabled"
    reply_groups = sorted(settings.reply_group_ids) if settings.reply_group_ids else "disabled"
    logger.info(
        "ONEBOT_SERVER_STARTING host=%s port=%s db=%s groups=%s reply_private_users=%s reply_groups=%s",
        settings.host, settings.port, settings.database_path, group_summary, reply_users, reply_groups,
    )
    reply_handler = (
        OneBotPrivateReplyHandler(allowed_user_ids=settings.reply_private_user_ids, database_path=settings.database_path)
        if settings.reply_private_user_ids
        else None
    )
    group_reply_handler = (
        OneBotGroupReplyHandler(allowed_group_ids=settings.reply_group_ids, database_path=settings.database_path)
        if settings.reply_group_ids
        else None
    )
    try:
        with OneBotIngestService(settings.database_path, allowed_group_ids=settings.allowed_group_ids) as service:
            app = create_onebot_app(
                service,
                token=settings.token,
                private_reply_handler=reply_handler,
                group_reply_handler=group_reply_handler,
            )
            uvicorn.run(app, host=settings.host, port=settings.port, log_level="warning")
    finally:
        if reply_handler is not None:
            reply_handler.close()
        if group_reply_handler is not None:
            group_reply_handler.close()
    return 0


def run_onebot_command(args: argparse.Namespace) -> int:
    """执行 ``trivae onebot`` CLI 子命令。"""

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
