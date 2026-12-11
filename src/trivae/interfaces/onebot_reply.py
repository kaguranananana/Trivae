"""OneBot 11 私聊合并转发问答执行器与共享转发/问答辅助函数。"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trivae.bootstrap.application import TrivaeApplication, create_application
from trivae.capabilities.contracts import ExecutionScope
from trivae.data.ingestion.onebot_segments import POSITIVE_INT_RE, normalize_segments, optional_text
from trivae.interfaces.onebot_backfill import OneBotWsActionClient, OneBotWsActionError
from trivae.query.contracts import QueryRequest, QueryResult
from trivae.query.evidence.inline_citations import strip_injected_inline_citations

logger = logging.getLogger(__name__)

MAX_QQ_REPLY_CHARS = 2500
MAX_FORWARD_CHARS = 12000
MAX_FORWARD_NODE_CHARS = 900
MAX_FORWARD_QUESTION_CHARS = 500
MAX_FORWARD_ANSWER_NODES = 19
DEFAULT_REPLY_TIMEOUT_SECONDS = 120.0
DEFAULT_BOT_NICKNAME = "Trivae"
TRUNCATED_SUFFIX = "\n\n（内容较长已截断）"
_HEADING_SPLIT_RE = re.compile(r"\n+(?=#{1,3}\s+)")
_LEXICAL_ONLY_CAPABILITIES = (
    "lexical_search",
    "get_recent_messages",
    "get_message_context",
    "find_members",
    "get_schema",
    "execute_sql",
)

QueryRunnerFn = Callable[[str], Awaitable[str]]


@dataclass(frozen=True)
class PrivateQuestionRequest:
    """命中白名单私聊提问事件后的标准化请求。"""

    user_id: str
    self_id: str
    asker_name: str
    question: str


def parse_id_allowlist(
    cli_values: list[str] | None,
    env_value: str | None,
    *,
    cli_flag: str,
    env_name: str,
    label: str,
) -> frozenset[str] | None:
    """解析 CLI 或环境变量中的逗号分隔正整数 QQ/群号白名单。"""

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
    """提取纯最终回答并去除行内 `[[cite:N]]` 标记，按上限安全截断。"""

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
) -> str:
    capabilities = full_capabilities
    try:
        sem_status = application.semantic_index_status()
        if sem_status.status in ("missing", "failed", "building"):
            capabilities = lexical_only_capabilities
    except Exception:
        capabilities = lexical_only_capabilities
    request = QueryRequest(
        query=question,
        scope=ExecutionScope(allowed_session_ids=allowed_session_ids),
        available_capabilities=capabilities,
    )
    result = await application.query(request)
    return format_query_result(result, max_chars=max_chars)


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
    if len(cleaned) > MAX_FORWARD_CHARS:
        cutoff = max(1, MAX_FORWARD_CHARS - len(TRUNCATED_SUFFIX))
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


def build_forward_nodes(
    *,
    question: str,
    answer: str,
    asker_user_id: str,
    asker_name: str,
    bot_user_id: str,
    bot_nickname: str = DEFAULT_BOT_NICKNAME,
) -> list[dict[str, Any]]:
    """构造 OneBot 11 / NapCat 合并转发 `node` 列表（仅展示问题与最终回答，私聊与群聊共用）。"""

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


class OneBotPrivateReplyHandler:
    """只响应显式白名单 QQ 号的私聊提问，复用 TrivaeApplication.query 经同一 WS 发回合并转发卡片。"""

    def __init__(
        self,
        *,
        allowed_user_ids: Collection[str],
        database_path: Path | None = None,
        query_runner: QueryRunnerFn | None = None,
        timeout_seconds: float = DEFAULT_REPLY_TIMEOUT_SECONDS,
        bot_nickname: str = DEFAULT_BOT_NICKNAME,
    ) -> None:
        if database_path is None and query_runner is None:
            raise ValueError("Either database_path or query_runner must be provided")

        self.allowed_user_ids = parse_positive_id_set(allowed_user_ids, label="QQ user ID in private reply allowlist")
        self._database_path = database_path
        self._query_runner = query_runner
        self._timeout_seconds = timeout_seconds
        self._bot_nickname = bot_nickname.strip() or DEFAULT_BOT_NICKNAME
        self._application: TrivaeApplication | None = None
        self._in_flight_users: dict[str, object] = {}
        self._tasks: dict[asyncio.Task[None], tuple[OneBotWsActionClient, str | None, object | None]] = {}

    def _ensure_application(self) -> TrivaeApplication:
        if self._application is None:
            assert self._database_path is not None
            self._application = create_application(self._database_path)
        return self._application

    def cancel_for_client(self, action_client: OneBotWsActionClient) -> int:
        """WS 断连时取消绑定在该连接上的在途私聊查询并立即释放同用户锁。"""

        cancelled = 0
        for task, (client, user_id, token) in list(self._tasks.items()):
            if client is not action_client:
                continue
            if user_id is not None and token is not None and self._in_flight_users.get(user_id) is token:
                self._in_flight_users.pop(user_id, None)
            if not task.done():
                task.cancel()
                cancelled += 1
        return cancelled

    def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()
        self._in_flight_users.clear()
        if self._application is not None:
            self._application.close()
            self._application = None

    def matches_private_event(self, event: Mapping[str, Any]) -> PrivateQuestionRequest | None:
        """若为白名单用户的有效私聊提问，返回标准化请求；否则返回 None。"""

        if event.get("post_type") != "message" or event.get("message_type") != "private":
            return None
        user_id = coerce_positive_id(event.get("user_id"))
        self_id = coerce_positive_id(event.get("self_id"))
        if user_id is None or self_id is None or user_id not in self.allowed_user_ids or user_id == self_id:
            return None
        try:
            question = _extract_private_question(event)
        except Exception:
            return None
        if not question:
            return None
        sender_raw = event.get("sender")
        sender_map = sender_raw if isinstance(sender_raw, Mapping) else {}
        asker_name = optional_text(sender_map.get("remark")) or optional_text(sender_map.get("nickname")) or user_id
        return PrivateQuestionRequest(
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
        """异步派发私聊查询与合并转发回发，不阻塞同连接上的群消息实时入库。"""

        matched = self.matches_private_event(event)
        if matched is None:
            return False
        if matched.user_id in self._in_flight_users:
            busy_task = asyncio.create_task(self._send_busy_notice(action_client, matched.user_id))
            self._tasks[busy_task] = (action_client, None, None)
            busy_task.add_done_callback(lambda done: self._tasks.pop(done, None))
            return True

        token = object()
        self._in_flight_users[matched.user_id] = token
        try:
            task = asyncio.create_task(
                self._handle_private_query(
                    request=matched,
                    action_client=action_client,
                    lock_token=token,
                    on_replied=on_replied,
                    on_error=on_error,
                )
            )
        except Exception:
            if self._in_flight_users.get(matched.user_id) is token:
                self._in_flight_users.pop(matched.user_id, None)
            raise
        self._tasks[task] = (action_client, matched.user_id, token)
        task.add_done_callback(lambda done: self._tasks.pop(done, None))
        return True

    async def _run_query(self, question: str) -> str:
        if self._query_runner is not None:
            return await self._query_runner(question)
        return await run_trivae_query(
            self._ensure_application(),
            question,
            allowed_session_ids=None,
            max_chars=MAX_FORWARD_CHARS,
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
        query_failed = False
        try:
            try:
                reply_text = await asyncio.wait_for(self._run_query(request.question), timeout=self._timeout_seconds)
            except asyncio.TimeoutError:
                query_failed = True
                if on_error is not None:
                    on_error()
                logger.warning("ONEBOT_PRIVATE_REPLY_TIMEOUT user_id=%s", request.user_id)
                reply_text = "这次查询超时了，可以缩小时间范围或关键词再试一次。"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                query_failed = True
                if on_error is not None:
                    on_error()
                logger.warning("ONEBOT_PRIVATE_REPLY_FAILED user_id=%s error=%s", request.user_id, type(exc).__name__)
                reply_text = f"查询出错（{type(exc).__name__}），请稍后再试。"

            nodes = build_forward_nodes(
                question=request.question,
                answer=reply_text,
                asker_user_id=request.user_id,
                asker_name=request.asker_name,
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
            if self._in_flight_users.get(request.user_id) is lock_token:
                self._in_flight_users.pop(request.user_id, None)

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
