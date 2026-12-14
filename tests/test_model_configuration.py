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
    assert profiles["deepseek-flash"]["supported_reasoning_efforts"] == ["low", "high", "max"]
    assert profiles["deepseek-flash"]["default_reasoning_effort"] == "low"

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

        # 3. 单次对话覆盖（Web 内联模型选择器）独立于通道默认配置与 OneBot 通道。
        third = manager.get_runtime(model_profile_id="deepseek-flash", reasoning_effort="max")
        assert third is not second
        assert isinstance(third, OpenAIAgentsRuntimeAdapter)
        assert third._resolved_reasoning_effort() == "max"
        with pytest.raises(SettingsError, match="不在可选目录中"):
            resolve_effective_model_settings(
                store.read_config(),
                channel="web",
                environ=env,
                catalog=catalog,
                model_id_override="gpt-6.3-astra",
            )
        with pytest.raises(SettingsError, match="不支持推理强度"):
            resolve_effective_model_settings(
                store.read_config(),
                channel="web",
                environ=env,
                catalog=catalog,
                model_id_override="deepseek-flash",
                reasoning_effort_override="medium",
            )
    finally:
        store.close()


def test_chatgpt_loopback_bridge_validation_readiness_and_responses(monkeypatch):
    import httpx

    from trivae.auth import ChatGPTAuthError, chatgpt_bridge_url, probe_bridge_status, resolve_chatgpt_runtime_auth
    from trivae.bootstrap.status import ProviderReadiness
    from trivae.query.runtime.chatgpt_responses import ChatGPTResponsesModel

    assert chatgpt_bridge_url({"TRIVAE_CHATGPT_BRIDGE_URL": "http://127.0.0.1:18715/"}) == "http://127.0.0.1:18715"
    assert chatgpt_bridge_url({}) is None
    for bad in (
        "https://127.0.0.1:18715",
        "http://example.com:18715",
        "http://127.0.0.1:18715/v1",
        "http://user@127.0.0.1:18715",
        "http://127.0.0.1:abc",
        "http://127.0.0.1:99999",
        "http://[::1",
        "http://127.0.0.1:18715?",
        "http://127.0.0.1:18715#",
    ):
        with pytest.raises(ChatGPTAuthError):
            chatgpt_bridge_url({"TRIVAE_CHATGPT_BRIDGE_URL": bad})

    # 配置回环桥接后，即使本地存在旧 OAuth 登录态，就绪检查与运行时也一律走桥接、不触碰本地凭证库。
    monkeypatch.setenv("TRIVAE_CHATGPT_BRIDGE_URL", "http://127.0.0.1:18715")
    settings = load_settings({}, model_id="gpt-6.3-astra")
    with (
        patch("trivae.auth.ChatGPTAuthStore.status", return_value={"authenticated": True, "plan_usage_enabled": True}),
        patch("trivae.auth.probe_bridge_status", return_value={"online": True, "authenticated": True, "plan_usage_enabled": True, "error": None}),
    ):
        readiness = ProviderReadiness.from_settings(settings)
        assert readiness.status == "ready"
        auth, bridge = resolve_chatgpt_runtime_auth()
        assert bridge == "http://127.0.0.1:18715"
        assert asyncio.run(auth.access_token()) == ""

    with (
        patch("trivae.auth.ChatGPTAuthStore.status", return_value={"authenticated": True, "plan_usage_enabled": True}),
        patch("trivae.auth.probe_bridge_status", return_value={"online": False, "authenticated": False, "plan_usage_enabled": False, "error": "refused"}),
    ):
        offline = ProviderReadiness.from_settings(settings)
        assert offline.status == "not_configured"
        assert offline.error_code == "CHATGPT_BRIDGE_OFFLINE"

    seen_headers: list[dict[str, str]] = []
    seen_urls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        seen_headers.append(dict(request.headers))
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"models": [{"slug": "gpt-6.3-astra"}]})
        if request.url.path == "/v1/responses":
            body = (
                'data: {"type":"response.completed","sequence_number":1,"response":'
                '{"id":"resp_b1","object":"response","created_at":1000,"status":"completed",'
                '"model":"gpt-6.3-astra","output":[{"id":"msg_1","type":"message","status":"completed",'
                '"role":"assistant","content":[{"type":"output_text","text":"OK","annotations":[]}]}],'
                '"parallel_tool_calls":true,"tool_choice":"auto","tools":[],"usage":'
                '{"input_tokens":5,"output_tokens":2,"total_tokens":7,'
                '"input_tokens_details":{"cached_tokens":0,"cache_write_tokens":0},'
                '"output_tokens_details":{"reasoning_tokens":0}}}}\n\n'
            )
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream", "x-request-id": "req-bridge"})
        return httpx.Response(404)

    async def run_bridge_call() -> None:
        from trivae.auth import BridgedChatGPTAuth

        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        bridged_auth = BridgedChatGPTAuth("http://127.0.0.1:18715", client=client)
        model = ChatGPTResponsesModel(
            model="gpt-6.3-astra",
            auth=bridged_auth,
            client=client,
            reasoning_effort="medium",
            bridge_url="http://127.0.0.1:18715",
        )
        try:
            response, transport = await model.collect_response(
                {"model": "gpt-6.3-astra", "input": [{"role": "user", "content": "hi"}], "store": False, "stream": True}
            )
            assert response.output_text == "OK"
            assert transport["request_id"] == "req-bridge"
        finally:
            await client.aclose()

    asyncio.run(run_bridge_call())
    assert seen_urls == ["http://127.0.0.1:18715/v1/models", "http://127.0.0.1:18715/v1/responses"]
    assert all("authorization" not in {k.lower() for k in hdr} for hdr in seen_headers)
    assert probe_bridge_status("http://127.0.0.1:1")["online"] is False

    # 查询期间桥接断连（无论在目录校验还是 Responses 阶段）统一返回 CHATGPT_BRIDGE_OFFLINE。
    async def run_mid_query_disconnect(fail_on_models: bool) -> str:
        from trivae.auth import BridgedChatGPTAuth
        from trivae.query.runtime.chatgpt_responses import ChatGPTResponsesError

        def disconnect_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/models":
                if fail_on_models:
                    raise httpx.ConnectError("bridge down")
                return httpx.Response(200, json={"models": [{"slug": "gpt-6.3-astra"}]})
            raise httpx.ConnectError("bridge down mid-query")

        client = httpx.AsyncClient(transport=httpx.MockTransport(disconnect_handler))
        bridged_auth = BridgedChatGPTAuth("http://127.0.0.1:18715", client=client)
        model = ChatGPTResponsesModel(
            model="gpt-6.3-astra", auth=bridged_auth, client=client,
            reasoning_effort="medium", bridge_url="http://127.0.0.1:18715",
        )
        try:
            with pytest.raises(ChatGPTResponsesError) as exc_info:
                await model.collect_response({"model": "gpt-6.3-astra", "input": [], "store": False, "stream": True})
            return exc_info.value.code
        finally:
            await client.aclose()

    assert asyncio.run(run_mid_query_disconnect(True)) == "CHATGPT_BRIDGE_OFFLINE"
    assert asyncio.run(run_mid_query_disconnect(False)) == "CHATGPT_BRIDGE_OFFLINE"


