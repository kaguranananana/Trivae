"""Named profiles keep model identity separate from API keys and OAuth state."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from trivae.config.models import ModelConfigurationError, load_model_catalog
from trivae.config.settings import SettingsError, load_settings
from trivae.query.runtime.model_completion import ModelCompletionError, complete_json, completion_record


def test_repository_model_catalog_has_independent_query_agent_and_judge_defaults():
    catalog = load_model_catalog()
    assert catalog.select("query").profile_id == "gpt-6.2-sol"
    assert catalog.select("query").auth_type == "chatgpt_oauth"
    assert catalog.select("query").reasoning_effort == "medium"
    assert catalog.select("agent").profile_id == "gpt-6.2-sol"
    assert catalog.select("agent").auth_type == "chatgpt_oauth"
    assert catalog.select("judge").profile_id == "gpt-plus"
    assert catalog.select("judge").auth_type == "chatgpt_oauth"
    assert catalog.select("judge").reasoning_effort == "medium"


def test_named_api_profile_uses_its_secret_env_and_ignores_legacy_model_identity():
    settings = load_settings(
        {
            "DEEPSEEK_API_KEY": "api-key-fixture",
            "TRIVAE_MODEL_PROVIDER": "chatgpt-plan",
            "TRIVAE_MODEL_NAME": "old-chatgpt-profile",
            "TRIVAE_MODEL_API_KEY": "stale-generic-key",
        },
        model_id="deepseek-flash",
    )
    assert (settings.provider, settings.model_name, settings.base_url) == (
        "deepseek",
        "deepseek-flash",
        "https://api.deepseek.com",
    )
    assert settings.api_key == "api-key-fixture"
    safe = settings.to_safe_dict()
    assert safe["model_profile"] == "deepseek-flash"
    assert safe["auth_mode"] == "api_key"
    assert safe["api_key_env"] == "DEEPSEEK_API_KEY"
    assert "api-key-fixture" not in repr(settings)
    assert "api-key-fixture" not in json.dumps(safe)


def test_named_api_profile_requires_the_declared_secret_environment_variable():
    with pytest.raises(SettingsError, match="DEEPSEEK_API_KEY"):
        load_settings({}, model_id="deepseek-flash")


def test_chatgpt_named_profile_keeps_official_oauth_boundary_and_ignores_api_keys():
    settings = load_settings(
        {"DEEPSEEK_API_KEY": "api-key-fixture", "TRIVAE_MODEL_API_KEY": "legacy-key"},
        model_id="gpt-plus",
    )
    assert settings.provider == "chatgpt-plan"
    assert settings.model_name == "gpt-6.1-sol"
    assert settings.base_url == "https://api.openai.com/v1"
    assert settings.api_key == ""
    assert settings.chatgpt_reasoning_effort == "medium"
    assert settings.to_safe_dict()["auth_mode"] == "chatgpt_oauth"


def test_model_catalog_rejects_provider_auth_mismatch(tmp_path: Path):
    config = tmp_path / "models.yaml"
    config.write_text(
        "models:\n  gpt:\n    provider: chatgpt-plan\n    model: gpt-6.1-sol\n"
        "    auth:\n      type: api_key\n      env: OPENAI_API_KEY\n"
        "defaults:\n  query: gpt\nevaluation:\n  agent: gpt\n  judge: gpt\n",
        encoding="utf-8",
    )
    with pytest.raises(ModelConfigurationError, match="chatgpt_oauth"):
        load_model_catalog(config)


def test_api_key_judge_request_uses_selected_model_parameters_and_no_retries():
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"axes":{}}'), finish_reason="stop")],
        model="deepseek-flash",
        usage=SimpleNamespace(model_dump=lambda **_: {"prompt_tokens": 120, "completion_tokens": 60}),
        _request_id="request-fixture",
    )
    client = AsyncMock()
    client.chat.completions.create.return_value = response
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=False)
    settings = load_settings(
        {"DEEPSEEK_API_KEY": "api-key-fixture", "TRIVAE_MAX_OUTPUT_TOKENS": "16000"},
        model_id="deepseek-flash",
    )
    with patch("trivae.query.runtime.model_completion.AsyncOpenAI", return_value=context) as constructor:
        completion = asyncio.run(
            complete_json(settings, system_prompt="score", user_prompt="payload")
        )
    assert constructor.call_args.kwargs["api_key"] == "api-key-fixture"
    assert constructor.call_args.kwargs["max_retries"] == 0
    request = client.chat.completions.create.call_args.kwargs
    assert request["model"] == "deepseek-flash"
    assert request["messages"] == [
        {"role": "system", "content": "score"},
        {"role": "user", "content": "payload"},
    ]
    assert request["temperature"] == 0
    assert request["max_tokens"] == 16000
    assert request["reasoning_effort"] == "low"
    assert request["response_format"] == {"type": "json_object"}
    assert completion.finish_reason == "stop"
    assert completion.usage == {"prompt_tokens": 120, "completion_tokens": 60}
    assert "api-key-fixture" not in json.dumps(completion_record(completion))


@pytest.mark.parametrize("text", ['{"axes":{}}', " "])
def test_chatgpt_judge_uses_existing_oauth_responses_model_without_api_client(text):
    settings = load_settings({"DEEPSEEK_API_KEY": "api-key-fixture"}, model_id="gpt-plus")
    auth = object()
    model = MagicMock()
    model.request_projection.return_value = {
        "provider": "chatgpt-plan",
        "model": "gpt-6.1-sol",
        "endpoint": "https://api.openai.com/v1/responses",
        "store": False,
        "stream": True,
        "reasoning": {"summary": "auto", "effort": "medium"},
    }
    model._payload.return_value = {"model": "gpt-6.1-sol", "input": []}
    model.collect_response = AsyncMock(
        return_value=(
            SimpleNamespace(
                output_text=text,
                model="gpt-6.1-sol",
                id="response-fixture",
                status="completed",
                usage=SimpleNamespace(
                    input_tokens=100, output_tokens=10, total_tokens=110,
                    input_tokens_details=SimpleNamespace(cached_tokens=80),
                    output_tokens_details=SimpleNamespace(reasoning_tokens=3),
                ) if not text.strip() else None,
            ),
            {"status_code": 200, "request_id": "request-fixture", "stream_completed": True},
        )
    )
    model.close = AsyncMock()
    with (
        patch("trivae.query.runtime.model_completion.ChatGPTAuthManager", return_value=auth),
        patch("trivae.query.runtime.model_completion.ChatGPTResponsesModel", return_value=model) as constructor,
        patch("trivae.query.runtime.model_completion.AsyncOpenAI") as api_client,
    ):
        completion = asyncio.run(
            complete_json(settings, system_prompt="judge prompt", user_prompt="case")
        )
    constructor.assert_called_once_with(model="gpt-6.1-sol", auth=auth, reasoning_effort="medium")
    model._payload.assert_called_once()
    assert model._payload.call_args.args[0] == "judge prompt"
    assert model._payload.call_args.args[1] == [{"role": "user", "content": "case"}]
    model.close.assert_awaited_once()
    api_client.assert_not_called()
    assert completion.content == text
    if not text.strip():
        assert completion.usage["total_tokens"] == 110
        with pytest.raises(ModelCompletionError, match="no JSON content"):
            completion.require_content()
    else:
        assert completion.usage is None
        assert completion.require_content() == text
    assert completion.finish_reason == "completed"
    assert completion.request["endpoint"] == "https://api.openai.com/v1/responses"
    assert completion.request["reasoning"] == {"summary": "auto", "effort": "medium"}
    assert completion.request_id == "request-fixture"


def test_model_catalog_supports_gpt_63_astra_and_configurable_deepseek_reasoning_effort(tmp_path: Path):
    repo_catalog = load_model_catalog()
    astra = repo_catalog.select("query", "gpt-6.3-astra")
    assert (astra.provider, astra.model, astra.auth_type, astra.reasoning_effort, astra.selectable) == (
        "chatgpt-plan",
        "gpt-6.3-astra",
        "chatgpt_oauth",
        "medium",
        False,
    )

    config = tmp_path / "models.yaml"
    config.write_text(
        "models:\n"
        "  ds-high:\n"
        "    provider: deepseek\n"
        "    model: DeepSeek-Flash\n"
        "    base_url: https://api.deepseek.com\n"
        "    parameters:\n"
        "      reasoning_effort: high\n"
        "    auth:\n"
        "      type: api_key\n"
        "      env: DEEPSEEK_API_KEY\n"
        "  office:\n"
        "    provider: openai-compatible\n"
        "    model: local-chat\n"
        "    base_url: http://127.0.0.1:11434/v1\n"
        "    auth:\n"
        "      type: api_key\n"
        "      env: OFFICE_API_KEY\n"
        "defaults:\n  query: ds-high\nevaluation:\n  agent: ds-high\n  judge: ds-high\n",
        encoding="utf-8",
    )
    settings = load_settings({"DEEPSEEK_API_KEY": "api-key-fixture"}, model_id="ds-high", config_path=config)
    assert settings.reasoning_effort == "high"
    assert settings.chatgpt_reasoning_effort is None
    assert settings.to_safe_dict()["reasoning_effort"] == "high"

    overridden = load_settings(
        {"DEEPSEEK_API_KEY": "api-key-fixture", "TRIVAE_REASONING_EFFORT": "low"},
        model_id="ds-high",
        config_path=config,
    )
    assert overridden.reasoning_effort == "low"

    # TRIVAE_REASONING_EFFORT=max 在同进程存在时，不得阻断其他未登记 API 档位的模型或传统 ChatGPT 环境入口。
    office = load_settings(
        {"OFFICE_API_KEY": "api-key-fixture", "TRIVAE_REASONING_EFFORT": "max"},
        model_id="office",
        config_path=config,
    )
    assert office.model_name == "local-chat"
    assert office.reasoning_effort is None

    legacy_chatgpt = load_settings(
        {
            "TRIVAE_MODEL_PROVIDER": "chatgpt-plan",
            "TRIVAE_MODEL_NAME": "gpt-6.2-sol",
            "TRIVAE_REASONING_EFFORT": "max",
        }
    )
    assert legacy_chatgpt.provider == "chatgpt-plan"
    assert legacy_chatgpt.reasoning_effort is None

    bad_config = tmp_path / "bad.yaml"
    bad_config.write_text(config.read_text(encoding="utf-8").replace("reasoning_effort: high", "reasoning_effort: medium"), encoding="utf-8")
    with pytest.raises(ModelConfigurationError, match="reasoning_effort"):
        load_model_catalog(bad_config)

    with pytest.raises(SettingsError, match="reasoning effort"):
        load_settings(
            {"DEEPSEEK_API_KEY": "api-key-fixture", "TRIVAE_REASONING_EFFORT": "medium"},
            model_id="deepseek-flash",
        )


def test_deepseek_configured_reasoning_effort_propagates_to_runtime_and_admin(tmp_path: Path, monkeypatch):
    from trivae.bootstrap.runtime_manager import DynamicRuntimeManager
    from trivae.capabilities.registry import CapabilityRegistry
    from trivae.config.runtime_control import (
        list_model_profiles_status,
        resolve_effective_model_settings,
    )
    from trivae.config.runtime_control_store import RuntimeControlStore
    from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter

    catalog = load_model_catalog()
    profiles = {item["id"]: item for item in list_model_profiles_status(catalog)}
    assert profiles["deepseek-flash"]["supported_reasoning_efforts"] == ["high", "low", "max"]

    store = RuntimeControlStore.for_canonical_database(tmp_path / "trivae.sqlite3")
    try:
        # 1. 混合通道与升级兼容：已有 ChatGPT reasoning_effort=high 不改变 DeepSeek，api_reasoning_effort 不改变 ChatGPT。
        mixed = store.update_config(
            {
                "models": {
                    "web_model_id": "deepseek-flash",
                    "onebot_model_id": "gpt-6.2-sol",
                    "reasoning_effort": "high",
                    "api_reasoning_effort": None,
                }
            }
        )
        env = {"DEEPSEEK_API_KEY": "api-key-fixture"}
        ds_before = resolve_effective_model_settings(mixed, channel="web", environ=env, catalog=catalog)
        gpt_high = resolve_effective_model_settings(mixed, channel="onebot", environ=env, catalog=catalog)
        assert ds_before.reasoning_effort is None
        assert gpt_high.chatgpt_reasoning_effort == "high"

        isolated_api = store.update_config(
            {
                "models": {
                    "web_model_id": "deepseek-flash",
                    "onebot_model_id": "gpt-6.2-sol",
                    "reasoning_effort": None,
                    "api_reasoning_effort": "high",
                }
            }
        )
        ds_high = resolve_effective_model_settings(isolated_api, channel="web", environ=env, catalog=catalog)
        gpt_default = resolve_effective_model_settings(isolated_api, channel="onebot", environ=env, catalog=catalog)
        assert ds_high.reasoning_effort == "high"
        assert ds_high.chatgpt_reasoning_effort is None
        assert gpt_default.chatgpt_reasoning_effort == "medium"

        # 2. 同进程热更新：DynamicRuntimeManager 缓存键必须包含 settings.reasoning_effort。
        monkeypatch.setenv("DEEPSEEK_API_KEY", "api-key-fixture")
        monkeypatch.delenv("TRIVAE_REASONING_EFFORT", raising=False)
        store.update_config({"models": {"web_model_id": "deepseek-flash", "api_reasoning_effort": "low"}})
        manager = DynamicRuntimeManager(capability_registry=CapabilityRegistry(), control_store=store, channel="web")
        first = manager.get_runtime()
        assert isinstance(first, OpenAIAgentsRuntimeAdapter)
        assert first._resolved_reasoning_effort() == "low"

        store.update_config({"models": {"web_model_id": "deepseek-flash", "api_reasoning_effort": "high"}})
        second = manager.get_runtime()
        assert second is not first
        assert isinstance(second, OpenAIAgentsRuntimeAdapter)
        assert second._resolved_reasoning_effort() == "high"
    finally:
        store.close()
