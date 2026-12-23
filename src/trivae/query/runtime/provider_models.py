"""OpenAI-compatible Provider 传输观测、Chat Completions 适配与流式响应检查。"""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from time import perf_counter
from typing import Any

import httpx
from agents.model_settings import ModelSettings as SDKModelSettings
from agents.models.chatcmpl_helpers import ChatCmplHelpers
from agents.models.openai_chatcompletions import OpenAIChatCompletionsModel
from openai import APIStatusError, AsyncOpenAI, OpenAIError

from trivae.query.completion import CompletionObservation, CompletionProviderError, CompletionResult
from trivae.query.runtime.chatgpt_responses import ChatGPTResponsesError, ChatGPTResponsesModel, project_response_usage
from trivae.query.runtime.runtime_projection import (
    _HIDDEN_ITEM_TYPES,
    _MODEL_ACTION_ITEM_TYPES,
    _MODEL_RESULT_ITEM_TYPES,
    _item_mapping,
    _item_type,
    _project_usage_mapping,
)

_PROVIDER_RESPONSE_OBSERVER: ContextVar[Callable[[Mapping[str, object]], None] | None] = ContextVar(
    "trivae_provider_response_observer",
    default=None,
)


def _safe_provider_identifier(value: object) -> str | None:
    """只保留短的公开 provider 标识，拒绝把未知对象或异常正文写进 Trace。"""

    if not isinstance(value, str) or not value or len(value) > 256:
        return None
    return value


def _provider_headers(stream: object) -> Mapping[str, object] | None:
    """读取底层 HTTP response headers 的普通 mapping，不访问响应正文。"""

    response = getattr(stream, "response", None)
    headers = getattr(response, "headers", None)
    return headers if isinstance(headers, Mapping) else None


def _provider_transport_observation(
    stream: object,
    *,
    response_id: str | None,
    finish_reason: str | None,
    chunk_count: int,
    usage: object,
    completed: bool,
    exception_type: str | None = None,
) -> dict[str, object]:
    """生成 Chat Completions transport 的 bounded 元数据，不复制 provider body。"""

    headers = _provider_headers(stream)
    request_id = None if headers is None else _safe_provider_identifier(headers.get("x-request-id"))
    status_code = getattr(getattr(stream, "response", None), "status_code", None)
    observation: dict[str, object] = {
        "transport": "chat_completions_stream",
        "status_code": status_code if isinstance(status_code, int) and not isinstance(status_code, bool) else None,
        "request_id": request_id,
        "response_id": _safe_provider_identifier(response_id),
        "finish_reason": finish_reason,
        "chunk_count": chunk_count,
        "stream_completed": completed,
        "usage": _project_usage_mapping(usage) or None,
    }
    if exception_type is not None:
        observation["exception_type"] = exception_type
    return observation


def _attach_api_error_fields(observation: dict[str, object], error: object) -> None:
    """复用 SDK 已解析的公开分类字段；异常正文和完整响应不进入 Trace。"""

    for name, attr in (("error_code", "code"), ("error_type", "type")):
        identifier = _safe_provider_identifier(getattr(error, attr, None))
        if identifier is not None:
            observation[name] = identifier


def _provider_http_error_observation(error: APIStatusError, *, stream: bool) -> dict[str, object]:
    """HTTP 在建立 stream 前被拒绝时，同样保存状态、请求 ID 和公开错误分类。"""

    observation = _provider_transport_observation(
        error,
        response_id=None,
        finish_reason=None,
        chunk_count=0,
        usage=None,
        completed=False,
        exception_type=type(error).__name__,
    )
    observation["transport"] = "chat_completions_stream" if stream else "chat_completions"
    _attach_api_error_fields(observation, error)
    return observation


