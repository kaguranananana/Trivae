"""隔离验证后台配置、实时群目录与轻量首屏。"""
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from shutil import copyfile
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from trivae.bootstrap.application import create_application
from trivae.config.runtime_control import resolve_effective_model_settings
from trivae.data.ingestion.onebot import OneBotIngestService
from trivae.interfaces.onebot_backfill import OneBotBackfillSettings
from trivae.interfaces.onebot_cli import create_onebot_app
from trivae.interfaces.onebot_directory import directory_signature
from trivae.interfaces.web.server import create_web_app
from trivae.interfaces.web.system_status import SystemStatusConfig


@pytest.fixture
def admin(tmp_path, monkeypatch):
    catalog = tmp_path / "models.yaml"
    copyfile(Path(__file__).parent / "fixtures/admin-models.yaml", catalog)
    monkeypatch.setenv("TRIVAE_MODELS_CONFIG", str(catalog))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-provider-key")
    for key in ("TRIVAE_MODEL_NAME", "TRIVAE_MODEL_ID", "TRIVAE_MODEL_PROVIDER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TRIVAE_ONEBOT_GROUP_IDS", "123")
    with create_application(tmp_path / "test.db") as app:
        with TestClient(create_web_app(app, admin_password="", system_status_config=SystemStatusConfig())) as client:
            yield client, catalog, app


def test_directory_never_waits_for_statistics(admin):
    client, _, _ = admin
    with (
        patch("trivae.interfaces.web.admin_ops._read_per_session_semantic_stats", side_effect=AssertionError),
        patch("trivae.interfaces.web.admin_ops._read_per_session_canonical_stats", side_effect=AssertionError),
    ):
        group = client.get("/api/admin/groups?include_stats=false").json()["groups"][0]
        assert group["group_id"] == "123"
        assert group["rule"]["ingest_enabled"] is True
        assert "message_count" not in group


def test_onebot_directory_requires_signed_request_and_reads_unseen_groups(tmp_path):
    with OneBotIngestService(tmp_path / "test.db", allowed_group_ids={"123"}) as service:
        app = create_onebot_app(service, token="test", backfill_settings=OneBotBackfillSettings(enabled=False))
        with TestClient(app) as client:
            headers = {"Authorization": "Bearer test"}
            assert client.post("/admin/groups").status_code == 401
            stamp = str(int(time.time()))
            signed = {"x-trivae-time": stamp, "x-trivae-groups": directory_signature("test", stamp)}
            assert client.post("/admin/groups", headers=signed).status_code == 409
            assert client.post("/admin/groups", headers={**signed, "x-trivae-groups": "bad"}).status_code == 401
            with client.websocket_connect("/onebot/v11/ws", headers=headers) as ws, ThreadPoolExecutor() as pool:
                pending = pool.submit(client.post, "/admin/groups", headers=signed)
                action = ws.receive_json()
                assert action["action"] == "get_group_list"
                ws.send_json({"echo": action["echo"], "status": "ok", "retcode": 0, "data": [
                    {"group_id": 456, "group_name": "未采集", "private": "ignore"},
                    {"group_id": "456", "group_name": "未采集"},
                ]})
                result = pending.result(timeout=4).json()
                assert result["groups"] == [{"group_id": "456", "name": "未采集"}]
                assert result["startup_defaults"]["ingest_group_ids"] == ["123"]


def test_admin_can_configure_custom_model_without_exposing_key_or_overwriting_evaluation(admin, monkeypatch):
    monkeypatch.setenv("TRIVAE_MODEL_NAME", "legacy")
    client, catalog, app = admin
    before = client.get("/api/admin/config").json()
    assert all(p["provider"] != "chatgpt-plan" for p in before["model_profiles"])
    spec = {"id": "office", "provider": "openai-compatible", "model": "my-model",
            "base_url": "https://models.example.test/v1", "api_key": "test-only-secret"}
    result = client.post("/api/admin/models", json={"profile": spec, "revision": before["catalog_revision"]})
    assert result.status_code == 200
    assert "test-only-secret" not in result.text
    assert "test-only-secret" not in catalog.read_text()
    saved = client.patch("/api/admin/config", json={
        "models": {"web_model_id": "office", "onebot_model_id": "deepseek-flash"},
        "revision": result.json()["catalog_revision"],
    })
    assert saved.status_code == 200
    assert "web_model_id: office" in catalog.read_text()
    assert "agent: gpt-6.2-sol" in catalog.read_text()
    assert app.readiness().provider.model == "my-model"
    assert client.get("/api/admin/config").json()["effective_models"]["onebot"]["model"] == "deepseek-flash"
    assert client.post("/api/admin/models", json={"profile": spec, "revision": before["catalog_revision"]}).status_code == 409


def test_live_directory_merges_actual_receiver_defaults_and_separates_permissions(admin, monkeypatch):
    from trivae.interfaces.onebot_group_reply import OneBotGroupReplyHandler

    client, _, app = admin
    monkeypatch.setenv("TRIVAE_ONEBOT_TOKEN", "only-for-fixture")
    monkeypatch.setenv("TRIVAE_ONEBOT_REPLY_GROUP_IDS", "222")
    monkeypatch.delenv("TRIVAE_ONEBOT_HEALTH_URL", raising=False)
    directory = {
        "groups": [{"group_id": "222", "name": "当前群"}, {"group_id": "456", "name": "未入库"}],
        "startup_defaults": {"ingest_group_ids": ["222"], "reply_group_ids": ["222"], "private_reply_user_ids": []},
    }
    client.patch("/api/admin/groups/789", json={"reply_mode": "off"})
    with patch("trivae.interfaces.web.admin_ops.httpx.post") as post:
        post.return_value.status_code = 200
        post.return_value.json.return_value = directory
        live = client.get("/api/admin/onebot/groups").json()
        assert post.call_args.args[0] == "http://127.0.0.1:8711/admin/groups"
        assert "only-for-fixture" not in repr(post.call_args)
    groups = {row["group_id"]: row for row in live["groups"]}
    assert set(groups) == {"222", "456", "789"}
    assert groups["222"]["in_qq"] and groups["222"]["rule"]["reply_mode"] == "everyone"
    assert not groups["456"]["rule"]["ingest_enabled"] and not groups["456"]["has_session"]
    assert not groups["789"]["in_qq"]
    assert not app.control_store.read_config().onebot.groups.get("456")

    handler = OneBotGroupReplyHandler(allowed_group_ids={"222"}, database_path=app.store.database_path,
                                      control_store=app.control_store)
    client.patch("/api/admin/groups/222", json={"ingest_enabled": False})
    assert handler._is_group_user_authorized("222", "456")
    client.patch("/api/admin/groups/222", json={"reply_mode": "off"})
    assert not handler._is_group_user_authorized("222", "456")
    client.patch("/api/admin/groups/222", json={"ingest_enabled": True})
    assert not handler._is_group_user_authorized("222", "456")


