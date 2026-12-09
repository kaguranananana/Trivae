"""Evidence 与 Answer Finalization 的基础常量、异常与通用校验工具。"""

from __future__ import annotations

import math
import re
from typing import Literal, Mapping, Sequence, TypeGuard, TypeVar
from urllib.parse import urlsplit

from trivae.capabilities.contracts import ExecutionScope
from trivae.config.limits import MAX_STRUCTURED_RESULT_ITEMS

MAX_FINALIZATION_DIAGNOSTIC_ITEMS = 20

SourceRelation = Literal["supports", "contradicts", "context"]
EvidenceSufficiency = Literal["sufficient", "partial", "insufficient"]
StructuredLocatorKind = Literal["scalar", "row", "field", "aggregate"]
ToolResultStatus = Literal["ok", "partial", "error"]

MAX_CONTENT_BLOCKS = 40
# 每条 claim 编译为 1 个 EvidenceItem，上限与 MAX_CONTENT_BLOCKS / MAX_CITATION_BINDINGS 对齐。
MAX_EVIDENCE_ITEMS = MAX_CONTENT_BLOCKS
MAX_SOURCES_PER_EVIDENCE = 20
MAX_CITATION_BINDINGS = 40
MAX_LIMITATIONS = 20
MAX_FIELD_CHARS = 4_000
MAX_ANSWER_CHARS = 20_000
MAX_SAFE_EXCERPT_CHARS = 1_000
MAX_DISPLAY_CHARS = 200
MAX_TOOL_RESULT_STRUCTURED_ITEMS = MAX_STRUCTURED_RESULT_ITEMS
MAX_VALUE_NESTING = 6
MAX_SOURCE_URLS = 12
MAX_SOURCE_URL_CHARS = 2_000
MAX_MODEL_MESSAGE_CHARS = 600
MODEL_MESSAGE_DEFAULTS: dict[str, object] = {"message_type": "text", "content_truncated": False, "hit": False}
MODEL_TOKEN_CHAR_RATIO = 3

_URL_PATTERN = re.compile(
    r"https?://[^\s<>\"'，。；：！？、（）【】《》“”‘’\u3400-\u4dbf\u4e00-\u9fff]+",
    re.IGNORECASE,
)
_URL_TRAILING_PUNCTUATION = ".,;:!"
_URL_BRACKET_PAIRS = {")": "(", "]": "[", "}": "{"}
_MISSING_STRUCTURED_VALUE = object()
_T = TypeVar("_T")


class AnswerContractError(ValueError):
    """Answer/Evidence 领域 contract 无效。"""


class AnswerFinalizationError(AnswerContractError):
    """模型输出无法通过确定性 finalization。"""

    def __init__(self, code: str, message: str, path: str | None = None) -> None:
        self.code = code
        self.message = message
        self.path = path
        super().__init__(message)


class SourceInspectionError(AnswerContractError):
    """来源查看无法在当前可信 scope 内完成时的显式错误。"""


class ToolResultProjectionError(AnswerContractError):
    """Canonical Tool Result 无法在独立模型预算内形成合法 projection。"""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise AnswerContractError(message)


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _text(name: str, value: object, *, max_chars: int = MAX_FIELD_CHARS) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AnswerContractError(f"{name} must be a non-empty string")
    normalized = value.strip()
    if len(normalized) > max_chars:
        raise AnswerContractError(f"{name} exceeds {max_chars} characters")
    return normalized


def _optional_text(name: str, value: object, *, max_chars: int = MAX_FIELD_CHARS) -> str | None:
    return None if value is None else _text(name, value, max_chars=max_chars)


def _set_texts(obj: object, names: Sequence[str], *, max_chars: int = MAX_FIELD_CHARS) -> None:
    for name in names:
        object.__setattr__(obj, name, _text(name, getattr(obj, name), max_chars=max_chars))


