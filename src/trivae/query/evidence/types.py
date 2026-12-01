"""Evidence 与 Answer Finalization 的基础常量、异常与通用校验工具。"""

from __future__ import annotations

import math
import re
from typing import Literal, Mapping
from urllib.parse import urlsplit

from trivae.capabilities.contracts import ExecutionScope
from trivae.config.limits import MAX_STRUCTURED_RESULT_ITEMS

MAX_FINALIZATION_DIAGNOSTIC_ITEMS = 20

SourceRelation = Literal["supports", "contradicts", "context"]
EvidenceSufficiency = Literal["sufficient", "partial", "insufficient"]
StructuredLocatorKind = Literal["scalar", "row", "field", "aggregate"]
ToolResultStatus = Literal["ok", "partial", "error"]

# 这些是第一版可校准的保守上限；超限输入显式失败，不把无界 payload 带入答案。
MAX_CONTENT_BLOCKS = 40
MAX_EVIDENCE_ITEMS = 20
MAX_SOURCES_PER_EVIDENCE = 20
MAX_CITATION_BINDINGS = 40
MAX_LIMITATIONS = 20
MAX_FIELD_CHARS = 4_000
MAX_ANSWER_CHARS = 20_000
MAX_SAFE_EXCERPT_CHARS = 1_000
MAX_DISPLAY_CHARS = 200
# message provenance 的 item ceiling 属于 Tool Result record 自身，不绑定任何 retrieval strategy。
MAX_TOOL_RESULT_STRUCTURED_ITEMS = MAX_STRUCTURED_RESULT_ITEMS
MAX_VALUE_NESTING = 6
MAX_SOURCE_URLS = 12
MAX_SOURCE_URL_CHARS = 2_000
MAX_MODEL_MESSAGE_CHARS = 600
# 公共默认值在每个有消息的模型结果中显式声明，避免逐条重复占用证据预算。
MODEL_MESSAGE_DEFAULTS: dict[str, object] = {"message_type": "text", "urls": (), "content_truncated": False}
MODEL_TOKEN_CHAR_RATIO = 3

_URL_PATTERN = re.compile(
    r"https?://[^\s<>\"'，。；：！？、（）【】《》“”‘’\u3400-\u4dbf\u4e00-\u9fff]+",
    re.IGNORECASE,
)
_URL_TRAILING_PUNCTUATION = ".,;:!"
_URL_BRACKET_PAIRS = {
    ")": "(",
    "]": "[",
    "}": "{",
}
_MISSING_STRUCTURED_VALUE = object()


class AnswerContractError(ValueError):
    """Answer/Evidence 领域 contract 无效。"""


class AnswerFinalizationError(AnswerContractError):
    """模型输出无法通过确定性 finalization。"""

    def __init__(self, code: str, message: str, path: str | None = None) -> None:
        # 只保留稳定错误码、静态消息和字段路径，避免把模型正文或 provider payload 带入诊断。
        self.code = code
        self.message = message
        self.path = path
        super().__init__(message)


class SourceInspectionError(AnswerContractError):
    """来源查看无法在当前可信 scope 内完成时的显式错误。"""


class ToolResultProjectionError(AnswerContractError):
    """Canonical Tool Result 无法在独立模型预算内形成合法 projection。"""


def _diagnostic_texts(values: tuple[str, ...], name: str, *, max_chars: int) -> tuple[str, ...]:
    """规范化有限诊断文本，避免错误路径本身造成无界增长。"""

    if not isinstance(values, tuple):
        raise AnswerContractError(f"{name} must be a tuple")
    if len(values) > MAX_FINALIZATION_DIAGNOSTIC_ITEMS:
        raise AnswerContractError(f"{name} exceeds {MAX_FINALIZATION_DIAGNOSTIC_ITEMS} items")
    normalized: list[str] = []
    for index, value in enumerate(values):
        if not isinstance(value, str) or not value.strip():
            raise AnswerContractError(f"{name}[{index}] must be a non-empty string")
        item = value.strip()
        if len(item) > max_chars:
            raise AnswerContractError(f"{name}[{index}] exceeds {max_chars} characters")
        if item not in normalized:
            normalized.append(item)
    return tuple(normalized)


def _text(name: str, value: object, *, max_chars: int = MAX_FIELD_CHARS) -> str:
    """校验 bounded 文本；所有模型生成的文本都先经过这一条入口。"""

    if not isinstance(value, str) or not value.strip():
        raise AnswerContractError(f"{name} must be a non-empty string")
    normalized = value.strip()
    if len(normalized) > max_chars:
        raise AnswerContractError(f"{name} exceeds {max_chars} characters")
    return normalized


def _optional_text(name: str, value: object, *, max_chars: int = MAX_FIELD_CHARS) -> str | None:
    """允许 canonical projection 中确实不存在的可选显示字段。"""

    if value is None:
        return None
    return _text(name, value, max_chars=max_chars)


