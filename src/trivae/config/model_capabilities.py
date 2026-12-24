"""已验证的模型能力和 context window 解析。"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

ContextWindowSource = Literal[
    "explicit_config",
    "verified_model_registry",
    "fallback",
    "not_used",
]
ReasoningEffort = str

_REASONING_EFFORT_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,31}")
_EFFORT_ORDER: dict[str, int] = {
    "none": 0,
    "minimal": 1,
    "low": 2,
    "medium": 3,
    "high": 4,
    "xhigh": 5,
    "max": 6,
    "ultra": 7,
    "persistent": 8,
}


def is_valid_reasoning_effort(value: object) -> bool:
    """校验单个推理强度标识的合法格式（不写死封闭枚举，兼容各服务商自定义档位）。"""

    return isinstance(value, str) and bool(_REASONING_EFFORT_RE.fullmatch(value.strip()))


def normalize_reasoning_efforts(values: Iterable[object]) -> tuple[str, ...]:
    """去重并保留服务商原始顺序，仅保留合法的推理强度标识。"""

    ordered: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if cleaned and _REASONING_EFFORT_RE.fullmatch(cleaned) and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return tuple(ordered)


def _to_mapping(raw: Any) -> Mapping[str, Any] | None:
    if isinstance(raw, Mapping):
        return raw
    dump = getattr(raw, "model_dump", None)
    if callable(dump):
        dumped = dump()
        if isinstance(dumped, Mapping):
            return dumped
    return None


def _extract_effort_list(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    candidates: list[object] = []
    for item in raw:
        if isinstance(item, str):
            candidates.append(item)
        elif isinstance(item, Mapping):
            value = item.get("effort") or item.get("level") or item.get("id")
            if isinstance(value, str):
                candidates.append(value)
    return normalize_reasoning_efforts(candidates)


def extract_model_reasoning_capabilities_status(raw: Any) -> tuple[bool, tuple[str, ...], str | None]:
    """提取服务商 /models 条目的推理强度能力，并区分「未提供能力字段」与「明确声明」。

    返回 ``(declared, supported_efforts, default_effort)``：
    - ``declared=False``：条目不含任何推理强度元数据键（如标准 OpenAI /models 或旧版桥接），
      同步时不得据此抹掉已有配置。
    - ``declared=True``：条目明确返回了推理强度字段（即使为空列表）。
    """

    mapping = _to_mapping(raw)
    if mapping is None:
        return False, (), None

    declared = False
    supported: tuple[str, ...] = ()
    default_raw: object = None

    if "supported_reasoning_levels" in mapping:
        declared = True
        supported = _extract_effort_list(mapping.get("supported_reasoning_levels"))
        default_raw = mapping.get("default_reasoning_level")
    if not declared and isinstance(mapping.get("effort"), Mapping):
        effort_obj = mapping["effort"]
        for key in ("supported_levels", "supported_efforts", "levels"):
            if key in effort_obj:
                declared = True
                supported = _extract_effort_list(effort_obj.get(key))
                break
        for key in ("default_level", "default_effort", "default"):
            if effort_obj.get(key) is not None:
                default_raw = effort_obj.get(key)
                break
    if not declared and "supported_reasoning_efforts" in mapping:
        declared = True
        supported = _extract_effort_list(mapping.get("supported_reasoning_efforts"))
        default_raw = mapping.get("default_reasoning_effort")
    if not declared and "reasoning_efforts" in mapping:
        declared = True
        supported = _extract_effort_list(mapping.get("reasoning_efforts"))
        default_raw = mapping.get("default_reasoning_effort")

    default_effort: str | None = None
    if isinstance(default_raw, str):
        cleaned = default_raw.strip()
        if cleaned and _REASONING_EFFORT_RE.fullmatch(cleaned) and cleaned in supported:
            default_effort = cleaned
    return declared, supported, default_effort


def extract_model_context_window(raw: Any) -> int | None:
    """从服务商 /models 条目提取明确声明的上下文窗口大小（正整数）；未声明时返回 None。"""

    mapping = _to_mapping(raw)
    if mapping is None:
        return None
    for key in ("context_window", "context_length", "max_context_length", "max_model_len", "input_token_limit"):
        value = mapping.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


def extract_model_reasoning_capabilities(raw: Any) -> tuple[tuple[str, ...], str | None]:
    """从各服务商 /models 条目中提取可用推理强度列表与服务商原生默认档位。"""

    _, supported, default_effort = extract_model_reasoning_capabilities_status(raw)
    return supported, default_effort


# 仅用于升级前尚未写入 capabilities 块的旧版 models.yaml 兼容回退，不覆盖显式 capabilities，也不注入请求默认档位。
_LEGACY_UNSYNCED_CAPABILITIES: dict[tuple[str, str], tuple[tuple[str, ...], str | None]] = {
    ("deepseek", "deepseek-flash"): (("low", "high", "max"), "high"),
    ("chatgpt-plan", "gpt-6.1-sol"): (("low", "medium", "high", "xhigh", "max", "ultra"), "low"),
    ("chatgpt-plan", "gpt-6.2-sol"): (("low", "medium", "high", "xhigh", "max", "ultra"), "low"),
    ("chatgpt-plan", "gpt-6.3-astra"): (("low", "medium", "high", "xhigh", "max", "ultra", "persistent"), "low"),
}


def fallback_legacy_reasoning_capabilities(provider: str, model_name: str) -> tuple[tuple[str, ...], str | None]:
    """为旧版缺少 capabilities 块的内置型号提供升级前兼容列表；未知型号返回空集合。"""

    return _LEGACY_UNSYNCED_CAPABILITIES.get((provider.strip().casefold(), model_name.strip().casefold()), ((), None))


class ModelCapabilityError(ValueError):
    """模型能力注册或 context 解析输入违反契约。"""


@dataclass(frozen=True)
class VerifiedModelMetadata:
    """一条已经通过外部验证、可以参与预算计算的模型能力事实。"""

    provider: str
    model_name: str
    context_window_tokens: int
    reasoning_effort: ReasoningEffort | None = None

    def __post_init__(self) -> None:
        """只接受有意义的 provider/model 和正整数 context，拒绝伪精确值。"""

        if not isinstance(self.provider, str) or not self.provider.strip():
            raise ModelCapabilityError("provider must be a non-empty string")
        if not isinstance(self.model_name, str) or not self.model_name.strip():
            raise ModelCapabilityError("model_name must be a non-empty string")
        if (
            isinstance(self.context_window_tokens, bool)
            or not isinstance(self.context_window_tokens, int)
            or self.context_window_tokens <= 0
        ):
            raise ModelCapabilityError("context_window_tokens must be a positive integer")
        if self.reasoning_effort is not None and not is_valid_reasoning_effort(self.reasoning_effort):
            raise ModelCapabilityError("reasoning_effort must be a valid effort token or None")
        object.__setattr__(self, "provider", self.provider.strip())
        object.__setattr__(self, "model_name", self.model_name.strip())
        if self.reasoning_effort is not None:
            object.__setattr__(self, "reasoning_effort", self.reasoning_effort.strip())


class ModelCapabilityRegistry:
    """按 provider/model 精确查找 verified metadata，不在 Runtime 分散模型特判。"""

    def __init__(self, metadata: tuple[VerifiedModelMetadata, ...] = ()) -> None:
        """建立不可变查找表，并在注册阶段拒绝重复 identity。"""

        if not isinstance(metadata, tuple):
            raise ModelCapabilityError("metadata must be a tuple")
        index: dict[tuple[str, str], VerifiedModelMetadata] = {}
        for item in metadata:
            if not isinstance(item, VerifiedModelMetadata):
                raise ModelCapabilityError("metadata must contain VerifiedModelMetadata values")
            key = self._key(item.provider, item.model_name)
            if key in index:
                raise ModelCapabilityError("verified model metadata identity must be unique")
            index[key] = item
        self._metadata = index

    @staticmethod
    def _key(provider: str, model_name: str) -> tuple[str, str]:
        """只做 identity 的大小写归一化，不从名称推导任何未注册能力。"""

        return provider.strip().casefold(), model_name.strip().casefold()

    def resolve(self, provider: str, model_name: str) -> VerifiedModelMetadata | None:
        """返回精确匹配的 verified metadata；未知组合明确返回 None。"""

        if not isinstance(provider, str) or not isinstance(model_name, str):
            raise ModelCapabilityError("provider and model_name must be strings")
        return self._metadata.get(self._key(provider, model_name))


@dataclass(frozen=True)
class ContextWindowResolution:
    """把 context 数值和事实来源绑定，供预算和 Trace 共同消费。"""

    context_window_tokens: int | None
    source: ContextWindowSource

    def __post_init__(self) -> None:
        """确保 source 与 context 是否存在相互一致，避免 Trace 产生矛盾事实。"""

        if self.source not in {
            "explicit_config",
            "verified_model_registry",
            "fallback",
            "not_used",
        }:
            raise ModelCapabilityError(f"unsupported context window source: {self.source!r}")
        if self.context_window_tokens is not None and (
            isinstance(self.context_window_tokens, bool)
            or not isinstance(self.context_window_tokens, int)
            or self.context_window_tokens <= 0
        ):
            raise ModelCapabilityError("context_window_tokens must be a positive integer when present")
        if self.source in {"explicit_config", "verified_model_registry"} and self.context_window_tokens is None:
            raise ModelCapabilityError(f"{self.source} requires context_window_tokens")
        if self.source in {"fallback", "not_used"} and self.context_window_tokens is not None:
            raise ModelCapabilityError(f"{self.source} cannot carry a context window")


DEFAULT_MODEL_CAPABILITY_REGISTRY = ModelCapabilityRegistry(
    (
        # 2026-10-23官方订阅/models目录明确返回context_window=500000；不由effort或型号猜测。
        VerifiedModelMetadata(
            provider="chatgpt-plan",
            model_name="gpt-6.1-sol",
            context_window_tokens=500_000,
        ),
        # 官方 DeepSeek /models 确认 deepseek-flash 支持 1M context；不再硬编码人为默认推理档位。
        VerifiedModelMetadata(
            provider="deepseek",
            model_name="deepseek-flash",
            context_window_tokens=1_000_000,
        ),
    )
)


def resolve_context_window(
    *,
    explicit_context_window_tokens: int | None,
    provider: str,
    model_name: str,
    discovered_context_window_tokens: int | None = None,
    registry: ModelCapabilityRegistry = DEFAULT_MODEL_CAPABILITY_REGISTRY,
) -> ContextWindowResolution:
    """按 explicit → 服务商 /models 声明 → verified registry → fallback 的固定优先级解析 context。"""

    if explicit_context_window_tokens is not None:
        if (
            isinstance(explicit_context_window_tokens, bool)
            or not isinstance(explicit_context_window_tokens, int)
            or explicit_context_window_tokens <= 0
        ):
            raise ModelCapabilityError("explicit context window must be a positive integer")
        return ContextWindowResolution(explicit_context_window_tokens, "explicit_config")
    if discovered_context_window_tokens is not None:
        if (
            isinstance(discovered_context_window_tokens, bool)
            or not isinstance(discovered_context_window_tokens, int)
            or discovered_context_window_tokens <= 0
        ):
            raise ModelCapabilityError("discovered context window must be a positive integer")
        return ContextWindowResolution(discovered_context_window_tokens, "verified_model_registry")
    metadata = registry.resolve(provider, model_name)
    if metadata is not None:
        return ContextWindowResolution(metadata.context_window_tokens, "verified_model_registry")
    return ContextWindowResolution(None, "fallback")


def ordered_reasoning_efforts(efforts: Iterable[str]) -> list[str]:
    """按 none → minimal → low → medium → high → xhigh → max → ultra → persistent 排列。"""

    unique = normalize_reasoning_efforts(efforts)
    return sorted(unique, key=lambda item: (_EFFORT_ORDER.get(item.lower(), 99), item))


def resolve_reasoning_effort(
    *,
    provider: str,
    model_name: str,
    registry: ModelCapabilityRegistry = DEFAULT_MODEL_CAPABILITY_REGISTRY,
) -> ReasoningEffort | None:
    """仅当显式注册表登记了 reasoning 档位时返回；默认不注入人为默认强度。"""

    metadata = registry.resolve(provider, model_name)
    return None if metadata is None else metadata.reasoning_effort
