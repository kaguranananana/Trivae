from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Collection, Coroutine, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trivae.bootstrap.application import TrivaeApplication, create_application
from trivae.capabilities.contracts import ExecutionScope
from trivae.capabilities.python_sandbox import is_sandbox_capability_ready
from trivae.capabilities.web_search import is_web_capability_ready
from trivae.config.runtime_control_store import RuntimeControlStore
from trivae.data.ingestion.onebot_segments import POSITIVE_INT_RE, normalize_segments
from trivae.interfaces.onebot_backfill import OneBotWsActionClient, OneBotWsActionError
from trivae.interfaces.onebot_text import (
    DEFAULT_BOT_NICKNAME,
    MAX_FORWARD_ANSWER_NODES,
    MAX_FORWARD_CHARS,
    MAX_FORWARD_NODE_CHARS,
    TRUNCATED_SUFFIX,
    build_forward_nodes,
    format_qq_plain_text,
    split_forward_answer_chunks,
)
from trivae.query.contracts import QueryRequest, QueryResult
from trivae.query.evidence.inline_citations import strip_injected_inline_citations

logger = logging.getLogger(__name__)

MAX_QQ_REPLY_CHARS = 2500
DEFAULT_REPLY_TIMEOUT_SECONDS = 120.0
_LEXICAL_ONLY_CAPABILITIES = (
    "lexical_search",
    "get_recent_messages",
    "get_message_context",
    "find_members",
    "get_schema",
    "execute_sql",
)

QueryRunnerFn = Callable[[str], Awaitable[str]]
__all__ = [
    "DEFAULT_BOT_NICKNAME",
    "DEFAULT_REPLY_TIMEOUT_SECONDS",
    "MAX_FORWARD_ANSWER_NODES",
    "MAX_FORWARD_CHARS",
    "MAX_FORWARD_NODE_CHARS",
    "MAX_QQ_REPLY_CHARS",
    "OneBotPrivateReplyHandler",
    "PrivateQuestionRequest",
    "TRUNCATED_SUFFIX",
    "build_forward_nodes",
    "coerce_positive_id",
    "format_qq_plain_text",
    "format_query_result",
    "parse_id_allowlist",
    "parse_positive_id_set",
    "run_trivae_query",
    "split_forward_answer_chunks",
]


@dataclass(frozen=True)
class PrivateQuestionRequest:
    user_id: str
    self_id: str
    question: str


def parse_id_allowlist(
    cli_values: list[str] | None,
    env_value: str | None,
    *,
    cli_flag: str,
    env_name: str,
    label: str,
) -> frozenset[str] | None:
    if cli_values is None and env_value is None:
        return None
    raw_items: list[str] = []
    source_name = cli_flag if cli_values is not None else env_name
    if cli_values is not None:
        for item in cli_values:
            raw_items.extend(part.strip() for part in item.split(","))
    elif env_value is not None:
        raw_items.extend(part.strip() for part in env_value.split(","))
    non_empty = [item for item in raw_items if item]
    if not non_empty:
        raise ValueError(f"{source_name} was explicitly set but contains no valid {label}")
    for item in non_empty:
        if not POSITIVE_INT_RE.fullmatch(item):
            raise ValueError(f"Invalid {label} in {source_name}: {item!r}")
    return frozenset(non_empty)


def parse_positive_id_set(raw_ids: Collection[str], *, label: str) -> frozenset[str]:
    parsed: set[str] = set()
    for raw_id in raw_ids:
        candidate = str(raw_id).strip()
        if not POSITIVE_INT_RE.fullmatch(candidate):
            raise ValueError(f"Invalid {label}: {raw_id!r}")
        parsed.add(candidate)
    if not parsed:
        raise ValueError(f"{label} allowlist cannot be empty")
    return frozenset(parsed)


