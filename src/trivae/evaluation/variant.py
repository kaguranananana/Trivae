from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Literal, Mapping

from trivae.query.contracts import ExecutionOverride

from .contracts import EvaluationContractError, _json_safe, _mapping, _pick, _text, _texts

VariantRole = Literal["last_stable", "minimal_control", "forced_standard", "forced_planned", "candidate"]

_SENSITIVE_KEY_FRAGMENTS = (
    "apikey",
    "authorization",
    "accesstoken",
    "refreshtoken",
    "clientsecret",
    "secret",
    "password",
    "privatekey",
    "credential",
)
_MAPPING_FIELDS = (
    "model_parameters",
    "runtime_configuration",
    "retrieval_configuration",
    "context_expansion_configuration",
    "budget",
    "extra_configuration",
)


def _normalize(value: object, path: str = "config") -> object:
    if isinstance(value, Mapping):
        normalized: dict[str, object] = {}
        for key, nested in value.items():
            if not isinstance(key, str) or not key:
                raise EvaluationContractError(f"{path} contains an invalid configuration key")
            normalized_key = key.lower().replace("_", "").replace("-", "")
            if any(fragment in normalized_key for fragment in _SENSITIVE_KEY_FRAGMENTS):
                raise EvaluationContractError(f"{path}.{key} must not contain secrets")
            normalized[key] = _normalize(nested, f"{path}.{key}")
        return {key: normalized[key] for key in sorted(normalized)}
    if isinstance(value, (tuple, list)):
        return [_normalize(item, f"{path}[{index}]") for index, item in enumerate(value)]
    _json_safe(value, path)
    return value


@dataclass(frozen=True)
class ControlledVariant:
    variant_id: str
    code_version: str
    provider: str
    model: str
    role: VariantRole = "candidate"
    model_parameters: Mapping[str, object] = field(default_factory=dict)
    prompt_identity: str = "prompt-unknown"
    runtime_configuration: Mapping[str, object] = field(default_factory=dict)
    available_tools: tuple[str, ...] = ("search_messages",)
    sandbox_enabled: bool = False
    retrieval_configuration: Mapping[str, object] = field(default_factory=dict)
    index_identity: str = "index-unknown"
    context_expansion_configuration: Mapping[str, object] = field(default_factory=dict)
    evidence_citation_version: str = "evidence-citation-unknown"
    budget: Mapping[str, object] = field(default_factory=dict)
    execution_override: ExecutionOverride = field(default_factory=ExecutionOverride)
    extra_configuration: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for field_name in ("variant_id", "code_version", "provider", "model", "prompt_identity", "index_identity", "evidence_citation_version"):
            object.__setattr__(self, field_name, _text(getattr(self, field_name), field_name))
        if self.role not in ("last_stable", "minimal_control", "forced_standard", "forced_planned", "candidate"):
            raise EvaluationContractError("variant role is invalid")
        for field_name in _MAPPING_FIELDS:
            object.__setattr__(self, field_name, _normalize(_mapping(getattr(self, field_name), field_name), field_name))
        object.__setattr__(self, "available_tools", _texts(self.available_tools, "available_tools"))
        if not isinstance(self.sandbox_enabled, bool):
            raise EvaluationContractError("variant sandbox_enabled must be boolean")
        if self.sandbox_enabled and "run_python_analysis" not in self.available_tools:
            raise EvaluationContractError("variant sandbox_enabled requires 'run_python_analysis' in available_tools")
        if not self.sandbox_enabled and "run_python_analysis" in self.available_tools:
            raise EvaluationContractError("variant with 'run_python_analysis' in available_tools must set sandbox_enabled=True")
        if not isinstance(self.execution_override, ExecutionOverride):
            raise EvaluationContractError("variant execution_override is invalid")

    def configuration_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "code_version": self.code_version,
            "provider": self.provider,
            "model": self.model,
            "role": self.role,
            "prompt_identity": self.prompt_identity,
            "available_tools": self.available_tools,
            "index_identity": self.index_identity,
            "evidence_citation_version": self.evidence_citation_version,
            "execution_override": self.execution_override.to_dict(),
            **{name: getattr(self, name) for name in _MAPPING_FIELDS},
        }
        if self.sandbox_enabled:
            payload["sandbox_enabled"] = True
        return payload

    @property
    def fingerprint(self) -> str:
        return json.dumps(_normalize(self.configuration_dict()), ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @property
    def identity(self) -> str:
        return f"{self.variant_id}:{self.fingerprint}"

    def to_dict(self) -> dict[str, object]:
        cfg = self.configuration_dict()
        return {
            "variant_id": self.variant_id,
            **{k: dict(v) if isinstance(v, Mapping) else list(v) if isinstance(v, tuple) else v for k, v in cfg.items()},
            "variant_fingerprint": self.fingerprint,
        }

    @classmethod
    def from_dict(cls, value: object) -> ControlledVariant:
        payload = _mapping(value, "controlled_variant")
        override_payload = payload.get("execution_override", {})
        if not isinstance(override_payload, Mapping):
            raise EvaluationContractError("controlled_variant.execution_override must be an object")
        return cls(
            **_pick(
                payload,
                (
                    "variant_id", "role", "code_version", "provider", "model",
                    "prompt_identity", "available_tools", "sandbox_enabled", "index_identity",
                    "evidence_citation_version", *_MAPPING_FIELDS,
                ),
                {
                    "role": "candidate",
                    "prompt_identity": "prompt-unknown",
                    "available_tools": ("search_messages",),
                    "sandbox_enabled": False,
                    "index_identity": "index-unknown",
                    "evidence_citation_version": "evidence-citation-unknown",
                    **{name: {} for name in _MAPPING_FIELDS},
                },
                tuples=("available_tools",),
            ),
            execution_override=ExecutionOverride(
                context_window_limit=override_payload.get("context_window_limit"),
            ),
        )


def _diff_values(baseline: object, candidate: object, path: str, output: dict[str, object]) -> None:
    if isinstance(baseline, Mapping) and isinstance(candidate, Mapping):
        for key in sorted(set(baseline) | set(candidate)):
            next_path = f"{path}.{key}" if path else str(key)
            if key not in baseline:
                output[next_path] = {"baseline": None, "candidate": candidate[key]}
            elif key not in candidate:
                output[next_path] = {"baseline": baseline[key], "candidate": None}
            else:
                _diff_values(baseline[key], candidate[key], next_path, output)
        return
    if baseline != candidate:
        output[path] = {"baseline": baseline, "candidate": candidate}


def variant_diff(baseline: ControlledVariant, candidate: ControlledVariant) -> dict[str, object]:
    if not isinstance(baseline, ControlledVariant) or not isinstance(candidate, ControlledVariant):
        raise EvaluationContractError("variant_diff requires ControlledVariant values")
    if baseline.fingerprint == candidate.fingerprint:
        raise EvaluationContractError("baseline and candidate configurations are identical")
    output: dict[str, object] = {}
    _diff_values(baseline.configuration_dict(), candidate.configuration_dict(), "", output)
    return output
