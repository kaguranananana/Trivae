"""OneBot 11 群聊 @小号 问答与合并转发卡片回复执行器。"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trivae.bootstrap.application import TrivaeApplication, create_application
from trivae.config.runtime_control import GroupControlRule
from trivae.config.runtime_control_store import RuntimeControlStore
from trivae.data.ingestion.onebot import ONEBOT_PLATFORM
from trivae.data.ingestion.onebot_segments import (
    normalize_segments,
    optional_text,
    parse_cq_string_segments,
)
from trivae.interfaces.onebot_backfill import OneBotWsActionClient, OneBotWsActionError
from trivae.interfaces.onebot_reply import (
    DEFAULT_BOT_NICKNAME,
    DEFAULT_REPLY_TIMEOUT_SECONDS,
    MAX_FORWARD_CHARS,
    build_forward_nodes,
    coerce_positive_id,
    format_qq_plain_text,
    parse_positive_id_set,
    run_trivae_query,
    split_forward_answer_chunks,
)
from trivae.interfaces.onebot_text import is_short_plain_reply

logger = logging.getLogger(__name__)

MAX_GROUP_FORWARD_CHARS = MAX_FORWARD_CHARS
DEFAULT_GROUP_COOLDOWN_SECONDS = 15.0
# 群聊公开问答仅开放严格按 session_id 隔离的消息检索能力，屏蔽可能读取跨群全局备注/活跃时间的成员与 SQL 工具。
_GROUP_FULL_CAPABILITIES = (
    "lexical_search",
    "hybrid_search",
    "get_recent_messages",
    "get_message_context",
)
_GROUP_LEXICAL_ONLY_CAPABILITIES = (
    "lexical_search",
    "get_recent_messages",
    "get_message_context",
)

GroupQueryRunnerFn = Callable[[str, str], Awaitable[str]]
build_group_forward_nodes = build_forward_nodes
__all__ = [
    "GroupMentionRequest",
    "OneBotGroupReplyHandler",
    "build_group_forward_nodes",
    "split_forward_answer_chunks",
]


@dataclass(frozen=True)
class GroupMentionRequest:
    """命中白名单群内 @小号 提问事件后的标准化请求。"""

    group_id: str
    user_id: str
    self_id: str
    question: str


class OneBotGroupReplyHandler:
    """响应白名单群内任意成员的 @小号 提问，限定当前群检索并以合并转发卡片回复最终回答。"""

    def __init__(
        self,
        *,
        allowed_group_ids: Collection[str] | None = None,
        database_path: Path | None = None,
        query_runner: GroupQueryRunnerFn | None = None,
        timeout_seconds: float = DEFAULT_REPLY_TIMEOUT_SECONDS,
        cooldown_seconds: float = DEFAULT_GROUP_COOLDOWN_SECONDS,
        bot_nickname: str = DEFAULT_BOT_NICKNAME,
        control_store: RuntimeControlStore | None = None,
    ) -> None:
        if database_path is None and query_runner is None:
            raise ValueError("Either database_path or query_runner must be provided")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if cooldown_seconds < 0:
            raise ValueError("cooldown_seconds must be non-negative")

        if allowed_group_ids is None:
            if control_store is None:
                raise ValueError("QQ group ID in group reply allowlist cannot be empty")
            self.allowed_group_ids: frozenset[str] = frozenset()
        else:
            self.allowed_group_ids = parse_positive_id_set(allowed_group_ids, label="QQ group ID in group reply allowlist")
        self._database_path = database_path
        self._query_runner = query_runner
        self._timeout_seconds = timeout_seconds
        self._cooldown_seconds = cooldown_seconds
        self._bot_nickname = bot_nickname.strip() or DEFAULT_BOT_NICKNAME
        self._control_store = control_store
        self._application: TrivaeApplication | None = None
        self._in_flight_groups: dict[str, object] = {}
        self._last_reply_monotonic: dict[str, float] = {}
        self._tasks: dict[asyncio.Task[None], tuple[OneBotWsActionClient, str, object]] = {}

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
        """WS 断连时取消绑定在该连接上的所有在途群聊查询并立即释放同群占用锁。"""

        cancelled = 0
        for task, (client, group_id, token) in list(self._tasks.items()):
            if client is not action_client:
                continue
            if self._in_flight_groups.get(group_id) is token:
                self._in_flight_groups.pop(group_id, None)
            if not task.done():
                task.cancel()
                cancelled += 1
        return cancelled

    def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()
        self._in_flight_groups.clear()
        if self._application is not None:
            self._application.close()
            self._application = None

    def _is_group_user_authorized(self, group_id: str, user_id: str) -> bool:
        if self._control_store is None:
            return group_id in self.allowed_group_ids
        cfg = self._control_store.read_config().onebot
        if cfg.reply_paused:
            return False
        rule = cfg.groups.get(group_id, GroupControlRule())
        mode = rule.effective_reply_mode(group_id, self.allowed_group_ids)
        if mode == "off":
            return False
        if mode == "admins_only":
            return user_id in cfg.admin_user_ids
        if mode == "allowlist":
            return user_id in rule.reply_allowlist_user_ids or user_id in cfg.admin_user_ids
        return True

    def matches_group_event(self, event: Mapping[str, Any]) -> GroupMentionRequest | None:
        """若为已授权群内有效 @小号 提问，返回标准化请求；否则返回 None。"""

        if event.get("post_type") != "message" or event.get("message_type") != "group":
            return None
        group_id = coerce_positive_id(event.get("group_id"))
        user_id = coerce_positive_id(event.get("user_id"))
        self_id = coerce_positive_id(event.get("self_id"))
        if group_id is None or user_id is None or self_id is None or user_id == self_id:
            return None
        if not self._is_group_user_authorized(group_id, user_id):
            return None

        raw_message = event.get("message")
        raw_fallback = event.get("raw_message")
        if isinstance(raw_message, list):
            segments: list[Any] = raw_message
        elif isinstance(raw_message, str):
            segments = parse_cq_string_segments(raw_message)
        elif isinstance(raw_fallback, str):
            segments = parse_cq_string_segments(raw_fallback)
        else:
            return None

        mentioned_bot = False
        remaining: list[dict[str, Any]] = []
        for segment in segments:
            if not isinstance(segment, Mapping):
                return None
            seg_type = optional_text(segment.get("type"))
            raw_data = segment.get("data")
            data = raw_data if isinstance(raw_data, Mapping) else {}
            if seg_type == "at" and coerce_positive_id(data.get("qq")) == self_id:
                mentioned_bot = True
                continue
            remaining.append(dict(segment))
        if not mentioned_bot:
            return None

        try:
            _, question, _ = normalize_segments(remaining, None)
        except Exception:
            return None
        question = question.strip()
        if not question:
            return None

        return GroupMentionRequest(
            group_id=group_id,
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
        """异步派发群聊 @小号 查询与合并转发回发；同群并发或冷却期内静默跳过。"""

        matched = self.matches_group_event(event)
        if matched is None:
            return False
        if matched.group_id in self._in_flight_groups:
            logger.info("ONEBOT_GROUP_REPLY_BUSY group_id=%s user_id=%s", matched.group_id, matched.user_id)
            return False
        cooldown_seconds = self._cooldown_seconds
        if self._control_store is not None:
            cfg = self._control_store.read_config().onebot
            rule = cfg.groups.get(matched.group_id)
            cooldown_seconds = (
                rule.cooldown_seconds
                if rule is not None and rule.cooldown_seconds is not None
                else cfg.default_group_cooldown_seconds
            )
        if cooldown_seconds > 0:
            last_done = self._last_reply_monotonic.get(matched.group_id)
            if last_done is not None and (time.monotonic() - last_done) < cooldown_seconds:
                logger.info("ONEBOT_GROUP_REPLY_COOLDOWN group_id=%s user_id=%s", matched.group_id, matched.user_id)
                return False
        if self._control_store is not None:
            cfg = self._control_store.read_config().onebot
            rule = cfg.groups.get(matched.group_id)
            group_limit = (
                rule.daily_limit
                if rule is not None and rule.daily_limit is not None
                else cfg.default_group_daily_limit
            )
            user_limit = (
                rule.user_daily_limit
                if rule is not None and rule.user_daily_limit is not None
                else cfg.default_user_daily_limit
            )
            allowed, reason = self._control_store.check_and_record_daily_reply(
                group_id=matched.group_id,
                user_id=matched.user_id,
                group_limit=group_limit,
                user_limit=user_limit,
            )
            if not allowed:
                logger.info(
                    "ONEBOT_GROUP_REPLY_QUOTA group_id=%s user_id=%s reason=%s",
                    matched.group_id,
                    matched.user_id,
                    reason,
                )
                self._control_store.record_event(
                    level="warning",
                    category="onebot_reply",
                    message=f"群 {matched.group_id} 用户 {matched.user_id} 触发每日回复上限",
                    detail={"group_id": matched.group_id, "user_id": matched.user_id, "reason": reason},
                )
                return False

        token = object()
        self._in_flight_groups[matched.group_id] = token
        try:
            task = asyncio.create_task(
                self._handle_group_query(
                    request=matched,
                    action_client=action_client,
                    lock_token=token,
                    on_replied=on_replied,
                    on_error=on_error,
                )
            )
        except Exception:
            if self._in_flight_groups.get(matched.group_id) is token:
                self._in_flight_groups.pop(matched.group_id, None)
            raise
        self._tasks[task] = (action_client, matched.group_id, token)
        task.add_done_callback(lambda done: self._tasks.pop(done, None))
        return True

    async def _run_query(self, group_id: str, question: str, *, user_id: str | None = None) -> str:
        if self._query_runner is not None:
            return await self._query_runner(group_id, question)
        req_id = f"onebot-group:{group_id}:{user_id or '0'}:{uuid.uuid4().hex[:8]}"
        return await run_trivae_query(
            self._ensure_application(),
            question,
            allowed_session_ids=(f"{ONEBOT_PLATFORM}:{group_id}",),
            max_chars=MAX_GROUP_FORWARD_CHARS,
            full_capabilities=_GROUP_FULL_CAPABILITIES,
            lexical_only_capabilities=_GROUP_LEXICAL_ONLY_CAPABILITIES,
            request_id=req_id,
            model_group_id=group_id,
        )

    async def _handle_group_query(
        self,
        *,
        request: GroupMentionRequest,
        action_client: OneBotWsActionClient,
        lock_token: object,
        on_replied: Callable[[], None] | None,
        on_error: Callable[[], None] | None,
    ) -> None:
        query_failed = False
        sent_ok = False
        try:
            try:
                reply_text = await asyncio.wait_for(
                    self._run_query(request.group_id, request.question, user_id=request.user_id),
                    timeout=self._timeout_seconds,
                )
            except asyncio.TimeoutError:
                query_failed = True
                if on_error is not None:
                    on_error()
                logger.warning("ONEBOT_GROUP_REPLY_TIMEOUT group_id=%s user_id=%s", request.group_id, request.user_id)
                if self._control_store is not None:
                    self._control_store.record_event(
                        level="warning",
                        category="onebot_reply",
                        message=f"群 {request.group_id} 查询超时",
                        detail={"group_id": request.group_id, "user_id": request.user_id},
                    )
                reply_text = "这次查询超时了，可以缩小时间范围或关键词再试一次。"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                query_failed = True
                if on_error is not None:
                    on_error()
                logger.warning(
                    "ONEBOT_GROUP_REPLY_FAILED group_id=%s user_id=%s error=%s",
                    request.group_id,
                    request.user_id,
                    type(exc).__name__,
                )
                if self._control_store is not None:
                    self._control_store.record_event(
                        level="error",
                        category="onebot_reply",
                        message=f"群 {request.group_id} 查询失败：{type(exc).__name__}",
                        detail={"group_id": request.group_id, "user_id": request.user_id, "error": type(exc).__name__},
                    )
                reply_text = "查询暂时出错，请稍后再试。"

            plain_text = format_qq_plain_text(reply_text)
            use_plain_msg = is_short_plain_reply(plain_text)
            nodes: list[dict[str, Any]] = []
            try:
                if use_plain_msg:
                    await action_client.call_action(
                        "send_group_msg",
                        {
                            "group_id": int(request.group_id),
                            "message": [
                                {"type": "at", "data": {"qq": request.user_id}},
                                {"type": "text", "data": {"text": f" {plain_text}"}},
                            ],
                        },
                    )
                else:
                    nodes = build_group_forward_nodes(
                        answer=reply_text,
                        bot_user_id=request.self_id,
                        bot_nickname=self._bot_nickname,
                    )
                    await action_client.call_action(
                        "send_group_forward_msg",
                        {"group_id": int(request.group_id), "messages": nodes},
                    )
                sent_ok = True
            except asyncio.CancelledError:
                raise
            except (OneBotWsActionError, Exception) as exc:
                if not query_failed and on_error is not None:
                    on_error()
                logger.warning(
                    "ONEBOT_GROUP_REPLY_SEND_FAILED group_id=%s user_id=%s error=%s",
                    request.group_id,
                    request.user_id,
                    exc,
                )
                return

            if not query_failed:
                if on_replied is not None:
                    on_replied()
                logger.info(
                    "ONEBOT_GROUP_REPLIED group_id=%s user_id=%s mode=%s nodes=%d chars=%d",
                    request.group_id,
                    request.user_id,
                    "plain" if use_plain_msg else "forward",
                    len(nodes),
                    len(plain_text if use_plain_msg else reply_text),
                )
        finally:
            if sent_ok:
                self._last_reply_monotonic[request.group_id] = time.monotonic()
            if self._in_flight_groups.get(request.group_id) is lock_token:
                self._in_flight_groups.pop(request.group_id, None)