def _limitations(name: str, values: tuple[str, ...], maximum: int = MAX_LIMITATIONS) -> tuple[str, ...]:
    """统一校验限制项数量和文本长度，避免错误信息本身无界增长。"""

    if not isinstance(values, tuple):
        raise AnswerContractError(f"{name} must be a tuple")
    if len(values) > maximum:
        raise AnswerContractError(f"{name} exceeds {maximum} items")
    return tuple(_text(f"{name}[{index}]", value) for index, value in enumerate(values))


def _check_bounded_value(name: str, value: object, *, depth: int = 0) -> None:
    """校验 structured value 只能由 bounded JSON-like 值组成。"""

    if depth > MAX_VALUE_NESTING:
        raise AnswerContractError(f"{name} exceeds {MAX_VALUE_NESTING} nesting levels")
    if value is None or isinstance(value, (bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise AnswerContractError(f"{name} must contain finite numbers")
        return
    if isinstance(value, str):
        if len(value) > MAX_FIELD_CHARS:
            raise AnswerContractError(f"{name} contains oversized text")
        return
    if isinstance(value, Mapping):
        if len(value) > MAX_TOOL_RESULT_STRUCTURED_ITEMS:
            raise AnswerContractError(f"{name} contains too many object fields")
        for key, nested in value.items():
            if not isinstance(key, str) or len(key) > 256:
                raise AnswerContractError(f"{name} contains an invalid object key")
            _check_bounded_value(f"{name}.{key}", nested, depth=depth + 1)
        return
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_TOOL_RESULT_STRUCTURED_ITEMS:
            raise AnswerContractError(f"{name} contains too many array items")
        for index, nested in enumerate(value):
            _check_bounded_value(f"{name}[{index}]", nested, depth=depth + 1)
        return
    raise AnswerContractError(f"{name} contains an unsupported value type")


def _normalize_time_range_snapshot(
    name: str,
    value: Mapping[str, object] | None,
) -> dict[str, object] | None:
    """校验 Host 写入的时间事实，并保留可供 renderer/replay 使用的字段。"""

    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise AnswerContractError(f"{name} must be a mapping or None")
    _check_bounded_value(name, value)
    normalized = dict(value)
    kind = normalized.get("kind")
    if kind not in {"relative", "absolute"}:
        raise AnswerContractError(f"{name}.kind must be relative or absolute")
    for field_name in ("resolved_start_timestamp", "resolved_end_timestamp"):
        if field_name not in normalized:
            raise AnswerContractError(f"{name}.{field_name} is required")

    def optional_timestamp(field_name: str) -> int | None:
        """把 Host 时间边界收窄为可比较的整数类型。"""

        timestamp = normalized[field_name]
        if timestamp is not None and (isinstance(timestamp, bool) or not isinstance(timestamp, int)):
            raise AnswerContractError(f"{name}.{field_name} must be an integer or None")
        return timestamp

    start_timestamp = optional_timestamp("resolved_start_timestamp")
    end_timestamp = optional_timestamp("resolved_end_timestamp")
    if (
        isinstance(start_timestamp, int)
        and not isinstance(start_timestamp, bool)
        and isinstance(end_timestamp, int)
        and not isinstance(end_timestamp, bool)
        and start_timestamp > end_timestamp
    ):
        raise AnswerContractError(f"{name} interval is reversed")
    for field_name in ("anchor_utc", "resolved_start_utc", "resolved_end_utc", "resolved_interval_utc"):
        text = normalized.get(field_name)
        if text is not None and (not isinstance(text, str) or not text.strip()):
            raise AnswerContractError(f"{name}.{field_name} must be non-empty text or None")
    return normalized


def _normalize_retrieval_coverage(
    name: str,
    value: Mapping[str, object] | None,
) -> dict[str, object] | None:
    """校验最终 Artifact 中的 recent coverage，保证 partial 事实可直接回放。"""

    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise AnswerContractError(f"{name} must be a mapping or None")
    _check_bounded_value(name, value)
    normalized = dict(value)
    status = normalized.get("status")
    if status not in {"complete", "partial"}:
        raise AnswerContractError(f"{name}.status must be complete or partial")
    basis = normalized.get("basis")
    if not isinstance(basis, str) or not basis.strip():
        raise AnswerContractError(f"{name}.basis must be non-empty text")
    if normalized.get("unit") != "message":
        raise AnswerContractError(f"{name}.unit must be message")
    covered_units = normalized.get("covered_units")
    eligible_units = normalized.get("eligible_units")
    retrieved_count = normalized.get("retrieved_count")
    for field_name, field_value in (
        ("covered_units", covered_units),
        ("eligible_units", eligible_units),
        ("retrieved_count", retrieved_count),
    ):
        if isinstance(field_value, bool) or not isinstance(field_value, int):
            raise AnswerContractError(f"{name}.{field_name} must be a non-negative integer")
        if field_value < 0:
            raise AnswerContractError(f"{name}.{field_name} must be a non-negative integer")
    assert isinstance(covered_units, int)
    assert isinstance(eligible_units, int)
    assert isinstance(retrieved_count, int)
    if covered_units > eligible_units:
        raise AnswerContractError(f"{name}.covered_units cannot exceed eligible_units")
    if retrieved_count > covered_units:
        raise AnswerContractError(f"{name}.retrieved_count cannot exceed covered_units")
    has_more = normalized.get("has_more")
    if not isinstance(has_more, bool):
        raise AnswerContractError(f"{name}.has_more must be a boolean")
    if has_more != (status == "partial"):
        raise AnswerContractError(f"{name}.status and has_more disagree")
    if status == "complete" and covered_units != eligible_units:
        raise AnswerContractError(f"{name}.complete coverage must cover all eligible messages")
    return normalized


def _trim_url_candidate(candidate: str) -> str:
    """只裁掉句末标点和不成对的 Markdown 外层括号。"""

    trimmed = candidate
    while trimmed:
        # 先处理明确的句末标点，避免它阻挡后续的括号边界判断。
        punctuation_trimmed = trimmed.rstrip(_URL_TRAILING_PUNCTUATION)
        if punctuation_trimmed != trimmed:
            trimmed = punctuation_trimmed
            continue

        # URL 内部的成对括号属于地址本身，只有多出来的右括号才是 Markdown 外层括号。
        closing = trimmed[-1]
        opening = _URL_BRACKET_PAIRS.get(closing)
        if opening is None or trimmed.count(closing) <= trimmed.count(opening):
            break
        trimmed = trimmed[:-1]
    return trimmed


def _is_valid_http_url(url: str) -> bool:
    """校验 URL 的协议、主机、端口和 percent escape，拒绝模糊候选。"""

    # URL 中的百分号必须后跟两个十六进制字符，避免把坏编码写入 trusted snapshot。
    if re.search(r"%(?![0-9A-Fa-f]{2})", url):
        return False

    try:
        # urlsplit 负责拆分标准 URL 结构，避免手写规则遗漏 netloc 边界。
        parsed = urlsplit(url)
        # hostname 属性会触发 IPv6/非法主机字符校验，port 属性会触发非法端口校验。
        hostname = parsed.hostname
        parsed.port
    except ValueError:
        return False

    # 只有 HTTP(S) 且同时存在非空 netloc/hostname 的候选才进入来源列表。
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc) and bool(hostname)


def extract_urls(value: object) -> tuple[str, ...]:
    """从可信 bounded projection 提取去重 URL，不把模型重新抄写的链接当作来源。"""

    urls: list[str] = []
    seen: set[str] = set()

    def visit(candidate: object) -> None:
        """递归读取普通字符串容器，并在统一入口施加数量和长度上限。"""

        if len(urls) >= MAX_SOURCE_URLS:
            return
        if isinstance(candidate, str):
            for match in _URL_PATTERN.findall(candidate):
                # 扫描器只负责找候选，完整边界和合法性在进入 seen 之前统一确认。
                url = _trim_url_candidate(match)
                if (
                    not url
                    or len(url) > MAX_SOURCE_URL_CHARS
                    or url in seen
                    or not _is_valid_http_url(url)
                ):
                    continue
                # 只有已经通过校验的 canonical URL 才占用去重集合和数量上限。
                seen.add(url)
                urls.append(url)
                if len(urls) >= MAX_SOURCE_URLS:
                    return
            return
        if isinstance(candidate, Mapping):
            for nested in candidate.values():
                visit(nested)
                if len(urls) >= MAX_SOURCE_URLS:
                    return
            return
        if isinstance(candidate, (list, tuple)):
            for nested in candidate:
                visit(nested)
                if len(urls) >= MAX_SOURCE_URLS:
                    return

    visit(value)
    return tuple(urls)


def scope_snapshot(scope: ExecutionScope) -> dict[str, object]:
    """将 trusted scope 转成可比较的普通快照，不把 scope 对象泄漏到 Answer Artifact。"""

    return {
        "allowed_session_ids": scope.allowed_session_ids,
        "start_timestamp": scope.start_timestamp,
        "end_timestamp": scope.end_timestamp,
        "max_results": scope.max_results,
    }


def _validate_content_range(offset: int, total_chars: int | None) -> None:
    """字符范围是公开续读契约，拒绝非整数和负位置。"""
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise AnswerContractError("content offset must be a non-negative integer")
    if total_chars is not None and (
        isinstance(total_chars, bool) or not isinstance(total_chars, int) or total_chars < offset
    ):
        raise AnswerContractError("content total chars must be an integer no smaller than offset")


def _model_error(code: str, message: str, path: str | None = None) -> AnswerFinalizationError:
    """把 parser/contract 错误统一成不含原始模型输出的 finalization failure。"""

    return AnswerFinalizationError(code, message, path)