def _text_tuple(
    values: tuple[str, ...],
    name: str,
    *,
    maximum: int,
    max_chars: int = MAX_FIELD_CHARS,
    dedup: bool = False,
) -> tuple[str, ...]:
    _require(isinstance(values, tuple), f"{name} must be a tuple")
    _require(len(values) <= maximum, f"{name} exceeds {maximum} items")
    items = tuple(_text(f"{name}[{index}]", value, max_chars=max_chars) for index, value in enumerate(values))
    return tuple(dict.fromkeys(items)) if dedup else items


def _diagnostic_texts(values: tuple[str, ...], name: str, *, max_chars: int) -> tuple[str, ...]:
    return _text_tuple(values, name, maximum=MAX_FINALIZATION_DIAGNOSTIC_ITEMS, max_chars=max_chars, dedup=True)


def _limitations(name: str, values: tuple[str, ...], maximum: int = MAX_LIMITATIONS) -> tuple[str, ...]:
    return _text_tuple(values, name, maximum=maximum)


def _check_tuple_of(
    values: object,
    name: str,
    item_type: type[_T],
    *,
    maximum: int | None = None,
    non_empty: bool = False,
) -> tuple[_T, ...]:
    if non_empty:
        _require(isinstance(values, tuple) and bool(values), f"{name} must be a non-empty tuple")
    else:
        _require(isinstance(values, tuple), f"{name} must be a tuple")
    assert isinstance(values, tuple)
    if maximum is not None:
        _require(len(values) <= maximum, f"{name} exceeds {maximum} items")
    _require(all(isinstance(item, item_type) for item in values), f"{name} must contain {item_type.__name__} values")
    return values


def _check_bounded_value(name: str, value: object, *, depth: int = 0) -> None:
    """校验 structured value 只能由 bounded JSON-like 值组成。"""

    _require(depth <= MAX_VALUE_NESTING, f"{name} exceeds {MAX_VALUE_NESTING} nesting levels")
    if value is None or isinstance(value, (bool, int)):
        return
    if isinstance(value, float):
        _require(math.isfinite(value), f"{name} must contain finite numbers")
        return
    if isinstance(value, str):
        _require(len(value) <= MAX_FIELD_CHARS, f"{name} contains oversized text")
        return
    if isinstance(value, Mapping):
        _require(len(value) <= MAX_TOOL_RESULT_STRUCTURED_ITEMS, f"{name} contains too many object fields")
        for key, nested in value.items():
            _require(isinstance(key, str) and len(key) <= 256, f"{name} contains an invalid object key")
            _check_bounded_value(f"{name}.{key}", nested, depth=depth + 1)
        return
    if isinstance(value, (list, tuple)):
        _require(len(value) <= MAX_TOOL_RESULT_STRUCTURED_ITEMS, f"{name} contains too many array items")
        for index, nested in enumerate(value):
            _check_bounded_value(f"{name}[{index}]", nested, depth=depth + 1)
        return
    raise AnswerContractError(f"{name} contains an unsupported value type")


def _normalize_time_range_snapshot(name: str, value: Mapping[str, object] | None) -> dict[str, object] | None:
    """校验 Host 写入的时间事实，并保留可供 renderer/replay 使用的字段。"""

    if value is None:
        return None
    _require(isinstance(value, Mapping), f"{name} must be a mapping or None")
    _check_bounded_value(name, value)
    normalized = dict(value)
    _require(normalized.get("kind") in {"relative", "absolute"}, f"{name}.kind must be relative or absolute")
    bounds: list[int | None] = []
    for field_name in ("resolved_start_timestamp", "resolved_end_timestamp"):
        _require(field_name in normalized, f"{name}.{field_name} is required")
        ts = normalized[field_name]
        _require(ts is None or _is_int(ts), f"{name}.{field_name} must be an integer or None")
        bounds.append(ts if _is_int(ts) else None)
    if bounds[0] is not None and bounds[1] is not None:
        _require(bounds[0] <= bounds[1], f"{name} interval is reversed")
    for field_name in ("anchor_utc", "resolved_start_utc", "resolved_end_utc", "resolved_interval_utc"):
        text = normalized.get(field_name)
        _require(text is None or (isinstance(text, str) and bool(text.strip())), f"{name}.{field_name} must be non-empty text or None")
    return normalized


