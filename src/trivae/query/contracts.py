from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Mapping

from trivae.capabilities.contracts import ExecutionScope
from trivae.observability.contracts import TraceProfile
from trivae.query.evidence import (
    AnswerArtifact,
    FinalizationDiagnostics,
    FinalizationErrorInfo,
    FinalizationStatus,
)
from trivae.query.runtime.contracts import AgentRunRequest, ModelContextMessage, RuntimeResult


class QueryContractError(ValueError):
    pass


@dataclass(frozen=True)
class ExecutionOverride:
    context_window_limit: int | None = None

    def __post_init__(self) -> None:
        if self.context_window_limit is not None and (
            isinstance(self.context_window_limit, bool)
            or not isinstance(self.context_window_limit, int)
            or self.context_window_limit < 0
        ):
            raise QueryContractError("context_window_limit must be a non-negative integer or null")

    def to_dict(self) -> dict[str, object]:
        return {"context_window_limit": self.context_window_limit}


@dataclass(frozen=True)
class QueryContext:
    query: str
    locale: str
    prior_context: tuple[ModelContextMessage, ...]
    data_snapshot: Mapping[str, object]
    available_capabilities: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.query, str) or not self.query.strip():
            raise QueryContractError("query must be a non-empty string")
        if not isinstance(self.locale, str) or not self.locale.strip():
            raise QueryContractError("locale must be a non-empty string")
        if not isinstance(self.prior_context, tuple):
            raise QueryContractError("prior_context must be a tuple")
        if any(not isinstance(message, ModelContextMessage) for message in self.prior_context):
            raise QueryContractError("prior_context must contain ModelContextMessage values")
        if not isinstance(self.data_snapshot, Mapping):
            raise QueryContractError("data_snapshot must be a mapping")
        if not isinstance(self.available_capabilities, tuple):
            raise QueryContractError("available_capabilities must be a tuple")
        if any(not isinstance(name, str) or not name for name in self.available_capabilities):
            raise QueryContractError("available_capabilities must contain non-empty names")
        if len(set(self.available_capabilities)) != len(self.available_capabilities):
            raise QueryContractError("available_capabilities must not contain duplicates")
        object.__setattr__(self, "query", self.query.strip())
        object.__setattr__(self, "locale", self.locale.strip())


DEFAULT_AVAILABLE_CAPABILITIES: tuple[str, ...] = (
    "lexical_search",
    "hybrid_search",
    "get_recent_messages",
    "get_message_context",
    "find_members",
    "get_schema",
    "execute_sql",
)


@dataclass(frozen=True)
class QueryRequest:
    query: str
    scope: ExecutionScope
    request_id: str | None = None
    locale: str = "zh-CN"
    prior_context: tuple[ModelContextMessage, ...] = ()
    data_snapshot: Mapping[str, object] = field(default_factory=dict)
    available_capabilities: tuple[str, ...] = DEFAULT_AVAILABLE_CAPABILITIES
    conversation_id: str | None = None
    trace_profile: TraceProfile = "normal"
    execution_override: ExecutionOverride = field(default_factory=ExecutionOverride)
    exploration_hint: str | None = None
    evaluation_time: datetime | None = None
    model_profile_id: str | None = None
    reasoning_effort: str | None = None
    web_search_enabled: bool = False
    sandbox_enabled: bool = False
    # Host-only message lookup aliases. They carry no permission or evidence.
    message_locators: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.query, str) or not self.query.strip():
            raise QueryContractError("query must be a non-empty string")
        if not isinstance(self.scope, ExecutionScope):
            raise QueryContractError("scope must be an ExecutionScope")
        if self.request_id is not None:
            if not isinstance(self.request_id, str) or not self.request_id.strip():
                raise QueryContractError("request_id must be a non-empty string when provided")
            object.__setattr__(self, "request_id", self.request_id.strip())
        if self.conversation_id is not None:
            if not isinstance(self.conversation_id, str) or not self.conversation_id.strip():
                raise QueryContractError("conversation_id must be a non-empty string when provided")
            object.__setattr__(self, "conversation_id", self.conversation_id.strip())
        if self.trace_profile not in ("normal", "debug"):
            raise QueryContractError("trace_profile must be normal or debug")
        if not isinstance(self.execution_override, ExecutionOverride):
            raise QueryContractError("execution_override must be an ExecutionOverride")
        if self.exploration_hint is not None:
            if not isinstance(self.exploration_hint, str) or not self.exploration_hint.strip():
                raise QueryContractError("exploration_hint must be a non-empty string when provided")
            object.__setattr__(self, "exploration_hint", self.exploration_hint.strip())
        object.__setattr__(self, "query", self.query.strip())
        QueryContext(
            query=self.query,
            locale=self.locale,
            prior_context=self.prior_context,
            data_snapshot=self.data_snapshot,
            available_capabilities=self.available_capabilities,
        )

    def to_context(self) -> QueryContext:
        return QueryContext(
            query=self.query,
            locale=self.locale,
            prior_context=self.prior_context,
            data_snapshot=self.data_snapshot,
            available_capabilities=self.available_capabilities,
        )

    def to_runtime_request(
        self,
        *,
        trace_context: object | None = None,
    ) -> AgentRunRequest:
        runtime_query = f"{self.query}\n\n{self.exploration_hint}" if self.exploration_hint else self.query
        return AgentRunRequest(
            query=runtime_query,
            scope=self.scope,
            available_capabilities=self.available_capabilities,
            model_context=self.prior_context,
            message_locators=self.message_locators,
            request_id=self.request_id,
            trace_context=trace_context,
            context_window_limit=self.execution_override.context_window_limit,
            evaluation_time=self.evaluation_time,
        )


@dataclass(frozen=True)
class QueryDiagnostic:
    stage: str
    code: str
    message: str
    degraded: bool = True


@dataclass(frozen=True)
class QueryResult:
    runtime_result: RuntimeResult
    diagnostics: tuple[QueryDiagnostic, ...] = ()
    answer_artifact: AnswerArtifact | None = None
    finalization_error: FinalizationErrorInfo | None = None
    finalization_status: FinalizationStatus = "valid"
    finalization_diagnostics: FinalizationDiagnostics | None = None
    conversation_id: str | None = None
    trace_id: str | None = None
    assistant_message_ordinal: int | None = None

    @property
    def final_answer(self) -> str | None:
        return None if self.answer_artifact is None else self.answer_artifact.answer_text

    @property
    def runtime_answer(self) -> str | None:
        return self.runtime_result.final_answer

    @property
    def is_successful(self) -> bool:
        return (
            self.runtime_result.termination == "completed"
            and self.answer_artifact is not None
            and self.finalization_error is None
            and self.finalization_status in {"valid", "degraded"}
        )

    @property
    def is_degraded(self) -> bool:
        return self.finalization_status == "degraded"

    @property
    def execution_status(self) -> Literal["completed", "completed_degraded", "failed", "aborted"]:
        if self.runtime_result.termination == "aborted":
            return "aborted"
        if not self.is_successful:
            return "failed"
        return "completed_degraded" if self.is_degraded else "completed"

    @property
    def termination(self) -> str:
        return self.runtime_result.termination
