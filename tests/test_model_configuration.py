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
    class _ChunkStream:
        response = SimpleNamespace(status_code=200, headers={"x-request-id": "request-fixture"})

        def __init__(self) -> None:
            self._items = iter([
                SimpleNamespace(
                    id="chatcmpl-judge",
                    model="deepseek-flash",
                    choices=[SimpleNamespace(delta=SimpleNamespace(content='{"axes":'), finish_reason=None)],
                ),
                SimpleNamespace(
                    id="chatcmpl-judge",
                    model="deepseek-flash",
                    choices=[SimpleNamespace(delta=SimpleNamespace(content='{}' + "}"), finish_reason="stop")],
                    usage=SimpleNamespace(model_dump=lambda **_: {"prompt_tokens": 120, "completion_tokens": 60}),
                ),
            ])

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._items)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    client = AsyncMock()
    client.base_url = "https://api.deepseek.com"
    client.chat.completions.create.return_value = _ChunkStream()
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
    assert request["stream"] is True
    assert request["messages"] == [
        {"role": "system", "content": "score"},
        {"role": "user", "content": "payload"},
    ]
    assert request["temperature"] == 0
    assert request["max_tokens"] == 16000
    assert "reasoning_effort" not in request
    assert request["response_format"] == {"type": "json_object"}
    assert completion.content == '{"axes":{}}'
    assert completion.finish_reason == "stop"
    assert completion.request_id == "request-fixture"
    assert completion.response_id == "chatcmpl-judge"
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
    constructor.assert_called_once_with(
        model="gpt-6.1-sol",
        auth=auth,
        reasoning_effort="medium",
        supported_reasoning_efforts=("low", "medium", "high", "xhigh", "max", "ultra"),
    )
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
        "    capabilities:\n"
        "      supported_reasoning_efforts:\n"
        "        - low\n"
        "        - high\n"
        "        - max\n"
        "      default_reasoning_effort: high\n"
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
    assert profiles["deepseek-flash"]["default_reasoning_effort"] == "high"

    store = RuntimeControlStore.for_canonical_database(tmp_path / "trivae.sqlite3")
    try:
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
            return httpx.Response(200, json={"models": [{"slug": "gpt-6.3-astra"}], "account_id": "acct-bridge-pinned"})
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
    assert {k.lower(): v for k, v in seen_headers[1].items()}.get("x-trivae-account-id") == "acct-bridge-pinned"
    assert probe_bridge_status("http://127.0.0.1:1")["online"] is False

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
                assert (await client.get("/v1/models")).status_code == 200
                assert created_upstream == 1
                assert manager_init_accounts == [None]

                assert (await client.post("/v1/responses", json={"model": "gpt-6.3-astra"})).status_code == 200
                assert created_upstream == 1
                assert manager_init_accounts == [None]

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
        "    capabilities:\n"
        "      supported_reasoning_efforts:\n"
        "        - low\n"
        "        - high\n"
        "        - max\n"
        "      default_reasoning_effort: high\n"
        "    auth:\n"
        "      type: api_key\n"
        "      env: DEEPSEEK_API_KEY\n"
        "  gpt-6.3-astra:\n"
        "    selectable: true\n"
        "    provider: chatgpt-plan\n"
        "    model: gpt-6.3-astra\n"
        "    capabilities:\n"
        "      supported_reasoning_efforts:\n"
        "        - low\n"
        "        - medium\n"
        "        - high\n"
        "        - xhigh\n"
        "        - max\n"
        "        - ultra\n"
        "        - persistent\n"
        "      default_reasoning_effort: low\n"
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
            assert body["active_reasoning_effort"] is None
            by_id = {p["id"]: p for p in body["profiles"]}
            assert "hidden-model" not in by_id
            assert by_id["deepseek-flash"]["ready"] is True
            assert by_id["deepseek-flash"]["supported_reasoning_efforts"] == ["low", "high", "max"]
            assert by_id["deepseek-flash"]["default_reasoning_effort"] == "high"
            assert by_id["gpt-6.3-astra"]["supported_reasoning_efforts"] == [
                "low", "medium", "high", "xhigh", "max", "ultra", "persistent",
            ]
            assert by_id["gpt-6.3-astra"]["default_reasoning_effort"] == "low"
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
                json={"query": "hello", "scope": {"mode": "all"}, "model_profile_id": "gpt-6.3-astra", "reasoning_effort": "persistent"},
            )
            assert offline_astra.status_code == 503
            assert offline_astra.json()["detail"]["error_code"] == "CHATGPT_BRIDGE_OFFLINE"

        monkeypatch.setenv("TRIVAE_CHATGPT_BRIDGE_URL", "http://127.0.0.1:badport")
        res_bad_url = client.get("/api/models")
        assert res_bad_url.status_code == 200
        by_id_bad = {p["id"]: p for p in res_bad_url.json()["profiles"]}
        assert by_id_bad["deepseek-flash"]["ready"] is True
        assert by_id_bad["gpt-6.3-astra"]["ready"] is False
        assert by_id_bad["gpt-6.3-astra"]["error_code"] == "BRIDGE_URL_INVALID"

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

        legacy_path = tmp_path / "legacy-models.yaml"
        legacy_path.write_text(
            "models:\n"
            "  deepseek-flash:\n"
            "    provider: deepseek\n"
            "    model: deepseek-flash\n"
            "    base_url: https://api.deepseek.com\n"
            "    auth:\n"
            "      type: api_key\n"
            "      env: DEEPSEEK_API_KEY\n"
            "  deepseek-alt:\n"
            "    provider: deepseek\n"
            "    model: deepseek-v4-pro\n"
            "    base_url: https://api.deepseek.com\n"
            "    capabilities:\n"
            "      supported_reasoning_efforts: [low, high]\n"
            "      default_reasoning_effort: low\n"
            "    auth:\n"
            "      type: api_key\n"
            "      env: DEEPSEEK_API_KEY\n"
            "channels:\n"
            "  web_model_id: deepseek-flash\n"
            "  api_reasoning_effort: high\n"
            "defaults:\n  web: deepseek-flash\n  query: deepseek-flash\n"
            "evaluation:\n  agent: deepseek-flash\n  judge: deepseek-flash\n",
            encoding="utf-8",
        )
        legacy_catalog = load_model_catalog(legacy_path)
        legacy_resolved = resolve_effective_model_settings(
            RuntimeControlConfig(),
            channel="web",
            catalog=legacy_catalog,
            environ={"DEEPSEEK_API_KEY": "sk-test-fixture"},
        )
        assert legacy_resolved.reasoning_effort == "high"
        legacy_env = load_settings(
            {"DEEPSEEK_API_KEY": "sk-test-fixture", "TRIVAE_REASONING_EFFORT": "low"},
            model_id="deepseek-flash",
            catalog=legacy_catalog,
        )
        assert legacy_env.reasoning_effort == "low"

        monkeypatch.setenv("TRIVAE_MODELS_CONFIG", str(legacy_path))
        models_body = client.get("/api/models").json()
        proj_by_id = {p["id"]: p for p in models_body["profiles"]}
        assert proj_by_id["deepseek-alt"]["default_reasoning_effort"] == "low"
        assert proj_by_id["deepseek-alt"]["effective_reasoning_effort"] == "high"
    finally:
        app_core.close()


