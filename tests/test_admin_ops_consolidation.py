"""Web UI 运维控制台补全回归：日报触发/续跑/补发/定时暂停、向量重建/续建、单模型测试/删除、Trace 导出与导入诊断。"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from fastapi.testclient import TestClient

from tests.test_ingestion import make_message, write_export
from trivae.bootstrap.application import create_application
from trivae.bootstrap.digest import digest_lock, run_daily_digest
from trivae.data.ingestion.importer import SharedImporter
from trivae.data.storage.sqlite import SQLiteCanonicalStore
from trivae.data.storage.sqlite_digest import SQLiteDigestState
from trivae.digest.contracts import TIMEZONE
from trivae.digest.mail import MailSettings
from trivae.interfaces.web.server import create_web_app
from trivae.observability.contracts import NormalizedQueryEvent
from trivae.retrieval.semantic.builder import semantic_write_lock
from trivae.retrieval.semantic.contracts import EmbeddingModelIdentity, SemanticIndexStorageError


def _wait_until(predicate, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.03)
    raise AssertionError("condition not met before timeout")


def _write_models_yaml(path: Path) -> Path:
    data = {
        "models": {
            "deepseek-flash": {
                "provider": "deepseek",
                "model": "deepseek-flash",
                "base_url": "https://api.deepseek.com",
                "auth": {"type": "api_key", "env": "DEEPSEEK_API_KEY"},
            },
            "custom-api": {
                "provider": "openai-compatible",
                "model": "qwen-test",
                "base_url": "https://api.example.com/v1",
                "auth": {"type": "api_key", "env": "CUSTOM_API_KEY"},
            },
            "gpt-plus": {
                "selectable": False,
                "provider": "chatgpt-plan",
                "model": "gpt-6.1-sol",
                "auth": {"type": "chatgpt_oauth"},
            },
        },
        "defaults": {"web": "deepseek-flash", "query": "deepseek-flash"},
        "evaluation": {"agent": "deepseek-flash", "judge": "gpt-plus"},
    }
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


@pytest.fixture()
def admin_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "trivae.sqlite3"
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    now_ms = int(datetime.now(TIMEZONE).timestamp() * 1000)
    export = write_export(
        raw_dir,
        "技术群(10001).json",
        [make_message("m1", 1, now_ms - 60_000, "推荐开源项目 https://github.com/example/trivae 很实用")],
        chat_name="技术群",
        peer_uid="10001",
        version="0.1.0",
    )
    with SQLiteCanonicalStore(db_path) as store:
        SharedImporter(store).import_paths((export,))

    models_path = _write_models_yaml(tmp_path / "models.yaml")
    monkeypatch.setenv("TRIVAE_MODELS_CONFIG", str(models_path))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek-test")
    monkeypatch.setenv("CUSTOM_API_KEY", "sk-custom-test")
    monkeypatch.setenv("TRIVAE_ADMIN_DISABLE_MAIL_ENV_FILES", "1")
    for key in (
        "TRIVAE_SMTP_HOST", "TRIVAE_SMTP_PORT", "TRIVAE_SMTP_USERNAME",
        "TRIVAE_SMTP_PASSWORD", "TRIVAE_MAIL_FROM", "TRIVAE_MAIL_TO",
    ):
        monkeypatch.delenv(key, raising=False)

    app_core = create_application(db_path)
    web_app = create_web_app(app_core, host="127.0.0.1", admin_password=None)
    client = TestClient(web_app)
    try:
        yield client, db_path, models_path, app_core
    finally:
        client.close()
        app_core.close()


def test_digest_schedule_pause_blocks_only_scheduled_runs(admin_env, tmp_path: Path) -> None:
    client, db_path, _, _ = admin_env

    status = client.get("/api/admin/digests/status")
    assert status.status_code == 200
    assert status.json()["schedule_paused"] is False
    assert not db_path.with_name("trivae.digest.sqlite3").exists()

    assert client.patch("/api/admin/config", json={"digest": {"schedule_paused": "yes"}}).status_code == 400
    toggled = client.patch("/api/admin/config", json={"digest": {"schedule_paused": True}})
    assert toggled.status_code == 200
    assert toggled.json()["config"]["digest"]["schedule_paused"] is True

    overview = client.get("/api/admin/overview")
    assert overview.status_code == 200
    assert overview.json()["digest"]["schedule_paused"] is True

    import asyncio

    mail = MailSettings("smtp.example.com", 465, "bot@example.com", "secret", "me@example.com")
    state_path = db_path.with_name("trivae.digest.sqlite3")
    skipped = asyncio.run(
        run_daily_digest(db_path, state_path, tmp_path / "digests", mail, scheduled=True)
    )
    assert skipped == {"status": "schedule_paused"}
    assert not state_path.exists()


def test_digest_mail_isolation_never_falls_back_to_alert_env(admin_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _, _, _ = admin_env
    monkeypatch.delenv("TRIVAE_ADMIN_DISABLE_MAIL_ENV_FILES", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env.alert").write_text(
        "TRIVAE_SMTP_HOST=smtp.alert.example\nTRIVAE_SMTP_USERNAME=alert@example.com\n"
        "TRIVAE_SMTP_PASSWORD=pw\nTRIVAE_MAIL_FROM=alert@example.com\nTRIVAE_MAIL_TO=alert-only@example.com\n",
        encoding="utf-8",
    )
    # 仅有 .env.alert 时，日报接口不得误用告警收件人
    st = client.get("/api/admin/digests/status").json()
    assert st["mail_configured"] is False
    assert st["recipient"] is None
    assert client.post("/api/admin/digests/run", json={}).status_code == 400

    # .env.digest 存在但损坏时显式报错，不回退到 .env.alert
    (tmp_path / ".env.digest").write_text("INVALID_LINE_WITHOUT_EQUALS\n", encoding="utf-8")
    st_bad = client.get("/api/admin/digests/status").json()
    assert st_bad["mail_configured"] is False
    assert st_bad["mail_error"]


def test_digest_preview_isolated_from_formal_lock_and_uses_report_day(admin_env) -> None:
    client, db_path, _, _ = admin_env
    state_path = db_path.with_name("trivae.digest.sqlite3")

    assert client.post("/api/admin/digests/preview", json={"date": "not-a-date"}).status_code == 400

    fake_report = {
        "run_id": "preview-test",
        "window_start": "2026-12-20T00:00:00+08:00",
        "window_end": "2026-12-21T00:00:00+08:00",
        "group_count": 1,
        "root_message_count": 1,
        "batch_count": 1,
        "revision": 1,
        "items": [{"category": "tools", "title": "开源项目", "summary": "实用", "why_it_matters": "", "action": "", "sources": []}],
        "sources": {},
    }

    async def fake_generate(_db: Path, directory: Path, *, run_id: str, **_kwargs):
        directory.mkdir(parents=True, exist_ok=True)
        payload = {**fake_report, "run_id": run_id}
        (directory / "report.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return payload

    # 正式日报锁被占用时，预览独立执行不阻塞且不报 409；而正式 run 仍正确报 409
    with digest_lock(state_path):
        busy_status = client.get("/api/admin/digests/status").json()
        assert busy_status["job"]["external_running"] is True
        with patch("trivae.interfaces.web.admin_digest.generate_report", side_effect=fake_generate):
            resp = client.post("/api/admin/digests/preview", json={"date": "2026-12-20"})
            assert resp.status_code == 202
            run_id = resp.json()["job"]["run_id"]
            _wait_until(lambda: not client.get("/api/admin/digests/status").json()["job"]["running"])

    st = client.get("/api/admin/digests/status").json()
    assert st["job"]["last_error"] is None
    assert st["job"]["last_result"]["status"] == "preview"
    matched = next(r for r in st["runs"] if r["run_id"] == run_id)
    assert matched["day"] == "2026-12-20"
    public_list = client.get("/api/digests").json()["items"]
    assert any(item["run_id"] == run_id and item["day"] == "2026-12-20" for item in public_list)


def test_digest_run_resume_and_send_contracts(admin_env, monkeypatch: pytest.MonkeyPatch) -> None:
    client, db_path, _, _ = admin_env
    # 未配置 SMTP 时正式运行立即 400，不启动后台任务
    assert client.post("/api/admin/digests/run", json={}).status_code == 400

    monkeypatch.setenv("TRIVAE_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("TRIVAE_SMTP_PORT", "465")
    monkeypatch.setenv("TRIVAE_SMTP_USERNAME", "bot@example.com")
    monkeypatch.setenv("TRIVAE_SMTP_PASSWORD", "app-pass")
    monkeypatch.setenv("TRIVAE_MAIL_FROM", "bot@example.com")
    monkeypatch.setenv("TRIVAE_MAIL_TO", "owner@example.com")

    state_path = db_path.with_name("trivae.digest.sqlite3")
    report_dir = db_path.parent / "digests" / "20261222-220000-fail"
    report_dir.mkdir(parents=True, exist_ok=True)
    # 待补发 2026-12-21 发送后水位将为 1，因此 2026-12-22 失败任务以 after_revision=1、revision=2 落盘快照。
    (report_dir / "inventory.json").write_text(
        json.dumps({"revision": 2, "after_revision": 1, "messages": []}),
        encoding="utf-8",
    )
    state = SQLiteDigestState(state_path)
    state.create("20261222-220000-fail", "2026-12-22", 1000, 2000, report_dir, "2026-12-22T22:00:00+08:00")
    state.update("20261222-220000-fail", "generation_failed", error="HTTP 402")

    ready_dir = db_path.parent / "digests" / "20261221-220000-ready"
    ready_dir.mkdir(parents=True, exist_ok=True)
    (ready_dir / "report.json").write_text(
        json.dumps(
            {
                "run_id": "20261221-220000-ready",
                "delivery_day": "2026-12-21",
                "window_start": "2026-12-20T22:00:00+08:00",
                "window_end": "2026-12-21T22:00:00+08:00",
                "group_count": 1,
                "root_message_count": 1,
                "revision": 1,
                "items": [],
                "sources": {},
                "missing_forward_paths": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    state.create("20261221-220000-ready", "2026-12-21", 500, 1000, ready_dir, "2026-12-21T22:00:00+08:00")
    state.update("20261221-220000-ready", "send_not_submitted", revision=1, error="SMTP timeout")
    state.close()

    runs = {r["run_id"]: r for r in client.get("/api/admin/digests/status").json()["runs"]}
    # 存在跨日待补发任务时禁止续跑其他失败任务，防止重复投递；补发完成后才恢复可续跑。
    assert runs["20261222-220000-fail"]["can_resume"] is False
    assert runs["20261222-220000-fail"]["can_send"] is False
    assert runs["20261221-220000-ready"]["can_resume"] is False
    assert runs["20261221-220000-ready"]["can_send"] is True

    # 错误状态及跨日待发期间均拒绝
    assert client.post("/api/admin/digests/20261221-220000-ready/resume", json={}).status_code == 409
    assert client.post("/api/admin/digests/20261222-220000-fail/resume", json={}).status_code == 409
    assert client.post("/api/admin/digests/20261222-220000-fail/send").status_code == 409

    with patch("trivae.bootstrap.digest.send_digest_mail", return_value="<msg-1@example.com>"):
        send_resp = client.post("/api/admin/digests/20261221-220000-ready/send")
        assert send_resp.status_code == 202
        _wait_until(lambda: not client.get("/api/admin/digests/status").json()["job"]["running"])
    assert client.get("/api/admin/digests/status").json()["job"]["last_result"]["status"] == "sent"
    assert client.post("/api/admin/digests/20261221-220000-ready/send").status_code == 409

    runs_ready_to_resume = {r["run_id"]: r for r in client.get("/api/admin/digests/status").json()["runs"]}
    assert runs_ready_to_resume["20261222-220000-fail"]["can_resume"] is True

    async def fake_resume_gen(_db: Path, directory: Path, *, run_id: str, **_kwargs):
        return {
            "run_id": run_id,
            "window_start": "2026-12-21T22:00:00+08:00",
            "window_end": "2026-12-22T22:00:00+08:00",
            "group_count": 1,
            "root_message_count": 1,
            "revision": 2,
            "items": [],
            "sources": {},
            "missing_forward_paths": [],
        }

    with (
        patch("trivae.bootstrap.digest.generate_report", side_effect=fake_resume_gen),
        patch("trivae.bootstrap.digest.send_digest_mail", return_value="<msg-2@example.com>"),
    ):
        resume_resp = client.post("/api/admin/digests/20261222-220000-fail/resume", json={})
        assert resume_resp.status_code == 202
        _wait_until(lambda: not client.get("/api/admin/digests/status").json()["job"]["running"])
    assert client.get("/api/admin/digests/status").json()["job"]["last_result"]["status"] == "sent"


def test_digest_superseded_and_already_sent_runs_are_not_resumable(
    admin_env, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from trivae.bootstrap.digest import resume_and_deliver_report

    client, db_path, _, _ = admin_env
    monkeypatch.setenv("TRIVAE_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("TRIVAE_SMTP_PORT", "465")
    monkeypatch.setenv("TRIVAE_SMTP_USERNAME", "bot@example.com")
    monkeypatch.setenv("TRIVAE_SMTP_PASSWORD", "app-pass")
    monkeypatch.setenv("TRIVAE_MAIL_FROM", "bot@example.com")
    monkeypatch.setenv("TRIVAE_MAIL_TO", "owner@example.com")
    mail = MailSettings("smtp.example.com", 465, "bot@example.com", "app-pass", "bot@example.com", "owner@example.com")

    state_path = db_path.with_name("trivae.digest.sqlite3")
    base_dir = db_path.parent / "digests" / "20261220-220000-base"
    old_dir = db_path.parent / "digests" / "20261221-220000-old"
    day21_dir = db_path.parent / "digests" / "20261222-003000-day21"
    day22_dir = db_path.parent / "digests" / "20261222-220000-day22"
    missing_inv_dir = db_path.parent / "digests" / "20261223-220000-missing"
    for folder in (base_dir, old_dir, day21_dir, day22_dir, missing_inv_dir):
        folder.mkdir(parents=True, exist_ok=True)
    # 两个跨日失败任务基于同一已发送水位 10：(10, 15] 与 (10, 20]；missing_inv_dir 缺少 inventory.json。
    (old_dir / "inventory.json").write_text(json.dumps({"revision": 12, "after_revision": 10, "messages": []}), encoding="utf-8")
    (day21_dir / "inventory.json").write_text(json.dumps({"revision": 15, "after_revision": 10, "messages": []}), encoding="utf-8")
    (day22_dir / "inventory.json").write_text(json.dumps({"revision": 20, "after_revision": 10, "messages": []}), encoding="utf-8")

    state = SQLiteDigestState(state_path)
    state.create("20261220-220000-base", "2026-12-20", 0, 1000, base_dir, "2026-12-20T22:00:00+08:00")
    state.update("20261220-220000-base", "sent", revision=10, sent_at="2026-12-20T22:02:00+08:00")
    state.create("20261221-220000-old", "2026-12-21", 1000, 2000, old_dir, "2026-12-21T22:00:00+08:00")
    state.update("20261221-220000-old", "generation_failed", error="length limit")
    state.create("20261222-003000-day21", "2026-12-21", 1000, 3000, day21_dir, "2026-12-22T00:30:00+08:00")
    state.update("20261222-003000-day21", "generation_failed", error="HTTP 402")
    state.create("20261222-220000-day22", "2026-12-22", 1000, 4000, day22_dir, "2026-12-22T22:00:00+08:00")
    state.update("20261222-220000-day22", "generation_failed", error="timeout")
    state.create("20261223-220000-missing", "2026-12-23", 1000, 5000, missing_inv_dir, "2026-12-23T22:00:00+08:00")
    state.update("20261223-220000-missing", "generation_failed", error="crashed before snapshot")
    state.close()

    runs = {r["run_id"]: r for r in client.get("/api/admin/digests/status").json()["runs"]}
    # 同日旧失败与缺少 inventory.json 的任务不可续跑；最新且起点匹配水位的任务（即使尚未生成 trace.jsonl）可续跑
    assert runs["20261221-220000-old"]["can_resume"] is False
    assert runs["20261223-220000-missing"]["can_resume"] is False
    assert runs["20261222-003000-day21"]["can_resume"] is True
    assert runs["20261222-220000-day22"]["can_resume"] is True
    assert client.post("/api/admin/digests/20261221-220000-old/resume", json={}).status_code == 409
    assert client.post("/api/admin/digests/20261223-220000-missing/resume", json={}).status_code == 409
    with pytest.raises(ValueError, match="缺少有效的数据快照"):
        asyncio.run(resume_and_deliver_report(db_path, state_path, "20261223-220000-missing", mail))

    # 跨日待发邮件存在时（如 day22 进入 send_failed），必须阻止续跑其他日期的旧任务，防止重复投递
    state = SQLiteDigestState(state_path)
    state.update("20261222-220000-day22", "send_failed", revision=20, error="SMTP reset")
    state.close()
    runs_pending = {r["run_id"]: r for r in client.get("/api/admin/digests/status").json()["runs"]}
    assert runs_pending["20261222-003000-day21"]["can_resume"] is False
    assert client.post("/api/admin/digests/20261222-003000-day21/resume", json={}).status_code == 409
    with pytest.raises(ValueError, match="待发送或待确认"):
        asyncio.run(resume_and_deliver_report(db_path, state_path, "20261222-003000-day21", mail))

    # 恢复 day22 为 generation_failed，若 day21 续跑成功并推进已发送水位至 15，
    # 原基于水位 10 的 day22 (10, 20] 与新水位 15 起点不再一致，Web 和 CLI 必须统一拒绝
    state = SQLiteDigestState(state_path)
    state.update("20261222-220000-day22", "generation_failed", error="timeout")
    state.update("20261222-003000-day21", "sent", revision=15, sent_at="2026-12-22T01:00:00+08:00")
    state.close()

    runs_after = {r["run_id"]: r for r in client.get("/api/admin/digests/status").json()["runs"]}
    assert runs_after["20261222-220000-day22"]["can_resume"] is False
    assert client.post("/api/admin/digests/20261222-220000-day22/resume", json={}).status_code == 409
    with pytest.raises(ValueError, match="原快照起点不一致"):
        asyncio.run(resume_and_deliver_report(db_path, state_path, "20261222-220000-day22", mail))


def test_semantic_rebuild_with_concurrent_write_and_cross_process_lock(admin_env) -> None:
    client, db_path, _, _ = admin_env
    # 非字符串 mode 返回 400，不抛 500 TypeError
    assert client.post("/api/admin/semantic/update", json={"mode": "invalid"}).status_code == 400
    assert client.post("/api/admin/semantic/update", json={"mode": ["rebuild"]}).status_code == 400

    semantic_path = db_path.with_name("trivae.semantic.sqlite3")

    class ConcurrentWriteProvider:
        def __init__(self, target_db: Path) -> None:
            self._target_db = target_db
            self.identity = EmbeddingModelIdentity(
                provider="test",
                model="fake-embed",
                dimension=4,
                pooling="last_token",
                normalized=True,
                query_instruction="test",
            )
            self.document_batch_size = 8
            self.mutated = False

        def preload(self) -> None:
            if not self.mutated:
                self.mutated = True
                # 模拟重建过程中 OneBot 并发向主库提交新消息
                with sqlite3.connect(self._target_db) as conn:
                    conn.execute(
                        "UPDATE trivae_derived_meta SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) "
                        "WHERE key = 'canonical_revision'"
                    )

        def embed_documents(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

        def embed_query(self, text: str) -> list[float]:
            return [1.0, 0.0, 0.0, 0.0]

        def close(self) -> None:
            pass

    # 外部进程持有向量写锁时，Web 立即拒绝启动并暴露 external_running=True
    with semantic_write_lock(semantic_path):
        st_busy = client.get("/api/admin/semantic/update").json()
        assert st_busy["external_running"] is True
        r_blocked = client.post("/api/admin/semantic/update", json={"mode": "rebuild"})
        assert r_blocked.status_code == 200
        assert r_blocked.json()["started"] is False

    # 真实 SemanticIndexBuilder + read_snapshot 在并发主库 revision 增长下仍可完整重建并通过完整性校验
    provider = ConcurrentWriteProvider(db_path)
    orig_create = create_application

    def _patched_create(path: Path, **kwargs):
        return orig_create(path, semantic_provider=provider, **kwargs)

    with patch("trivae.interfaces.web.admin_ops.create_application", side_effect=_patched_create):
        r1 = client.post("/api/admin/semantic/update", json={"mode": "rebuild"})
        assert r1.status_code == 200
        assert r1.json()["started"] is True
        assert r1.json()["job"]["mode"] == "rebuild"
        _wait_until(lambda: not client.get("/api/admin/semantic/update").json()["running"])

    final_st = client.get("/api/admin/semantic/update").json()
    assert provider.mutated is True
    assert final_st["last_error"] is None
    assert final_st["last_result"]["status"] == "completed"
    assert final_st["last_result"]["integrity_status"] == "valid"
    assert final_st["last_result"]["embedded_chunks"] >= 1
    assert final_st["last_result"]["reused_chunks"] == 0

    # 直接调用 builder.rebuild 时若锁已被其他线程/进程持有则抛出 SemanticIndexStorageError
    import threading

    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def _hold_external_lock() -> None:
        with semantic_write_lock(semantic_path):
            lock_acquired.set()
            release_lock.wait(timeout=5.0)

    holder = threading.Thread(target=_hold_external_lock, daemon=True)
    holder.start()
    assert lock_acquired.wait(timeout=3.0)
    try:
        with orig_create(db_path, semantic_provider=provider) as direct_app:
            with pytest.raises(SemanticIndexStorageError):
                direct_app.rebuild_semantic_index()
    finally:
        release_lock.set()
        holder.join(timeout=3.0)


def test_model_single_profile_check_and_safe_delete(admin_env, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _, models_path, _ = admin_env
    cfg = client.get("/api/admin/config").json()
    rev = cfg["catalog_revision"]

    # 单模型连接测试：可测非网页模型，拒绝不可选模型
    with patch("trivae.interfaces.web.admin_models.OpenAIAgentsRuntimeAdapter", autospec=True) as adapter:
        adapter.return_value.complete_text_with_observation.return_value.content = "OK"
        ok = client.post("/api/admin/models/check", json={"profile_id": "custom-api"})
        assert ok.status_code == 200
        assert ok.json() == {"model": "qwen-test"}
        assert adapter.call_args.kwargs["settings"].model_name == "qwen-test"

        bad = client.post("/api/admin/models/check", json={"profile_id": "gpt-plus"})
        assert bad.status_code == 400

    # 旧部署未保存 channels 时，TRIVAE_MODEL_ID 正在使用的模型（即使凭据暂时缺失）也必须受删除保护
    monkeypatch.setenv("TRIVAE_MODEL_ID", "custom-api")
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
    env_blocked = client.delete(f"/api/admin/models/custom-api?revision={rev}")
    assert env_blocked.status_code == 400
    assert "网页对话" in env_blocked.json()["detail"]
    monkeypatch.setenv("CUSTOM_API_KEY", "sk-custom-test")
    monkeypatch.delenv("TRIVAE_MODEL_ID", raising=False)

    # 引用保护：内置默认模型、不可选模型、被群规则占用的模型均禁止删除
    assert client.delete(f"/api/admin/models/deepseek-flash?revision={rev}").status_code == 400
    assert client.delete(f"/api/admin/models/gpt-plus?revision={rev}").status_code == 400

    client.patch("/api/admin/groups/10001", json={"model_id": "custom-api"})
    blocked = client.delete(f"/api/admin/models/custom-api?revision={rev}")
    assert blocked.status_code == 400
    assert "10001" in blocked.json()["detail"]

    # 新增一个带独立密钥文件的模型，再验证版本冲突与成功删除+密钥清理
    added = client.post(
        "/api/admin/models",
        json={
            "revision": rev,
            "edit": False,
            "profile": {
                "id": "temp-model",
                "provider": "openai-compatible",
                "model": "temp-v1",
                "base_url": "https://api.temp.example/v1",
                "api_key": "sk-temp-12345",
            },
        },
    )
    assert added.status_code == 200
    new_rev = added.json()["catalog_revision"]
    keys_dir = models_path.parent / ".trivae-keys"
    key_files = list(keys_dir.iterdir())
    assert len(key_files) == 1

    # 旧 revision 报 409
    assert client.delete(f"/api/admin/models/temp-model?revision={rev}").status_code == 409

    deleted = client.delete(f"/api/admin/models/temp-model?revision={new_rev}")
    assert deleted.status_code == 200
    assert all(p["id"] != "temp-model" for p in deleted.json()["model_profiles"])
    assert list(keys_dir.iterdir()) == []


def test_trace_export_and_import_diagnostics_and_auth_gate(admin_env, tmp_path: Path) -> None:
    client, db_path, _, app_core = admin_env
    app_core._trace_store.create_trace("trace-export-test", "req-1", "normal", "2026-12-22T12:00:00+08:00")
    app_core._trace_store.append_event(
        NormalizedQueryEvent(
            schema_version=1,
            event_id="ev-1",
            trace_id="trace-export-test",
            request_id="req-1",
            sequence=1,
            occurred_at="2026-12-22T12:00:00+08:00",
            observed_at="2026-12-22T12:00:00+08:00",
            stage="query",
            operation="query_run",
            phase="started",
            operation_id="op-1",
            parent_operation_id=None,
            outcome=None,
            duration_ms=None,
            limitations=(),
            payload={"query": "测试提问"},
            failure=None,
        )
    )
    app_core._trace_store.mark_terminal("trace-export-test", "completed", "2026-12-22T12:00:02+08:00")

    tr_resp = client.get("/api/admin/traces/trace-export-test/export?view=transcript")
    assert tr_resp.status_code == 200
    assert "text/plain" in tr_resp.headers["content-type"]
    assert "trace-export-test.transcript.log" in tr_resp.headers["content-disposition"]
    assert "trace_id: trace-export-test" in tr_resp.text

    raw_resp = client.get("/api/admin/traces/trace-export-test/export?view=raw")
    assert raw_resp.status_code == 200
    assert "RAW TRACE EVENTS" in raw_resp.text
    assert client.get("/api/admin/traces/trace-export-test/export?view=raw&context=full").status_code == 400
    assert client.get("/api/admin/traces/missing-trace/export").status_code == 404

    diag = client.get("/api/admin/imports/diagnostics")
    assert diag.status_code == 200
    payload = diag.json()
    assert payload["total"] >= 1
    assert payload["batches"][0]["inserted_count"] == 1

    # 密码保护下所有新增管理接口都拒绝未登录访问
    locked_app = create_application(db_path)
    try:
        locked_client = TestClient(create_web_app(locked_app, host="0.0.0.0", admin_password="secret-pw"))
        assert locked_client.get("/api/admin/digests/status").status_code == 401
        assert locked_client.post("/api/admin/digests/preview", json={}).status_code == 401
        assert locked_client.delete("/api/admin/models/custom-api?revision=x").status_code == 401
        assert locked_client.get("/api/admin/traces/trace-export-test/export").status_code == 401
        assert locked_client.get("/api/admin/imports/diagnostics").status_code == 401
        locked_client.close()
    finally:
        locked_app.close()


def test_digest_preferences_group_priority_preview_resume_and_dismiss(admin_env) -> None:
    client, db_path, _, _ = admin_env

    # 1. 阅读偏好读写与校验
    assert client.patch("/api/admin/config", json={"digest": {"preferences": 123}}).status_code == 400
    assert client.patch("/api/admin/config", json={"digest": {"preferences": "x" * 4001}}).status_code == 400
    saved_prefs = client.patch("/api/admin/config", json={"digest": {"preferences": "  关注资源链接与工程实操  "}})
    assert saved_prefs.status_code == 200
    assert saved_prefs.json()["config"]["digest"]["preferences"] == "关注资源链接与工程实操"
    assert client.get("/api/admin/digests/status").json()["preferences"] == "关注资源链接与工程实操"

    # 2. 群聊重点关注档位读写与校验
    assert client.patch("/api/admin/groups/10001", json={"digest_priority": "high"}).status_code == 400
    prio_resp = client.patch("/api/admin/groups/10001", json={"digest_priority": "priority"})
    assert prio_resp.status_code == 200
    assert prio_resp.json()["rule"]["digest_priority"] == "priority"
    groups_payload = client.get("/api/admin/groups?include_stats=false").json()["groups"]
    g10001 = next(g for g in groups_payload if g["group_id"] == "10001")
    assert g10001["rule"]["digest_priority"] == "priority"

    # 3. 预览失败保留已跑完批次进度，无需 SMTP 配置即可断点续跑
    async def fail_preview(_db: Path, directory: Path, *, run_id: str, **_kwargs):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "inventory.json").write_text(
            json.dumps({"revision": 1, "after_revision": None, "messages": []}),
            encoding="utf-8",
        )
        (directory / "trace.jsonl").write_text(
            json.dumps({"stage": "batch-1", "event": "response", "content": '{"items":[]}', "observation": None}) + "\n",
            encoding="utf-8",
        )
        raise RuntimeError("simulated preview interruption")

    with patch("trivae.interfaces.web.admin_digest.generate_report", side_effect=fail_preview):
        start_resp = client.post("/api/admin/digests/preview", json={"date": "2026-12-22"})
        assert start_resp.status_code == 202
        preview_id = start_resp.json()["job"]["run_id"]
        _wait_until(lambda: not client.get("/api/admin/digests/status").json()["job"]["running"])

    st_after_fail = client.get("/api/admin/digests/status").json()
    failed_preview = next(r for r in st_after_fail["runs"] if r["run_id"] == preview_id)
    assert failed_preview["kind"] == "preview"
    assert failed_preview["status"] == "generation_failed"
    assert failed_preview["can_resume"] is True
    assert failed_preview["can_dismiss"] is True
    assert failed_preview["completed_batches"] == 1

    resumed_flags: list[bool] = []

    async def resume_preview(_db: Path, directory: Path, *, run_id: str, resume: bool = False, **_kwargs):
        resumed_flags.append(resume)
        payload = {
            "run_id": run_id, "window_start": "2026-12-22T00:00:00+08:00",
            "window_end": "2026-12-23T00:00:00+08:00", "group_count": 1,
            "root_message_count": 1, "batch_count": 1, "revision": 1, "items": [], "sources": {},
        }
        (directory / "report.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return payload

    with patch("trivae.interfaces.web.admin_digest.generate_report", side_effect=resume_preview):
        resume_resp = client.post(f"/api/admin/digests/{preview_id}/resume", json={})
        assert resume_resp.status_code == 202
        _wait_until(lambda: not client.get("/api/admin/digests/status").json()["job"]["running"])
    assert resumed_flags == [True]
    resumed_row = next(r for r in client.get("/api/admin/digests/status").json()["runs"] if r["run_id"] == preview_id)
    assert resumed_row["status"] == "preview" and resumed_row["has_report"] is True

    # 4. 忽略失败的正式任务和预览任务后不再展示在列表中；已发送任务禁止忽略
    state_path = db_path.with_name("trivae.digest.sqlite3")
    fail_dir = db_path.parent / "digests" / "20261221-fail-formal"
    fail_dir.mkdir(parents=True, exist_ok=True)
    state = SQLiteDigestState(state_path)
    state.create("20261221-fail-formal", "2026-12-21", 1000, 2000, fail_dir, "2026-12-21T22:00:00+08:00")
    state.update("20261221-fail-formal", "generation_failed", error="timeout")
    state.create("20261220-sent-formal", "2026-12-20", 500, 1000, fail_dir, "2026-12-20T22:00:00+08:00")
    state.update("20261220-sent-formal", "sent", revision=1, sent_at="2026-12-20T22:01:00+08:00")
    state.close()

    assert client.post("/api/admin/digests/20261220-sent-formal/dismiss").status_code == 409
    dismiss_resp = client.post("/api/admin/digests/20261221-fail-formal/dismiss")
    assert dismiss_resp.status_code == 200
    remaining_ids = {r["run_id"] for r in client.get("/api/admin/digests/status").json()["runs"]}
    assert "20261221-fail-formal" not in remaining_ids
    assert "20261220-sent-formal" in remaining_ids


def test_web_preview_real_generator_succeeds_resumes_and_does_not_leak_priority_ids(admin_env, tmp_path: Path) -> None:
    """走真实 generate_report + DigestGenerator：预览建目录不冲突、中断可续跑且前台详情不泄露未参与重点群 ID。"""

    from trivae.query.completion import CompletionObservation, CompletionProviderError, CompletionResult

    client, db_path, _, _ = admin_env
    # 导入第二个群形成 2 批，并把一个未参与本期消息的群 qq:77777 设为重点关注
    now_ms = int(datetime.now(TIMEZONE).timestamp() * 1000)
    raw2 = tmp_path / "raw2"
    raw2.mkdir()
    export2 = write_export(
        raw2, "二号群(10002).json",
        [make_message("m2", 1, now_ms - 30_000, "二号群分享 https://github.com/example/two")],
        chat_name="二号群", peer_uid="10002", version="0.1.0",
    )
    with SQLiteCanonicalStore(db_path) as store:
        SharedImporter(store).import_paths((export2,))
    assert client.patch("/api/admin/groups/77777", json={"digest_priority": "priority"}).status_code == 200

    # 1. 首次预览真实走 DigestGenerator，在第 2 批中断；验证无 FileExistsError 且精准记录 1 批进度
    call_count = 0
    fail_second = True

    async def fake_complete(_self, prompt: str, **_kwargs):
        nonlocal call_count
        call_count += 1
        if "当前群：技术群" in prompt:
            body = json.dumps({"items": [{
                "category": "tools", "title": "Trivae 项目", "summary": "开源项目推荐",
                "why_it_matters": "直接可用", "action": "",
                "sources": [{"id": "m1", "quote": "https://github.com/example/trivae"}],
            }]}, ensure_ascii=False)
            return CompletionResult(content=body, observation=CompletionObservation(finish_reason="stop"))
        if "当前群：二号群" in prompt:
            if fail_second:
                raise CompletionProviderError("HTTP 520")
            return CompletionResult(content='{"items":[]}', observation=CompletionObservation(finish_reason="stop"))
        synth = json.dumps({"items": [{
            "category": "tools", "title": "Trivae 项目", "summary": "开源项目推荐。",
            "why_it_matters": "直接可用。", "action": "", "sources": ["r1"],
        }]}, ensure_ascii=False)
        return CompletionResult(content=synth, observation=CompletionObservation(finish_reason="stop"))

    with patch("trivae.query.runtime.openai_adapter.OpenAIAgentsRuntimeAdapter.complete_text_with_observation", fake_complete):
        resp = client.post("/api/admin/digests/preview", json={})
        assert resp.status_code == 202
        preview_id = resp.json()["job"]["run_id"]
        _wait_until(lambda: not client.get("/api/admin/digests/status").json()["job"]["running"])

        st_failed = client.get("/api/admin/digests/status").json()
        assert "FileExistsError" not in (st_failed["job"]["last_error"] or "")
        failed_entry = next(r for r in st_failed["runs"] if r["run_id"] == preview_id)
        assert failed_entry["status"] == "generation_failed"
        assert failed_entry["can_resume"] is True
        assert failed_entry["completed_batches"] == 1

        # 2. 断点续跑预览：复用 batch-1，只补跑 batch-2 和 synthesis
        fail_second = False
        calls_before = call_count
        resume_resp = client.post(f"/api/admin/digests/{preview_id}/resume", json={})
        assert resume_resp.status_code == 202
        _wait_until(lambda: not client.get("/api/admin/digests/status").json()["job"]["running"])
        assert call_count - calls_before == 2

    # 3. 校验报告与前台只读详情不泄露未参与本期日报的重点群 ID（qq:77777）
    report_json = json.loads((db_path.parent / "digests" / preview_id / "report.json").read_text(encoding="utf-8"))
    assert report_json["priority_session_ids"] == []
    public_detail = client.get(f"/api/digests/{preview_id}")
    assert public_detail.status_code == 200
    detail_payload = public_detail.json()
    assert "priority_session_ids" not in detail_payload
    assert "77777" not in json.dumps(detail_payload)


def test_admin_digest_status_exposes_live_progress_and_clears_on_finish(admin_env) -> None:
    """运行中状态接口返回实时阶段与进度百分比数据，结束后清空 progress。"""

    import threading

    client, _, _, _ = admin_env
    entered = threading.Event()
    release = threading.Event()

    async def slow_preview(_db: Path, directory: Path, *, run_id: str, on_progress=None, **_kwargs):
        directory.mkdir(parents=True, exist_ok=True)
        if on_progress is not None:
            on_progress({
                "phase": "batch", "completed": 2, "total": 5, "batch_index": 3, "batch_count": 4,
                "group": "快乐的小奶龙", "reused_batches": 1, "message": "正在阅读第 3/4 批：快乐的小奶龙",
            })
        entered.set()
        release.wait(timeout=5)
        payload = {
            "run_id": run_id, "window_start": "2026-12-22T00:00:00+08:00",
            "window_end": "2026-12-23T00:00:00+08:00", "group_count": 1,
            "root_message_count": 1, "batch_count": 4, "revision": 1, "items": [], "sources": {},
        }
        (directory / "report.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return payload

    with patch("trivae.interfaces.web.admin_digest.generate_report", side_effect=slow_preview):
        resp = client.post("/api/admin/digests/preview", json={})
        assert resp.status_code == 202
        assert entered.wait(timeout=5)
        mid_status = client.get("/api/admin/digests/status").json()
        assert mid_status["job"]["running"] is True
        assert mid_status["job"]["progress"]["completed"] == 2
        assert mid_status["job"]["progress"]["total"] == 5
        assert mid_status["job"]["progress"]["group"] == "快乐的小奶龙"
        release.set()
        _wait_until(lambda: not client.get("/api/admin/digests/status").json()["job"]["running"])
    done_status = client.get("/api/admin/digests/status").json()
    assert done_status["job"]["progress"] is None
