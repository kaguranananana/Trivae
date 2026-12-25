from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from trivae.capabilities.contracts import CapabilityContractError, ExecutionScope
from trivae.config.limits import DEFAULT_TRUSTED_RESULT_LIMIT
from trivae.config.model_capabilities import is_valid_reasoning_effort


class ScopeRequest(BaseModel):
    mode: Literal["all", "sessions"] = "all"
    session_ids: list[str] | None = None
    start_timestamp: int | None = None
    end_timestamp: int | None = None
    max_results: int | None = Field(default=None, gt=0)

    @field_validator("session_ids")
    @classmethod
    def _validate_session_ids(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        normalized = [item.strip() for item in value]
        if not normalized or any(not item for item in normalized):
            raise ValueError("session_ids must contain non-empty strings when mode is 'sessions'")
        return normalized

    def to_scope(self) -> ExecutionScope:
        if self.mode == "all":
            allowed: tuple[str, ...] | None = None
        else:
            if not self.session_ids:
                raise WebScopeError("mode 'sessions' requires session_ids")
            allowed = tuple(self.session_ids)
        try:
            return ExecutionScope(
                allowed_session_ids=allowed,
                start_timestamp=self.start_timestamp,
                end_timestamp=self.end_timestamp,
                max_results=self.max_results if self.max_results is not None else DEFAULT_TRUSTED_RESULT_LIMIT,
            )
        except (CapabilityContractError, TypeError, ValueError) as exc:
            raise WebScopeError(f"scope request violates its contract: {exc}") from exc


class WebScopeError(ValueError):
    pass


class ConversationCreateRequest(BaseModel):
    scope: ScopeRequest


class ConversationRenameRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    archived: bool | None = None

    @model_validator(mode="after")
    def _require_update_field(self) -> ConversationRenameRequest:
        if self.title is None and self.archived is None:
            raise ValueError("at least one of title or archived must be provided")
        return self


class FollowUpQuoteRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    source_message_ordinal: int | None = Field(default=None, ge=0)
    source_indices: list[int] = Field(default_factory=list, max_length=10)

    @field_validator("text")
    @classmethod
    def _validate_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("quote text must be a non-empty string")
        return normalized

    @field_validator("source_indices")
    @classmethod
    def _validate_source_indices(cls, value: list[int]) -> list[int]:
        deduped: list[int] = []
        for item in value:
            if item < 1:
                raise ValueError("source_indices must contain positive integers")
            if item not in deduped:
                deduped.append(item)
        return deduped


class QueryStreamRequest(BaseModel):
    query: str = Field(min_length=1)
    scope: ScopeRequest
    conversation_id: str | None = Field(default=None, min_length=1)
    request_id: str | None = Field(default=None, min_length=1)
    quote: FollowUpQuoteRequest | None = None
    model_profile_id: str | None = Field(default=None, min_length=1, max_length=64)
    reasoning_effort: str | None = None
    web_search_enabled: bool = False

    @field_validator("reasoning_effort")
    @classmethod
    def _validate_reasoning_effort(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not is_valid_reasoning_effort(cleaned):
            raise ValueError("reasoning_effort must be a valid effort token")
        return cleaned

    @field_validator("query")
    @classmethod
    def _validate_query(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("query must be a non-empty string")
        return normalized


class QueryStopRequest(BaseModel):
    request_id: str = Field(min_length=1)
