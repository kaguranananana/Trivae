from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Mapping, cast

from trivae.config.limits import (
    DEFAULT_COMPLETION_MAX_TOKENS,
    DEFAULT_MAX_OUTPUT_TOKENS,
    DEFAULT_MAX_TOOL_ROUNDS,
    DEFAULT_MAX_TURNS,
    DEFAULT_PER_CALL_TOOL_RESULT_CAP,
    DEFAULT_PER_CALL_TOOL_RESULT_PERCENT,
    DEFAULT_RUN_TOOL_EVIDENCE_CAP,
    DEFAULT_RUN_TOOL_EVIDENCE_PERCENT,
    ToolResultBudgetMode,
)
from trivae.config.model_capabilities import (
    ReasoningEffort,
    is_valid_reasoning_effort,
)
from trivae.config.models import (
    MODEL_PROVIDERS,
    ModelCatalog,
    ModelConfigurationError,
    load_model_catalog,
    models_config_path,
)

DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
CHATGPT_PLAN_BASE_URL = "https://api.openai.com/v1"
_DEFAULT_PROVIDER = "deepseek"


class SettingsError(ValueError):
    pass


@dataclass(frozen=True)
class ModelSettings:
    api_key: str
    base_url: str
    provider: str
    model_name: str
    max_turns: int
    max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    completion_max_tokens: int = DEFAULT_COMPLETION_MAX_TOKENS
    tool_result_budget_mode: ToolResultBudgetMode = "dynamic"
    model_context_window_tokens: int | None = None
    discovered_context_window_tokens: int | None = None
    per_call_tool_result_percent: int = DEFAULT_PER_CALL_TOOL_RESULT_PERCENT
    per_call_tool_result_cap: int = DEFAULT_PER_CALL_TOOL_RESULT_CAP
    run_tool_evidence_percent: int = DEFAULT_RUN_TOOL_EVIDENCE_PERCENT
    run_tool_evidence_cap: int = DEFAULT_RUN_TOOL_EVIDENCE_CAP
    run_tool_evidence_budget: int | None = None
    chatgpt_reasoning_effort: str | None = None
    reasoning_effort: ReasoningEffort | None = None
    supported_reasoning_efforts: tuple[str, ...] = ()
    model_profile: str | None = None
    auth_mode: str | None = None
    api_key_env: str | None = None

    def __post_init__(self) -> None:
        if self.chatgpt_reasoning_effort is not None:
            if self.provider != "chatgpt-plan" or not is_valid_reasoning_effort(self.chatgpt_reasoning_effort):
                raise SettingsError("unsupported chatgpt reasoning effort for the configured provider/model")
            if self.supported_reasoning_efforts and self.chatgpt_reasoning_effort not in self.supported_reasoning_efforts:
                raise SettingsError("unsupported chatgpt reasoning effort for the configured provider/model")
        if self.reasoning_effort is not None:
            if self.provider == "chatgpt-plan" or not is_valid_reasoning_effort(self.reasoning_effort):
                raise SettingsError("unsupported reasoning effort for the configured provider/model")
            if self.supported_reasoning_efforts and self.reasoning_effort not in self.supported_reasoning_efforts:
                raise SettingsError("unsupported reasoning effort for the configured provider/model")
        if self.provider == "chatgpt-plan":
            if self.api_key:
                raise SettingsError("chatgpt-plan must not contain an API key; use trivae auth login")
            if self.base_url != CHATGPT_PLAN_BASE_URL:
                raise SettingsError(f"chatgpt-plan requires the official base URL {CHATGPT_PLAN_BASE_URL}")

    def __repr__(self) -> str:
        return (
            "ModelSettings("
            "api_key='[REDACTED]', "
            f"base_url={self.base_url!r}, provider={self.provider!r}, "
            f"model_name={self.model_name!r}, max_turns={self.max_turns!r}, "
            f"max_tool_rounds={self.max_tool_rounds!r}, "
            f"max_output_tokens={self.max_output_tokens!r}, "
            f"completion_max_tokens={self.completion_max_tokens!r}, "
            f"chatgpt_reasoning_effort={self.chatgpt_reasoning_effort!r}, "
            f"reasoning_effort={self.reasoning_effort!r}, "
            f"tool_result_budget_mode={self.tool_result_budget_mode!r}, "
            f"model_context_window_tokens={self.model_context_window_tokens!r}, "
            f"per_call_tool_result_percent={self.per_call_tool_result_percent!r}, "
            f"per_call_tool_result_cap={self.per_call_tool_result_cap!r}, "
            f"run_tool_evidence_percent={self.run_tool_evidence_percent!r}, "
            f"run_tool_evidence_cap={self.run_tool_evidence_cap!r}, "
            f"run_tool_evidence_budget={self.run_tool_evidence_budget!r}, "
            f"model_profile={self.model_profile!r}, auth_mode={self.auth_mode!r})"
        )

    def to_safe_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "api_key_configured": bool(self.api_key),
            "base_url": self.base_url,
            "provider": self.provider,
            "model_name": self.model_name,
            "max_turns": self.max_turns,
            "max_tool_rounds": self.max_tool_rounds,
            "max_output_tokens": self.max_output_tokens,
            "completion_max_tokens": self.completion_max_tokens,
            "tool_result_budget_mode": self.tool_result_budget_mode,
            "model_context_window_tokens": self.model_context_window_tokens,
            "per_call_tool_result_percent": self.per_call_tool_result_percent,
            "per_call_tool_result_cap": self.per_call_tool_result_cap,
            "run_tool_evidence_percent": self.run_tool_evidence_percent,
            "run_tool_evidence_cap": self.run_tool_evidence_cap,
            "run_tool_evidence_budget": self.run_tool_evidence_budget,
        }
        if self.provider == "chatgpt-plan":
            result.update(
                auth_mode="chatgpt_oauth",
                protocol="responses",
                server_max_tokens_allowed=False,
                reasoning_effort=self.chatgpt_reasoning_effort,
            )
        elif self.reasoning_effort is not None:
            result["reasoning_effort"] = self.reasoning_effort
        if self.model_profile is not None:
            result["model_profile"] = self.model_profile
            result["auth_mode"] = self.auth_mode
            if self.api_key_env is not None:
                result["api_key_env"] = self.api_key_env
        return result


