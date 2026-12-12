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
