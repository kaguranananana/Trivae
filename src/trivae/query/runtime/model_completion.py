"""One-shot JSON completions for independent evaluators, using the configured provider."""

from __future__ import annotations

from dataclasses import dataclass
from time import perf_counter
from typing import Any

from agents.model_settings import ModelSettings as AgentModelSettings
from openai import AsyncOpenAI

from trivae.auth import ChatGPTAuthManager
from trivae.config.settings import ModelSettings
from trivae.query.completion import CompletionProviderError
from trivae.query.runtime.chatgpt_responses import (
    ChatGPTResponsesModel,
    project_response_usage,
)
from trivae.query.runtime.provider_models import (
    ChatCompletionStreamError,
    collect_chat_completion_stream,
)


class ModelCompletionError(CompletionProviderError):
    """A sanitized one-shot completion failure with provider diagnostics."""

    def __init__(self, message: str, observation: dict[str, object]) -> None:
        super().__init__(message, stops_inference=observation.get("status_code") in (401, 402, 403, 429))
        self.observation = observation


@dataclass(frozen=True)
class ModelCompletion:
    """Provider receipt before JSON validation. Empty responses can still carry paid usage."""

    content: str | None
    provider: str
    model: str
    request: dict[str, object]
    finish_reason: str | None
    usage: dict[str, object] | None
    latency_ms: float
    transport: dict[str, object] | None = None
    request_id: str | None = None
    response_id: str | None = None

    def require_content(self) -> str:
        """Reject missing JSON only after evaluators have had a chance to save the receipt."""
        if self.content is None or not self.content.strip():
            raise ModelCompletionError("Judge returned no JSON content", {
                "provider": self.provider, "model": self.model, "finish_reason": self.finish_reason,
                "request_id": self.request_id, "response_id": self.response_id,
            })
        return self.content


async def complete_json(
    settings: ModelSettings,
    *,
    system_prompt: str,
    user_prompt: str,
) -> ModelCompletion:
    """Request one JSON object; subscription models use OAuth and the official Responses stream."""

    if settings.provider == "chatgpt-plan":
        return await _complete_chatgpt(settings, system_prompt=system_prompt, user_prompt=user_prompt)
    return await _complete_api_key(
        settings,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
    )


async def _complete_chatgpt(settings: ModelSettings, *, system_prompt: str, user_prompt: str) -> ModelCompletion:
    from trivae.auth import resolve_chatgpt_runtime_auth

    auth, bridge_url = resolve_chatgpt_runtime_auth(manager_factory=ChatGPTAuthManager)
    model = (
        ChatGPTResponsesModel(
            model=settings.model_name,
            auth=auth,
            reasoning_effort=settings.chatgpt_reasoning_effort,
            supported_reasoning_efforts=settings.supported_reasoning_efforts or None,
            bridge_url=bridge_url,
        )
        if bridge_url
        else ChatGPTResponsesModel(
            model=settings.model_name,
            auth=auth,
            reasoning_effort=settings.chatgpt_reasoning_effort,
            supported_reasoning_efforts=settings.supported_reasoning_efforts or None,
        )
    )
    request = model.request_projection()
    payload = model._payload(
        system_prompt,
        [{"role": "user", "content": user_prompt}],
        AgentModelSettings(),
        [],
        None,
        [],
    )
    started = perf_counter()
    try:
        response, transport = await model.collect_response(payload)
    finally:
        await model.close()
    content = response.output_text
    usage = project_response_usage(response)
    return ModelCompletion(
        content=content if isinstance(content, str) else None,
        provider=settings.provider,
        model=response.model,
        request=request,
        finish_reason=response.status,
        usage=None if usage is None else dict(usage),
        latency_ms=(perf_counter() - started) * 1000,
        transport=_safe_transport(transport),
        request_id=_optional_string(transport.get("request_id")),
        response_id=response.id,
    )


async def _complete_api_key(
    settings: ModelSettings,
    *,
    system_prompt: str,
    user_prompt: str,
) -> ModelCompletion:
    reasoning_effort = settings.reasoning_effort
    request: dict[str, object] = {
        "provider": settings.provider,
        "model": settings.model_name,
        "endpoint": settings.base_url.rstrip("/") + "/chat/completions",
        "response_format": {"type": "json_object"},
        "temperature": 0,
        "max_tokens": settings.max_output_tokens,
        "stream": True,
    }
    if reasoning_effort is not None:
        request["reasoning_effort"] = reasoning_effort
    started = perf_counter()
    async with AsyncOpenAI(
        api_key=settings.api_key,
        base_url=settings.base_url,
        max_retries=0,
    ) as client:
        try:
            create_kwargs: dict[str, Any] = {
                "model": settings.model_name,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0,
                "max_tokens": settings.max_output_tokens,
            }
            if reasoning_effort is not None:
                create_kwargs["reasoning_effort"] = reasoning_effort
            collected = await collect_chat_completion_stream(client, create_kwargs)
        except ChatCompletionStreamError as exc:
            cause = exc.cause
            message = str(cause)
            if settings.api_key:
                message = message.replace(settings.api_key, "[REDACTED]")
            observation: dict[str, object] = {
                "provider": settings.provider,
                "model": settings.model_name,
                "error_type": type(cause).__name__,
                "error_message": message,
                "status_code": getattr(cause, "status_code", None) or exc.transport.get("status_code"),
                "request_id": getattr(cause, "request_id", None) or exc.transport.get("request_id"),
                "transport": _safe_transport(exc.transport),
            }
            raise ModelCompletionError(f"{settings.provider} Judge request failed: {type(cause).__name__}",
                                       observation) from cause

    usage_value = collected.usage
    usage: dict[str, object] | None = None
    if usage_value is not None:
        dump = getattr(usage_value, "model_dump", None)
        if callable(dump):
            value = dump(exclude_none=True)
            if isinstance(value, dict):
                usage = value
    return ModelCompletion(
        content=collected.content,
        provider=settings.provider,
        model=collected.model or settings.model_name,
        request=request,
        finish_reason=collected.finish_reason,
        usage=usage,
        latency_ms=(perf_counter() - started) * 1000,
        transport=_safe_transport(collected.transport),
        request_id=collected.request_id,
        response_id=collected.response_id,
    )


def completion_record(completion: ModelCompletion) -> dict[str, object]:
    """Project the saved response fields without any authorization header or credential."""

    return {
        "provider": completion.provider,
        "model": completion.model,
        "request": completion.request,
        "finish_reason": completion.finish_reason,
        "usage": completion.usage,
        "latency_ms": completion.latency_ms,
        "request_id": completion.request_id,
        "response_id": completion.response_id,
        "transport": completion.transport,
        "content": completion.content,
    }


def _safe_transport(value: dict[str, object]) -> dict[str, object]:
    """Keep only non-secret transport facts from the existing OAuth Responses boundary."""

    allowed = {"status_code", "request_id", "response_id", "terminal_event", "stream_completed", "chunk_count"}
    return {key: item for key, item in value.items() if key in allowed}


def _optional_string(value: Any) -> str | None:
    return value if isinstance(value, str) else None