def _normalize_retrieval_coverage(name: str, value: Mapping[str, object] | None) -> dict[str, object] | None:
    """校验最终 Artifact 中的 recent coverage，保证 partial 事实可直接回放。"""

    if value is None:
        return None
    _require(isinstance(value, Mapping), f"{name} must be a mapping or None")
    _check_bounded_value(name, value)
    normalized = dict(value)
    status = normalized.get("status")
    _require(status in {"complete", "partial"}, f"{name}.status must be complete or partial")
    basis = normalized.get("basis")
    _require(isinstance(basis, str) and bool(basis.strip()), f"{name}.basis must be non-empty text")
    _require(normalized.get("unit") == "message", f"{name}.unit must be message")
    counts: dict[str, int] = {}
    for field_name in ("covered_units", "eligible_units", "retrieved_count"):
        raw = normalized.get(field_name)
        _require(_is_int(raw) and raw >= 0, f"{name}.{field_name} must be a non-negative integer")
        assert _is_int(raw)
        counts[field_name] = raw
    _require(counts["covered_units"] <= counts["eligible_units"], f"{name}.covered_units cannot exceed eligible_units")
    _require(counts["retrieved_count"] <= counts["covered_units"], f"{name}.retrieved_count cannot exceed covered_units")
    has_more = normalized.get("has_more")
    _require(isinstance(has_more, bool), f"{name}.has_more must be a boolean")
    _require(has_more == (status == "partial"), f"{name}.status and has_more disagree")
    _require(status != "complete" or counts["covered_units"] == counts["eligible_units"], f"{name}.complete coverage must cover all eligible messages")
    return normalized


def _trim_url_candidate(candidate: str) -> str:
    trimmed = candidate
    while trimmed:
        if (stripped := trimmed.rstrip(_URL_TRAILING_PUNCTUATION)) != trimmed:
            trimmed = stripped
            continue
        opening = _URL_BRACKET_PAIRS.get(trimmed[-1])
        if opening is None or trimmed.count(trimmed[-1]) <= trimmed.count(opening):
            break
        trimmed = trimmed[:-1]
    return trimmed


def _is_valid_http_url(url: str) -> bool:
    if re.search(r"%(?![0-9A-Fa-f]{2})", url):
        return False
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        return False
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc) and bool(hostname)


def extract_urls(value: object) -> tuple[str, ...]:
    """从可信 bounded projection 提取去重 URL，不把模型重新抄写的链接当作来源。"""

    urls: list[str] = []
    seen: set[str] = set()

    def visit(candidate: object) -> None:
        if len(urls) >= MAX_SOURCE_URLS:
            return
        if isinstance(candidate, str):
            for match in _URL_PATTERN.findall(candidate):
                url = _trim_url_candidate(match)
                if not url or len(url) > MAX_SOURCE_URL_CHARS or url in seen or not _is_valid_http_url(url):
                    continue
                seen.add(url)
                urls.append(url)
                if len(urls) >= MAX_SOURCE_URLS:
                    return
        elif isinstance(candidate, Mapping):
            for nested in candidate.values():
                visit(nested)
                if len(urls) >= MAX_SOURCE_URLS:
                    return
        elif isinstance(candidate, (list, tuple)):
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
    _require(_is_int(offset) and offset >= 0, "content offset must be a non-negative integer")
    _require(total_chars is None or (_is_int(total_chars) and total_chars >= offset), "content total chars must be an integer no smaller than offset")


def _model_error(code: str, message: str, path: str | None = None) -> AnswerFinalizationError:
    return AnswerFinalizationError(code, message, path)
