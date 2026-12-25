from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

from trivae.capabilities.contracts import ExecutionScope
from trivae.query.evidence import AnswerArtifact, StructuredSource
from trivae.query.runtime.contracts import ModelContextMessage

ConversationRole = Literal["user", "assistant"]


class ConversationError(ValueError):
    pass


class ConversationNotFoundError(ConversationError):
    pass


class ConversationPersistenceError(ConversationError):
    pass


class ConversationCodecError(ConversationError):
    pass


class ConversationScopeError(ConversationError):
    pass


def _required_text(name: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConversationError(f"{name} must be a non-empty string")
    return value.strip()


def _optional_snapshot_text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _historical_member_identity_context(artifact: AnswerArtifact) -> tuple[str, ...]:
    identities: dict[str, dict[str, str | None]] = {}
    for evidence_item in artifact.evidence_items:
        for evidence_source in evidence_item.sources:
            reference = evidence_source.reference
            if not isinstance(reference, StructuredSource):
                continue
            if reference.locator_kind != "row" or not reference.locator.startswith("candidates["):
                continue
            snapshot = reference.value_snapshot
            if not isinstance(snapshot, Mapping):
                continue
            if not isinstance(snapshot.get("memberships"), list) or not isinstance(snapshot.get("matches"), list):
                continue

            user_id_value = snapshot.get("user_id")
            platform_value = snapshot.get("platform")
            platform_user_id_value = snapshot.get("platform_user_id")
            if (
                not isinstance(user_id_value, str)
                or not user_id_value.strip()
                or not isinstance(platform_value, str)
                or not platform_value.strip()
                or not isinstance(platform_user_id_value, str)
                or not platform_user_id_value.strip()
            ):
                continue

            user_id = user_id_value.strip()
            identities.setdefault(
                user_id,
                {
                    "platform": platform_value.strip(),
                    "platform_user_id": platform_user_id_value.strip(),
                    "platform_uin": _optional_snapshot_text(snapshot.get("platform_uin")),
                    "display_name": _optional_snapshot_text(snapshot.get("display_name")),
                    "nickname": _optional_snapshot_text(snapshot.get("nickname")),
                    "remark": _optional_snapshot_text(snapshot.get("remark")),
                },
            )

    if not identities:
        return ()
    if len(identities) > 1:
        return (
            "Historical member identity context is ambiguous: a previous member lookup returned "
            "multiple canonical candidates. Call find_members again before applying a sender filter; "
            "do not choose a candidate silently.",
        )

    user_id, fields = next(iter(identities.items()))
    identity_fields = [
        f"user_id={user_id}",
        f"platform={fields['platform']}",
        f"platform_user_id={fields['platform_user_id']}",
    ]
    for field_name in ("platform_uin", "display_name", "nickname", "remark"):
        field_value = fields[field_name]
        if field_value is not None:
            identity_fields.append(f"{field_name}={field_value}")
    return (
        "Historical member identity context (identity bookkeeping only; not fresh evidence):",
        "A previous find_members result resolved the referenced member to this canonical identity:",
        f"- {'; '.join(identity_fields)}",
        "For sender filters, pass the exact user_id above to sender_user_ids. "
        "Never pass platform_uin/QQ number, nickname, group card, or display name as sender_user_ids.",
    )


@dataclass(frozen=True)
class ConversationMessage:
    message_id: str
    conversation_id: str
    ordinal: int
    role: ConversationRole
    content: str
    created_at: str
    answer_artifact: AnswerArtifact | None = None
    trace_id: str | None = None
    process_projection: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "message_id", _required_text("message_id", self.message_id))
        object.__setattr__(self, "conversation_id", _required_text("conversation_id", self.conversation_id))
        if isinstance(self.ordinal, bool) or not isinstance(self.ordinal, int) or self.ordinal < 0:
            raise ConversationError("ordinal must be a non-negative integer")
        if self.role not in ("user", "assistant"):
            raise ConversationError("role must be user or assistant")
        object.__setattr__(self, "content", _required_text("content", self.content))
        object.__setattr__(self, "created_at", _required_text("created_at", self.created_at))
        if self.trace_id is not None:
            object.__setattr__(self, "trace_id", _required_text("trace_id", self.trace_id))
        if self.process_projection is not None and not isinstance(self.process_projection, Mapping):
            raise ConversationError("process_projection must be a mapping when provided")

        if self.role == "user" and self.answer_artifact is not None:
            raise ConversationError("user message cannot contain an answer artifact")
        if self.role == "assistant" and not isinstance(self.answer_artifact, AnswerArtifact):
            raise ConversationError("assistant message requires an answer artifact")
        if self.role == "assistant" and self.answer_artifact is not None:
            if self.content != self.answer_artifact.answer_text:
                raise ConversationError("assistant content must match answer artifact text")

    def to_model_context(self) -> ModelContextMessage:
        if self.role == "user":
            return ModelContextMessage(role="user", content=self.content)

        artifact = self.answer_artifact
        if artifact is None:
            raise ConversationError("assistant message is missing an answer artifact")
        from trivae.query.evidence.inline_citations import strip_injected_inline_citations

        lines = [
            "[Historical assistant answer; its evidence is context only and is not fresh evidence for this run.]",
            strip_injected_inline_citations(artifact.answer_text),
        ]
        if artifact.limitations:
            lines.append(f"Historical answer limitations: {'; '.join(artifact.limitations)}")
        if artifact.resolved_time_range:
            start = artifact.resolved_time_range.get("resolved_start_utc")
            end = artifact.resolved_time_range.get("resolved_end_utc")
            lines.append(f"Historical Host-resolved time range: [{start or '-'}, {end or '-'})")
        if artifact.retrieval_coverage:
            status = artifact.retrieval_coverage.get("status")
            retrieved = artifact.retrieval_coverage.get("retrieved_count")
            eligible = artifact.retrieval_coverage.get("eligible_units")
            lines.append(
                f"Historical retrieval coverage: status={status}, "
                f"retrieved={retrieved}, eligible={eligible}"
            )
        lines.extend(_historical_member_identity_context(artifact))
        return ModelContextMessage(role="assistant", content="\n".join(lines))