def test_catalog_rejects_unavailable_profiles_and_key_forwarding(admin, monkeypatch):
    client, path, _ = admin
    initial = path.read_bytes()
    rev = client.get("/api/admin/config").json()["catalog_revision"]
    for spec in [
        {"model": "x", "base_url": "https://elsewhere.test"},
        {"model": "x", "base_url": "https://user:pass@elsewhere.test", "api_key": "fixture"},
        {"model": "x", "base_url": "https://elsewhere.test", "auth_env": "TRIVAE_ADMIN_PASSWORD"},
    ]:
        resp = client.post("/api/admin/models", json={"revision": rev, "edit": True, "profile": {
            "id": "deepseek-flash", "provider": "deepseek", **spec,
        }})
        assert resp.status_code == 400
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    for pid in ("gpt-6.2-sol", "unknown", "deepseek-flash"):
        assert client.patch("/api/admin/groups/222", json={"model_id": pid}).status_code == 400
        assert client.patch("/api/admin/config", json={
            "models": {"web_model_id": pid}, "revision": rev,
        }).status_code == 400
    assert path.read_bytes() == initial
    assert client.patch("/api/admin/config", json={"onebot": {"reply_paused": True}}).status_code == 200


def test_key_rotation_replaces_runtime_and_failed_write_keeps_old_key(admin):
    client, path, app = admin
    spec = {"id": "deepseek-flash", "provider": "deepseek", "model": "deepseek-flash",
            "base_url": "https://api.deepseek.com", "api_key": "replacement-credential"}
    rev = client.get("/api/admin/config").json()["catalog_revision"]
    original = app._runtime_manager.get_runtime()
    with patch.object(Path, "replace", side_effect=OSError("write failure")):
        resp = client.post("/api/admin/models", json={"profile": spec, "revision": rev, "edit": True})
        assert resp.status_code == 500
        assert not list((path.parent / ".trivae-keys").iterdir())
        assert app._runtime_manager.get_runtime() is original
    resp = client.post("/api/admin/models", json={"profile": spec, "revision": rev, "edit": True})
    assert resp.status_code == 200
    assert "replacement-credential" not in resp.text + path.read_text()
    key, = (path.parent / ".trivae-keys").iterdir()
    assert key.stat().st_mode & 0o777 == 0o600
    assert app._runtime_manager.get_runtime() is not original


def test_subscription_model_must_be_listed_by_current_account(admin):
    client, path, _ = admin
    before = path.read_bytes()
    rev = client.get("/api/admin/config").json()["catalog_revision"]
    spec = {"id": "mine", "provider": "chatgpt-plan", "model": "unavailable"}
    with patch("trivae.interfaces.web.admin_models.ChatGPTAuthManager") as manager:
        manager.return_value.list_models = AsyncMock(return_value=[{"slug": "available"}])
        manager.return_value.aclose = AsyncMock()
        resp = client.post("/api/admin/models", json={"profile": spec, "revision": rev})
        assert resp.status_code == 400
        assert path.read_bytes() == before
        spec["model"] = "available"
        with patch("trivae.bootstrap.status.ProviderReadiness.from_settings") as readiness:
            readiness.return_value.status = "ready"
            readiness.return_value.error_code = readiness.return_value.message = None
            resp = client.post("/api/admin/models", json={"profile": spec, "revision": rev})
        assert resp.status_code == 200
        assert "mine" in {p["id"] for p in resp.json()["model_profiles"]}


def test_failed_stats_and_invalid_allowlist_are_not_assumed_empty(admin, monkeypatch):
    client, _, _ = admin

    with patch("trivae.interfaces.web.admin_ops._read_per_session_semantic_stats", side_effect=sqlite3.OperationalError):
        assert client.get("/api/admin/groups/stats").status_code == 503
        assert client.get("/api/admin/groups?include_stats=false").status_code == 200
    monkeypatch.setenv("TRIVAE_ONEBOT_GROUP_IDS", "")
    assert client.get("/api/admin/groups?include_stats=false").status_code == 400


@pytest.mark.parametrize("legacy", [
    {"TRIVAE_MODEL_NAME": "legacy-model", "TRIVAE_MODEL_PROVIDER": "deepseek"},
    {"TRIVAE_MODEL_ID": "gpt-6.2-sol"},
])
def test_first_channel_save_takes_over_legacy_explicit_model_selection(admin, monkeypatch, legacy):
    client, _, app = admin
    revision = client.get("/api/admin/config").json()["catalog_revision"]
    for key, value in legacy.items():
        monkeypatch.setenv(key, value)
    expected = legacy.get("TRIVAE_MODEL_NAME", legacy.get("TRIVAE_MODEL_ID"))
    for channel in ("web", "onebot"):
        assert resolve_effective_model_settings(app.control_store.read_config(), channel=channel).model_name == expected
    saved = client.patch("/api/admin/config", json={
        "models": {"web_model_id": "deepseek-flash"}, "revision": revision,
    })
    assert saved.status_code == 200
    for channel in ("web", "onebot"):
        assert saved.json()["effective_models"][channel]["model"] == "deepseek-flash"
        assert resolve_effective_model_settings(app.control_store.read_config(), channel=channel).model_name == "deepseek-flash"


def test_collection_requires_opt_in_and_survives_restart(admin, monkeypatch):
    client, _, app = admin
    monkeypatch.delenv("TRIVAE_ONEBOT_GROUP_IDS", raising=False)
    event = dict(post_type="message", message_type="group", group_id=123, user_id=321,
                 time=1765334500, message_id=1, message="合成试读消息")
    path = app.store.database_path
    with OneBotIngestService(path, control_store=app.control_store) as service:
        assert service.ingest_event(event).reason == "group_not_allowed"
        assert not service.allowed_group_ids
        assert client.get("/api/admin/groups").json()["startup_defaults"]["ingest_group_ids"] == []
        assert client.patch("/api/admin/groups/123", json={"ingest_enabled": True}).is_success
    with OneBotIngestService(path, control_store=app.control_store) as service:
        assert service.allowed_group_ids == {"123"}
        assert service.ingest_event(event).status == "inserted"
        assert service.ingest_event(dict(event, group_id=456)).reason == "group_not_allowed"
        assert client.patch("/api/admin/groups/123", json={"ingest_enabled": False}).is_success
        assert not service.allowed_group_ids
        assert service.ingest_event(dict(event, message_id=2)).reason == "group_not_allowed"


