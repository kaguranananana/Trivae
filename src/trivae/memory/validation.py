"""记忆提案的代码级硬安检门：证据绑定、同群归属、长度边界与隐私泄露拦截。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal, cast

from trivae.memory.contracts import (
    MEMORY_KINDS,
    DiscussionSide,
    DiscussionSummary,
    DistillConfig,
    MemoryKind,
    MemoryOperation,
    beijing_day,
)
from trivae.retrieval.structured import MessageProjection

# 严格按 RFC 3986 ASCII URL 字符匹配，不在中文标点或紧随正文中吞掉后续手机号/隐私字段。
_URL_STRIP_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", re.IGNORECASE)
_TITLE_URL_RE = re.compile(r"https?:|www\.", re.IGNORECASE)
_SPEAKER_LEAK_RE = re.compile(r"群友\s*\d+")
_AT_MENTION_RE = re.compile(r"(?<![A-Za-z0-9._%+-])@[\w\u4e00-\u9fff-]{1,30}")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_QQ_EXPLICIT_RE = re.compile(r"(?:QQ|qq|扣扣)[号:\s：]{0,4}\d{5,11}")
# 使用 ASCII 边界而非 \b，避免中文紧贴密钥（如“密钥为sk-...请保密”）绕过拦截。
_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|Bearer\s+[A-Za-z0-9._-]{16,})"
)


@dataclass(frozen=True)
class ValidationOutcome:
    """单条模型提案经过代码安检门后的校验结果。"""

    operation: MemoryOperation | None = None
    skipped: bool = False
    rejected_reason: str | None = None


def _privacy_issue(texts: list[str]) -> str | None:
    for raw in texts:
        if not raw:
            continue
        if _SPEAKER_LEAK_RE.search(raw):
            return "speaker_label_leak"
        if _SECRET_RE.search(raw):
            return "secret_leak"
        if _EMAIL_RE.search(raw):
            return "email_leak"
        stripped = _URL_STRIP_RE.sub(" ", raw)
        if _AT_MENTION_RE.search(stripped):
            return "at_mention_leak"
        if _PHONE_RE.search(stripped):
            return "phone_leak"
        if _QQ_EXPLICIT_RE.search(stripped):
            return "qq_number_leak"
    return None


def validate_memory_proposal(
    raw: Any,
    *,
    session_id: str,
    handle_to_message: dict[str, MessageProjection],
    shown_entry_ids: set[str],
    config: DistillConfig,
) -> ValidationOutcome:
    """代码级硬安检门：模型只能提议，所有证据绑定、权限范围、长度与隐私由代码独立校验。"""

    if not isinstance(raw, dict):
        return ValidationOutcome(rejected_reason="invalid_proposal_type")

    action = raw.get("action")
    if action not in {"skip", "create", "update", "supersede"}:
        return ValidationOutcome(rejected_reason="invalid_action")

    if action == "skip":
        return ValidationOutcome(skipped=True)

    raw_sources = raw.get("source_ids")
    if not isinstance(raw_sources, list) or not raw_sources:
        return ValidationOutcome(rejected_reason="missing_source_ids")
    cited_messages: list[MessageProjection] = []
    seen_ids: set[str] = set()
    for handle in raw_sources:
        if not isinstance(handle, str) or handle not in handle_to_message:
            return ValidationOutcome(rejected_reason=f"unknown_source_handle:{handle}")
        msg = handle_to_message[handle]
        if msg.session_id != session_id:
            return ValidationOutcome(rejected_reason="cross_session_source_message")
        if msg.internal_message_id not in seen_ids:
            seen_ids.add(msg.internal_message_id)
            cited_messages.append(msg)

    target_entry_id: str | None = None
    if action in {"update", "supersede"}:
        raw_target = raw.get("target_entry_id")
        if not isinstance(raw_target, str) or raw_target not in shown_entry_ids:
            return ValidationOutcome(rejected_reason=f"unknown_target_entry:{raw_target}")
        target_entry_id = raw_target

    kind_raw = raw.get("kind")
    if not isinstance(kind_raw, str) or kind_raw not in MEMORY_KINDS:
        return ValidationOutcome(rejected_reason=f"invalid_kind:{kind_raw}")
    kind = cast(MemoryKind, kind_raw)

    # 新建经验/动态/争议卡片必须至少有 2 条真实讨论消息支撑，拦掉单条随口新闻转发。
    if action == "create" and kind in {"dynamic", "practice", "discussion"} and len(seen_ids) < 2:
        return ValidationOutcome(rejected_reason="insufficient_source_messages")

    title = raw.get("title")
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > 40 or _TITLE_URL_RE.search(title):
        return ValidationOutcome(rejected_reason="invalid_title")
    title = title.strip()

    conclusion = raw.get("conclusion")
    if not isinstance(conclusion, str) or not conclusion.strip() or len(conclusion.strip()) > 160:
        return ValidationOutcome(rejected_reason="invalid_conclusion")
    conclusion = conclusion.strip()

    raw_points = raw.get("points")
    if not isinstance(raw_points, list) or not (1 <= len(raw_points) <= 6):
        return ValidationOutcome(rejected_reason="invalid_points_count")
    points: list[str] = []
    for item in raw_points:
        if not isinstance(item, str) or not item.strip() or len(item.strip()) > 160:
            return ValidationOutcome(rejected_reason="invalid_point_item")
        points.append(item.strip())

    raw_change = raw.get("change")
    if isinstance(raw_change, str) and raw_change.strip():
        change = raw_change.strip()
        if len(change) > 120:
            return ValidationOutcome(rejected_reason="invalid_change_summary")
    elif action == "create":
        change = f"新增：{title}"
    else:
        return ValidationOutcome(rejected_reason="invalid_change_summary")

    discussion: DiscussionSummary | None = None
    raw_discussion = raw.get("discussion")
    if kind == "discussion":
        if not isinstance(raw_discussion, dict):
            return ValidationOutcome(rejected_reason="missing_discussion_object")
        raw_sides = raw_discussion.get("sides")
        if not isinstance(raw_sides, list) or not (2 <= len(raw_sides) <= 4):
            return ValidationOutcome(rejected_reason="invalid_discussion_sides")
        parsed_sides: list[DiscussionSide] = []
        for side in raw_sides:
            if not isinstance(side, dict):
                return ValidationOutcome(rejected_reason="invalid_discussion_side_item")
            label = side.get("label")
            reasons = side.get("reasons")
            if not isinstance(label, str) or not label.strip() or len(label.strip()) > 30:
                return ValidationOutcome(rejected_reason="invalid_discussion_label")
            if not isinstance(reasons, list) or not (1 <= len(reasons) <= 4):
                return ValidationOutcome(rejected_reason="invalid_discussion_reasons")
            cleaned_reasons: list[str] = []
            for r in reasons:
                if not isinstance(r, str) or not r.strip() or len(r.strip()) > 120:
                    return ValidationOutcome(rejected_reason="invalid_discussion_reason_text")
                cleaned_reasons.append(r.strip())
            parsed_sides.append(DiscussionSide(label=label.strip(), reasons=tuple(cleaned_reasons)))
        consensus_raw = raw_discussion.get("consensus", "")
        if not isinstance(consensus_raw, str) or len(consensus_raw.strip()) > 160:
            return ValidationOutcome(rejected_reason="invalid_discussion_consensus")
        discussion = DiscussionSummary(sides=tuple(parsed_sides), consensus=consensus_raw.strip())

    all_texts = [title, conclusion, change, *points]
    if discussion is not None:
        all_texts.append(discussion.consensus)
        for s in discussion.sides:
            all_texts.append(s.label)
            all_texts.extend(s.reasons)
    privacy_err = _privacy_issue(all_texts)
    if privacy_err is not None:
        return ValidationOutcome(rejected_reason=privacy_err)

    # 依据日期由真实引用消息的最新北京时间决定，不信任模型自填日期。
    as_of = max(beijing_day(msg.timestamp) for msg in cited_messages)
    may_expire_raw = raw.get("may_expire")
    may_expire = True if kind == "dynamic" else bool(may_expire_raw) if isinstance(may_expire_raw, bool) else False
    ttl_days = config.ttl_for(kind)

    return ValidationOutcome(
        operation=MemoryOperation(
            action=cast(Literal["create", "update", "supersede"], action),
            session_id=session_id,
            kind=kind,
            title=title,
            conclusion=conclusion,
            points=tuple(points),
            discussion=discussion,
            as_of=as_of,
            may_expire=may_expire,
            ttl_days=ttl_days,
            source_message_ids=tuple(sorted(seen_ids)),
            change_summary=change,
            target_entry_id=target_entry_id,
        )
    )
