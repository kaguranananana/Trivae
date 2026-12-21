"""Application facade 结果到 Web JSON 的 bounded projection。

只输出普通值；不把 canonical 大 payload、secret 或 raw SDK object 带进浏览器。
"""

from __future__ import annotations

from typing import Any, Mapping

from trivae.bootstrap.status import ApplicationReadiness
from trivae.capabilities.contracts import ExecutionScope, format_timestamp_utc
from trivae.conversation.contracts import Conversation, ConversationMessage, ConversationSummary
from trivae.data.model import ChatSession
from trivae.query.evidence import (
    AnswerArtifact,
    AnswerSourceSummary,
    MessageDisplaySnapshot,
    MessageSource,
    StructuredSource,
    answer_source_summaries,
)
from trivae.query.evidence.web_evidence import is_web_locator
from trivae.retrieval.structured import MessageProjection

MAX_SOURCE_CONTEXT_MESSAGES = 12


def project_readiness(readiness: ApplicationReadiness) -> dict[str, object]:
    """readiness 已是 secret-safe projection；直接复用其 to_dict。"""

    return readiness.to_dict()


def project_sessions(sessions: tuple[ChatSession, ...]) -> list[dict[str, object]]:
    """Source Session 列表（scope picker 数据源）；与 AI Conversation 是不同概念。"""

    return [
        {
            "session_id": session.session_id,
            "platform": session.platform,
            "name": session.name,
            "chat_type": session.chat_type,
        }
        for session in sessions
    ]


def project_scope(scope: ExecutionScope | None) -> dict[str, object] | None:
    """把 trusted scope 快照回给前端，保证 follow-up 能原样回传。"""

    if scope is None:
        return None
    return {
        "mode": "all" if scope.allowed_session_ids is None else "sessions",
        "session_ids": None if scope.allowed_session_ids is None else list(scope.allowed_session_ids),
        "start_timestamp": scope.start_timestamp,
        "end_timestamp": scope.end_timestamp,
        "max_results": scope.max_results,
    }


def project_conversation_summary(summary: ConversationSummary) -> dict[str, object]:
    """Conversation 侧栏条目；preview/title 由 Conversation Store 提供。"""

    return {
        "conversation_id": summary.conversation_id,
        "created_at": summary.created_at,
        "updated_at": summary.updated_at,
        "title": summary.title,
        "message_count": summary.message_count,
        "preview": summary.preview,
        "scope": project_scope(summary.scope),
        "archived_at": summary.archived_at,
    }


def project_source_snapshot(snapshot: MessageDisplaySnapshot) -> dict[str, object]:
    """message citation 的可信展示快照。"""

    payload: dict[str, object] = {
        "session_display": snapshot.session_display,
        "author_display": snapshot.author_display,
        "timestamp_ms": snapshot.timestamp_ms,
        "timezone": snapshot.timezone,
        "excerpt": snapshot.excerpt,
        "excerpt_truncated": snapshot.excerpt_truncated,
        "excerpt_offset": snapshot.excerpt_offset,
        "content_total_chars": snapshot.content_total_chars,
        "source_message_id": snapshot.source_message_id,
        "urls": list(snapshot.urls),
    }
    if snapshot.forward is not None:
        # 来源面板只显示 Finalizer 固定下来的 occurrence，不从回答正文推断转发位置。
        payload["forward"] = snapshot.forward.to_dict()
    if snapshot.sender_platform_id is not None or snapshot.sender_uin is not None:
        payload["sender_platform_id"] = snapshot.sender_platform_id
        payload["sender_uin"] = snapshot.sender_uin
    if snapshot.unexpanded_forward_paths:
        payload["unexpanded_forward_paths"] = list(snapshot.unexpanded_forward_paths)
    return payload


def project_source_summary(summary: AnswerSourceSummary) -> dict[str, object]:
    """一个去重后的 answer source；locator 细节按 source 类型投影。"""

    reference = summary.reference
    base: dict[str, object] = {
        "index": summary.index,
        "evidence_ids": list(summary.evidence_ids),
        "relations": list(summary.relations),
    }
    if isinstance(reference, MessageSource):
        base["kind"] = "message"
        base["session_id"] = reference.session_id
        base["internal_message_id"] = reference.internal_message_id
        if reference.snapshot is not None:
            base["snapshot"] = project_source_snapshot(reference.snapshot)
        return base
    if isinstance(reference, StructuredSource):
        if is_web_locator(reference.locator) and isinstance(reference.value_snapshot, Mapping):
            snap = reference.value_snapshot
            base["kind"] = "web"
            base["locator_kind"] = reference.locator_kind
            base["locator"] = reference.locator
            base["title"] = str(snap.get("title") or snap.get("url") or "外部网页")
            base["url"] = str(snap.get("url") or "")
            base["site_name"] = str(snap.get("site_name") or "")
            base["excerpt"] = str(snap.get("snippet") or snap.get("excerpt") or "")
            raw_urls = snap.get("urls")
            web_urls = [str(u) for u in raw_urls if isinstance(u, str) and u] if isinstance(raw_urls, (list, tuple)) else []
            if base["url"] and base["url"] not in web_urls:
                web_urls.insert(0, str(base["url"]))
            base["urls"] = web_urls
            if snap.get("fetched_at"):
                base["fetched_at"] = str(snap["fetched_at"])
            if "from_cache" in snap:
                base["from_cache"] = bool(snap["from_cache"])
            base["value"] = _json_safe(reference.value_snapshot)
            if reference.execution_limitations:
                base["limitations"] = list(reference.execution_limitations)
            return base
        base["kind"] = "structured"
        base["locator_kind"] = reference.locator_kind
        base["locator"] = reference.locator
        base["value"] = _json_safe(reference.value_snapshot)
        if reference.execution_limitations:
            base["limitations"] = list(reference.execution_limitations)
        return base
    # SourceHandleReference 是未完成 finalization 的残余引用；显式表达 unavailable。
    base["kind"] = "unavailable"
    base["source_id"] = reference.source_id
    return base


