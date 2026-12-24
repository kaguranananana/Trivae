"""Local Web API 的请求/响应 DTO 与 scope 编译。

scope 只能由后端从 bounded DTO 构造，前端不能传任意 ExecutionScope 字段。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from trivae.capabilities.contracts import CapabilityContractError, ExecutionScope
from trivae.config.limits import DEFAULT_TRUSTED_RESULT_LIMIT
from trivae.config.model_capabilities import is_valid_reasoning_effort


class ScopeRequest(BaseModel):
    """Web scope 选择；``all`` 表示全部聊天，``sessions`` 必须携带非空 session ids。"""

    mode: Literal["all", "sessions"] = "all"
    session_ids: list[str] | None = None
    start_timestamp: int | None = None
    end_timestamp: int | None = None
    max_results: int | None = Field(default=None, gt=0)

    @field_validator("session_ids")
    @classmethod
    def _validate_session_ids(cls, value: list[str] | None) -> list[str] | None:
        """只接受非空字符串 id 列表；禁止伪造通配符。"""

        if value is None:
            return None
        normalized = [item.strip() for item in value]
        if not normalized or any(not item for item in normalized):
            raise ValueError("session_ids must contain non-empty strings when mode is 'sessions'")
        return normalized

    def to_scope(self) -> ExecutionScope:
        """编译为 trusted ExecutionScope；非法取值显式失败，不猜测默认权限。"""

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
    """Web scope DTO 无法编译为 trusted ExecutionScope。"""


class ConversationCreateRequest(BaseModel):
    """New Chat 请求：先创建 conversation，再在其上发送 query。"""

    scope: ScopeRequest


class ConversationRenameRequest(BaseModel):
    """更新会话请求：支持 rename title 与 archive/unarchive。"""

    title: str | None = Field(default=None, min_length=1, max_length=120)
    archived: bool | None = None

    @model_validator(mode="after")
    def _require_update_field(self) -> ConversationRenameRequest:
        if self.title is None and self.archived is None:
            raise ValueError("at least one of title or archived must be provided")
        return self


class FollowUpQuoteRequest(BaseModel):
    """划词/分块引用追问载荷；仅传文本与历史来源序号，具体消息锚点由后端从可信存储解析。"""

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
    """流式 Query 请求；scope/conversation 与 Application 契约一一对应。"""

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
    """Stop 请求：按 request_id 取消运行中的 query。"""

    request_id: str = Field(min_length=1)
