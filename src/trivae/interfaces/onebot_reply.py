"""OneBot 11 私聊问答回复执行器（仅面向显式白名单用户，不触发群聊发言）。"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping
from pathlib import Path
from typing import Any

from trivae.bootstrap.application import TrivaeApplication, create_application
from trivae.capabilities.contracts import ExecutionScope
from trivae.data.ingestion.onebot_segments import POSITIVE_INT_RE, normalize_segments
from trivae.query.contracts import QueryRequest, QueryResult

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

SendActionFn = Callable[[dict[str, Any]], Awaitable[None]]
QueryRunnerFn = Callable[[str], Awaitable[str]]


def _extract_private_question(event: Mapping[str, Any]) -> str:
    _, text, _ = normalize_segments(event.get("message"), event.get("raw_message"))
    return text.strip()


def _format_query_result(result: QueryResult) -> str:
    answer = (result.final_answer or "").strip()
    if not answer:
        if result.finalization_error is not None:
            return f"查询未生成可交付答案（{result.finalization_error.code}），可以换个问法再试。"
        return "这次没有查到足够信息，可以补充一下关键词或时间范围再问我。"
    if len(answer) > MAX_QQ_REPLY_CHARS:
        return answer[: MAX_QQ_REPLY_CHARS - 20].rstrip() + "\n\n（内容较长已截断）"
    return answer


class OneBotPrivateReplyHandler:
    """只响应显式白名单 QQ 号的私聊提问，复用 TrivaeApplication.query 经同一 WS 回发。"""

    def __init__(
        self,
        *,
        allowed_user_ids: Collection[str],
        database_path: Path | None = None,
        query_runner: QueryRunnerFn | None = None,
        timeout_seconds: float = DEFAULT_REPLY_TIMEOUT_SECONDS,
    ) -> None:
        parsed: set[str] = set()
        for raw_uid in allowed_user_ids:
            candidate = str(raw_uid).strip()
            if not POSITIVE_INT_RE.fullmatch(candidate):
                raise ValueError(f"Invalid QQ user ID in private reply allowlist: {raw_uid!r}")
            parsed.add(candidate)
        if not parsed:
            raise ValueError("Private reply allowlist cannot be empty")
        if database_path is None and query_runner is None:
            raise ValueError("Either database_path or query_runner must be provided")

        self.allowed_user_ids: frozenset[str] = frozenset(parsed)
        self._database_path = database_path
        self._query_runner = query_runner
        self._timeout_seconds = timeout_seconds
        self._application: TrivaeApplication | None = None
        self._in_flight_users: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()

    def _ensure_application(self) -> TrivaeApplication:
        if self._application is None:
            assert self._database_path is not None
            self._application = create_application(self._database_path)
        return self._application

    def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()
        if self._application is not None:
            self._application.close()
            self._application = None

    def matches_private_event(self, event: Mapping[str, Any]) -> tuple[str, str] | None:
        """若为白名单用户的有效私聊提问，返回 (user_id, question)；否则返回 None。"""

        if event.get("post_type") != "message" or event.get("message_type") != "private":
            return None
        raw_user_id = event.get("user_id")
        if isinstance(raw_user_id, bool) or raw_user_id is None:
            return None
        user_id = str(raw_user_id).strip()
        if user_id not in self.allowed_user_ids:
            return None
        if event.get("self_id") is not None and str(event.get("self_id")).strip() == user_id:
            return None
        try:
            question = _extract_private_question(event)
        except Exception:
            return None
        if not question:
            return None
        return user_id, question

    def schedule_reply(
        self,
        event: Mapping[str, Any],
        send_action: SendActionFn,
        *,
        on_replied: Callable[[], None] | None = None,
        on_error: Callable[[], None] | None = None,
    ) -> bool:
        """异步派发私聊查询与回发，不阻塞同连接上的群消息实时入库。"""

        matched = self.matches_private_event(event)
        if matched is None:
            return False
        user_id, question = matched
        task = asyncio.create_task(
            self._handle_private_query(
                user_id=user_id,
                question=question,
                send_action=send_action,
                on_replied=on_replied,
                on_error=on_error,
            )
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def _run_query(self, question: str) -> str:
        if self._query_runner is not None:
            return await self._query_runner(question)
        application = self._ensure_application()
        capabilities = QueryRequest.available_capabilities
        try:
            sem_status = application.semantic_index_status()
            if sem_status.status in ("missing", "failed", "building"):
                capabilities = _LEXICAL_ONLY_CAPABILITIES
        except Exception:
            capabilities = _LEXICAL_ONLY_CAPABILITIES
        request = QueryRequest(
            query=question,
            scope=ExecutionScope(allowed_session_ids=None),
            available_capabilities=capabilities,
        )
        result = await application.query(request)
        return _format_query_result(result)

    async def _handle_private_query(
        self,
        *,
        user_id: str,
        question: str,
        send_action: SendActionFn,
        on_replied: Callable[[], None] | None,
        on_error: Callable[[], None] | None,
    ) -> None:
        if user_id in self._in_flight_users:
            await self._send_private_text(send_action, user_id, "上一条还在查，稍等片刻再问我～")
            return
        self._in_flight_users.add(user_id)
        try:
            reply_text = await asyncio.wait_for(self._run_query(question), timeout=self._timeout_seconds)
            await self._send_private_text(send_action, user_id, reply_text)
            if on_replied is not None:
                on_replied()
            logger.info("ONEBOT_PRIVATE_REPLIED user_id=%s chars=%d", user_id, len(reply_text))
        except asyncio.TimeoutError:
            if on_error is not None:
                on_error()
            logger.warning("ONEBOT_PRIVATE_REPLY_TIMEOUT user_id=%s", user_id)
            await self._send_private_text(send_action, user_id, "这次查询超时了，可以缩小时间范围或关键词再试一次。")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if on_error is not None:
                on_error()
            logger.warning("ONEBOT_PRIVATE_REPLY_FAILED user_id=%s error=%s", user_id, type(exc).__name__)
            await self._send_private_text(send_action, user_id, f"查询出错（{type(exc).__name__}），请稍后再试。")
        finally:
            self._in_flight_users.discard(user_id)

    @staticmethod
    async def _send_private_text(send_action: SendActionFn, user_id: str, text: str) -> None:
        payload = {
            "action": "send_private_msg",
            "params": {
                "user_id": int(user_id),
                "message": [{"type": "text", "data": {"text": text}}],
            },
            "echo": f"trivae-reply-{uuid.uuid4().hex[:12]}",
        }
        await send_action(payload)