class _ObservedProviderStream:
    """透传 SDK stream，同时在结束边界保存 finish/status/id 的形状事实。"""

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._chunk_count = 0
        self._response_id: str | None = None
        self._finish_reason: str | None = None
        self._usage: object = None
        self._reported = False

    @property
    def response(self) -> object:
        """保留 SDK 用来读取 x-request-id 的 response 属性。"""

        return getattr(self._stream, "response", None)

    def __aiter__(self) -> "_ObservedProviderStream":
        return self

    async def __anext__(self) -> Any:
        try:
            chunk = await self._stream.__anext__()
        except StopAsyncIteration:
            self._report(completed=True)
            raise
        except Exception as exc:
            self._report(completed=False, exception_type=type(exc).__name__)
            raise

        self._chunk_count += 1
        response_id = getattr(chunk, "id", None)
        if isinstance(response_id, str) and response_id:
            self._response_id = response_id
        choices = getattr(chunk, "choices", ())
        if isinstance(choices, (list, tuple)):
            for choice in choices:
                finish_reason = getattr(choice, "finish_reason", None)
                if isinstance(finish_reason, str) and finish_reason:
                    self._finish_reason = finish_reason
        usage = getattr(chunk, "usage", None)
        if usage is not None:
            self._usage = usage
        return chunk

    async def aclose(self) -> Any:
        """只关闭原始 stream；未完成时不猜测 finish_reason。"""

        close = getattr(self._stream, "aclose", None)
        if callable(close):
            return await close()
        return None

    def _report(self, *, completed: bool, exception_type: str | None = None) -> None:
        """每个 provider attempt 只上报一次 bounded transport observation。"""

        if self._reported:
            return
        self._reported = True
        observer = _PROVIDER_RESPONSE_OBSERVER.get()
        if observer is not None:
            observer(
                _provider_transport_observation(
                    self._stream,
                    response_id=self._response_id,
                    finish_reason=self._finish_reason,
                    chunk_count=self._chunk_count,
                    usage=self._usage,
                    completed=completed,
                    exception_type=exception_type,
                )
            )


def _provider_response_shape(response: object) -> dict[str, object]:
    """投影模型 output 的类型/数量/文本空值，不保存任何正文。"""
    output = getattr(response, "output", ())
    shape: dict[str, object] = {
        "output_is_sequence": False, "output_item_count": 0, "output_item_types": [],
        "assistant_message_count": 0, "assistant_content_part_count": 0,
        "assistant_nonempty_text_parts": 0, "assistant_empty_text_parts": 0,
        "assistant_text_chars": 0, "reasoning_item_count": 0,
        "tool_call_count": 0, "tool_result_count": 0, "metadata_only_item_count": 0,
    }
    if not isinstance(output, (list, tuple)):
        return shape

    item_types: list[str] = []
    assistant_message_count = assistant_content_part_count = assistant_nonempty_text_parts = 0
    assistant_empty_text_parts = assistant_text_chars = reasoning_item_count = 0
    tool_call_count = tool_result_count = metadata_only_item_count = 0

    for item in output:
        item_type = _item_type(item)
        if item_type is not None and item_type not in item_types and len(item_types) < 16:
            item_types.append(item_type)
        if item_type in _HIDDEN_ITEM_TYPES:
            reasoning_item_count += 1
            continue
        if item_type in _MODEL_ACTION_ITEM_TYPES:
            tool_call_count += 1
            continue
        if item_type in _MODEL_RESULT_ITEM_TYPES:
            tool_result_count += 1
            continue

        item_mapping = _item_mapping(item)
        role = item_mapping.get("role") if item_mapping is not None else getattr(item, "role", None)
        if item_type == "message" and role == "assistant":
            assistant_message_count += 1
            content = item_mapping.get("content") if item_mapping is not None else getattr(item, "content", None)
            parts = content if isinstance(content, (list, tuple)) else [content]
            if content is None:
                metadata_only_item_count += 1
            for part in parts:
                if part is None:
                    continue
                assistant_content_part_count += 1
                part_mapping = _item_mapping(part)
                text_value = (
                    part_mapping.get("text") if part_mapping is not None
                    else part if isinstance(part, str) else getattr(part, "text", None)
                )
                if not isinstance(text_value, str):
                    text_value = (
                        part_mapping.get("refusal") if part_mapping is not None
                        else getattr(part, "refusal", None)
                    )
                if not isinstance(text_value, str):
                    metadata_only_item_count += 1
                elif text_value:
                    assistant_nonempty_text_parts += 1
                    assistant_text_chars += len(text_value)
                else:
                    assistant_empty_text_parts += 1
            continue
        metadata_only_item_count += 1

    shape.update({
        "output_is_sequence": True, "output_item_count": len(output),
        "output_item_types": item_types, "output_item_types_truncated": len(output) > len(item_types),
        "assistant_message_count": assistant_message_count,
        "assistant_content_part_count": assistant_content_part_count,
        "assistant_nonempty_text_parts": assistant_nonempty_text_parts,
        "assistant_empty_text_parts": assistant_empty_text_parts,
        "assistant_text_chars": assistant_text_chars, "reasoning_item_count": reasoning_item_count,
        "tool_call_count": tool_call_count, "tool_result_count": tool_result_count,
        "metadata_only_item_count": metadata_only_item_count,
    })
    return shape


def _provider_response_observation(response: object) -> dict[str, object]:
    """合并 SDK response 的公开 identity、usage 和 output shape。"""

    observation: dict[str, object] = {
        "response_id": _safe_provider_identifier(getattr(response, "response_id", None)),
        "request_id": _safe_provider_identifier(getattr(response, "request_id", None)),
        "output_shape": _provider_response_shape(response),
        "usage": _project_usage_mapping(getattr(response, "usage", None)) or None,
    }
    return observation


