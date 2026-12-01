"""OpenAI-compatible Provider 传输观测、Chat Completions 适配与流式响应检查。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Mapping
from contextvars import ContextVar
from dataclasses import replace
from typing import Any

from agents.model_settings import ModelSettings as SDKModelSettings
from agents.models.openai_chatcompletions import OpenAIChatCompletionsModel
from openai import APIStatusError

from trivae.query.runtime.runtime_projection import (
    _HIDDEN_ITEM_TYPES,
    _MODEL_ACTION_ITEM_TYPES,
    _MODEL_RESULT_ITEM_TYPES,
    _item_mapping,
    _item_type,
    _project_model_output,
    _project_usage_mapping,
)

# Provider 的 Chat Completions JSON mode 只约束最终文本形状，不改变 Trivae 的
# AnswerArtifact、Citation 或 current-run provenance contract。
_FINAL_SYNTHESIS_RESPONSE_FORMAT = {"type": "json_object"}
_DEFAULT_MAX_OUTPUT_TOKENS = 16384
_DEFAULT_COMPLETION_MAX_TOKENS = 2048
# 真实 smoke 证明 OpenCode Go 的 Chat Completions 不兼容 tools + JSON mode 组合。
_PROVIDERS_WITHOUT_TOOL_JSON_MODE = frozenset({"opencode-go"})
_JSON_REPAIR_OBSERVER: ContextVar[Callable[[Any], None] | None] = ContextVar(
    "trivae_json_repair_observer",
    default=None,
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


class _OpenCodeGoChatCompletionsModel(_ObservedChatCompletionsModel):
    """处理 OpenCode Go 的 tool-turn JSON mode 限制，并保持 finalizer 可验证。"""

    async def get_response(self, *args: Any, **kwargs: Any) -> Any:
        """保留 SDK response path，必要时用无工具回合完成一次 JSON finalization。"""

        adjusted_args, adjusted_kwargs = self._adjust_model_call(args, kwargs)
        response = await super().get_response(*adjusted_args, **adjusted_kwargs)
        if not _response_needs_json_repair(
            response,
            _tools_from_model_call(adjusted_args, adjusted_kwargs),
        ):
            return response

        # 真实 Failure Case 表明普通 tool turn 可能返回 prose/Markdown；这里不是静默解析，
        # 而是在同一 provider、同一 Runtime、同一 model-visible input 上显式完成一次 JSON 回合。
        observer = _JSON_REPAIR_OBSERVER.get()
        if observer is not None:
            observer(response)
        no_tools_args, no_tools_kwargs = _replace_model_call_tools(args, kwargs, [])
        return await super().get_response(*no_tools_args, **no_tools_kwargs)

    def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        """保持 SDK streaming generator，并对无工具最终文本做一次有界 JSON 回合。"""

        adjusted_args, adjusted_kwargs = self._adjust_model_call(args, kwargs)
        return self._stream_with_json_repair(
            args,
            kwargs,
            adjusted_args,
            adjusted_kwargs,
        )

    async def _stream_with_json_repair(
        self,
        original_args: tuple[Any, ...],
        original_kwargs: dict[str, Any],
        adjusted_args: tuple[Any, ...],
        adjusted_kwargs: dict[str, Any],
    ) -> AsyncIterator[Any]:
        """只在最终响应不是 JSON object 时重发无工具请求，避免吞掉真实 provider 错误。"""

        buffered_events: list[Any] = []
        saw_tool_call = False
        async for event in super().stream_response(*adjusted_args, **adjusted_kwargs):
            buffered_events.append(event)
            # 一旦观察到 function call，就把本轮事件正常交给 SDK；该回合仍需保留工具。
            if _stream_event_has_tool_call(event):
                saw_tool_call = True
                for buffered_event in buffered_events:
                    yield buffered_event
                buffered_events.clear()

            if _stream_event_type(event) != "response.completed":
                continue
            response = _stream_event_response(event)
            if not saw_tool_call and _response_needs_json_repair(
                response,
                _tools_from_model_call(adjusted_args, adjusted_kwargs),
            ):
                # 不把第一次不合约的文本交给 Runner；只记录一次公开的 compatibility observation。
                observer = _JSON_REPAIR_OBSERVER.get()
                if observer is not None:
                    observer(response)
                no_tools_args, no_tools_kwargs = _replace_model_call_tools(
                    original_args,
                    original_kwargs,
                    [],
                )
                async for repaired_event in super().stream_response(
                    *no_tools_args,
                    **no_tools_kwargs,
                ):
                    yield repaired_event
                return

            for buffered_event in buffered_events:
                yield buffered_event
            return

        # SDK 正常情况下总会发送 response.completed；若 Provider 违反该约定，
        # 不猜测结果，保留已经观察到的事件并让 Runner 继续暴露真实 stream failure。
        for buffered_event in buffered_events:
            yield buffered_event

    @staticmethod
    def _adjust_model_call(
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        """有工具时移除 JSON mode；无工具时保留 Finalizer 所需的 structured-output 约束。"""

        adjusted_args = list(args)
        adjusted_kwargs = dict(kwargs)
        settings = adjusted_kwargs.get("model_settings")
        tools = adjusted_kwargs.get("tools")
        settings_index = 2
        tools_index = 3
        if settings is None and len(adjusted_args) > settings_index:
            settings = adjusted_args[settings_index]
        if tools is None and len(adjusted_args) > tools_index:
            tools = adjusted_args[tools_index]
        if not isinstance(settings, SDKModelSettings) or not tools:
            return tuple(adjusted_args), adjusted_kwargs
        if not settings.extra_args or "response_format" not in settings.extra_args:
            return tuple(adjusted_args), adjusted_kwargs

        # 只删除冲突字段，保留 max_tokens 和其他已配置的 provider 参数。
        extra_args = {
            key: value for key, value in settings.extra_args.items() if key != "response_format"
        }
        adjusted_settings = replace(settings, extra_args=extra_args)
        if "model_settings" in adjusted_kwargs:
            adjusted_kwargs["model_settings"] = adjusted_settings
        elif len(adjusted_args) > settings_index:
            adjusted_args[settings_index] = adjusted_settings
        return tuple(adjusted_args), adjusted_kwargs


def _tools_from_model_call(
    args: tuple[Any, ...],
    kwargs: Mapping[str, Any],
) -> list[Any]:
    """读取 SDK model call 的工具列表，不修改调用方传入的对象。"""

    tools = kwargs.get("tools")
    if tools is None and len(args) > 3:
        tools = args[3]
    return tools if isinstance(tools, list) else []


def _replace_model_call_tools(
    args: tuple[Any, ...],
    kwargs: Mapping[str, Any],
    tools: list[Any],
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    """只替换 SDK call 的 tools 参数，保留原始 JSON mode 和其他设置。"""

    adjusted_args = list(args)
    adjusted_kwargs = dict(kwargs)
    if "tools" in adjusted_kwargs:
        adjusted_kwargs["tools"] = tools
    elif len(adjusted_args) > 3:
        adjusted_args[3] = tools
    else:
        adjusted_kwargs["tools"] = tools
    return tuple(adjusted_args), adjusted_kwargs


def _stream_event_type(event: Any) -> str | None:
    """读取 Chat Completions 转换后的公开 event type。"""

    event_type = getattr(event, "type", None)
    if isinstance(event_type, str):
        return event_type
    data = getattr(event, "data", None)
    data_type = getattr(data, "type", None)
    return data_type if isinstance(data_type, str) else None


def _stream_event_response(event: Any) -> Any:
    """从 response.completed event 读取公开 response，不保留 SDK 对象。"""

    response = getattr(event, "response", None)
    if response is not None:
        return response
    data = getattr(event, "data", None)
    return getattr(data, "response", None)


def _stream_event_has_tool_call(event: Any) -> bool:
    """识别公开 function call event，避免把正常工具回合误判为最终文本。"""

    if _stream_event_type(event) not in {
        "response.output_item.added",
        "response.output_item.done",
    }:
        return False
    item = getattr(event, "item", None)
    if item is None:
        data = getattr(event, "data", None)
        item = getattr(data, "item", None)
    return _item_type(item) in _MODEL_ACTION_ITEM_TYPES


def _response_text(response: Any) -> str | None:
    """提取 assistant 公开文本，供 JSON object 形状判断，不做业务解析。"""

    if response is None:
        return None
    projected = _project_model_output(getattr(response, "output", ()))
    if projected is None:
        return None
    parts: list[str] = []
    for item in projected:
        content = item.get("content")
        if isinstance(content, str):
            parts.append(content)
            continue
        if not isinstance(content, (list, tuple)):
            continue
        for block in content:
            if isinstance(block, Mapping) and isinstance(block.get("text"), str):
                parts.append(block["text"])
    text = "".join(parts).strip()
    return text or None


def _response_needs_json_repair(response: Any, tools: list[Any]) -> bool:
    """仅当有工具且最终响应不是 JSON object 时触发一次显式 finalization。"""

    if not tools or _response_has_tool_call(response):
        return False
    text = _response_text(response)
    if text is None:
        return True
    try:
        return not isinstance(json.loads(text), Mapping)
    except (TypeError, ValueError):
        return True


def _response_has_tool_call(response: Any) -> bool:
    """检查已完成 response 的公开 output item 类型。"""

    output = getattr(response, "output", ())
    if not isinstance(output, (list, tuple)):
        return False
    return any(_item_type(item) in _MODEL_ACTION_ITEM_TYPES for item in output)
