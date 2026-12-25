"""Small, secret-free model registry shared by normal queries and Eval."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import yaml  # type: ignore[import-untyped]

if TYPE_CHECKING:
    from trivae.config.runtime_control import ModelControlConfig

DEFAULT_MODELS_PATH = Path(__file__).resolve().parents[3] / "config" / "models.yaml"
MODEL_PROVIDERS = frozenset({"deepseek", "chatgpt-plan", "openai-compatible"})
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_MODEL_KEYS = {"provider", "model", "base_url", "auth", "parameters", "capabilities", "selectable"}
_PARAMETER_KEYS = {"reasoning_effort", "max_output_tokens", "completion_max_tokens", "model_context_window_tokens"}
_CAPABILITY_KEYS = {"supported_reasoning_efforts", "default_reasoning_effort", "context_window_tokens"}


class ModelConfigurationError(ValueError):
    """The model registry is missing, malformed, or names unsupported capabilities."""


@dataclass(frozen=True)
class ModelProfile:
    """Resolved non-secret model identity and authentication reference."""

    profile_id: str
    provider: str
    model: str
    base_url: str
    auth_type: str
    auth_env: str | None
    key_id: str | None
    selectable: bool
    reasoning_effort: str | None
    max_output_tokens: int | None
    completion_max_tokens: int | None
    model_context_window_tokens: int | None
    supported_reasoning_efforts: tuple[str, ...] = ()
    default_reasoning_effort: str | None = None
    discovered_context_window_tokens: int | None = None

    def to_safe_dict(self) -> dict[str, object]:
        """Return the selected profile without credentials or private auth state."""

        auth: dict[str, str] = {"type": self.auth_type}
        if self.auth_env is not None:
            auth["env"] = self.auth_env
        result: dict[str, object] = {
            "id": self.profile_id,
            "provider": self.provider,
            "model": self.model,
            "base_url": self.base_url,
            "auth": auth,
        }
        parameters = {
            key: value
            for key, value in {
                "reasoning_effort": self.reasoning_effort,
                "max_output_tokens": self.max_output_tokens,
                "completion_max_tokens": self.completion_max_tokens,
                "model_context_window_tokens": self.model_context_window_tokens,
            }.items()
            if value is not None
        }
        if parameters:
            result["parameters"] = parameters
        return result


@dataclass(frozen=True)
class ModelCatalog:
    """Validated model profiles and their small set of role defaults."""

    profiles: Mapping[str, ModelProfile]
    query_default: str
    agent_default: str
    judge_default: str
    web_default: str
    channels: ModelControlConfig | None
    revision: str
    source_path: Path | None = None

    def select(self, role: str, profile_id: str | None = None) -> ModelProfile:
        """Resolve an explicit profile or the configured default for a known role."""

        if profile_id is None:
            if role == "query":
                profile_id = self.query_default
            elif role == "web":
                profile_id = self.web_default
            elif role == "agent":
                profile_id = self.agent_default
            elif role == "judge":
                profile_id = self.judge_default
            else:
                raise ModelConfigurationError("model role must be query, web, agent, or judge")
        try:
            return self.profiles[profile_id]
        except KeyError as exc:
            raise ModelConfigurationError(f"unknown model profile: {profile_id}") from exc


def default_user_models_path(database_path: Path) -> Path:
    """Derive the runtime user model catalog path beside the canonical database."""

    return database_path.resolve().parent / "models.yaml"


def models_config_path(
    environ: Mapping[str, str] | None = None,
    *,
    database_path: Path | None = None,
    for_write: bool = False,
) -> Path:
    values = os.environ if environ is None else environ
    raw = values.get("TRIVAE_MODELS_CONFIG", "").strip()
    if raw:
        return Path(raw)
    if database_path is not None:
        user_path = default_user_models_path(database_path)
        if for_write or user_path.is_file():
            return user_path
    return DEFAULT_MODELS_PATH


def load_model_catalog(path: Path = DEFAULT_MODELS_PATH) -> ModelCatalog:
    """Load and validate the deliberately small YAML profile format."""

    try:
        content = path.read_bytes()
        raw = yaml.safe_load(content.decode("utf-8"))
    except OSError as exc:
        raise ModelConfigurationError(f"cannot read model configuration: {path}") from exc
    except (UnicodeError, yaml.YAMLError) as exc:
        raise ModelConfigurationError(f"cannot parse model configuration: {path}") from exc
    return parse_catalog(raw, revision=hashlib.sha256(content).hexdigest(), source_path=path.resolve())


def parse_catalog(raw: Any, *, revision: str, source_path: Path | None = None) -> ModelCatalog:
    from trivae.config.runtime_control import ModelControlConfig, RuntimeControlError

    if not isinstance(raw, Mapping) or set(raw) - {"models", "defaults", "evaluation", "channels"}:
        raise ModelConfigurationError("model configuration must contain only models, defaults, channels and evaluation")

    raw_models = raw.get("models")
    if not isinstance(raw_models, Mapping) or not raw_models:
        raise ModelConfigurationError("model configuration must define at least one model")
    profiles = {str(profile_id): _parse_profile(str(profile_id), value) for profile_id, value in raw_models.items()}

    defaults = raw.get("defaults", {})
    evaluation = raw.get("evaluation", {})
    if not isinstance(defaults, Mapping) or set(defaults) - {"query", "web"}:
        raise ModelConfigurationError("defaults may define only query and web")
    if not isinstance(evaluation, Mapping) or set(evaluation) - {"agent", "judge"}:
        raise ModelConfigurationError("evaluation may define only agent and judge")
    query = _profile_reference(defaults.get("query"), "defaults.query", profiles)
    agent = _profile_reference(evaluation.get("agent"), "evaluation.agent", profiles)
    judge = _profile_reference(evaluation.get("judge"), "evaluation.judge", profiles)
    web = _profile_reference(defaults.get("web", query), "defaults.web", profiles)
    channels = None
    if "channels" in raw:
        values = raw["channels"]
        if not isinstance(values, Mapping) or set(values) - set(ModelControlConfig().to_dict()):
            raise ModelConfigurationError("invalid channels")
        try:
            channels = ModelControlConfig.from_dict(values)
        except RuntimeControlError as exc:
            raise ModelConfigurationError(str(exc)) from exc
        for ref in (
            channels.web_model_id,
            channels.onebot_model_id or channels.web_model_id,
            channels.digest_model_id or channels.web_model_id,
        ):
            if not ref or ref not in profiles or not profiles[ref].selectable:
                raise ModelConfigurationError("请选择已启用的模型")
    return ModelCatalog(profiles, query, agent, judge, web, channels, revision, source_path=source_path)


def _parse_profile(profile_id: str, raw: Any) -> ModelProfile:
    if not profile_id or not isinstance(raw, Mapping) or set(raw) - _MODEL_KEYS:
        raise ModelConfigurationError(f"invalid model profile: {profile_id or '<empty>'}")
    provider = _required_string(raw, "provider", profile_id).lower()
    model = _required_string(raw, "model", profile_id)
    if provider not in MODEL_PROVIDERS:
        raise ModelConfigurationError(f"unsupported provider in model profile: {profile_id}")

    selectable = raw.get("selectable", True)
    if not isinstance(selectable, bool):
        raise ModelConfigurationError("selectable must be boolean")
    auth = raw.get("auth")
    if not isinstance(auth, Mapping) or set(auth) - {"type", "env", "key_id"}:
        raise ModelConfigurationError(f"invalid authentication reference in model profile: {profile_id}")
    auth_type = auth.get("type")
    key_id = auth.get("key_id")
    if provider == "chatgpt-plan":
        if auth_type != "chatgpt_oauth" or set(auth) != {"type"}:
            raise ModelConfigurationError(f"chatgpt-plan requires chatgpt_oauth authentication: {profile_id}")
        configured_url = raw.get("base_url")
        if configured_url is not None and configured_url != "https://api.openai.com/v1":
            raise ModelConfigurationError(f"chatgpt-plan must use the official Responses endpoint: {profile_id}")
        base_url = "https://api.openai.com/v1"
        auth_env = None
    else:
        auth_env = auth.get("env")
        env_valid = isinstance(auth_env, str) and _ENV_NAME.fullmatch(auth_env) and "key_id" not in auth
        key_valid = isinstance(key_id, str) and re.fullmatch("[a-f0-9]{32}", key_id) and "env" not in auth
        if auth_type != "api_key" or not (env_valid or key_valid):
            raise ModelConfigurationError(f"API-key provider requires auth.env or auth.key_id: {profile_id}")
        base_url = _required_string(raw, "base_url", profile_id)
        parsed = urlsplit(base_url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.query or parsed.fragment
                or parsed.username is not None or "\\" in base_url or any(c.isspace() for c in base_url)):
            raise ModelConfigurationError(f"invalid base_url in model profile: {profile_id}")

    from trivae.config.model_capabilities import (
        fallback_legacy_reasoning_capabilities,
        is_valid_reasoning_effort,
        normalize_reasoning_efforts,
    )

    raw_capabilities = raw.get("capabilities", {})
    if not isinstance(raw_capabilities, Mapping) or set(raw_capabilities) - _CAPABILITY_KEYS:
        raise ModelConfigurationError(f"unsupported model capabilities in profile: {profile_id}")
    has_reasoning_capabilities = "supported_reasoning_efforts" in raw_capabilities
    raw_supported = raw_capabilities.get("supported_reasoning_efforts")
    if raw_supported is None:
        supported_efforts: tuple[str, ...] = ()
    elif isinstance(raw_supported, list) and all(is_valid_reasoning_effort(item) for item in raw_supported):
        supported_efforts = normalize_reasoning_efforts(raw_supported)
    else:
        raise ModelConfigurationError(f"invalid supported_reasoning_efforts in model profile: {profile_id}")
    raw_default_effort = raw_capabilities.get("default_reasoning_effort")
    if raw_default_effort is None:
        default_effort: str | None = None
    elif is_valid_reasoning_effort(raw_default_effort):
        cleaned_default = raw_default_effort.strip()
        if not supported_efforts or cleaned_default not in supported_efforts:
            raise ModelConfigurationError(f"invalid default_reasoning_effort in model profile: {profile_id}")
        default_effort = cleaned_default
    else:
        raise ModelConfigurationError(f"invalid default_reasoning_effort in model profile: {profile_id}")
    discovered_context_window_tokens = _positive_optional(raw_capabilities, "context_window_tokens", profile_id)
    if not has_reasoning_capabilities:
        supported_efforts, default_effort = fallback_legacy_reasoning_capabilities(provider, model)

    parameters = raw.get("parameters", {})
    if not isinstance(parameters, Mapping) or set(parameters) - _PARAMETER_KEYS:
        raise ModelConfigurationError(f"unsupported model parameters in profile: {profile_id}")
    effort = parameters.get("reasoning_effort")
    if effort is not None:
        if not is_valid_reasoning_effort(effort):
            raise ModelConfigurationError(f"unsupported reasoning_effort in model profile: {profile_id}")
        effort = effort.strip()
        if supported_efforts and effort not in supported_efforts:
            raise ModelConfigurationError(f"unsupported reasoning_effort in model profile: {profile_id}")
    max_output_tokens = _positive_optional(parameters, "max_output_tokens", profile_id)
    completion_max_tokens = _positive_optional(parameters, "completion_max_tokens", profile_id)
    model_context_window_tokens = _positive_optional(parameters, "model_context_window_tokens", profile_id)

    return ModelProfile(
        profile_id=profile_id,
        provider=provider,
        model=model,
        base_url=base_url,
        auth_type=auth_type,
        auth_env=auth_env,
        key_id=key_id,
        selectable=selectable,
        reasoning_effort=effort,
        max_output_tokens=max_output_tokens,
        completion_max_tokens=completion_max_tokens,
        model_context_window_tokens=model_context_window_tokens,
        supported_reasoning_efforts=supported_efforts,
        default_reasoning_effort=default_effort,
        discovered_context_window_tokens=discovered_context_window_tokens,
    )


def _required_string(raw: Mapping[str, Any], name: str, profile_id: str) -> str:
    value = raw.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ModelConfigurationError(f"model profile {profile_id} requires {name}")
    return value.strip()


def _positive_optional(raw: Mapping[str, Any], name: str, profile_id: str) -> int | None:
    value = raw.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ModelConfigurationError(f"{name} in model profile {profile_id} must be a positive integer")
    return value


def _profile_reference(value: Any, field: str, profiles: Mapping[str, ModelProfile]) -> str:
    if not isinstance(value, str) or value not in profiles:
        raise ModelConfigurationError(f"{field} must name a configured model profile")
    return value