def test_macos_chatgpt_bridge_app_pins_account_and_decompresses_gzip_sse():
    import gzip
    import importlib.util

    import httpx

    bridge_path = Path(__file__).resolve().parents[1] / "scripts" / "macos" / "chatgpt_bridge.py"
    spec = importlib.util.spec_from_file_location("chatgpt_bridge_mod", bridge_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    created_managers = 0
    current_token = ["token-account-A"]
    account_a_signed_in = [True]

    class FakeStore:
        def status(self) -> dict[str, object]:
            return {
                "authenticated": True,
                "plan_usage_enabled": True,
                "accounts": [
                    {"account_id": "acct-A", "signed_in": account_a_signed_in[0], "plan_usage_enabled": account_a_signed_in[0]},
                    {"account_id": "acct-B", "signed_in": True, "plan_usage_enabled": True},
                ],
            }

    class FakeManager:
        def __init__(self) -> None:
            nonlocal created_managers
            created_managers += 1
            self.store = FakeStore()
            self.account_id: str | None = None
            self._pinned: str | None = None

        async def list_models(self) -> list[dict[str, object]]:
            if self._pinned is None:
                self._pinned = current_token[0]
                self.account_id = "acct-A"
            return [{"slug": "gpt-6.3-astra"}]

        async def access_token(self) -> str:
            if self._pinned is None:
                self._pinned = current_token[0]
                self.account_id = "acct-A"
            return self._pinned

        def redact(self, msg: str) -> str:
            return msg

        async def aclose(self) -> None:
            pass

    seen_auth: list[str] = []
    sse_plain = b'data: {"type":"response.completed","sequence_number":1}\n\n'
    sse_gzipped = gzip.compress(sse_plain)

    def upstream_handler(req: httpx.Request) -> httpx.Response:
        seen_auth.append(req.headers.get("authorization", ""))
        return httpx.Response(
            200,
            content=sse_gzipped,
            headers={"content-type": "text/event-stream", "content-encoding": "gzip", "x-request-id": "req-gz"},
        )

    real_async_client = httpx.AsyncClient

    async def exercise() -> None:
        with (
            patch.object(mod, "ChatGPTAuthManager", FakeManager),
            patch.object(
                mod.httpx,
                "AsyncClient",
                side_effect=lambda **kw: real_async_client(transport=httpx.MockTransport(upstream_handler), **kw),
            ),
        ):
            app = mod.create_bridge_app()
            async with (
                app.router.lifespan_context(app),
                real_async_client(transport=httpx.ASGITransport(app=app), base_url="http://bridge") as client,
            ):
                models_resp = await client.get("/v1/models")
                assert models_resp.status_code == 200
                health_ok = await client.get("/health")
                assert health_ok.json()["authenticated"] is True
                current_token[0] = "token-account-B"
                account_a_signed_in[0] = False
                # 已绑定账号 A 退出登录，即使账号 B 已选中，/health 仍如实报告绑定账号不可用。
                health_logged_out = await client.get("/health")
                assert health_logged_out.json()["authenticated"] is False
                assert health_logged_out.json()["plan_usage_enabled"] is False
                stream_resp = await client.post("/v1/responses", json={"model": "gpt-6.3-astra"})
                assert stream_resp.status_code == 200
                assert stream_resp.headers.get("x-request-id") == "req-gz"
                assert stream_resp.content == sse_plain

    asyncio.run(exercise())
    assert created_managers == 1
    assert seen_auth == ["Bearer token-account-A"]


def test_macos_chatgpt_bridge_rebuilds_clients_when_system_proxy_changes():
    import importlib.util

    import httpx

    bridge_path = Path(__file__).resolve().parents[1] / "scripts" / "macos" / "chatgpt_bridge.py"
    spec = importlib.util.spec_from_file_location("chatgpt_bridge_proxy_mod", bridge_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    current_proxies: dict[str, str] = {}
    manager_init_accounts: list[str | None] = []
    closed_managers = 0
    created_upstream = 0

    class FakeManager:
        def __init__(self, account_id: str | None = None) -> None:
            manager_init_accounts.append(account_id)
            self.account_id = account_id

        async def list_models(self) -> list[dict[str, object]]:
            if self.account_id is None:
                self.account_id = "acct-A"
            return [{"slug": "gpt-6.3-astra"}]

        async def access_token(self) -> str:
            if self.account_id is None:
                self.account_id = "acct-A"
            return f"token-{self.account_id}"

        def redact(self, msg: str) -> str:
            return msg

        async def aclose(self) -> None:
            nonlocal closed_managers
            closed_managers += 1

    def upstream_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"data: {}\n\n", headers={"content-type": "text/event-stream"})

    real_async_client = httpx.AsyncClient

    def make_upstream_client(**kw):
        nonlocal created_upstream
        created_upstream += 1
        return real_async_client(transport=httpx.MockTransport(upstream_handler), **kw)

    async def exercise() -> None:
        with (
            patch.object(mod.urllib.request, "getproxies", side_effect=lambda: dict(current_proxies)),
            patch.object(mod, "ChatGPTAuthManager", FakeManager),
            patch.object(mod.httpx, "AsyncClient", side_effect=make_upstream_client),
        ):
            app = mod.create_bridge_app()
            async with (
                app.router.lifespan_context(app),
                real_async_client(transport=httpx.ASGITransport(app=app), base_url="http://bridge") as client,
            ):
                # 启动时无代理，第一次请求复用初始实例并绑定 acct-A。
                assert (await client.get("/v1/models")).status_code == 200
                assert created_upstream == 1
                assert manager_init_accounts == [None]

                # 代理未变化时不重建。
                assert (await client.post("/v1/responses", json={"model": "gpt-6.3-astra"})).status_code == 200
                assert created_upstream == 1
                assert manager_init_accounts == [None]

                # 模拟用户后续开启系统代理：下次请求自动重建 client 与 manager，并保留已绑定账号。
                current_proxies["https"] = "http://127.0.0.1:7897"
                assert (await client.post("/v1/responses", json={"model": "gpt-6.3-astra"})).status_code == 200
                assert created_upstream == 2
                assert manager_init_accounts == [None, "acct-A"]
                assert closed_managers == 1

    asyncio.run(exercise())
    assert closed_managers == 2


def test_chat_models_endpoint_and_stream_model_override_validation(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient

    from trivae.bootstrap.application import create_application
    from trivae.interfaces.web.server import create_web_app

    cfg_path = tmp_path / "models.yaml"
    cfg_path.write_text(
        "models:\n"
        "  deepseek-flash:\n"
        "    provider: deepseek\n"
        "    model: deepseek-flash\n"
        "    base_url: https://api.deepseek.com\n"
        "    auth:\n"
        "      type: api_key\n"
        "      env: DEEPSEEK_API_KEY\n"
        "  gpt-6.3-astra:\n"
        "    selectable: true\n"
        "    provider: chatgpt-plan\n"
        "    model: gpt-6.3-astra\n"
        "    parameters:\n"
        "      reasoning_effort: medium\n"
        "    auth:\n"
        "      type: chatgpt_oauth\n"
        "  hidden-model:\n"
        "    selectable: false\n"
        "    provider: deepseek\n"
        "    model: deepseek-flash\n"
        "    base_url: https://api.deepseek.com\n"
        "    auth:\n"
        "      type: api_key\n"
        "      env: DEEPSEEK_API_KEY\n"
        "defaults:\n  web: deepseek-flash\n  query: deepseek-flash\n"
        "evaluation:\n  agent: deepseek-flash\n  judge: deepseek-flash\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TRIVAE_MODELS_CONFIG", str(cfg_path))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-fixture")
    monkeypatch.setenv("TRIVAE_CHATGPT_BRIDGE_URL", "http://127.0.0.1:18715")

    app_core = create_application(tmp_path / "trivae.sqlite3")
    try:
        client = TestClient(create_web_app(app_core))
        with (
            patch("trivae.auth.ChatGPTAuthStore.status", return_value={"authenticated": False, "plan_usage_enabled": False}),
            patch("trivae.auth.probe_bridge_status", return_value={"online": False, "authenticated": False, "plan_usage_enabled": False, "error": "refused"}),
        ):
            res = client.get("/api/models")
            assert res.status_code == 200
            body = res.json()
            assert body["active_profile_id"] == "deepseek-flash"
            assert body["active_reasoning_effort"] == "low"
            by_id = {p["id"]: p for p in body["profiles"]}
            assert "hidden-model" not in by_id
            assert by_id["deepseek-flash"]["ready"] is True
            assert by_id["deepseek-flash"]["supported_reasoning_efforts"] == ["low", "high", "max"]
            assert by_id["gpt-6.3-astra"]["ready"] is False
            assert by_id["gpt-6.3-astra"]["error_code"] == "CHATGPT_BRIDGE_OFFLINE"

            bad_profile = client.post(
                "/api/query/stream",
                json={"query": "hello", "scope": {"mode": "all"}, "model_profile_id": "hidden-model"},
            )
            assert bad_profile.status_code == 422

            bad_effort = client.post(
                "/api/query/stream",
                json={"query": "hello", "scope": {"mode": "all"}, "model_profile_id": "deepseek-flash", "reasoning_effort": "medium"},
            )
            assert bad_effort.status_code == 422

            offline_astra = client.post(
                "/api/query/stream",
                json={"query": "hello", "scope": {"mode": "all"}, "model_profile_id": "gpt-6.3-astra", "reasoning_effort": "medium"},
            )
            assert offline_astra.status_code == 503
            assert offline_astra.json()["detail"]["error_code"] == "CHATGPT_BRIDGE_OFFLINE"

        # 非法桥接 URL 不得导致 GET /api/models 整页 500，DeepSeek 仍应正常返回。
        monkeypatch.setenv("TRIVAE_CHATGPT_BRIDGE_URL", "http://127.0.0.1:badport")
        res_bad_url = client.get("/api/models")
        assert res_bad_url.status_code == 200
        by_id_bad = {p["id"]: p for p in res_bad_url.json()["profiles"]}
        assert by_id_bad["deepseek-flash"]["ready"] is True
        assert by_id_bad["gpt-6.3-astra"]["ready"] is False
        assert by_id_bad["gpt-6.3-astra"]["error_code"] == "BRIDGE_URL_INVALID"

        # 显式保存 api_reasoning_effort=low 必须覆盖环境中的 TRIVAE_REASONING_EFFORT=high。
        from trivae.config.runtime_control import (
            ModelControlConfig,
            RuntimeControlConfig,
            resolve_effective_model_settings,
        )
        resolved_low = resolve_effective_model_settings(
            RuntimeControlConfig(models=ModelControlConfig(web_model_id="deepseek-flash", api_reasoning_effort="low")),
            channel="web",
            environ={"DEEPSEEK_API_KEY": "sk-test-fixture", "TRIVAE_REASONING_EFFORT": "high"},
        )
        assert resolved_low.reasoning_effort == "low"
    finally:
        app_core.close()
