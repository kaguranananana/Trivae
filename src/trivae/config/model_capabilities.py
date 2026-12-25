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
    return isinstance(value, str) and bool(_REASONING_EFFORT_RE.fullmatch(value.strip()))


def normalize_reasoning_efforts(values: Iterable[object]) -> tuple[str, ...]:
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
    mapping = _to_mapping(raw)
    if mapping is None:
        return None
    for key in ("context_window", "context_length", "max_context_length", "max_model_len", "input_token_limit"):
        value = mapping.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


_LEGACY_UNSYNCED_CAPABILITIES: dict[tuple[str, str], tuple[tuple[str, ...], str | None]] = {
    ("deepseek", "deepseek-flash"): (("low", "high", "max"), "high"),
    ("chatgpt-plan", "gpt-6.1-sol"): (("low", "medium", "high", "xhigh", "max", "ultra"), "low"),
    ("chatgpt-plan", "gpt-6.2-sol"): (("low", "medium", "high", "xhigh", "max", "ultra"), "low"),
    ("chatgpt-plan", "gpt-6.3-astra"): (("low", "medium", "high", "xhigh", "max", "ultra", "persistent"), "low"),
}


def fallback_legacy_reasoning_capabilities(provider: str, model_name: str) -> tuple[tuple[str, ...], str | None]:
    return _LEGACY_UNSYNCED_CAPABILITIES.get((provider.strip().casefold(), model_name.strip().casefold()), ((), None))


class ModelCapabilityError(ValueError):
    pass


@dataclass(frozen=True)
class VerifiedModelMetadata:
    provider: str
    model_name: str
    context_window_tokens: int
    reasoning_effort: ReasoningEffort | None = None

    def __post_init__(self) -> None:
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
    def __init__(self, metadata: tuple[VerifiedModelMetadata, ...] = ()) -> None:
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
        return provider.strip().casefold(), model_name.strip().casefold()

    def resolve(self, provider: str, model_name: str) -> VerifiedModelMetadata | None:
        if not isinstance(provider, str) or not isinstance(model_name, str):
            raise ModelCapabilityError("provider and model_name must be strings")
        return self._metadata.get(self._key(provider, model_name))


@dataclass(frozen=True)
class ContextWindowResolution:
    context_window_tokens: int | None
    source: ContextWindowSource

    def __post_init__(self) -> None:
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
        VerifiedModelMetadata(
            provider="chatgpt-plan",
            model_name="gpt-6.1-sol",
            context_window_tokens=500_000,
        ),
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


def resolve_reasoning_effort(
    *,
    provider: str,
    model_name: str,
    registry: ModelCapabilityRegistry = DEFAULT_MODEL_CAPABILITY_REGISTRY,
) -> ReasoningEffort | None:
    metadata = registry.resolve(provider, model_name)
    return None if metadata is None else metadata.reasoning_effort
