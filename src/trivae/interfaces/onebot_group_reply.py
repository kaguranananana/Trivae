"""OneBot 11 群聊 @小号 问答与合并转发卡片回复执行器。"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trivae.bootstrap.application import TrivaeApplication, create_application
from trivae.data.ingestion.onebot import ONEBOT_PLATFORM
from trivae.data.ingestion.onebot_segments import (
    normalize_segments,
    optional_text,
    parse_cq_string_segments,
)
from trivae.interfaces.onebot_backfill import OneBotWsActionClient, OneBotWsActionError
from trivae.interfaces.onebot_reply import (
    DEFAULT_REPLY_TIMEOUT_SECONDS,
    TRUNCATED_SUFFIX,
    coerce_positive_id,
    parse_positive_id_set,
    run_trivae_query,
)
from trivae.query.evidence.inline_citations import strip_injected_inline_citations

logger = logging.getLogger(__name__)

MAX_GROUP_FORWARD_CHARS = 12000
MAX_FORWARD_NODE_CHARS = 900
MAX_FORWARD_QUESTION_CHARS = 500
MAX_FORWARD_ANSWER_NODES = 19
DEFAULT_GROUP_COOLDOWN_SECONDS = 15.0
DEFAULT_BOT_NICKNAME = "Trivae"
_HEADING_SPLIT_RE = re.compile(r"\n+(?=#{1,3}\s+)")
# 群聊公开问答仅开放严格按 session_id 隔离的消息检索能力，屏蔽可能读取跨群全局备注/活跃时间的成员与 SQL 工具。
_GROUP_FULL_CAPABILITIES = (
    "lexical_search",
    "semantic_search",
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


@dataclass(frozen=True)
class GroupMentionRequest:
    """命中白名单群内 @小号 提问事件后的标准化请求。"""

    group_id: str
    user_id: str
    self_id: str
    asker_name: str
    question: str


def _pack_units(units: list[str], *, separator: str, limit: int) -> list[str]:
    chunks: list[str] = []
    current = ""
    for unit in units:
        if len(unit) > limit:
            if current:
                chunks.append(current)
                current = ""
            if separator == "\n\n" and "\n" in unit:
                chunks.extend(_pack_units(unit.split("\n"), separator="\n", limit=limit))
            else:
                chunks.extend(unit[i : i + limit] for i in range(0, len(unit), limit))
            continue
        candidate = f"{current}{separator}{unit}" if current else unit
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = unit
    if current:
        chunks.append(current)
    return chunks


def split_forward_answer_chunks(
    answer: str,
    *,
    max_node_chars: int = MAX_FORWARD_NODE_CHARS,
    max_nodes: int = MAX_FORWARD_ANSWER_NODES,
) -> list[str]:
    """将最终回答按标题与段落切分为适合 QQ 合并转发阅读的气泡分段（去除引用角标）。"""

    cleaned = strip_injected_inline_citations(answer).replace("\r\n", "\n").strip()
    if not cleaned:
        return ["这次没有查到足够信息，可以补充一下关键词或时间范围再问我。"]
    if len(cleaned) > MAX_GROUP_FORWARD_CHARS:
        cutoff = max(1, MAX_GROUP_FORWARD_CHARS - len(TRUNCATED_SUFFIX))
        cleaned = cleaned[:cutoff].rstrip() + TRUNCATED_SUFFIX

    sections = [part.strip() for part in _HEADING_SPLIT_RE.split(cleaned) if part.strip()]
    chunks: list[str] = []
    for section in sections:
        if len(section) <= max_node_chars:
            chunks.append(section)
        else:
            paragraphs = [p.strip() for p in re.split(r"\n{2,}", section) if p.strip()]
            chunks.extend(_pack_units(paragraphs, separator="\n\n", limit=max_node_chars))

    if len(chunks) <= max_nodes:
        return chunks
    kept = chunks[: max_nodes - 1]
    overflow_tail = chunks[max_nodes - 1]
    cutoff = max(1, max_node_chars - len(TRUNCATED_SUFFIX))
    tail_text = overflow_tail[:cutoff].rstrip()
    if not tail_text.endswith(TRUNCATED_SUFFIX.strip()):
        tail_text += TRUNCATED_SUFFIX
    kept.append(tail_text)
    return kept


def build_group_forward_nodes(
    *,
    question: str,
    answer: str,
    asker_user_id: str,
    asker_name: str,
    bot_user_id: str,
    bot_nickname: str = DEFAULT_BOT_NICKNAME,
) -> list[dict[str, Any]]:
    """构造 OneBot 11 / NapCat `send_group_forward_msg` 所需的 `node` 列表（仅展示问题与最终回答）。"""

    question_text = question.strip()
    if len(question_text) > MAX_FORWARD_QUESTION_CHARS:
        question_text = question_text[: MAX_FORWARD_QUESTION_CHARS - 1].rstrip() + "…"
    nodes: list[dict[str, Any]] = [
        {
            "type": "node",
            "data": {
                "user_id": asker_user_id,
                "nickname": asker_name,
                "content": [{"type": "text", "data": {"text": question_text}}],
            },
        }
    ]
    for chunk in split_forward_answer_chunks(answer):
        nodes.append(
            {
                "type": "node",
                "data": {
                    "user_id": bot_user_id,
                    "nickname": bot_nickname,
                    "content": [{"type": "text", "data": {"text": chunk}}],
                },
            }
        )
    return nodes


class OneBotGroupReplyHandler:
    """响应白名单群内任意成员的 @小号 提问，限定当前群检索并以合并转发卡片回复最终回答。"""

    def __init__(
        self,
        *,
        allowed_group_ids: Collection[str],
        database_path: Path | None = None,
        query_runner: GroupQueryRunnerFn | None = None,
        timeout_seconds: float = DEFAULT_REPLY_TIMEOUT_SECONDS,
        cooldown_seconds: float = DEFAULT_GROUP_COOLDOWN_SECONDS,
        bot_nickname: str = DEFAULT_BOT_NICKNAME,
    ) -> None:
        if database_path is None and query_runner is None:
            raise ValueError("Either database_path or query_runner must be provided")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if cooldown_seconds < 0:
            raise ValueError("cooldown_seconds must be non-negative")

        self.allowed_group_ids = parse_positive_id_set(allowed_group_ids, label="QQ group ID in group reply allowlist")
        self._database_path = database_path
        self._query_runner = query_runner
        self._timeout_seconds = timeout_seconds
        self._cooldown_seconds = cooldown_seconds
        self._bot_nickname = bot_nickname.strip() or DEFAULT_BOT_NICKNAME
        self._application: TrivaeApplication | None = None
        self._in_flight_groups: dict[str, object] = {}
        self._last_reply_monotonic: dict[str, float] = {}
        self._tasks: dict[asyncio.Task[None], tuple[OneBotWsActionClient, str, object]] = {}

    def _ensure_application(self) -> TrivaeApplication:
        if self._application is None:
            assert self._database_path is not None
            self._application = create_application(self._database_path)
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

    def matches_group_event(self, event: Mapping[str, Any]) -> GroupMentionRequest | None:
        """若为白名单群内有效 @小号 提问，返回标准化请求；否则返回 None。"""

        if event.get("post_type") != "message" or event.get("message_type") != "group":
            return None
        group_id = coerce_positive_id(event.get("group_id"))
        if group_id is None or group_id not in self.allowed_group_ids:
            return None
        user_id = coerce_positive_id(event.get("user_id"))
        self_id = coerce_positive_id(event.get("self_id"))
        if user_id is None or self_id is None or user_id == self_id:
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

        sender_raw = event.get("sender")
        sender_map = sender_raw if isinstance(sender_raw, Mapping) else {}
        asker_name = optional_text(sender_map.get("card")) or optional_text(sender_map.get("nickname")) or user_id
        return GroupMentionRequest(
            group_id=group_id,
            user_id=user_id,
            self_id=self_id,
            asker_name=asker_name,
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
        if self._cooldown_seconds > 0:
            last_done = self._last_reply_monotonic.get(matched.group_id)
            if last_done is not None and (time.monotonic() - last_done) < self._cooldown_seconds:
                logger.info("ONEBOT_GROUP_REPLY_COOLDOWN group_id=%s user_id=%s", matched.group_id, matched.user_id)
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

    async def _run_query(self, group_id: str, question: str) -> str:
        if self._query_runner is not None:
            return await self._query_runner(group_id, question)
        return await run_trivae_query(
            self._ensure_application(),
            question,
            allowed_session_ids=(f"{ONEBOT_PLATFORM}:{group_id}",),
            max_chars=MAX_GROUP_FORWARD_CHARS,
            full_capabilities=_GROUP_FULL_CAPABILITIES,
            lexical_only_capabilities=_GROUP_LEXICAL_ONLY_CAPABILITIES,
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
                    self._run_query(request.group_id, request.question),
                    timeout=self._timeout_seconds,
                )
            except asyncio.TimeoutError:
                query_failed = True
                if on_error is not None:
                    on_error()
                logger.warning("ONEBOT_GROUP_REPLY_TIMEOUT group_id=%s user_id=%s", request.group_id, request.user_id)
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
                reply_text = "查询暂时出错，请稍后再试。"

            nodes = build_group_forward_nodes(
                question=request.question,
                answer=reply_text,
                asker_user_id=request.user_id,
                asker_name=request.asker_name,
                bot_user_id=request.self_id,
                bot_nickname=self._bot_nickname,
            )
            try:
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
                    "ONEBOT_GROUP_REPLIED group_id=%s user_id=%s nodes=%d chars=%d",
                    request.group_id,
                    request.user_id,
                    len(nodes),
                    len(reply_text),
                )
        finally:
            if sent_ok:
                self._last_reply_monotonic[request.group_id] = time.monotonic()
            if self._in_flight_groups.get(request.group_id) is lock_token:
                self._in_flight_groups.pop(request.group_id, None)