def test_model_probe_is_explicit_isolated_and_sanitized(admin):
    client, _, _ = admin
    url = "/api/admin/models/check"
    with patch("trivae.interfaces.web.admin_models.OpenAIAgentsRuntimeAdapter", autospec=True) as adapter:
        assert client.post(url).status_code == 415
        adapter.assert_not_called()
        runtime = adapter.return_value
        runtime.complete_text_with_observation.return_value.content = "OK"
        response = client.post(url, json={"query": "never forward this"})
        assert response.status_code == 200
        assert response.json() == {"model": adapter.call_args.kwargs["settings"].model_name}
        runtime.complete_text_with_observation.assert_awaited_once_with(
            "Reply with OK.", json_mode=False, max_tokens_override=128,
        )
        runtime.aclose.assert_awaited_once()
        runtime.complete_text_with_observation.side_effect = RuntimeError("private-key")
        failed = client.post(url, json={})
        assert failed.status_code == 502 and "private-key" not in failed.text
        assert runtime.aclose.await_count == 2


def test_user_models_decouple_from_repo_config_into_data_dir(tmp_path, monkeypatch):
    from trivae.bootstrap.digest import _resolve_digest_settings
    from trivae.config.models import DEFAULT_MODELS_PATH

    monkeypatch.delenv("TRIVAE_MODELS_CONFIG", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-provider-key")
    for key in ("TRIVAE_MODEL_NAME", "TRIVAE_MODEL_ID", "TRIVAE_MODEL_PROVIDER"):
        monkeypatch.delenv(key, raising=False)
    repo_before = DEFAULT_MODELS_PATH.read_bytes()
    db_path = tmp_path / "data" / "trivae.sqlite3"
    db_path.parent.mkdir(parents=True)
    user_models = db_path.parent / "models.yaml"

    with create_application(db_path) as app:
        with TestClient(create_web_app(app, admin_password="", system_status_config=SystemStatusConfig())) as client:
            cfg = client.get("/api/admin/config").json()
            assert not user_models.exists()

            added = client.post("/api/admin/models", json={
                "revision": cfg["catalog_revision"],
                "profile": {
                    "id": "",
                    "provider": "openai-compatible",
                    "model": "deepseek-ai/DeepSeek-V3",
                    "base_url": "https://api.megaseek.dev/v1",
                    "api_key": "sk-megaseek-secret",
                },
            })
            assert added.status_code == 200
            body = added.json()
            assert body["saved_profile_id"] == "deepseek-v3"
            assert user_models.is_file()
            assert DEFAULT_MODELS_PATH.read_bytes() == repo_before
            assert "sk-megaseek-secret" not in user_models.read_text(encoding="utf-8")
            keys = list((db_path.parent / ".trivae-keys").iterdir())
            assert len(keys) == 1 and (keys[0].stat().st_mode & 0o777) == 0o600

            # 再次添加同名模型自动带域名后缀与递增序号防冲突
            second = client.post("/api/admin/models", json={
                "revision": body["catalog_revision"],
                "profile": {
                    "id": "",
                    "provider": "openai-compatible",
                    "model": "deepseek-ai/DeepSeek-V3",
                    "base_url": "https://api.megaseek.dev/v1",
                    "api_key": "sk-megaseek-secret-2",
                },
            })
            assert second.status_code == 200
            assert second.json()["saved_profile_id"] == "megaseek-deepseek-v3"

            third = client.post("/api/admin/models", json={
                "revision": second.json()["catalog_revision"],
                "profile": {
                    "id": "",
                    "provider": "openai-compatible",
                    "model": "deepseek-ai/DeepSeek-V3",
                    "base_url": "https://api.megaseek.dev/v1",
                    "api_key": "sk-megaseek-secret-3",
                },
            })
            assert third.status_code == 200
            assert third.json()["saved_profile_id"] == "megaseek-deepseek-v3-2"

            # 通道切换写入 data/models.yaml，Web/Runtime/Digest 共享生效且不改仓库文件
            saved = client.patch("/api/admin/config", json={
                "models": {"web_model_id": "deepseek-v3"},
                "revision": third.json()["catalog_revision"],
            })
            assert saved.status_code == 200
            assert DEFAULT_MODELS_PATH.read_bytes() == repo_before
            assert app.readiness().provider.model == "deepseek-ai/DeepSeek-V3"
            assert client.get("/api/models").json()["active_profile_id"] == "deepseek-v3"
            digest_settings = _resolve_digest_settings(app.control_store.read_config(), database_path=db_path)
            assert digest_settings.model_name == "deepseek-ai/DeepSeek-V3"
            assert digest_settings.base_url == "https://api.megaseek.dev/v1"


def test_discover_models_and_draft_probe_contracts(admin, tmp_path):
    from types import SimpleNamespace

    client, catalog, app = admin
    rev = client.get("/api/admin/config").json()["catalog_revision"]

    # 1. 拉取第三方 /models 列表（去重、排序、不回显 key，拒绝非 JSON 与非法 URL）
    assert client.post("/api/admin/models/discover").status_code == 415
    assert client.post("/api/admin/models/discover", json={
        "provider": "openai-compatible",
        "base_url": "http://api.megaseek.dev/v1",
        "api_key": "sk-secret",
    }).status_code == 400
    assert client.post("/api/admin/models/discover", json={
        "provider": "openai-compatible",
        "base_url": "https://api.megaseek.dev/v1",
        "api_key": "",
    }).status_code == 400

    fake_page = SimpleNamespace(data=[
        SimpleNamespace(id="deepseek-reasoner"),
        SimpleNamespace(
            id="deepseek-chat",
            model_dump=lambda: {
                "id": "deepseek-chat",
                "effort": {"supported_levels": ["low", "high", "max"], "default_level": "high"},
            },
        ),
        SimpleNamespace(id="deepseek-chat"),
    ])
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value = fake_client
    fake_client.__aexit__.return_value = None
    fake_client.models.list = AsyncMock(return_value=fake_page)

    with patch("trivae.interfaces.web.admin_model_probe.AsyncOpenAI", return_value=fake_client) as ctor:
        resp = client.post("/api/admin/models/discover", json={
            "provider": "openai-compatible",
            "base_url": "https://api.megaseek.dev/v1",
            "api_key": "sk-live-secret",
        })
        assert resp.status_code == 200
        assert resp.json() == {
            "models": ["deepseek-chat", "deepseek-reasoner"],
            "total": 2,
            "model_capabilities": {
                "deepseek-chat": {
                    "supported_reasoning_efforts": ["low", "high", "max"],
                    "default_reasoning_effort": "high",
                },
            },
        }
        assert "sk-live-secret" not in resp.text
        assert ctor.call_args.kwargs["base_url"] == "https://api.megaseek.dev/v1"

    # 2. 保存前草稿测试：不写盘、不生成密钥文件，且更换地址时拒绝复用旧密钥
    before_bytes = catalog.read_bytes()
    with patch("trivae.interfaces.web.admin_models.OpenAIAgentsRuntimeAdapter", autospec=True) as adapter:
        adapter.return_value.complete_text_with_observation.return_value.content = "OK"
        probe = client.post("/api/admin/models/check", json={
            "draft": {
                "id": "",
                "provider": "openai-compatible",
                "model": "deepseek-chat",
                "base_url": "https://api.megaseek.dev/v1",
                "api_key": "sk-draft-secret",
            },
        })
        assert probe.status_code == 200
        assert probe.json() == {"model": "deepseek-chat"}
        assert adapter.call_args.kwargs["settings"].base_url == "https://api.megaseek.dev/v1"
        assert catalog.read_bytes() == before_bytes
        assert not (catalog.parent / ".trivae-keys").exists()

    # 先保存一个模型，再验证编辑态复用原密钥时若改换 base_url 必须被拒绝（防密钥外传）
    saved = client.post("/api/admin/models", json={
        "revision": rev,
        "profile": {
            "id": "megaseek",
            "provider": "openai-compatible",
            "model": "deepseek-chat",
            "base_url": "https://api.megaseek.dev/v1",
            "api_key": "sk-stored-secret",
        },
    })
    assert saved.status_code == 200

    # 同地址留空 key 可复用旧密钥拉取模型
    with patch("trivae.interfaces.web.admin_model_probe.AsyncOpenAI", return_value=fake_client) as ctor:
        reused = client.post("/api/admin/models/discover", json={
            "provider": "openai-compatible",
            "base_url": "https://api.megaseek.dev/v1",
            "api_key": "",
            "profile_id": "megaseek",
        })
        assert reused.status_code == 200
        assert ctor.call_args.kwargs["api_key"] == "sk-stored-secret"

    # 改换地址却留空 key：discover 与 draft check 均必须拒绝
    assert client.post("/api/admin/models/discover", json={
        "provider": "openai-compatible",
        "base_url": "https://evil.example.test/v1",
        "api_key": "",
        "profile_id": "megaseek",
    }).status_code == 400
    assert client.post("/api/admin/models/check", json={
        "draft": {
            "id": "megaseek",
            "provider": "openai-compatible",
            "model": "deepseek-chat",
            "base_url": "https://evil.example.test/v1",
            "api_key": "",
        },
    }).status_code == 400

    # 3. 密码门禁保护 /models/discover
    locked_app = create_application(tmp_path / "locked.db")
    try:
        locked_client = TestClient(create_web_app(locked_app, host="0.0.0.0", admin_password="secret-pw"))
        assert locked_client.post("/api/admin/models/discover", json={
            "provider": "openai-compatible",
            "base_url": "https://api.megaseek.dev/v1",
            "api_key": "sk-x",
        }).status_code == 401
        locked_client.close()
    finally:
        locked_app.close()


def test_first_write_failures_template_protection_missing_explicit_config_and_probe_classification(
    tmp_path, monkeypatch
):
    import httpx

    from trivae.config.models import DEFAULT_MODELS_PATH

    monkeypatch.delenv("TRIVAE_MODELS_CONFIG", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-provider-key")
    for key in ("TRIVAE_MODEL_NAME", "TRIVAE_MODEL_ID", "TRIVAE_MODEL_PROVIDER"):
        monkeypatch.delenv(key, raising=False)
    repo_before = DEFAULT_MODELS_PATH.read_bytes()

    # 1. 首次写入遇 409/400/500 均不得提前落盘 data/models.yaml 或遗留密钥
    db_path = tmp_path / "fresh" / "trivae.sqlite3"
    db_path.parent.mkdir(parents=True)
    user_models = db_path.parent / "models.yaml"
    keys_dir = db_path.parent / ".trivae-keys"
    with create_application(db_path) as app:
        with TestClient(create_web_app(app, admin_password="", system_status_config=SystemStatusConfig())) as client:
            rev = client.get("/api/admin/config").json()["catalog_revision"]
            assert client.post("/api/admin/models", json={
                "revision": "stale-rev",
                "profile": {
                    "id": "m1", "provider": "openai-compatible", "model": "deepseek-chat",
                    "base_url": "https://api.megaseek.dev/v1", "api_key": "sk-test",
                },
            }).status_code == 409
            assert not user_models.exists() and not keys_dir.exists()

            assert client.post("/api/admin/models", json={
                "revision": rev,
                "profile": {
                    "id": "m1", "provider": "openai-compatible", "model": "deepseek-chat",
                    "base_url": "http://api.megaseek.dev/v1", "api_key": "sk-test",
                },
            }).status_code == 400
            assert not user_models.exists() and not keys_dir.exists()

            with patch.object(Path, "replace", side_effect=OSError("disk full")):
                assert client.post("/api/admin/models", json={
                    "revision": rev,
                    "profile": {
                        "id": "m1", "provider": "openai-compatible", "model": "deepseek-chat",
                        "base_url": "https://api.megaseek.dev/v1", "api_key": "sk-test",
                    },
                }).status_code == 500
            assert not user_models.exists()
            assert not keys_dir.exists() or list(keys_dir.iterdir()) == []

            # 首次迁移已有密钥失败时，同样全量回滚不留下 models.yaml 或孤立密钥
            fake_template_dir = tmp_path / "tpl"
            fake_template_dir.mkdir()
            fake_tpl = fake_template_dir / "models.yaml"
            old_key_id = "a" * 32
            (fake_template_dir / ".trivae-keys").mkdir()
            (fake_template_dir / ".trivae-keys" / old_key_id).write_text("old-key-secret", encoding="utf-8")
            fake_tpl.write_text(
                "models:\n"
                "  kept:\n"
                "    provider: openai-compatible\n"
                "    model: m-old\n"
                "    base_url: https://old.example.test/v1\n"
                f"    auth: {{type: api_key, key_id: {old_key_id}}}\n"
                "defaults: {web: kept, query: kept}\n"
                "evaluation: {agent: kept, judge: kept}\n",
                encoding="utf-8",
            )
            with (
                patch("trivae.config.models.DEFAULT_MODELS_PATH", fake_tpl),
                patch("trivae.interfaces.web.admin_models.DEFAULT_MODELS_PATH", fake_tpl),
            ):
                tpl_rev = client.get("/api/admin/config").json()["catalog_revision"]
                real_write_key = __import__("trivae.interfaces.web.admin_models", fromlist=["_write_key_file"])._write_key_file
                calls = {"n": 0}

                def fail_second_key(directory: Path, key_id: str, key_text: str) -> Path:
                    calls["n"] += 1
                    if calls["n"] == 2:
                        raise OSError("second key write failed")
                    return real_write_key(directory, key_id, key_text)

                with patch("trivae.interfaces.web.admin_models._write_key_file", side_effect=fail_second_key):
                    assert client.post("/api/admin/models", json={
                        "revision": tpl_rev,
                        "profile": {
                            "id": "m2", "provider": "openai-compatible", "model": "deepseek-chat",
                            "base_url": "https://api.megaseek.dev/v1", "api_key": "sk-new-secret",
                        },
                    }).status_code == 500
                assert not user_models.exists()
                assert list(keys_dir.iterdir()) == []

                # 密钥文件已创建后 fsync 失败，也必须立即清理当前未完成密钥文件
                import os as _os

                real_fsync = _os.fsync
                fsync_calls = {"n": 0}

                def fail_key_fsync(fd: int) -> None:
                    fsync_calls["n"] += 1
                    if fsync_calls["n"] == 2:
                        raise OSError("key fsync failed")
                    real_fsync(fd)

                with patch("trivae.interfaces.web.admin_models.os.fsync", side_effect=fail_key_fsync):
                    assert client.post("/api/admin/models", json={
                        "revision": tpl_rev,
                        "profile": {
                            "id": "m2", "provider": "openai-compatible", "model": "deepseek-chat",
                            "base_url": "https://api.megaseek.dev/v1", "api_key": "sk-new-secret",
                        },
                    }).status_code == 500
                assert not user_models.exists()
                assert list(keys_dir.iterdir()) == []

    # 1b. 显式 TRIVAE_MODELS_CONFIG 指向合法共享软链接时，保存后软链接与原目录凭据保持完整有效
    shared_dir = tmp_path / "shared_cfg"
    link_dir = tmp_path / "link_cfg"
    shared_dir.mkdir()
    link_dir.mkdir()
    shared_yaml = shared_dir / "models.yaml"
    copyfile(Path(__file__).parent / "fixtures/admin-models.yaml", shared_yaml)
    link_yaml = link_dir / "models.yaml"
    link_yaml.symlink_to(shared_yaml)
    monkeypatch.setenv("TRIVAE_MODELS_CONFIG", str(link_yaml))
    with create_application(tmp_path / "shared_app" / "trivae.sqlite3") as shared_app:
        with TestClient(create_web_app(shared_app, admin_password="", system_status_config=SystemStatusConfig())) as client:
            s_rev = client.get("/api/admin/config").json()["catalog_revision"]
            s_resp = client.post("/api/admin/models", json={
                "revision": s_rev,
                "profile": {
                    "id": "shared-m1", "provider": "openai-compatible", "model": "deepseek-chat",
                    "base_url": "https://api.megaseek.dev/v1", "api_key": "sk-shared-secret",
                },
            })
            assert s_resp.status_code == 200
            assert link_yaml.is_symlink() and link_yaml.resolve() == shared_yaml.resolve()
            assert len(list((shared_dir / ".trivae-keys").iterdir())) == 1
            assert not (link_dir / ".trivae-keys").exists()
            by_id = {p["id"]: p for p in client.get("/api/admin/config").json()["model_profiles"]}
            assert by_id["shared-m1"]["ready"] is True
    monkeypatch.delenv("TRIVAE_MODELS_CONFIG", raising=False)

    # 2. 数据库与模板同目录或 symlink 指向仓库模板时，保存/通道/删除均必须拒绝，绝不覆盖模板
    symlink_dir = tmp_path / "symdata"
    symlink_dir.mkdir()
    (symlink_dir / "models.yaml").symlink_to(DEFAULT_MODELS_PATH)
    with create_application(symlink_dir / "trivae.sqlite3") as sym_app:
        with TestClient(create_web_app(sym_app, admin_password="", system_status_config=SystemStatusConfig())) as client:
            rev = client.get("/api/admin/config").json()["catalog_revision"]
            assert client.post("/api/admin/models", json={
                "revision": rev,
                "profile": {
                    "id": "m1", "provider": "openai-compatible", "model": "deepseek-chat",
                    "base_url": "https://api.megaseek.dev/v1", "api_key": "sk-test",
                },
            }).status_code == 400
            assert client.patch("/api/admin/config", json={
                "revision": rev, "models": {"web_model_id": "deepseek-flash"},
            }).status_code == 400
            assert client.delete(f"/api/admin/models/deepseek-flash?revision={rev}").status_code == 400
    assert DEFAULT_MODELS_PATH.read_bytes() == repo_before

    # 3. 显式 TRIVAE_MODELS_CONFIG 指向不存在文件时，分群绑定不得回退模板
    monkeypatch.setenv("TRIVAE_MODELS_CONFIG", str(tmp_path / "nonexistent-models.yaml"))
    with create_application(tmp_path / "missing_cfg" / "trivae.sqlite3") as miss_app:
        with TestClient(create_web_app(miss_app, admin_password="", system_status_config=SystemStatusConfig())) as client:
            resp = client.patch("/api/admin/groups/222", json={"model_id": "deepseek-flash"})
            assert resp.status_code == 400
            assert miss_app.control_store.read_config().onebot.groups.get("222") is None

    # 4. 真实 CompletionProviderError 包装链的 HTTP 401/404/429 分类提示生效且脱敏
    monkeypatch.delenv("TRIVAE_MODELS_CONFIG", raising=False)
    from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter

    with create_application(tmp_path / "probe" / "trivae.sqlite3") as probe_app:
        with TestClient(create_web_app(probe_app, admin_password="", system_status_config=SystemStatusConfig())) as client:
            for status_code, expected_text in (
                (401, "401/403"),
                (404, "404"),
                (429, "429"),
            ):
                def _make_handler(code: int):
                    def _handler(_req: httpx.Request) -> httpx.Response:
                        return httpx.Response(code, json={"error": {"message": "secret-upstream-detail"}})
                    return _handler

                real_init = OpenAIAgentsRuntimeAdapter.__init__

                def _make_patched_init(orig_init, code: int):
                    def _patched_init(self, *args, **kwargs):
                        orig_init(self, *args, **kwargs)
                        if self._provider_client is not None:
                            self._provider_client._client = httpx.AsyncClient(
                                transport=httpx.MockTransport(_make_handler(code))
                            )
                    return _patched_init

                with patch.object(OpenAIAgentsRuntimeAdapter, "__init__", _make_patched_init(real_init, status_code)):
                    res = client.post("/api/admin/models/check", json={
                        "draft": {
                            "id": "", "provider": "openai-compatible", "model": "deepseek-chat",
                            "base_url": "https://api.megaseek.dev/v1", "api_key": "sk-probe-secret",
                        },
                    })
                assert res.status_code == 502
                assert expected_text in res.json()["detail"]
                assert "secret-upstream-detail" not in res.text
                assert "sk-probe-secret" not in res.text


def test_save_and_sync_model_reasoning_capabilities(admin, tmp_path):
    """保存与同步模型时自动从服务商 /models 拉取真实可用思考强度与原生默认档位，不写死子集或人为默认。"""
    from types import SimpleNamespace

    import yaml

    from trivae.interfaces.web.admin_model_capabilities import clear_discovery_cache

    clear_discovery_cache()
    client, catalog, _ = admin
    rev = client.get("/api/admin/config").json()["catalog_revision"]

    fake_gpt_models = [
        {
            "slug": "gpt-6.3-astra",
            "display_name": "GPT-6.3-Astra",
            "supported_reasoning_efforts": ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"],
            "default_reasoning_effort": "low",
        },
        {
            "slug": "gpt-6-luna",
            "display_name": "GPT-6-Luna",
            "supported_reasoning_efforts": ["low", "medium", "high", "xhigh", "max"],
            "default_reasoning_effort": "medium",
        },
    ]

    with patch("trivae.interfaces.web.admin_models.ChatGPTAuthManager") as manager_cls:
        manager = manager_cls.return_value
        manager.list_models = AsyncMock(return_value=fake_gpt_models)
        manager.aclose = AsyncMock()
        added = client.post("/api/admin/models", json={
            "revision": rev,
            "profile": {
                "id": "my-astra",
                "provider": "chatgpt-plan",
                "model": "gpt-6.3-astra",
                "base_url": "",
                "api_key": "",
            },
        })
    assert added.status_code == 200
    by_id = {item["id"]: item for item in added.json()["model_profiles"]}
    assert by_id["my-astra"]["supported_reasoning_efforts"] == [
        "low", "medium", "high", "xhigh", "max", "ultra", "persistent",
    ]
    assert by_id["my-astra"]["default_reasoning_effort"] == "low"
    rev = added.json()["catalog_revision"]

    # DeepSeek / OpenAI 兼容模型保存时自动从 /models 提取 effort.supported_levels 与 default_level
    fake_api_page = SimpleNamespace(data=[
        SimpleNamespace(
            id="deepseek-v4-pro",
            model_dump=lambda: {
                "id": "deepseek-v4-pro",
                "effort": {"supported_levels": ["low", "high", "max"], "default_level": "high"},
            },
        ),
        SimpleNamespace(id="plain-chat", model_dump=lambda: {"id": "plain-chat"}),
    ])
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value = fake_client
    fake_client.__aexit__.return_value = None
    fake_client.models.list = AsyncMock(return_value=fake_api_page)

    with patch("trivae.interfaces.web.admin_model_probe.AsyncOpenAI", return_value=fake_client):
        added_api = client.post("/api/admin/models", json={
            "revision": rev,
            "profile": {
                "id": "ds-pro",
                "provider": "openai-compatible",
                "model": "deepseek-v4-pro",
                "base_url": "https://api.example.test/v1",
                "api_key": "sk-pro-key",
            },
        })
    assert added_api.status_code == 200
    by_id = {item["id"]: item for item in added_api.json()["model_profiles"]}
    assert by_id["ds-pro"]["supported_reasoning_efforts"] == ["low", "high", "max"]
    assert by_id["ds-pro"]["default_reasoning_effort"] == "high"

    # 模拟旧配置缺少 capabilities，且 ds-pro 曾显式配置 parameters.reasoning_effort=max
    raw_yaml = yaml.safe_load(catalog.read_text(encoding="utf-8"))
    raw_yaml["models"]["my-astra"].pop("capabilities", None)
    raw_yaml["models"]["ds-pro"]["parameters"] = {"reasoning_effort": "max"}
    catalog.write_text(yaml.safe_dump(raw_yaml, allow_unicode=True, sort_keys=False), encoding="utf-8")
    stale_rev = rev
    fresh_rev = client.get("/api/admin/config").json()["catalog_revision"]

    # 过期 revision 必须返回 409，不能绕过版本冲突保护
    assert client.post("/api/admin/models/sync", json={"revision": stale_rev}).status_code == 409

    # 当 /models 仅返回模型 ID（未提供任何思考强度元数据字段）时，不得抹掉已有 capabilities 或 parameters
    metadata_free_page = SimpleNamespace(data=[SimpleNamespace(id="deepseek-v4-pro")])
    metadata_free_client = AsyncMock()
    metadata_free_client.__aenter__.return_value = metadata_free_client
    metadata_free_client.__aexit__.return_value = None
    metadata_free_client.models.list = AsyncMock(return_value=metadata_free_page)
    with (
        patch("trivae.interfaces.web.admin_models.ChatGPTAuthManager") as manager_cls,
        patch("trivae.interfaces.web.admin_model_probe.AsyncOpenAI", return_value=metadata_free_client),
    ):
        manager = manager_cls.return_value
        manager.list_models = AsyncMock(return_value=[{"slug": "gpt-6.3-astra", "display_name": "GPT-6.3-Astra"}])
        manager.aclose = AsyncMock()
        noop_sync = client.post("/api/admin/models/sync", json={"revision": fresh_rev})
    assert noop_sync.status_code == 200
    assert noop_sync.json()["sync"]["changed"] is False
    assert "ds-pro" in noop_sync.json()["sync"]["skipped"]
    assert "my-astra" in noop_sync.json()["sync"]["skipped"]
    preserved_by_id = {item["id"]: item for item in noop_sync.json()["model_profiles"]}
    assert preserved_by_id["ds-pro"]["supported_reasoning_efforts"] == ["low", "high", "max"]
    assert yaml.safe_load(catalog.read_text(encoding="utf-8"))["models"]["ds-pro"]["parameters"] == {
        "reasoning_effort": "max"
    }

    # 拉取期间若文件被其他标签页并发修改，写锁内复核版本必须返回 409 且不落盘旧结果
    async def _mutate_during_fetch():
        mutated = yaml.safe_load(catalog.read_text(encoding="utf-8"))
        mutated["channels"] = {"web_model_id": "deepseek-flash", "max_tool_rounds": 9}
        catalog.write_text(yaml.safe_dump(mutated, allow_unicode=True, sort_keys=False), encoding="utf-8")
        return fake_gpt_models

    with (
        patch("trivae.interfaces.web.admin_models.ChatGPTAuthManager") as manager_cls,
        patch("trivae.interfaces.web.admin_model_probe.AsyncOpenAI", return_value=fake_client),
    ):
        manager = manager_cls.return_value
        manager.list_models = AsyncMock(side_effect=_mutate_during_fetch)
        manager.aclose = AsyncMock()
        conflict_sync = client.post("/api/admin/models/sync", json={"revision": fresh_rev})
    assert conflict_sync.status_code == 409
    assert "capabilities" not in yaml.safe_load(catalog.read_text(encoding="utf-8"))["models"]["my-astra"]

    # 使用最新 revision 同步：服务商明确声明 ds-pro 仅支持 low/high，写入新能力并清理已失效的 parameters.reasoning_effort=max
    narrowed_api_page = SimpleNamespace(data=[
        SimpleNamespace(
            id="deepseek-v4-pro",
            model_dump=lambda: {
                "id": "deepseek-v4-pro",
                "effort": {"supported_levels": ["low", "high"], "default_level": "high"},
            },
        ),
    ])
    narrowed_client = AsyncMock()
    narrowed_client.__aenter__.return_value = narrowed_client
    narrowed_client.__aexit__.return_value = None
    narrowed_client.models.list = AsyncMock(return_value=narrowed_api_page)
    latest_rev = client.get("/api/admin/config").json()["catalog_revision"]
    with (
        patch("trivae.interfaces.web.admin_models.ChatGPTAuthManager") as manager_cls,
        patch("trivae.interfaces.web.admin_model_probe.AsyncOpenAI", return_value=narrowed_client),
    ):
        manager = manager_cls.return_value
        manager.list_models = AsyncMock(return_value=fake_gpt_models)
        manager.aclose = AsyncMock()
        synced = client.post("/api/admin/models/sync", json={"revision": latest_rev})
    assert synced.status_code == 200
    sync_body = synced.json()
    assert "my-astra" in sync_body["sync"]["synced"]
    assert "ds-pro" in sync_body["sync"]["synced"]
    assert sync_body["sync"]["changed"] is True
    synced_by_id = {item["id"]: item for item in sync_body["model_profiles"]}
    assert synced_by_id["my-astra"]["supported_reasoning_efforts"] == [
        "low", "medium", "high", "xhigh", "max", "ultra", "persistent",
    ]
    assert synced_by_id["my-astra"]["default_reasoning_effort"] == "low"
    assert synced_by_id["ds-pro"]["supported_reasoning_efforts"] == ["low", "high"]
    # 服务商明确移除了 max，过时的 parameters.reasoning_effort 已被清理
    reloaded = yaml.safe_load(catalog.read_text(encoding="utf-8"))
    assert "parameters" not in reloaded["models"]["ds-pro"]

    # 1. 服务商明确声明空档位列表时，落盘 supported_reasoning_efforts: []，重载不得回退旧版内置档位
    empty_api_page = SimpleNamespace(data=[
        SimpleNamespace(
            id="deepseek-flash",
            model_dump=lambda: {"id": "deepseek-flash", "effort": {"supported_levels": []}},
        ),
    ])
    empty_client = AsyncMock()
    empty_client.__aenter__.return_value = empty_client
    empty_client.__aexit__.return_value = None
    empty_client.models.list = AsyncMock(return_value=empty_api_page)
    rev_before_empty = synced.json()["catalog_revision"]
    with (
        patch("trivae.interfaces.web.admin_models.ChatGPTAuthManager") as manager_cls,
        patch("trivae.interfaces.web.admin_model_probe.AsyncOpenAI", return_value=empty_client),
    ):
        manager = manager_cls.return_value
        manager.list_models = AsyncMock(return_value=[
            {"slug": "gpt-6.3-astra", "display_name": "GPT-6.3-Astra", "supported_reasoning_efforts": []},
        ])
        manager.aclose = AsyncMock()
        emptied = client.post("/api/admin/models/sync", json={"revision": rev_before_empty})
    assert emptied.status_code == 200
    emptied_by_id = {item["id"]: item for item in emptied.json()["model_profiles"]}
    assert emptied_by_id["deepseek-flash"]["supported_reasoning_efforts"] == []
    assert emptied_by_id["my-astra"]["supported_reasoning_efforts"] == []
    assert yaml.safe_load(catalog.read_text(encoding="utf-8"))["models"]["deepseek-flash"]["capabilities"] == {
        "supported_reasoning_efforts": []
    }

    # 2. 同步期间切换 ChatGPT 账号（auth_epoch 变化），写锁内必须返回 409 拒绝写入旧账号能力
    rev_before_switch = emptied.json()["catalog_revision"]
    epoch_state = {"val": ("local", 1)}

    async def _switch_account_during_fetch():
        epoch_state["val"] = ("local", 2)
        return fake_gpt_models

    with (
        patch("trivae.interfaces.web.admin_model_capabilities.chatgpt_auth_epoch", side_effect=lambda: epoch_state["val"]),
        patch("trivae.interfaces.web.admin_models.ChatGPTAuthManager") as manager_cls,
        patch("trivae.interfaces.web.admin_model_probe.AsyncOpenAI", return_value=empty_client),
    ):
        manager = manager_cls.return_value
        manager.list_models = AsyncMock(side_effect=_switch_account_during_fetch)
        manager.aclose = AsyncMock()
        epoch_conflict = client.post("/api/admin/models/sync", json={"revision": rev_before_switch})
    assert epoch_conflict.status_code == 409
    assert yaml.safe_load(catalog.read_text(encoding="utf-8"))["models"]["my-astra"]["capabilities"] == {
        "supported_reasoning_efforts": []
    }

    # 管理员密码门禁保护 POST /api/admin/models/sync
    locked_app = create_application(tmp_path / "sync_locked.db")
    try:
        locked_client = TestClient(create_web_app(locked_app, host="0.0.0.0", admin_password="secret-pw"))
        assert locked_client.post("/api/admin/models/sync", json={"revision": "any"}).status_code == 401
        locked_client.close()
    finally:
        locked_app.close()


def test_admin_model_context_window_save_clear_and_sync(tmp_path: Path, monkeypatch) -> None:
    """隔离外部网络：验证非法窗口前置拦截、自动发现与连续同步、手动覆盖优先、清空回退与环境变量覆盖。"""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    import yaml

    from trivae.config.models import DEFAULT_MODELS_PATH
    from trivae.interfaces.web.admin_model_capabilities import clear_discovery_cache

    clear_discovery_cache()
    catalog = tmp_path / "models.yaml"
    catalog.write_text(DEFAULT_MODELS_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("TRIVAE_MODELS_CONFIG", str(catalog))
    app = create_application(tmp_path / "ctx_window.db")
    client = TestClient(create_web_app(app))
    try:
        rev = client.get("/api/admin/config").json()["catalog_revision"]

        # 1. 非法上下文窗口值（0、负数、非数字、bool）必须在任何外网拉取前直接返回 400
        guard_client = AsyncMock()
        guard_client.__aenter__.return_value = guard_client
        guard_client.__aexit__.return_value = None
        guard_client.models.list = AsyncMock()
        with patch("trivae.interfaces.web.admin_model_probe.AsyncOpenAI", return_value=guard_client):
            for bad in ("0", "-128000", "128k", True):
                resp = client.post(
                    "/api/admin/models",
                    json={
                        "revision": rev, "edit": False,
                        "profile": {
                            "id": "bad-ctx", "provider": "openai-compatible", "model": "deepseek-v4.1-flash",
                            "base_url": "https://api.example.test/v1", "api_key": "sk-test-ctx",
                            "model_context_window_tokens": bad,
                        },
                    },
                )
                assert resp.status_code == 400
        assert guard_client.models.list.await_count == 0

        # 2. 留空保存时自动提取服务商 /models 的 context_length=128000 到 capabilities（不污染 parameters）
        auto_client = AsyncMock()
        auto_client.__aenter__.return_value = auto_client
        auto_client.__aexit__.return_value = None
        auto_client.models.list = AsyncMock(
            return_value=SimpleNamespace(data=[{"id": "deepseek-v4.1-flash", "context_length": 128_000}])
        )
        with patch("trivae.interfaces.web.admin_model_probe.AsyncOpenAI", return_value=auto_client):
            saved_auto = client.post(
                "/api/admin/models",
                json={
                    "revision": rev, "edit": False,
                    "profile": {
                        "id": "relay-ds", "provider": "openai-compatible", "model": "deepseek-v4.1-flash",
                        "base_url": "https://api.example.test/v1", "api_key": "sk-test-ctx",
                    },
                },
            )
        assert saved_auto.status_code == 200
        assert auto_client.models.list.await_count == 1
        by_id = {p["id"]: p for p in saved_auto.json()["model_profiles"]}
        assert by_id["relay-ds"]["model_context_window_tokens"] is None
        assert by_id["relay-ds"]["discovered_context_window_tokens"] == 128_000
        assert by_id["relay-ds"]["effective_context_window_tokens"] == 128_000
        raw_auto = yaml.safe_load(catalog.read_text(encoding="utf-8"))["models"]["relay-ds"]
        assert raw_auto["capabilities"]["context_window_tokens"] == 128_000
        assert "parameters" not in raw_auto

        # 3. 服务商声明变更为 64000 后调用 /api/admin/models/sync，必须更新 capabilities 且 changed=True
        clear_discovery_cache()
        sync_client = AsyncMock()
        sync_client.__aenter__.return_value = sync_client
        sync_client.__aexit__.return_value = None
        sync_client.models.list = AsyncMock(
            return_value=SimpleNamespace(data=[{"id": "deepseek-v4.1-flash", "context_length": 64_000}])
        )
        with (
            patch("trivae.interfaces.web.admin_model_probe.AsyncOpenAI", return_value=sync_client),
            patch("trivae.interfaces.web.admin_models.ChatGPTAuthManager") as mgr_cls,
        ):
            mgr = mgr_cls.return_value
            mgr.list_models = AsyncMock(return_value=[])
            mgr.aclose = AsyncMock()
            synced = client.post("/api/admin/models/sync", json={"revision": saved_auto.json()["catalog_revision"]})
        assert synced.status_code == 200
        assert synced.json()["sync"]["changed"] is True
        assert sync_client.models.list.await_count >= 1
        synced_item = {p["id"]: p for p in synced.json()["model_profiles"]}["relay-ds"]
        assert synced_item["discovered_context_window_tokens"] == 64_000
        assert synced_item["effective_context_window_tokens"] == 64_000

        # 4. 手动设置 200000 覆盖服务商声明；再次清空后回退到 capabilities.context_window_tokens=64000
        clear_discovery_cache()
        with patch("trivae.interfaces.web.admin_model_probe.AsyncOpenAI", return_value=sync_client):
            manual = client.post(
                "/api/admin/models",
                json={
                    "revision": synced.json()["catalog_revision"], "edit": True,
                    "profile": {
                        "id": "relay-ds", "provider": "openai-compatible", "model": "deepseek-v4.1-flash",
                        "base_url": "https://api.example.test/v1", "api_key": "",
                        "model_context_window_tokens": "200000",
                    },
                },
            )
        assert manual.status_code == 200
        manual_item = {p["id"]: p for p in manual.json()["model_profiles"]}["relay-ds"]
        assert manual_item["model_context_window_tokens"] == 200_000
        assert manual_item["discovered_context_window_tokens"] == 64_000
        assert manual_item["effective_context_window_tokens"] == 200_000

        clear_discovery_cache()
        with patch("trivae.interfaces.web.admin_model_probe.AsyncOpenAI", return_value=sync_client):
            cleared = client.post(
                "/api/admin/models",
                json={
                    "revision": manual.json()["catalog_revision"], "edit": True,
                    "profile": {
                        "id": "relay-ds", "provider": "openai-compatible", "model": "deepseek-v4.1-flash",
                        "base_url": "https://api.example.test/v1", "api_key": "",
                        "model_context_window_tokens": "",
                    },
                },
            )
        assert cleared.status_code == 200
        cleared_item = {p["id"]: p for p in cleared.json()["model_profiles"]}["relay-ds"]
        assert cleared_item["model_context_window_tokens"] is None
        assert cleared_item["discovered_context_window_tokens"] == 64_000
        assert cleared_item["effective_context_window_tokens"] == 64_000

        # 5. 环境变量 TRIVAE_MODEL_CONTEXT_WINDOW_TOKENS 覆盖必须同步反映在后台 effective_context_window_tokens 中
        monkeypatch.setenv("TRIVAE_MODEL_CONTEXT_WINDOW_TOKENS", "32000")
        env_cfg = {p["id"]: p for p in client.get("/api/admin/config").json()["model_profiles"]}
        assert env_cfg["relay-ds"]["effective_context_window_tokens"] == 32_000

        # 6. capabilities 仅含 context_window_tokens 时不得屏蔽旧版内置推理强度回退；显式空列表仍保持空集合
        monkeypatch.delenv("TRIVAE_MODEL_CONTEXT_WINDOW_TOKENS", raising=False)
        raw_doc = yaml.safe_load(catalog.read_text(encoding="utf-8"))
        raw_doc["models"]["deepseek-flash"]["capabilities"] = {"context_window_tokens": 1_000_000}
        catalog.write_text(yaml.safe_dump(raw_doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
        legacy_item = {p["id"]: p for p in client.get("/api/admin/config").json()["model_profiles"]}["deepseek-flash"]
        assert legacy_item["supported_reasoning_efforts"] == ["low", "high", "max"]
        assert legacy_item["default_reasoning_effort"] == "high"
        assert legacy_item["discovered_context_window_tokens"] == 1_000_000

        raw_doc["models"]["deepseek-flash"]["capabilities"] = {
            "supported_reasoning_efforts": [],
            "context_window_tokens": 1_000_000,
        }
        catalog.write_text(yaml.safe_dump(raw_doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
        explicit_empty_item = {p["id"]: p for p in client.get("/api/admin/config").json()["model_profiles"]}["deepseek-flash"]
        assert explicit_empty_item["supported_reasoning_efforts"] == []
        assert explicit_empty_item["default_reasoning_effort"] is None
    finally:
        clear_discovery_cache()
        client.close()
        app.close()