def _chat_completion_transport_observation(response: object) -> dict[str, object]:
    """投影非流式 Chat Completion 的公开 finish/status/id 字段。"""

    choices = getattr(response, "choices", ())
    first_choice = choices[0] if isinstance(choices, (list, tuple)) and choices else None
    finish_reason = getattr(first_choice, "finish_reason", None)
    return {
        "transport": "chat_completions",
        "status_code": (
            getattr(response, "status_code", None)
            if isinstance(getattr(response, "status_code", None), int)
            else None
        ),
        "request_id": _safe_provider_identifier(getattr(response, "_request_id", None)),
        "response_id": _safe_provider_identifier(getattr(response, "id", None)),
        "finish_reason": finish_reason if isinstance(finish_reason, str) else None,
        "chunk_count": None,
        "stream_completed": True,
        "usage": _project_usage_mapping(getattr(response, "usage", None)) or None,
    }


class _ObservedChatCompletionsModel(OpenAIChatCompletionsModel):
    """在不改变 Agents SDK 行为的前提下捕获 provider response 边界。"""

    async def _fetch_response(self, *args: Any, **kwargs: Any) -> Any:
        """包装 SDK 的 raw response/stream，只增加 bounded 诊断回调。"""

        stream = kwargs.get("stream")
        if stream is None and len(args) > 8:
            stream = args[8]
        observer = _PROVIDER_RESPONSE_OBSERVER.get()
        try:
            response = await super()._fetch_response(*args, **kwargs)
        except APIStatusError as exc:
            # 此时没有 provider_stream，不能依赖 _ObservedProviderStream.__anext__ 记录错误。
            if observer is not None:
                observer(_provider_http_error_observation(exc, stream=stream is True))
            raise
        if stream is True and isinstance(response, tuple) and len(response) == 2:
            initial_response, provider_stream = response
            return initial_response, _ObservedProviderStream(provider_stream)
        if observer is not None and stream is not True:
            observer(_chat_completion_transport_observation(response))
        return response


@dataclass(frozen=True)
class CollectedChatCompletion:
    """流式聚合后的 Chat Completions 公开结果，不含 SDK 原始对象。"""

    content: str | None
    model: str | None
    finish_reason: str | None
    usage: object
    response_id: str | None
    request_id: str | None
    transport: dict[str, object]


class ChatCompletionStreamError(RuntimeError):
    """流式 Chat Completions 建连或读取失败，携带已脱敏的 transport 观测。"""

    def __init__(self, cause: Exception, transport: dict[str, object]) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.transport = transport


class ChatStreamInterruptedError(RuntimeError):
    """SSE 流在未收到 finish_reason 终态前即结束，拒绝把残缺内容当成成功结果。"""


def _stream_error_observation(
    stream: object, exc: Exception, *, response_id: str | None = None,
    finish_reason: str | None = None, chunk_count: int = 0, usage: object = None,
) -> dict[str, object]:
    transport = _provider_transport_observation(
        stream, response_id=response_id, finish_reason=finish_reason,
        chunk_count=chunk_count, usage=usage, completed=False, exception_type=type(exc).__name__,
    )
    _attach_api_error_fields(transport, exc)
    return transport