def test_admin_digest_model_config_and_resolution(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient

    from trivae.bootstrap.application import create_application
    from trivae.bootstrap.digest import _resolve_digest_settings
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
        "  office-fast:\n"
        "    provider: openai-compatible\n"
        "    model: office-fast-v1\n"
        "    base_url: https://office.example.com/v1\n"
        "    auth:\n"
        "      type: api_key\n"
        "      env: OFFICE_API_KEY\n"
        "  hidden-only:\n"
        "    selectable: false\n"
        "    provider: deepseek\n"
        "    model: deepseek-flash\n"
        "    base_url: https://api.deepseek.com\n"
        "    auth:\n"
        "      type: api_key\n"
        "      env: DEEPSEEK_API_KEY\n"
        "defaults:\n  web: deepseek-flash\n  query: hidden-only\n"
        "evaluation:\n  agent: hidden-only\n  judge: hidden-only\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TRIVAE_MODELS_CONFIG", str(cfg_path))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-fixture")
    monkeypatch.setenv("OFFICE_API_KEY", "sk-office-fixture")
    monkeypatch.delenv("TRIVAE_MODEL_ID", raising=False)
    monkeypatch.delenv("TRIVAE_MODEL_PROVIDER", raising=False)
    monkeypatch.delenv("TRIVAE_MODEL_NAME", raising=False)

    app_core = create_application(tmp_path / "trivae.sqlite3")
    try:
        client = TestClient(create_web_app(app_core))
        initial = client.get("/api/admin/config")
        assert initial.status_code == 200
        body = initial.json()
        assert body["effective_models"]["digest"]["profile_id"] == "deepseek-flash"
        revision = body["catalog_revision"]

        rejected = client.patch(
            "/api/admin/config",
            json={
                "revision": revision,
                "models": {"web_model_id": "deepseek-flash", "digest_model_id": "hidden-only"},
            },
        )
        assert rejected.status_code == 400

        saved = client.patch(
            "/api/admin/config",
            json={
                "revision": revision,
                "models": {
                    "web_model_id": "deepseek-flash",
                    "onebot_model_id": None,
                    "digest_model_id": "office-fast",
                },
            },
        )
        assert saved.status_code == 200
        saved_body = saved.json()
        assert saved_body["config"]["models"]["digest_model_id"] == "office-fast"
        assert saved_body["effective_models"]["web"]["profile_id"] == "deepseek-flash"
        assert saved_body["effective_models"]["digest"]["profile_id"] == "office-fast"

        resolved_from_ui = _resolve_digest_settings(None)
        assert resolved_from_ui.model_profile == "office-fast"
        assert resolved_from_ui.model_name == "office-fast-v1"
        resolved_override = _resolve_digest_settings(None, model_id="deepseek-flash")
        assert resolved_override.model_profile == "deepseek-flash"

        follow = client.patch(
            "/api/admin/config",
            json={
                "revision": saved_body["catalog_revision"],
                "models": {"web_model_id": "office-fast", "digest_model_id": None},
            },
        )
        assert follow.status_code == 200
        assert follow.json()["effective_models"]["digest"]["profile_id"] == "office-fast"
        assert _resolve_digest_settings(None).model_profile == "office-fast"
        assert "digest_model_id" not in cfg_path.read_text(encoding="utf-8")
    finally:
        app_core.close()