def load_settings(
    environ: Mapping[str, str] | None = None,
    *,
    model_id: str | None = None,
    role: str = "query",
    config_path: Path | None = None,
    catalog: ModelCatalog | None = None,
) -> ModelSettings:
    values = os.environ if environ is None else environ

    if model_id is None and ("TRIVAE_MODEL_PROVIDER" in values or "TRIVAE_MODEL_NAME" in values):
        return _load_environment_settings(values)
    if model_id is None and environ is not None and role != "web":
        return _load_environment_settings(values)

    configured_path = (
        config_path
        or (catalog.source_path if catalog is not None and catalog.source_path is not None else None)
        or models_config_path(values)
    )
    try:
        catalog = catalog or load_model_catalog(configured_path)
        selected_id = model_id
        if selected_id is None and role in {"query", "web"}:
            selected_id = values.get("TRIVAE_MODEL_ID")
        profile = catalog.select(role, selected_id)
    except ModelConfigurationError as exc:
        raise SettingsError(str(exc)) from exc

    configured_values = dict(values)
    configured_values.update(
        TRIVAE_MODEL_PROVIDER=profile.provider,
        TRIVAE_MODEL_NAME=profile.model,
        TRIVAE_MODEL_BASE_URL=profile.base_url,
    )
    if profile.auth_type == "api_key":
        auth_env = profile.auth_env
        if profile.key_id:
            path = configured_path.resolve().parent / ".trivae-keys" / profile.key_id
            try:
                api_key = path.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError) as exc:
                raise SettingsError("无法读取本机密钥，请重新填写 API Key") from exc
        elif auth_env and auth_env in values:
            api_key = values[auth_env].strip()
        else:
            raise SettingsError(f"model profile {profile.profile_id} requires environment variable {auth_env}")
        if not api_key:
            raise SettingsError(f"{auth_env or 'API key'} must not be empty")
        configured_values["TRIVAE_MODEL_API_KEY"] = api_key
    else:
        configured_values.pop("TRIVAE_MODEL_API_KEY", None)

    parameter_env = {
        "max_output_tokens": "TRIVAE_MAX_OUTPUT_TOKENS",
        "completion_max_tokens": "TRIVAE_COMPLETION_MAX_TOKENS",
        "model_context_window_tokens": "TRIVAE_MODEL_CONTEXT_WINDOW_TOKENS",
    }
    for name, env_name in parameter_env.items():
        value = getattr(profile, name)
        if env_name not in values and value is not None:
            configured_values[env_name] = str(value)
    if profile.provider != "chatgpt-plan":
        configured_values.pop("TRIVAE_CHATGPT_REASONING_EFFORT", None)
        if not profile.supported_reasoning_efforts and profile.reasoning_effort is None:
            configured_values.pop("TRIVAE_REASONING_EFFORT", None)
        if profile.reasoning_effort is not None and not configured_values.get("TRIVAE_REASONING_EFFORT", "").strip():
            configured_values["TRIVAE_REASONING_EFFORT"] = profile.reasoning_effort
    else:
        configured_values.pop("TRIVAE_REASONING_EFFORT", None)
        if profile.reasoning_effort is not None and "TRIVAE_CHATGPT_REASONING_EFFORT" not in values:
            configured_values["TRIVAE_CHATGPT_REASONING_EFFORT"] = profile.reasoning_effort

    settings = _load_environment_settings(
        configured_values,
        supported_reasoning_efforts=profile.supported_reasoning_efforts,
    )
    return replace(
        settings,
        model_profile=profile.profile_id,
        auth_mode=profile.auth_type,
        api_key_env=profile.auth_env,
        discovered_context_window_tokens=profile.discovered_context_window_tokens,
    )