@dataclass(frozen=True)
class Conversation:
    conversation_id: str
    created_at: str
    updated_at: str
    messages: tuple[ConversationMessage, ...] = ()
    scope: ExecutionScope | None = None
    archived_at: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "conversation_id", _required_text("conversation_id", self.conversation_id))
        object.__setattr__(self, "created_at", _required_text("created_at", self.created_at))
        object.__setattr__(self, "updated_at", _required_text("updated_at", self.updated_at))
        if not isinstance(self.messages, tuple):
            raise ConversationError("messages must be a tuple")
        if self.scope is not None and not isinstance(self.scope, ExecutionScope):
            raise ConversationError("scope must be an ExecutionScope or None")

        previous_ordinal = -1
        for message in self.messages:
            if not isinstance(message, ConversationMessage):
                raise ConversationError("messages must contain ConversationMessage values")
            if message.conversation_id != self.conversation_id:
                raise ConversationError("message belongs to a different conversation")
            if message.ordinal <= previous_ordinal:
                raise ConversationError("messages must be ordered by unique ordinal")
            previous_ordinal = message.ordinal

    def to_model_context(self) -> tuple[ModelContextMessage, ...]:
        return tuple(message.to_model_context() for message in self.messages)


@dataclass(frozen=True)
class ConversationSummary:
    conversation_id: str
    created_at: str
    updated_at: str
    title: str
    message_count: int
    scope: ExecutionScope | None
    preview: str | None = None
    archived_at: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "conversation_id", _required_text("conversation_id", self.conversation_id))
        object.__setattr__(self, "created_at", _required_text("created_at", self.created_at))
        object.__setattr__(self, "updated_at", _required_text("updated_at", self.updated_at))
        object.__setattr__(self, "title", _required_text("title", self.title)[:120])
        if isinstance(self.message_count, bool) or not isinstance(self.message_count, int) or self.message_count < 0:
            raise ConversationError("message_count must be a non-negative integer")
        if self.scope is not None and not isinstance(self.scope, ExecutionScope):
            raise ConversationError("scope must be an ExecutionScope or None")


@dataclass(frozen=True)
class ConversationScopeSelector:
    allowed_session_ids: tuple[str, ...] | None

    def __post_init__(self) -> None:
        if self.allowed_session_ids is None:
            return
        if not isinstance(self.allowed_session_ids, (tuple, list)):
            raise ConversationError("selector session identity must be a tuple of session ids or None")
        normalized = [_required_text("selector session id", item) for item in self.allowed_session_ids]
        if not normalized:
            raise ConversationError("selector session identity must be a non-empty tuple or None")
        object.__setattr__(self, "allowed_session_ids", tuple(sorted(set(normalized))))


class ConversationStore(Protocol):
    def create_conversation(self, scope: ExecutionScope | None = None) -> Conversation:
        ...

    def get_conversation(self, conversation_id: str) -> Conversation:
        ...

    def list_summaries(
        self,
        limit: int = 20,
        selector: ConversationScopeSelector | None = None,
        *,
        query: str = "",
        offset: int = 0,
        archived: bool = False,
    ) -> tuple[ConversationSummary, ...]:
        ...

    def rename_conversation(self, conversation_id: str, title: str) -> Conversation:
        ...

    def set_archived(self, conversation_id: str, archived: bool) -> Conversation:
        ...

    def delete_conversation(self, conversation_id: str) -> None:
        ...

    def commit_turn(
        self,
        conversation_id: str,
        user_content: str,
        answer_artifact: AnswerArtifact,
        *,
        trace_id: str | None = None,
        process_projection: Mapping[str, object] | None = None,
    ) -> Conversation:
        ...

    def close(self) -> None:
        ...