def project_answer_blocks(
    artifact: AnswerArtifact,
    *,
    summaries: tuple[AnswerSourceSummary, ...] | None = None,
) -> list[dict[str, object]]:
    """按正式证据绑定投影段落引用，绝不从正文或列表顺序猜测。"""

    # 去重来源编号与 Sources 面板使用同一个公共函数，避免重复计算。
    resolved_summaries = answer_source_summaries(artifact) if summaries is None else summaries
    # 每段只关联其显式绑定的 Evidence。
    bindings = {binding.content_block_id: set(binding.evidence_ids) for binding in artifact.citation_bindings}
    return [
        {
            "block_id": block.block_id,
            "text": block.text,
            "source_indices": [
                summary.index
                for summary in resolved_summaries
                if bindings.get(block.block_id, set()).intersection(summary.evidence_ids)
            ],
        }
        for block in artifact.content_blocks
    ]


def project_message(message: ConversationMessage) -> dict[str, object]:
    """一条 conversation message 的完整 UI projection（含 sources/trace/过程摘要）。"""

    payload: dict[str, object] = {
        "message_id": message.message_id,
        "ordinal": message.ordinal,
        "role": message.role,
        "content": message.content,
        "created_at": message.created_at,
        "trace_id": message.trace_id,
        "process_projection": _json_safe(message.process_projection),
    }
    if message.answer_artifact is not None:
        summaries = answer_source_summaries(message.answer_artifact)
        payload["sources"] = [project_source_summary(summary) for summary in summaries]
        payload["limitations"] = list(message.answer_artifact.limitations)
        payload["answer_blocks"] = project_answer_blocks(message.answer_artifact, summaries=summaries)
        if message.answer_artifact.resolved_time_range is not None:
            payload["resolved_time_range"] = dict(message.answer_artifact.resolved_time_range)
        if message.answer_artifact.retrieval_coverage is not None:
            payload["retrieval_coverage"] = dict(message.answer_artifact.retrieval_coverage)
        if message.answer_artifact.retrieval_windows:
            payload["retrieval_windows"] = [window.to_dict() for window in message.answer_artifact.retrieval_windows]
    return payload


def project_conversation(conversation: Conversation) -> dict[str, object]:
    """Open/Resume conversation 的完整响应。"""

    return {
        "conversation_id": conversation.conversation_id,
        "created_at": conversation.created_at,
        "updated_at": conversation.updated_at,
        "scope": project_scope(conversation.scope),
        "archived_at": conversation.archived_at,
        "messages": [project_message(message) for message in conversation.messages],
    }


def _project_context_entry(
    message: MessageProjection,
    *,
    is_target: bool,
) -> dict[str, object]:
    entry: dict[str, object] = {
        "internal_message_id": message.internal_message_id,
        "session_id": message.session_id,
        "session_display": message.session_display,
        "sender": message.sender_name or message.sender_user_id or message.sender_platform_id,
        "timestamp": message.timestamp,
        "content": message.normalized_content,
        "is_target": is_target,
    }
    if message.forward is not None:
        # drill-down 与回答来源保留相同的父子链；timestamp 仍按外层转发时间解释。
        entry["forward"] = message.forward.to_dict()
        entry["timestamp_semantics"] = "forwarded_at"
        entry["original_timestamp_utc"] = (
            None
            if message.forward.original_timestamp is None
            else format_timestamp_utc(message.forward.original_timestamp)
        )
        entry["source_message_id"] = message.source_message_id
        entry["sender_platform_id"] = message.sender_platform_id
        entry["sender_uin"] = message.sender_uin
    if message.unexpanded_forward_paths:
        entry["unexpanded_forward_paths"] = list(message.unexpanded_forward_paths)
    return entry


def project_context_messages(
    messages: tuple[MessageProjection, ...],
    *,
    target_internal_message_id: str,
    outer_before: tuple[MessageProjection, ...] = (),
    outer_after: tuple[MessageProjection, ...] = (),
) -> dict[str, object]:
    """来源上下文 drill-down；目标消息与邻居都来自 canonical read。"""

    projected = [
        _project_context_entry(message, is_target=message.internal_message_id == target_internal_message_id)
        for message in messages[:MAX_SOURCE_CONTEXT_MESSAGES]
    ]
    payload: dict[str, object] = {"messages": projected}
    if outer_before:
        payload["outer_before"] = [
            _project_context_entry(message, is_target=False)
            for message in outer_before[:MAX_SOURCE_CONTEXT_MESSAGES]
        ]
    if outer_after:
        payload["outer_after"] = [
            _project_context_entry(message, is_target=False)
            for message in outer_after[:MAX_SOURCE_CONTEXT_MESSAGES]
        ]
    return payload


def _json_safe(value: Any) -> Any:
    """递归把普通值转成 JSON-safe 值；tuple → list。"""

    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return str(value)