def _load_environment_settings(
    values: Mapping[str, str],
    *,
    supported_reasoning_efforts: tuple[str, ...] = (),
) -> ModelSettings:
    provider = values.get("TRIVAE_MODEL_PROVIDER", _DEFAULT_PROVIDER).strip().lower()
    if provider not in MODEL_PROVIDERS:
        raise SettingsError(f"unsupported model provider: {provider or '<empty>'}")

    api_key = "" if provider == "chatgpt-plan" else _provider_value(
        values, provider, "TRIVAE_MODEL_API_KEY", "DEEPSEEK_API_KEY", label="API key",
    )

    model_name = values.get("TRIVAE_MODEL_NAME", "").strip()
    if not model_name:
        if provider == "chatgpt-plan":
            raise SettingsError("TRIVAE_MODEL_NAME requires a slug from trivae auth models --provider chatgpt")
        raise SettingsError("TRIVAE_MODEL_NAME is required when the model is invoked")

    legacy_only_deepseek = provider == "deepseek" and "TRIVAE_MODEL_API_KEY" not in values
    base_url = CHATGPT_PLAN_BASE_URL if provider == "chatgpt-plan" else _provider_value(
        values,
        provider,
        "TRIVAE_MODEL_BASE_URL",
        "DEEPSEEK_BASE_URL",
        label="base URL",
        default=DEFAULT_DEEPSEEK_BASE_URL if legacy_only_deepseek else None,
    )

    max_turns = _positive_integer(values, "TRIVAE_MAX_TURNS", DEFAULT_MAX_TURNS)
    max_tool_rounds = _positive_integer(values, "TRIVAE_MAX_TOOL_ROUNDS", DEFAULT_MAX_TOOL_ROUNDS)
    max_output_tokens = _positive_integer(values, "TRIVAE_MAX_OUTPUT_TOKENS", DEFAULT_MAX_OUTPUT_TOKENS)
    completion_max_tokens = _positive_integer(
        values,
        "TRIVAE_COMPLETION_MAX_TOKENS",
        DEFAULT_COMPLETION_MAX_TOKENS,
    )
    tool_result_budget_mode = _budget_mode(values)
    model_context_window_tokens = _optional_positive_integer(values, "TRIVAE_MODEL_CONTEXT_WINDOW_TOKENS")
    per_call_tool_result_percent = _bounded_percentage(
        values,
        "TRIVAE_PER_CALL_TOOL_RESULT_PERCENT",
        DEFAULT_PER_CALL_TOOL_RESULT_PERCENT,
    )
    per_call_tool_result_cap = _positive_integer(
        values,
        "TRIVAE_PER_CALL_TOOL_RESULT_CAP",
        DEFAULT_PER_CALL_TOOL_RESULT_CAP,
    )
    run_tool_evidence_percent = _bounded_percentage(
        values,
        "TRIVAE_RUN_TOOL_EVIDENCE_PERCENT",
        DEFAULT_RUN_TOOL_EVIDENCE_PERCENT,
    )
    run_tool_evidence_cap = _positive_integer(
        values,
        "TRIVAE_RUN_TOOL_EVIDENCE_CAP",
        DEFAULT_RUN_TOOL_EVIDENCE_CAP,
    )
    run_tool_evidence_budget = _optional_positive_integer(values, "TRIVAE_RUN_TOOL_EVIDENCE_BUDGET")

    raw_reasoning_effort = values.get("TRIVAE_REASONING_EFFORT")
    reasoning_effort: ReasoningEffort | None = None
    if provider != "chatgpt-plan" and raw_reasoning_effort is not None:
        cleaned_effort = raw_reasoning_effort.strip()
        if cleaned_effort:
            if not is_valid_reasoning_effort(cleaned_effort):
                raise SettingsError("unsupported reasoning effort for the configured provider/model")
            if supported_reasoning_efforts and cleaned_effort not in supported_reasoning_efforts:
                raise SettingsError("unsupported reasoning effort for the configured provider/model")
            reasoning_effort = cleaned_effort
    raw_chatgpt_effort = values.get("TRIVAE_CHATGPT_REASONING_EFFORT")
    chatgpt_effort = raw_chatgpt_effort.strip() if isinstance(raw_chatgpt_effort, str) else None
    if raw_chatgpt_effort is not None and not chatgpt_effort:
        raise SettingsError("unsupported chatgpt reasoning effort for the configured provider/model")
    return ModelSettings(
        api_key=api_key,
        base_url=base_url,
        provider=provider,
        model_name=model_name,
        max_turns=max_turns,
        max_tool_rounds=max_tool_rounds,
        max_output_tokens=max_output_tokens,
        completion_max_tokens=completion_max_tokens,
        tool_result_budget_mode=tool_result_budget_mode,
        model_context_window_tokens=model_context_window_tokens,
        per_call_tool_result_percent=per_call_tool_result_percent,
        per_call_tool_result_cap=per_call_tool_result_cap,
        run_tool_evidence_percent=run_tool_evidence_percent,
        run_tool_evidence_cap=run_tool_evidence_cap,
        run_tool_evidence_budget=run_tool_evidence_budget,
        chatgpt_reasoning_effort=chatgpt_effort,
        reasoning_effort=reasoning_effort,
        supported_reasoning_efforts=supported_reasoning_efforts,
    )


