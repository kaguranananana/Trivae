"""从环境变量读取 OpenAI-compatible 模型配置，并保持密钥不进入可观测结果。"""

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
    """模型运行所需配置缺失、非法或不受支持。"""


@dataclass(frozen=True)
class ModelSettings:
    """主模型配置和本地运行预算；OAuth 凭证由独立 Auth Store 持有。"""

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
    answer_calibration_enabled: bool = False
    model_profile: str | None = None
    auth_mode: str | None = None
    api_key_env: str | None = None

    def __post_init__(self) -> None:
        """ChatGPT 订阅模式固定公开端点，直接构造也不能混入 API key。"""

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
        # Runtime 和测试可直接构造 settings，不能只在环境变量入口约束凭证边界。
        if self.provider == "chatgpt-plan":
            # OAuth token 仅能由独立 Auth Store 读取；普通 API key 不参与订阅调用。
            if self.api_key:
                raise SettingsError("chatgpt-plan must not contain an API key; use trivae auth login")
            # 公开 Responses 端点是协议契约，禁止将 OAuth 请求重定向到第三方服务。
            if self.base_url != CHATGPT_PLAN_BASE_URL:
                raise SettingsError(f"chatgpt-plan requires the official base URL {CHATGPT_PLAN_BASE_URL}")

    def __repr__(self) -> str:
        """调试时只显示密钥存在性，绝不显示密钥正文。"""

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
        """返回可用于日志或测试快照的非敏感配置。"""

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
        # 仅为订阅模式补充协议事实，保留旧 Provider 的历史快照形态。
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
    """Load a named model profile, retaining the previous environment contract."""

    values = os.environ if environ is None else environ

    # Existing explicit TRIVAE_MODEL_* settings continue to win for old scripts and shells.
    # A caller that passes a mapping also keeps the strict legacy parser used by library clients.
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
        # A pre-existing DeepSeek key may remain in the environment while the selected model uses OAuth.
        configured_values.pop("TRIVAE_MODEL_API_KEY", None)

    # Environment values override profile parameters; otherwise the profile fills the existing settings fields.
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
            # 未拉取到推理强度且未显式配置的 API 模型忽略环境中的 TRIVAE_REASONING_EFFORT，避免误传不支持参数。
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
    """Parse the established TRIVAE_MODEL_* settings and local execution budgets."""

    # Keep the original environment contract for older commands and integrations.
    provider = values.get("TRIVAE_MODEL_PROVIDER", _DEFAULT_PROVIDER).strip().lower()
    if provider not in MODEL_PROVIDERS:
        raise SettingsError(f"unsupported model provider: {provider or '<empty>'}")

    # 切换订阅 Provider 时忽略已存在的传统 key，避免意外消费 API key 额度。
    api_key = "" if provider == "chatgpt-plan" else _provider_value(
        values, provider, "TRIVAE_MODEL_API_KEY", "DEEPSEEK_API_KEY", label="API key",
    )

    model_name = values.get("TRIVAE_MODEL_NAME", "").strip()
    if not model_name:
        if provider == "chatgpt-plan":
            raise SettingsError("TRIVAE_MODEL_NAME requires a slug from trivae auth models --provider chatgpt")
        raise SettingsError("TRIVAE_MODEL_NAME is required when the model is invoked")

    # 新 generic 配置必须明确 URL；仅 legacy-only DeepSeek 保留历史默认 URL。
    legacy_only_deepseek = provider == "deepseek" and "TRIVAE_MODEL_API_KEY" not in values
    # .env 中保存的 DeepSeek/OpenCode URL 不应污染订阅 Provider 的官方 endpoint。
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
    answer_calibration_enabled = _boolean_flag(values, "TRIVAE_ANSWER_CALIBRATION_ENABLED", default=False)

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
        # Preserve the existing provider default when the environment controls identity.
        chatgpt_reasoning_effort=chatgpt_effort,
        reasoning_effort=reasoning_effort,
        supported_reasoning_efforts=supported_reasoning_efforts,
        answer_calibration_enabled=answer_calibration_enabled,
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
    """按 new-first 规则读取一个 Provider 字段，并显式拒绝空值。"""

    # 变量存在但为空时也必须走新变量的校验，不能悄悄借用旧变量掩盖配置冲突。
    if new_name in values:
        value = values[new_name].strip()
        if not value:
            raise SettingsError(f"{new_name} must not be empty")
        return value

    # legacy 变量只对 DeepSeek 生效，OpenCode Go 不会误用旧凭据或旧端点。
    if provider == "deepseek" and legacy_name in values:
        value = values[legacy_name].strip()
        if not value:
            raise SettingsError(f"{legacy_name} must not be empty")
        return value

    # 只有明确保留的旧 DeepSeek 默认值可以在这里生效。
    if default is not None:
        return default
    raise SettingsError(f"{new_name} is required when the {label} is used")


def _positive_integer(values: Mapping[str, str], name: str, default: int) -> int:
    """读取一个有界执行预算；格式错误必须在 provider 调用前暴露。"""

    # 读取原始文本而不是静默转换，避免例如 `2.0` 被当成合法预算。
    raw = values.get(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise SettingsError(f"{name} must be a positive integer") from exc
    # 保留正数和规范十进制表示，避免不同文本产生相同但不可追踪的配置。
    if value <= 0 or raw != str(value):
        raise SettingsError(f"{name} must be a positive integer")
    return value


def _optional_positive_integer(values: Mapping[str, str], name: str) -> int | None:
    """读取可选的正整数；缺失表示没有显式覆盖。"""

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
    """读取严格的 fixed/dynamic 模式，不接受未知模式的静默降级。"""

    raw = values.get("TRIVAE_TOOL_RESULT_BUDGET_MODE", "dynamic").strip().lower()
    if raw not in {"fixed", "dynamic"}:
        raise SettingsError("TRIVAE_TOOL_RESULT_BUDGET_MODE must be fixed or dynamic")
    return cast(ToolResultBudgetMode, raw)


def _bounded_percentage(values: Mapping[str, str], name: str, default: int) -> int:
    """读取一套 dynamic 预算百分比，确保每个参数的错误名称可定位。"""

    raw = values.get(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise SettingsError(f"{name} must be an integer from 1 to 100") from exc
    if value < 1 or value > 100 or raw != str(value):
        raise SettingsError(f"{name} must be an integer from 1 to 100")
    return value


def _boolean_flag(values: Mapping[str, str], name: str, *, default: bool) -> bool:
    """读取严格的布尔开关，拒绝无法识别的字符串静默降级。"""

    if name not in values:
        return default
    raw = values[name].strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise SettingsError(f"{name} must be a boolean value (true/false)")
