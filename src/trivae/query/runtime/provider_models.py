"""OpenAI-compatible Provider 传输观测、Chat Completions 适配与流式响应检查。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextvars import ContextVar
from time import perf_counter
from typing import Any

from agents.model_settings import ModelSettings as SDKModelSettings
from agents.models.openai_chatcompletions import OpenAIChatCompletionsModel
from openai import APIStatusError, AsyncOpenAI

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
    # 复用 SDK 已解析的分类字段；异常正文和完整响应不进入 Trace。
    for name, value in (("error_code", error.code), ("error_type", error.type)):
        identifier = _safe_provider_identifier(value)
        if identifier is not None:
            observation[name] = identifier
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
    if not isinstance(output, (list, tuple)):
        return {
            "output_is_sequence": False,
            "output_item_count": 0,
            "output_item_types": [],
            "assistant_message_count": 0,
            "assistant_content_part_count": 0,
            "assistant_nonempty_text_parts": 0,
            "assistant_empty_text_parts": 0,
            "assistant_text_chars": 0,
            "reasoning_item_count": 0,
            "tool_call_count": 0,
            "tool_result_count": 0,
            "metadata_only_item_count": 0,
        }

    item_types: list[str] = []
    assistant_message_count = 0
    assistant_content_part_count = 0
    assistant_nonempty_text_parts = 0
    assistant_empty_text_parts = 0
    assistant_text_chars = 0
    reasoning_item_count = 0
    tool_call_count = 0
    tool_result_count = 0
    metadata_only_item_count = 0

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
            content = (
                item_mapping.get("content") if item_mapping is not None else getattr(item, "content", None)
            )
            parts = content if isinstance(content, (list, tuple)) else [content]
            if content is None:
                metadata_only_item_count += 1
            for part in parts:
                if part is None:
                    continue
                assistant_content_part_count += 1
                part_mapping = _item_mapping(part)
                text_value = (
                    part_mapping.get("text")
                    if part_mapping is not None
                    else part
                    if isinstance(part, str)
                    else getattr(part, "text", None)
                )
                if not isinstance(text_value, str):
                    text_value = (
                        part_mapping.get("refusal")
                        if part_mapping is not None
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

    return {
        "output_is_sequence": True,
        "output_item_count": len(output),
        "output_item_types": item_types,
        "output_item_types_truncated": len(output) > len(item_types),
        "assistant_message_count": assistant_message_count,
        "assistant_content_part_count": assistant_content_part_count,
        "assistant_nonempty_text_parts": assistant_nonempty_text_parts,
        "assistant_empty_text_parts": assistant_empty_text_parts,
        "assistant_text_chars": assistant_text_chars,
        "reasoning_item_count": reasoning_item_count,
        "tool_call_count": tool_call_count,
        "tool_result_count": tool_result_count,
        "metadata_only_item_count": metadata_only_item_count,
    }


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


async def complete_chat_text(
    client: AsyncOpenAI, prompt: str, request_projection: dict[str, object]
) -> CompletionResult:
    """保留请求投影作观测，剔除本地元数据后发送相同参数。"""
    create_kwargs: dict[str, Any] = dict(request_projection)
    provider = create_kwargs.pop("provider")
    model = create_kwargs["model"]
    json_mode = create_kwargs.pop("json_mode")
    if create_kwargs.get("reasoning_effort") is None:
        create_kwargs.pop("reasoning_effort", None)
    instructions = "Return only the requested JSON or concise text." if json_mode else "Return only the requested Markdown answer."
    create_kwargs["messages"] = [
        {"role": "system", "content": instructions},
        {"role": "user", "content": prompt},
    ]
    started = perf_counter()
    try:
        response = await client.chat.completions.create(**create_kwargs)
    except APIStatusError as exc:
        # Router/Planner 已有 provider-neutral 失败观测通路；保留 HTTP 事实而不是只剩类型名。
        raise CompletionProviderError(
            f"provider completion failed (HTTP {exc.status_code})",
            CompletionObservation(
                provider=provider,
                model=model,
                request=request_projection,
                latency_ms=(perf_counter() - started) * 1000,
                transport=_provider_http_error_observation(exc, stream=False),
            ),
        ) from exc
    # 只读取公开 choices/message 字段；不保存 SDK response 或 raw repr。
    choices = getattr(response, "choices", None)
    choice = choices[0] if isinstance(choices, (list, tuple)) and choices else None
    message = None if choice is None else getattr(choice, "message", None)
    content = None if message is None else getattr(message, "content", None)
    # finish_reason 是判断 Provider length 截断的关键事实，缺失时保持 None。
    finish_reason = None if choice is None else getattr(choice, "finish_reason", None)
    if not isinstance(finish_reason, str):
        finish_reason = None
    # usage 只投影常见的数字字段，不跨 boundary 传递 SDK Usage 对象。
    usage = _project_usage_mapping(getattr(response, "usage", None)) or None
    observation = CompletionObservation(
        provider=provider,
        model=model,
        request=request_projection,
        latency_ms=(perf_counter() - started) * 1000,
        finish_reason=finish_reason,
        usage=usage,
        response_content=content if isinstance(content, str) else None,
    )
    # content 非字符串时返回 None，让 SoftPlanner 将其归为 provider response 阶段失败。
    return CompletionResult(content if isinstance(content, str) else None, observation)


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