def coerce_positive_id(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    candidate = str(value).strip()
    if POSITIVE_INT_RE.fullmatch(candidate):
        return candidate
    return None


def _extract_private_question(event: Mapping[str, Any]) -> str:
    _, text, _ = normalize_segments(event.get("message"), event.get("raw_message"))
    return text.strip()


def format_query_result(result: QueryResult, *, max_chars: int = MAX_QQ_REPLY_CHARS) -> str:
    answer = strip_injected_inline_citations(result.final_answer or "").strip()
    if not answer:
        if result.finalization_error is not None:
            return f"查询未生成可交付答案（{result.finalization_error.code}），可以换个问法再试。"
        return "这次没有查到足够信息，可以补充一下关键词或时间范围再问我。"
    if len(answer) > max_chars:
        cutoff = max(1, max_chars - len(TRUNCATED_SUFFIX))
        return answer[:cutoff].rstrip() + TRUNCATED_SUFFIX
    return answer


async def run_trivae_query(
    application: TrivaeApplication,
    question: str,
    *,
    allowed_session_ids: tuple[str, ...] | None,
    max_chars: int,
    full_capabilities: tuple[str, ...] = QueryRequest.available_capabilities,
    lexical_only_capabilities: tuple[str, ...] = _LEXICAL_ONLY_CAPABILITIES,
    request_id: str | None = None,
    model_group_id: str | None = None,
) -> str:
    capabilities = full_capabilities
    try:
        sem_status = application.semantic_index_status()
        if sem_status.status in ("missing", "failed", "building"):
            capabilities = lexical_only_capabilities
    except Exception:
        capabilities = lexical_only_capabilities
    registry = getattr(application, "capability_registry", None)
    request = QueryRequest(
        query=question,
        scope=ExecutionScope(allowed_session_ids=allowed_session_ids),
        request_id=request_id,
        available_capabilities=capabilities,
        web_search_enabled=registry is not None and is_web_capability_ready(registry),
        sandbox_enabled=registry is not None and is_sandbox_capability_ready(registry),
    )
    if model_group_id is not None and isinstance(application, TrivaeApplication):
        result = await application.query(request, model_group_id=model_group_id)
    else:
        result = await application.query(request)
    return format_query_result(result, max_chars=max_chars)


class _OneBotReplyBase:
    def __init__(
        self,
        *,
        database_path: Path | None,
        timeout_seconds: float,
        bot_nickname: str,
        control_store: RuntimeControlStore | None,
    ) -> None:
        self._database_path = database_path
        self._timeout_seconds = timeout_seconds
        self._bot_nickname = bot_nickname.strip() or DEFAULT_BOT_NICKNAME
        self._control_store = control_store
        self._application: TrivaeApplication | None = None
        self._in_flight: dict[str, object] = {}
        self._tasks: dict[asyncio.Task[None], tuple[OneBotWsActionClient, str | None, object | None]] = {}

    def _ensure_application(self) -> TrivaeApplication:
        if self._application is None:
            assert self._database_path is not None
            self._application = create_application(
                self._database_path,
                control_store=self._control_store,
                runtime_channel="onebot",
            )
        return self._application

    def cancel_for_client(self, action_client: OneBotWsActionClient) -> int:
        cancelled = 0
        for task, (client, key, token) in list(self._tasks.items()):
            if client is not action_client:
                continue
            if key is not None and token is not None and self._in_flight.get(key) is token:
                self._in_flight.pop(key, None)
            if not task.done():
                task.cancel()
                cancelled += 1
        return cancelled

    def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()
        self._in_flight.clear()
        if self._application is not None:
            self._application.close()
            self._application = None

    def _release_lock(self, key: str, token: object) -> None:
        if self._in_flight.get(key) is token:
            self._in_flight.pop(key, None)

    def _spawn_task(
        self,
        coro: Coroutine[Any, Any, None],
        action_client: OneBotWsActionClient,
        *,
        lock_key: str | None = None,
        lock_token: object | None = None,
    ) -> None:
        try:
            task: asyncio.Task[None] = asyncio.create_task(coro)
        except Exception:
            if lock_key is not None and lock_token is not None:
                self._release_lock(lock_key, lock_token)
            raise
        self._tasks[task] = (action_client, lock_key, lock_token)
        task.add_done_callback(lambda done: self._tasks.pop(done, None))

    async def _execute_query_with_timeout(
        self,
        coro: Awaitable[str],
        *,
        log_prefix: str,
        log_target: str,
        event_subject: str,
        detail: dict[str, Any],
        error_reply: Callable[[Exception], str],
        on_error: Callable[[], None] | None,
    ) -> tuple[str, bool]:
        try:
            return await asyncio.wait_for(coro, timeout=self._timeout_seconds), False
        except asyncio.TimeoutError:
            if on_error is not None:
                on_error()
            logger.warning("%s_TIMEOUT %s", log_prefix, log_target)
            if self._control_store is not None:
                self._control_store.record_event(
                    level="warning", category="onebot_reply", message=f"{event_subject}查询超时", detail=detail,
                )
            return "这次查询超时了，可以缩小时间范围或关键词再试一次。", True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if on_error is not None:
                on_error()
            logger.warning("%s_FAILED %s error=%s", log_prefix, log_target, type(exc).__name__)
            if self._control_store is not None:
                self._control_store.record_event(
                    level="error",
                    category="onebot_reply",
                    message=f"{event_subject}查询失败：{type(exc).__name__}",
                    detail={**detail, "error": type(exc).__name__},
                )
            return error_reply(exc), True


class OneBotPrivateReplyHandler(_OneBotReplyBase):
    def __init__(
        self,
        *,
        allowed_user_ids: Collection[str] | None = None,
        database_path: Path | None = None,
        query_runner: QueryRunnerFn | None = None,
        timeout_seconds: float = DEFAULT_REPLY_TIMEOUT_SECONDS,
        bot_nickname: str = DEFAULT_BOT_NICKNAME,
        control_store: RuntimeControlStore | None = None,
    ) -> None:
        if database_path is None and query_runner is None:
            raise ValueError("Either database_path or query_runner must be provided")
        if allowed_user_ids is None:
            if control_store is None:
                raise ValueError("QQ user ID in private reply allowlist cannot be empty")
            self.allowed_user_ids: frozenset[str] = frozenset()
        else:
            self.allowed_user_ids = parse_positive_id_set(allowed_user_ids, label="QQ user ID in private reply allowlist")
        super().__init__(
            database_path=database_path,
            timeout_seconds=timeout_seconds,
            bot_nickname=bot_nickname,
            control_store=control_store,
        )
        self._query_runner = query_runner
        self._in_flight_users = self._in_flight

    def _effective_allowed_users(self) -> frozenset[str] | None:
        if self._control_store is None:
            return self.allowed_user_ids
        cfg = self._control_store.read_config().onebot
        if cfg.reply_paused or not cfg.private_reply_enabled:
            return None
        if cfg.private_reply_user_ids is not None:
            return frozenset(cfg.private_reply_user_ids)
        return self.allowed_user_ids

    def matches_private_event(self, event: Mapping[str, Any]) -> PrivateQuestionRequest | None:
        if event.get("post_type") != "message" or event.get("message_type") != "private":
            return None
        allowed_users = self._effective_allowed_users()
        if not allowed_users:
            return None
        user_id = coerce_positive_id(event.get("user_id"))
        self_id = coerce_positive_id(event.get("self_id"))
        if user_id is None or self_id is None or user_id not in allowed_users or user_id == self_id:
            return None
        try:
            question = _extract_private_question(event)
        except Exception as exc:
            logger.warning("ONEBOT_PRIVATE_EXTRACT_FAILED user_id=%s error=%s", user_id, exc)
            return None
        if not question:
            return None
        return PrivateQuestionRequest(
            user_id=user_id,
            self_id=self_id,
            question=question,
        )

    def schedule_reply(
        self,
        event: Mapping[str, Any],
        action_client: OneBotWsActionClient,
        *,
        on_replied: Callable[[], None] | None = None,
        on_error: Callable[[], None] | None = None,
    ) -> bool:
        matched = self.matches_private_event(event)
        if matched is None:
            return False
        if matched.user_id in self._in_flight:
            self._spawn_task(self._send_busy_notice(action_client, matched.user_id), action_client)
            return True
        if self._control_store is not None:
            cfg = self._control_store.read_config().onebot
            allowed, reason = self._control_store.check_and_record_daily_reply(
                group_id=None,
                user_id=matched.user_id,
                group_limit=None,
                user_limit=cfg.default_user_daily_limit,
            )
            if not allowed:
                logger.info("ONEBOT_PRIVATE_REPLY_QUOTA user_id=%s reason=%s", matched.user_id, reason)
                self._control_store.record_event(
                    level="warning",
                    category="onebot_reply",
                    message=f"私聊用户 {matched.user_id} 触发每日回复上限",
                    detail={"user_id": matched.user_id, "reason": reason},
                )
                return False

        token = object()
        self._in_flight[matched.user_id] = token
        self._spawn_task(
            self._handle_private_query(
                request=matched,
                action_client=action_client,
                lock_token=token,
                on_replied=on_replied,
                on_error=on_error,
            ),
            action_client,
            lock_key=matched.user_id,
            lock_token=token,
        )
        return True

    async def _run_query(self, request: PrivateQuestionRequest) -> str:
        if self._query_runner is not None:
            return await self._query_runner(request.question)
        return await run_trivae_query(
            self._ensure_application(),
            request.question,
            allowed_session_ids=None,
            max_chars=MAX_FORWARD_CHARS,
            request_id=f"onebot-private:{request.user_id}:{uuid.uuid4().hex[:8]}",
        )

    async def _handle_private_query(
        self,
        *,
        request: PrivateQuestionRequest,
        action_client: OneBotWsActionClient,
        lock_token: object,
        on_replied: Callable[[], None] | None,
        on_error: Callable[[], None] | None,
    ) -> None:
        try:
            reply_text, query_failed = await self._execute_query_with_timeout(
                self._run_query(request),
                log_prefix="ONEBOT_PRIVATE_REPLY",
                log_target=f"user_id={request.user_id}",
                event_subject=f"私聊用户 {request.user_id} ",
                detail={"user_id": request.user_id},
                error_reply=lambda exc: f"查询出错（{type(exc).__name__}），请稍后再试。",
                on_error=on_error,
            )

            nodes = build_forward_nodes(
                answer=reply_text,
                bot_user_id=request.self_id,
                bot_nickname=self._bot_nickname,
            )
            try:
                await action_client.call_action(
                    "send_private_forward_msg",
                    {"user_id": int(request.user_id), "messages": nodes},
                )
            except asyncio.CancelledError:
                raise
            except (OneBotWsActionError, Exception) as exc:
                if not query_failed and on_error is not None:
                    on_error()
                logger.warning("ONEBOT_PRIVATE_REPLY_SEND_FAILED user_id=%s error=%s", request.user_id, exc)
                return

            if not query_failed:
                if on_replied is not None:
                    on_replied()
                logger.info(
                    "ONEBOT_PRIVATE_REPLIED user_id=%s nodes=%d chars=%d",
                    request.user_id,
                    len(nodes),
                    len(reply_text),
                )
        finally:
            self._release_lock(request.user_id, lock_token)

    @staticmethod
    async def _send_busy_notice(action_client: OneBotWsActionClient, user_id: str) -> None:
        try:
            await action_client.call_action(
                "send_private_msg",
                {
                    "user_id": int(user_id),
                    "message": [{"type": "text", "data": {"text": "上一条还在查，稍等片刻再问我～"}}],
                },
            )
        except asyncio.CancelledError:
            raise
        except (OneBotWsActionError, Exception) as exc:
            logger.warning("ONEBOT_PRIVATE_BUSY_NOTICE_FAILED user_id=%s error=%s", user_id, exc)