async def collect_chat_completion_stream(
    client: AsyncOpenAI, create_kwargs: Mapping[str, Any],
) -> CollectedChatCompletion:
    """以标准 SSE stream=True 调用 Chat Completions，避免长耗时请求撞反向代理读超时。"""
    kwargs: dict[str, Any] = dict(create_kwargs)
    kwargs["stream"] = True
    if "stream_options" not in kwargs and ChatCmplHelpers.is_openai(client):
        kwargs["stream_options"] = {"include_usage": True}

    try:
        stream = await client.chat.completions.create(**kwargs)
    except APIStatusError as exc:
        raise ChatCompletionStreamError(exc, _provider_http_error_observation(exc, stream=True)) from exc
    except (OpenAIError, httpx.HTTPError) as exc:
        raise ChatCompletionStreamError(exc, _stream_error_observation(None, exc)) from exc

    content_parts: list[str] = []
    chunk_count = 0
    response_id: str | None = None
    chunk_model: str | None = None
    finish_reason: str | None = None
    usage: object = None
    try:
        async for chunk in stream:
            chunk_count += 1
            cid = getattr(chunk, "id", None)
            if isinstance(cid, str) and cid:
                response_id = cid
            cmodel = getattr(chunk, "model", None)
            if isinstance(cmodel, str) and cmodel:
                chunk_model = cmodel
            chunk_usage = getattr(chunk, "usage", None)
            if chunk_usage is not None:
                usage = chunk_usage
            choices = getattr(chunk, "choices", None)
            if isinstance(choices, (list, tuple)) and choices:
                choice = choices[0]
                choice_finish = getattr(choice, "finish_reason", None)
                if isinstance(choice_finish, str) and choice_finish:
                    finish_reason = choice_finish
                delta = getattr(choice, "delta", None)
                delta_content = None if delta is None else getattr(delta, "content", None)
                if isinstance(delta_content, str):
                    content_parts.append(delta_content)
    except (OpenAIError, httpx.HTTPError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        transport = _stream_error_observation(
            stream, exc, response_id=response_id, finish_reason=finish_reason,
            chunk_count=chunk_count, usage=usage,
        )
        raise ChatCompletionStreamError(exc, transport) from exc
    finally:
        close = getattr(stream, "close", None) or getattr(stream, "aclose", None)
        if callable(close):
            maybe = close()
            if inspect.isawaitable(maybe):
                await maybe

    if finish_reason is None:
        cause = ChatStreamInterruptedError("stream ended without finish_reason")
        transport = _stream_error_observation(
            stream, cause, response_id=response_id, finish_reason=None, chunk_count=chunk_count, usage=usage,
        )
        raise ChatCompletionStreamError(cause, transport) from cause

    transport = _provider_transport_observation(
        stream, response_id=response_id, finish_reason=finish_reason,
        chunk_count=chunk_count, usage=usage, completed=True,
    )
    joined = "".join(content_parts)
    request_id = transport.get("request_id")
    return CollectedChatCompletion(
        content=joined if joined else None, model=chunk_model, finish_reason=finish_reason,
        usage=usage, response_id=_safe_provider_identifier(response_id),
        request_id=request_id if isinstance(request_id, str) else None, transport=transport,
    )


async def complete_chat_text(
    client: AsyncOpenAI, prompt: str, request_projection: dict[str, object]
) -> CompletionResult:
    """保留请求投影作观测，剔除本地元数据后以流式 Chat Completions 发送相同参数。"""
    create_kwargs: dict[str, Any] = dict(request_projection)
    provider, model, json_mode = create_kwargs.pop("provider"), create_kwargs["model"], create_kwargs.pop("json_mode")
    if create_kwargs.get("reasoning_effort") is None:
        create_kwargs.pop("reasoning_effort", None)
    instructions = "Return only the requested JSON or concise text." if json_mode else "Return only the requested Markdown answer."
    create_kwargs["messages"] = [{"role": "system", "content": instructions}, {"role": "user", "content": prompt}]
    started = perf_counter()
    try:
        collected = await collect_chat_completion_stream(client, create_kwargs)
    except ChatCompletionStreamError as exc:
        cause = exc.cause
        message = (
            f"provider completion failed (HTTP {cause.status_code})"
            if isinstance(cause, APIStatusError)
            else f"provider stream failed ({type(cause).__name__})"
        )
        raise CompletionProviderError(
            message,
            CompletionObservation(
                provider=provider, model=model, request=request_projection,
                latency_ms=(perf_counter() - started) * 1000, transport=exc.transport,
            ),
        ) from cause
    observation = CompletionObservation(
        provider=provider, model=model, request=request_projection,
        latency_ms=(perf_counter() - started) * 1000, finish_reason=collected.finish_reason,
        usage=_project_usage_mapping(collected.usage) or None,
        response_content=collected.content, transport=collected.transport,
    )
    return CompletionResult(collected.content, observation)


async def complete_responses_text(
    model: ChatGPTResponsesModel, prompt: str, provider: str, *, json_mode: bool
) -> CompletionResult:
    started = perf_counter()
    projection = model.request_projection(json_mode=json_mode)
    instructions = "Return only the requested JSON." if json_mode else "Return only the requested Markdown answer."
    payload = model._payload(
        instructions, [{"role": "user", "content": prompt}],
        SDKModelSettings(), [], None, [],
        json_mode=json_mode,
    )
    try:
        response, transport = await model.collect_response(payload)
    except ChatGPTResponsesError as exc:
        # 错误观测使用同一安全元数据，供 Router/Planner 的原 failure contract 归因。
        exc.completion_observation = CompletionObservation(
            provider=provider, model=model.model, request=projection,
            latency_ms=(perf_counter() - started) * 1000, transport=exc.safe_observation,
        )
        raise
    content = response.output_text
    return CompletionResult(content, CompletionObservation(
        provider=provider, model=response.model, request=projection,
        latency_ms=(perf_counter() - started) * 1000, finish_reason="stop",
        usage=project_response_usage(response), response_content=content, transport=transport,
    ))