def _provider_value(
    values: Mapping[str, str],
    provider: str,
    new_name: str,
    legacy_name: str,
    *,
    label: str,
    default: str | None = None,
) -> str:
    if new_name in values:
        value = values[new_name].strip()
        if not value:
            raise SettingsError(f"{new_name} must not be empty")
        return value

    if provider == "deepseek" and legacy_name in values:
        value = values[legacy_name].strip()
        if not value:
            raise SettingsError(f"{legacy_name} must not be empty")
        return value

    if default is not None:
        return default
    raise SettingsError(f"{new_name} is required when the {label} is used")


def _positive_integer(values: Mapping[str, str], name: str, default: int) -> int:
    raw = values.get(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise SettingsError(f"{name} must be a positive integer") from exc
    if value <= 0 or raw != str(value):
        raise SettingsError(f"{name} must be a positive integer")
    return value


def _optional_positive_integer(values: Mapping[str, str], name: str) -> int | None:
    if name not in values:
        return None
    raw = values[name].strip()
    if not raw:
        raise SettingsError(f"{name} must not be empty when provided")
    try:
        value = int(raw)
    except ValueError as exc:
        raise SettingsError(f"{name} must be a positive integer") from exc
    if value <= 0 or raw != str(value):
        raise SettingsError(f"{name} must be a positive integer")
    return value


def _budget_mode(values: Mapping[str, str]) -> ToolResultBudgetMode:
    raw = values.get("TRIVAE_TOOL_RESULT_BUDGET_MODE", "dynamic").strip().lower()
    if raw not in {"fixed", "dynamic"}:
        raise SettingsError("TRIVAE_TOOL_RESULT_BUDGET_MODE must be fixed or dynamic")
    return cast(ToolResultBudgetMode, raw)


def _bounded_percentage(values: Mapping[str, str], name: str, default: int) -> int:
    raw = values.get(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise SettingsError(f"{name} must be an integer from 1 to 100") from exc
    if value < 1 or value > 100 or raw != str(value):
        raise SettingsError(f"{name} must be an integer from 1 to 100")
    return value