def test_macos_chatgpt_bridge_account_switch_login_and_logout():
    import importlib.util

    import httpx

    from trivae.auth import ChatGPTAuthError

    bridge_path = Path(__file__).resolve().parents[1] / "scripts" / "macos" / "chatgpt_bridge.py"
    spec = importlib.util.spec_from_file_location("chatgpt_bridge_accounts_mod", bridge_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    accounts_state: dict[str, dict[str, object]] = {
        "acct-A": {
            "account_id": "acct-A",
            "email": "alpha@example.com",
            "label": "alpha@example.com (acct-A)",
            "signed_in": True,
            "plan_usage_enabled": True,
            "expires_at": 2000000000.0,
        },
        "acct-B": {
            "account_id": "acct-B",
            "email": "beta@example.com",
            "label": "beta@example.com (acct-B)",
            "signed_in": True,
            "plan_usage_enabled": True,
            "expires_at": 2000000000.0,
        },
    }
    selected_holder = ["acct-A"]
    persisted_gen = [1]
    login_gate: list[asyncio.Event] = []

    class FakeStore:
        def status(self) -> dict[str, object]:
            cur = accounts_state.get(selected_holder[0])
            return {
                "selected_account": selected_holder[0],
                "auth_generation": persisted_gen[0],
                "accounts": [dict(item) for item in accounts_state.values()],
                "authenticated": bool(cur and cur["signed_in"]),
                "plan_usage_enabled": bool(cur and cur["plan_usage_enabled"]),
            }

        def select_account(self, account_id: str) -> None:
            if account_id not in accounts_state:
                raise ChatGPTAuthError("AUTH_REQUIRED", "unknown account")
            selected_holder[0] = account_id
            persisted_gen[0] += 1

        async def async_select_account(self, account_id: str) -> None:
            self.select_account(account_id)

    class FakeManager:
        def __init__(self, account_id: str | None = None) -> None:
            self.store = FakeStore()
            self.account_id = account_id

        async def access_token(self) -> str:
            if self.account_id is None:
                self.account_id = selected_holder[0]
            return f"token-{self.account_id}"

        async def list_models(self) -> list[dict[str, object]]:
            if self.account_id is None:
                self.account_id = selected_holder[0]
            return [{"slug": "gpt-6.3-astra"}]

        async def login(self, *, new_account: bool = False, timeout_seconds: float = 300) -> dict[str, object]:
            del timeout_seconds
            gate = asyncio.Event()
            login_gate.append(gate)
            await gate.wait()
            new_id = "acct-C" if new_account else (self.account_id or selected_holder[0])
            accounts_state[new_id] = {
                "account_id": new_id,
                "email": "gamma@example.com" if new_account else "alpha@example.com",
                "label": f"{new_id}",
                "signed_in": True,
                "plan_usage_enabled": True,
                "expires_at": 2000000000.0,
            }
            selected_holder[0] = new_id
            persisted_gen[0] += 1
            self.account_id = new_id
            return accounts_state[new_id]

        async def logout(self) -> None:
            target = self.account_id or selected_holder[0]
            accounts_state[target]["signed_in"] = False
            accounts_state[target]["plan_usage_enabled"] = False
            persisted_gen[0] += 1
            if target == "acct-B":
                raise ChatGPTAuthError("AUTH_REVOCATION", "Local tokens cleared; remote revocation unconfirmed.")

        def redact(self, msg: str) -> str:
            return msg

        async def aclose(self) -> None:
            pass

    seen_auth: list[str] = []

    def upstream_handler(req: httpx.Request) -> httpx.Response:
        seen_auth.append(req.headers.get("authorization", ""))
        return httpx.Response(200, content=b"data: {}\n\n", headers={"content-type": "text/event-stream"})

    real_async_client = httpx.AsyncClient

    async def exercise() -> None:
        with (
            patch.object(mod, "ChatGPTAuthManager", FakeManager),
            patch.object(mod, "ChatGPTAuthStore", FakeStore),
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
                assert models_resp.json()["account_id"] == "acct-A"
                assert (
                    await client.post("/v1/responses", json={"model": "gpt-6.3-astra"}, headers={"X-Trivae-Account-Id": "acct-A"})
                ).status_code == 200
                assert seen_auth == ["Bearer token-acct-A"]
                health0 = (await client.get("/health")).json()
                gen0 = health0["auth_generation"]
                assert gen0 == 1
                assert health0["active_account"] == "acct-A"

                bad_logout = await client.post("/auth/logout", content=b"{bad", headers={"content-type": "application/json"})
                assert bad_logout.status_code == 400
                assert accounts_state["acct-A"]["signed_in"] is True
                bad_login = await client.post("/auth/login", content=b"{bad", headers={"content-type": "application/json"})
                assert bad_login.status_code == 400
                assert (await client.get("/auth/status")).json()["login_in_progress"] is False

                sw = await client.post("/auth/select", json={"account_id": "acct-B"})
                assert sw.status_code == 200
                assert sw.json()["active_account"] == "acct-B"
                assert sw.json()["auth_generation"] > gen0
                assert (
                    await client.post("/v1/responses", json={"model": "gpt-6.3-astra"}, headers={"X-Trivae-Account-Id": "acct-A"})
                ).status_code == 200
                assert (await client.post("/v1/responses", json={"model": "gpt-6.3-astra"})).status_code == 200
                assert seen_auth == ["Bearer token-acct-A", "Bearer token-acct-A", "Bearer token-acct-B"]

                login_start = await client.post("/auth/login", json={"new_account": True})
                assert login_start.status_code == 202
                assert login_start.json()["login_in_progress"] is True
                await asyncio.sleep(0)
                assert (await client.post("/auth/select", json={"account_id": "acct-A"})).status_code == 409
                assert (await client.post("/auth/login", json={"new_account": True})).status_code == 409

                login_gate[-1].set()
                for _ in range(20):
                    st = (await client.get("/auth/status")).json()
                    if not st["login_in_progress"]:
                        break
                    await asyncio.sleep(0.01)
                assert st["login_in_progress"] is False
                assert st["active_account"] == "acct-C"
                assert (await client.post("/v1/responses", json={"model": "gpt-6.3-astra"})).status_code == 200
                assert seen_auth[-1] == "Bearer token-acct-C"

                out = await client.post("/auth/logout", json={"account_id": "acct-B"})
                assert out.status_code == 200
                assert "warning" in out.json()
                acct_b = next(a for a in out.json()["accounts"] if a["account_id"] == "acct-B")
                assert acct_b["signed_in"] is False

            restarted_app = mod.create_bridge_app()
            async with (
                restarted_app.router.lifespan_context(restarted_app),
                real_async_client(transport=httpx.ASGITransport(app=restarted_app), base_url="http://bridge") as client2,
            ):
                restarted_health = (await client2.get("/health")).json()
                assert restarted_health["auth_generation"] == persisted_gen[0]
                assert restarted_health["auth_generation"] > gen0
                assert restarted_health["active_account"] == "acct-C"

    asyncio.run(exercise())


def test_admin_chatgpt_account_routes_bridge_local_and_runtime_invalidation(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient

    from trivae.auth import ChatGPTAuthError
    from trivae.bootstrap.application import create_application
    from trivae.interfaces.web.server import create_web_app

    app_core = create_application(tmp_path / "trivae.sqlite3")
    try:
        secured = TestClient(create_web_app(app_core, admin_password="secret-password"))
        assert secured.get("/api/admin/chatgpt/accounts").status_code == 401
        assert secured.post("/api/admin/chatgpt/accounts/select", json={"account_id": "acct-A"}).status_code == 401

        client = TestClient(create_web_app(app_core))

        monkeypatch.setenv("TRIVAE_CHATGPT_BRIDGE_URL", "http://127.0.0.1:18715")
        with patch(
            "trivae.interfaces.web.admin_chatgpt.bridge_auth_status",
            new=AsyncMock(side_effect=ChatGPTAuthError("CHATGPT_BRIDGE_OFFLINE", "bridge offline")),
        ):
            offline_res = client.get("/api/admin/chatgpt/accounts")
            assert offline_res.status_code == 200
            assert offline_res.json()["mode"] == "bridge"
            assert offline_res.json()["bridge_online"] is False

        closed_runtimes: list[str] = []

        class StubRuntime:
            def __init__(self, tag: str) -> None:
                self.tag = tag

            async def aclose(self) -> None:
                closed_runtimes.append(self.tag)

        app_core._runtime_manager._cache[("chatgpt-plan", "gpt-6.3-astra")] = (StubRuntime("gpt"), object())  # type: ignore[assignment]
        app_core._runtime_manager._cache[("deepseek", "deepseek-flash")] = (StubRuntime("ds"), object())  # type: ignore[assignment]

        bridge_payload = {
            "authenticated": True,
            "plan_usage_enabled": True,
            "selected_account": "acct-B",
            "active_account": "acct-B",
            "auth_generation": 2,
            "accounts": [
                {"account_id": "acct-A", "email": "a@example.com", "label": "a", "signed_in": True, "plan_usage_enabled": True, "expires_at": 2e9},
                {"account_id": "acct-B", "email": "b@example.com", "label": "b", "signed_in": True, "plan_usage_enabled": True, "expires_at": 2e9},
            ],
            "login_in_progress": False,
            "last_login_error": None,
            "last_login_account_id": None,
        }
        with patch(
            "trivae.interfaces.web.admin_chatgpt.bridge_select_account",
            new=AsyncMock(return_value=bridge_payload),
        ):
            selected = client.post("/api/admin/chatgpt/accounts/select", json={"account_id": "acct-B"})
            assert selected.status_code == 200
            assert selected.json()["active_account"] == "acct-B"
        assert closed_runtimes == ["gpt"]
        assert ("chatgpt-plan", "gpt-6.3-astra") not in app_core._runtime_manager._cache
        assert ("deepseek", "deepseek-flash") in app_core._runtime_manager._cache

        app_core._runtime_manager._cache[("chatgpt-plan", "gpt-6.3-astra")] = (StubRuntime("gpt-reauth"), object())  # type: ignore[assignment]
        with patch(
            "trivae.interfaces.web.admin_chatgpt.bridge_auth_status",
            new=AsyncMock(return_value={**bridge_payload, "auth_generation": 3}),
        ):
            polled = client.get("/api/admin/chatgpt/accounts")
            assert polled.status_code == 200
        assert closed_runtimes == ["gpt", "gpt-reauth"]

        monkeypatch.delenv("TRIVAE_CHATGPT_BRIDGE_URL", raising=False)
        local_store_state = {"selected": "acct-1", "gen": 0}

        class FakeLocalStore:
            def status(self) -> dict[str, object]:
                return {
                    "selected_account": local_store_state["selected"],
                    "auth_generation": local_store_state["gen"],
                    "authenticated": True,
                    "plan_usage_enabled": True,
                    "accounts": [
                        {"account_id": "acct-1", "email": "one@example.com", "label": "one", "signed_in": True, "plan_usage_enabled": True, "expires_at": 2e9},
                        {"account_id": "acct-2", "email": "two@example.com", "label": "two", "signed_in": True, "plan_usage_enabled": True, "expires_at": 2e9},
                    ],
                }

            async def async_select_account(self, account_id: str) -> None:
                local_store_state["selected"] = account_id
                local_store_state["gen"] = int(local_store_state["gen"]) + 1

        with patch("trivae.interfaces.web.admin_chatgpt.ChatGPTAuthStore", FakeLocalStore):
            local_get = client.get("/api/admin/chatgpt/accounts")
            assert local_get.status_code == 200
            assert local_get.json()["mode"] == "local"
            assert local_get.json()["active_account"] == "acct-1"

            local_sel = client.post("/api/admin/chatgpt/accounts/select", json={"account_id": "acct-2"})
            assert local_sel.status_code == 200
            assert local_sel.json()["active_account"] == "acct-2"
    finally:
        app_core.close()


def test_async_select_account_no_deadlock_and_runtime_lease_defers_close(tmp_path: Path, monkeypatch):
    from trivae.auth import ChatGPTAuthStore
    from trivae.bootstrap.runtime_manager import DynamicRuntimeManager
    from trivae.capabilities.registry import CapabilityRegistry
    from trivae.config.runtime_control_store import RuntimeControlStore

    store = ChatGPTAuthStore(tmp_path / "chatgpt-store")
    store._prepare()
    store._write(
        {
            "ext_agent_host_id": "urn:uuid:test-host",
            "selected_account": "acct-A",
            "auth_generation": 1,
            "accounts": {
                "acct-A": {
                    "client_id": "acct-A", "subject": "sub-a", "email": "a@example.com",
                    "issuer": "https://auth.openai.com", "access_token": "tok-a", "refresh_token": "ref-a",
                    "id_token": "id-a", "scopes": ["openid", "resource.invoke", "chatgpt.tokens.use.direct"],
                    "expires_at": 2e9, "token_type": "Bearer",
                },
                "acct-B": {
                    "client_id": "acct-B", "subject": "sub-b", "email": "b@example.com",
                    "issuer": "https://auth.openai.com", "access_token": "tok-b", "refresh_token": "ref-b",
                    "id_token": "id-b", "scopes": ["openid", "resource.invoke", "chatgpt.tokens.use.direct"],
                    "expires_at": 2e9, "token_type": "Bearer",
                },
            },
            "pending_registrations": [],
        }
    )

    async def exercise_lock() -> None:
        lock_acquired = asyncio.Event()
        release_lock = asyncio.Event()

        async def hold_refresh_lock() -> None:
            async with store.async_locked():
                lock_acquired.set()
                await release_lock.wait()

        holder = asyncio.create_task(hold_refresh_lock())
        await lock_acquired.wait()
        switcher = asyncio.create_task(store.async_select_account("acct-B"))
        await asyncio.sleep(0.08)
        assert not switcher.done()
        release_lock.set()
        await asyncio.wait_for(asyncio.gather(holder, switcher), timeout=2.0)

    asyncio.run(exercise_lock())
    st = store.status()
    assert st["selected_account"] == "acct-B"
    assert st["auth_generation"] == 2

    monkeypatch.setenv("TRIVAE_CHATGPT_BRIDGE_URL", "http://127.0.0.1:18715")
    control_store = RuntimeControlStore.for_canonical_database(tmp_path / "trivae.sqlite3")
    control_store.update_config({"models": {"web_model_id": "gpt-6.2-sol"}}, validate_models=False)
    closed_tags: list[str] = []
    created_tags: list[str] = []

    class TrackedRuntime:
        def __init__(self, *, capability_registry: object, settings: object) -> None:
            del capability_registry, settings
            self.tag = f"rt-{len(created_tags) + 1}"
            created_tags.append(self.tag)
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True
            closed_tags.append(self.tag)

    current_gen = [1]

    async def exercise_lease() -> None:
        manager = DynamicRuntimeManager(
            capability_registry=CapabilityRegistry(),
            control_store=control_store,
            channel="web",
        )
        try:
            with (
                patch("trivae.bootstrap.runtime_manager.chatgpt_auth_epoch", side_effect=lambda: ("bridge", "http://127.0.0.1:18715", current_gen[0])),
                patch("trivae.query.runtime.openai_adapter.OpenAIAgentsRuntimeAdapter", TrackedRuntime),
            ):
                async with manager.lease_runtime_and_orchestrator() as (rt1, _):
                    assert rt1.tag == "rt-1"
                    current_gen[0] = 2
                    await manager.invalidate_chatgpt()
                    assert rt1.closed is False
                    assert closed_tags == []

                    async with manager.lease_runtime_and_orchestrator() as (rt2, _):
                        assert rt2.tag == "rt-2"
                        assert rt1.closed is False

                assert closed_tags == ["rt-1"]

                current_gen[0] = 3
                async with manager.lease_runtime_and_orchestrator() as (rt3, _):
                    assert rt3.tag == "rt-3"
                assert closed_tags == ["rt-1", "rt-2"]
        finally:
            await manager.aclose()
            control_store.close()

    asyncio.run(exercise_lease())
    assert closed_tags == ["rt-1", "rt-2", "rt-3"]


def test_legacy_channels_answer_calibration_enabled_loads_and_cleans_on_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import yaml

    from trivae.config.runtime_control import RuntimeControlConfig, resolve_effective_model_settings
    from trivae.interfaces.web.admin_models import save_models

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-fixture")

    db_path = tmp_path / "trivae.sqlite3"
    models_path = tmp_path / "models.yaml"
    base_doc = {
        "models": {
            "deepseek-flash": {
                "provider": "deepseek",
                "model": "deepseek-flash",
                "base_url": "https://api.deepseek.com",
                "auth": {"type": "api_key", "env": "DEEPSEEK_API_KEY"},
            }
        },
        "defaults": {"query": "deepseek-flash", "web": "deepseek-flash"},
        "evaluation": {"agent": "deepseek-flash", "judge": "deepseek-flash"},
        "channels": {
            "web_model_id": "deepseek-flash",
            "onebot_model_id": None,
            "max_tool_rounds": 6,
            "reasoning_effort": None,
            "answer_calibration_enabled": False,
        },
    }
    models_path.write_text(yaml.safe_dump(base_doc, sort_keys=False), encoding="utf-8")

    catalog = load_model_catalog(models_path)
    assert catalog.channels is not None
    assert catalog.channels.web_model_id == "deepseek-flash"

    settings = resolve_effective_model_settings(
        RuntimeControlConfig(),
        channel="web",
        environ={"DEEPSEEK_API_KEY": "sk-fixture"},
        database_path=db_path,
    )
    assert settings.model_name == "deepseek-flash"

    bad_doc = {**base_doc, "channels": {**base_doc["channels"], "unexpected_key": 1}}
    bad_path = tmp_path / "bad_models.yaml"
    bad_path.write_text(yaml.safe_dump(bad_doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(ModelConfigurationError, match="invalid channels"):
        load_model_catalog(bad_path)

    save_models(
        RuntimeControlConfig(),
        {
            "revision": catalog.revision,
            "models": {
                "web_model_id": "deepseek-flash",
                "max_tool_rounds": 5,
                "answer_calibration_enabled": True,
            },
        },
        profile=False,
        database_path=db_path,
    )
    saved_after_channel = yaml.safe_load(models_path.read_text(encoding="utf-8"))
    assert "answer_calibration_enabled" not in saved_after_channel["channels"]
    assert saved_after_channel["channels"]["max_tool_rounds"] == 5

    saved_after_channel["channels"]["answer_calibration_enabled"] = True
    models_path.write_text(yaml.safe_dump(saved_after_channel, sort_keys=False), encoding="utf-8")
    reloaded = load_model_catalog(models_path)
    save_models(
        RuntimeControlConfig(),
        {
            "revision": reloaded.revision,
            "edit": True,
            "profile": {
                "id": "deepseek-flash",
                "provider": "deepseek",
                "model": "deepseek-flash",
                "base_url": "https://api.deepseek.com",
                "api_key": "",
            },
        },
        profile=True,
        database_path=db_path,
    )
    saved_after_profile = yaml.safe_load(models_path.read_text(encoding="utf-8"))
    assert "answer_calibration_enabled" not in saved_after_profile["channels"]
