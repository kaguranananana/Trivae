"""管理后台控制面、OneBot 热重载权限、Trace 透视与 Admin HTTP 鉴权测试。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from shutil import copyfile
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from trivae.bootstrap.application import create_application
from trivae.config.runtime_control import (
    RuntimeControlConfig,
    RuntimeControlError,
    resolve_effective_model_settings,
)
from trivae.config.runtime_control_store import RuntimeControlStore
from trivae.data.ingestion.onebot import OneBotIngestService
from trivae.interfaces.onebot_cli import create_onebot_app
from trivae.interfaces.onebot_group_reply import OneBotGroupReplyHandler
from trivae.interfaces.onebot_reply import OneBotPrivateReplyHandler
from trivae.interfaces.web.server import create_web_app
from trivae.interfaces.web.system_status import SystemStatusConfig
from trivae.observability.admin_reader import (
    list_traces_summary,
    parse_trace_source,
    project_trace_admin_detail,
    summarize_trace_usage,
)
from trivae.observability.collector import TraceCollector
from trivae.observability.sqlite import SQLiteTraceStore


def _make_group_mention_event(*, group_id: int, user_id: int, self_id: int = 99999, text: str = "今天聊了啥") -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": group_id,
        "user_id": user_id,
        "self_id": self_id,
        "message_id": 1001,
        "time": 1765411200,
        "message": [
            {"type": "at", "data": {"qq": str(self_id)}},
            {"type": "text", "data": {"text": f" {text}"}},
        ],
    }


def _make_private_event(*, user_id: int, self_id: int = 99999, text: str = "总结一下") -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "private",
        "user_id": user_id,
        "self_id": self_id,
        "message_id": 2002,
        "time": 1765411200,
        "message": [{"type": "text", "data": {"text": text}}],
    }


class AdminControlPlaneTests(unittest.TestCase):
    def test_runtime_control_store_persistence_validation_cross_reader_and_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "trivae.sqlite3"
            store_writer = RuntimeControlStore.for_canonical_database(db_path)
            store_reader = RuntimeControlStore.for_canonical_database(db_path)
            try:
                initial = store_reader.read_config()
                self.assertEqual(initial.version, 0)
                self.assertFalse(initial.onebot.reply_paused)

                saved = store_writer.update_config(
                    {
                        "models": {"web_model_id": "deepseek-flash", "max_tool_rounds": 4, "answer_calibration_enabled": False},
                        "onebot": {
                            "admin_user_ids": ["10001", "10002"],
                            "default_group_daily_limit": 2,
                            "groups": {
                                "88888": {
                                    "ingest_enabled": True,
                                    "reply_mode": "admins_only",
                                    "reply_allowlist_user_ids": ["10003"],
                                }
                            },
                        },
                    }
                )
                self.assertEqual(saved.version, 1)
                # 另一个连接应通过 PRAGMA data_version 立即看到最新配置。
                reloaded = store_reader.read_config()
                self.assertEqual(reloaded.version, 1)
                self.assertEqual(reloaded.models.web_model_id, "deepseek-flash")
                self.assertEqual(reloaded.models.max_tool_rounds, 4)
                self.assertFalse(reloaded.models.answer_calibration_enabled)
                self.assertEqual(reloaded.onebot.admin_user_ids, ("10001", "10002"))
                self.assertEqual(reloaded.onebot.groups["88888"].reply_mode, "admins_only")

                # 非法参数必须显式失败
                with self.assertRaises(RuntimeControlError):
                    store_writer.update_config({"models": {"web_model_id": "nonexistent-model"}})
                with self.assertRaises(RuntimeControlError):
                    store_writer.update_config({"onebot": {"groups": {"not-a-number": {"reply_mode": "everyone"}}}})
                with self.assertRaises(RuntimeControlError):
                    store_writer.update_config({"onebot": {"groups": {"88888": {"reply_mode": "invalid_mode"}}}})

                self.assertEqual(store_reader.read_config(), saved)
                reset = store_reader.save_config(RuntimeControlConfig())
                self.assertEqual(reset.version, 2)
                self.assertEqual(store_writer.read_config(), reset)
                self.assertEqual(reset.onebot.groups, {})
                self.assertIsNone(reset.models.web_model_id)
                paused = store_writer.update_config({"onebot": {"reply_paused": True}})
                self.assertEqual(paused.version, 3)
                self.assertEqual(store_reader.read_config(), paused)

                # 每日配额原子校验
                ok1, r1 = store_writer.check_and_record_daily_reply(
                    group_id="88888", user_id="10001", group_limit=2, user_limit=5, date_key="2026-12-11"
                )
                ok2, r2 = store_writer.check_and_record_daily_reply(
                    group_id="88888", user_id="10002", group_limit=2, user_limit=5, date_key="2026-12-11"
                )
                ok3, r3 = store_writer.check_and_record_daily_reply(
                    group_id="88888", user_id="10003", group_limit=2, user_limit=5, date_key="2026-12-11"
                )
                self.assertEqual((ok1, r1), (True, None))
                self.assertEqual((ok2, r2), (True, None))
                self.assertEqual((ok3, r3), (False, "group_daily_limit"))
                counts = store_reader.daily_reply_counts("2026-12-11")
                self.assertEqual(counts["groups"]["88888"], 2)

                # 系统事件记录与过滤
                store_writer.record_event(level="warning", category="onebot", message="测试告警事件", detail={"code": 1})
                events = store_reader.list_events(level="warning")
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["message"], "测试告警事件")
            finally:
                store_writer.close()
                store_reader.close()

    def test_resolve_effective_model_settings_supports_channel_and_group_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = RuntimeControlStore.for_canonical_database(Path(tmp) / "trivae.sqlite3")
            try:
                cfg = store.update_config(
                    {
                        "models": {
                            "web_model_id": "gpt-6.2-sol",
                            "onebot_model_id": "deepseek-flash",
                            "max_tool_rounds": 5,
                            "reasoning_effort": "high",
                            "answer_calibration_enabled": False,
                        },
                        "onebot": {"groups": {"123456": {"model_id": "gpt-plus"}}},
                    }
                )
                env = {"DEEPSEEK_API_KEY": "sk-test-placeholder"}
                web_settings = resolve_effective_model_settings(cfg, channel="web", environ=env)
                self.assertEqual(web_settings.model_name, "gpt-6.2-sol")
                self.assertEqual(web_settings.chatgpt_reasoning_effort, "high")
                self.assertEqual(web_settings.max_tool_rounds, 5)
                self.assertFalse(web_settings.answer_calibration_enabled)

                # DeepSeek 不支持 chatgpt_reasoning_effort，切换后不报错且清空该字段
                ob_settings = resolve_effective_model_settings(cfg, channel="onebot", group_id="999999", environ=env)
                self.assertEqual(ob_settings.model_name, "deepseek-flash")
                self.assertIsNone(ob_settings.chatgpt_reasoning_effort)

                # 单群独立模型覆盖生效
                group_override = resolve_effective_model_settings(cfg, channel="onebot", group_id="123456", environ=env)
                self.assertEqual(group_override.model_name, "gpt-6.1-sol")
                self.assertEqual(group_override.chatgpt_reasoning_effort, "high")
            finally:
                store.close()

    def test_onebot_hot_reload_ingest_and_fine_grained_reply_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "trivae.sqlite3"
            control = RuntimeControlStore.for_canonical_database(db_path)
            try:
                # 1. 实时采集开关热生效
                with OneBotIngestService(db_path, allowed_group_ids={"10001"}, control_store=control) as ingest:
                    ev_allowed = _make_group_mention_event(group_id=10001, user_id=20001)
                    self.assertEqual(ingest.ingest_event(ev_allowed).status, "inserted")

                    # 后台动态关闭群 10001 采集并打开群 10002 采集
                    control.update_config(
                        {
                            "onebot": {
                                "groups": {
                                    "10001": {"ingest_enabled": False, "reply_mode": "off"},
                                    "10002": {"ingest_enabled": True, "reply_mode": "admins_only"},
                                }
                            }
                        }
                    )
                    ev_disabled = {**_make_group_mention_event(group_id=10001, user_id=20001), "message_id": 1002}
                    self.assertEqual(ingest.ingest_event(ev_disabled).reason, "group_not_allowed")
                    ev_new_group = {**_make_group_mention_event(group_id=10002, user_id=20001), "message_id": 1003}
                    self.assertEqual(ingest.ingest_event(ev_new_group).status, "inserted")

                # 2. 群聊回复权限模式：off / admins_only / allowlist / everyone / reply_paused
                async def fake_group_runner(gid: str, q: str) -> str:
                    return f"{gid}:{q}"

                group_handler = OneBotGroupReplyHandler(
                    allowed_group_ids=None,
                    query_runner=fake_group_runner,
                    control_store=control,
                )
                control.update_config(
                    {
                        "onebot": {
                            "admin_user_ids": ["7001"],
                            "groups": {
                                "10002": {"ingest_enabled": True, "reply_mode": "admins_only"},
                                "10003": {
                                    "ingest_enabled": True,
                                    "reply_mode": "allowlist",
                                    "reply_allowlist_user_ids": ["7002"],
                                },
                                "10004": {"ingest_enabled": True, "reply_mode": "everyone"},
                            },
                        }
                    }
                )
                # admins_only: 仅 7001 可触发，7002 不可
                self.assertIsNotNone(group_handler.matches_group_event(_make_group_mention_event(group_id=10002, user_id=7001)))
                self.assertIsNone(group_handler.matches_group_event(_make_group_mention_event(group_id=10002, user_id=7002)))
                # allowlist: 7002 和管理员 7001 可触发，路人 7003 不可
                self.assertIsNotNone(group_handler.matches_group_event(_make_group_mention_event(group_id=10003, user_id=7002)))
                self.assertIsNotNone(group_handler.matches_group_event(_make_group_mention_event(group_id=10003, user_id=7001)))
                self.assertIsNone(group_handler.matches_group_event(_make_group_mention_event(group_id=10003, user_id=7003)))
                # everyone: 路人 7003 也可触发
                self.assertIsNotNone(group_handler.matches_group_event(_make_group_mention_event(group_id=10004, user_id=7003)))

                # 全局熔断暂停后全部拒绝
                control.update_config({"onebot": {"reply_paused": True}})
                self.assertIsNone(group_handler.matches_group_event(_make_group_mention_event(group_id=10004, user_id=7001)))

                # 3. 私聊白名单热更新与暂停
                async def fake_private_runner(q: str) -> str:
                    return q

                priv_handler = OneBotPrivateReplyHandler(
                    allowed_user_ids=None,
                    query_runner=fake_private_runner,
                    control_store=control,
                )
                control.update_config({"onebot": {"reply_paused": False, "private_reply_user_ids": ["8001"]}})
                self.assertIsNotNone(priv_handler.matches_private_event(_make_private_event(user_id=8001)))
                self.assertIsNone(priv_handler.matches_private_event(_make_private_event(user_id=8002)))
                control.update_config({"onebot": {"private_reply_enabled": False}})
                self.assertIsNone(priv_handler.matches_private_event(_make_private_event(user_id=8001)))
            finally:
                control.close()

    def test_onebot_manual_backfill_endpoint_auth_and_offline_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "trivae.sqlite3"
            with OneBotIngestService(db_path, allowed_group_ids={"10001"}) as service:
                app = create_onebot_app(service, token="onebot-secret")
                client = TestClient(app)
                self.assertEqual(client.post("/admin/backfill").status_code, 401)
                resp = client.post("/admin/backfill", headers={"Authorization": "Bearer onebot-secret"})
                self.assertEqual(resp.status_code, 409)

    def test_trace_admin_reader_lists_projects_thinking_tools_and_usage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "trivae.sqlite3"
            trace_store = SQLiteTraceStore.for_canonical_database(db_path)
            try:
                collector = TraceCollector(
                    trace_store,
                    trace_id="trace-qq-group-1",
                    request_id="onebot-group:31001:20001:abcd1234",
                )
                collector.emit(
                    stage="query",
                    operation="query.received",
                    phase="started",
                    operation_id="query",
                    payload={"query": "今天大家推荐了什么书", "scope": {"allowed_session_ids": ["qq:31001"]}},
                )
                collector.emit(
                    stage="runtime",
                    operation="runtime.configuration",
                    phase="completed",
                    operation_id="cfg",
                    outcome="ok",
                    payload={"provider": "deepseek", "model_name": "deepseek-flash"},
                )
                collector.emit(
                    stage="runtime",
                    operation="model.output",
                    phase="completed",
                    operation_id="turn-1",
                    outcome="ok",
                    payload={
                        "observable_output": [
                            {"type": "reasoning", "summary": "先用词法检索书名相关消息"},
                            {"type": "tool_call", "call_id": "call-1", "name": "lexical_search", "arguments": {"query": "推荐 书"}},
                        ]
                    },
                )
                collector.emit(
                    stage="tool",
                    operation="tool.call.completed",
                    phase="completed",
                    operation_id="call-1",
                    outcome="ok",
                    duration_ms=42.5,
                    payload={"tool_call_id": "call-1", "tool_name": "lexical_search", "returned_messages": 6},
                )
                collector.emit(
                    stage="runtime",
                    operation="runtime.run",
                    phase="completed",
                    operation_id="runtime.run",
                    outcome="ok",
                    payload={
                        "provider": "deepseek",
                        "model": "deepseek-flash",
                        "usage": {"input_tokens": 1000, "output_tokens": 200, "cached_tokens": 600},
                    },
                )
                collector.emit(
                    stage="citation",
                    operation="answer.finalization.completed",
                    phase="completed",
                    operation_id="final",
                    outcome="ok",
                    payload={"answer_text": "群里今天推荐了《设计数据密集型应用》。"},
                )
                collector.emit(
                    stage="query",
                    operation="query.completed",
                    phase="completed",
                    operation_id="query",
                    outcome="ok",
                    payload={},
                )

                self.assertEqual(
                    parse_trace_source("onebot-group:31001:20001:abcd1234"),
                    {"channel": "qq_group", "group_id": "31001", "user_id": "20001"},
                )
                listed = list_traces_summary(db_path, channel="qq_group", query_text="推荐")
                self.assertEqual(listed["total"], 1)
                items = listed["items"]
                assert isinstance(items, list)
                self.assertEqual(items[0]["group_id"], "31001")
                self.assertEqual(items[0]["cache_hit_rate"], 0.6)

                detail = project_trace_admin_detail(trace_store.read_trace("trace-qq-group-1"))
                self.assertEqual(detail["channel"], "qq_group")
                self.assertEqual(detail["final_answer"], "群里今天推荐了《设计数据密集型应用》。")
                steps = detail["steps"]
                assert isinstance(steps, list)
                kinds = [s["kind"] for s in steps]
                self.assertIn("thinking", kinds)
                self.assertIn("tool", kinds)

                usage = summarize_trace_usage(db_path, days=7)
                totals = usage["totals"]
                assert isinstance(totals, dict)
                self.assertEqual(totals["queries"], 1)
                self.assertEqual(totals["cached_tokens"], 600)
            finally:
                trace_store.close()

    def test_admin_http_api_auth_gate_and_end_to_end_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "trivae.sqlite3"
            # 先写入一条测试群聊消息，确保 /api/admin/groups 有真实会话数据
            with OneBotIngestService(db_path, allowed_group_ids={"555666"}) as ingest:
                ingest.ingest_event(_make_group_mention_event(group_id=555666, user_id=12345))

            catalog = Path(tmp) / "models.yaml"
            copyfile(Path(__file__).parent / "fixtures/admin-models.yaml", catalog)
            with patch.dict(os.environ, TRIVAE_MODELS_CONFIG=str(catalog), DEEPSEEK_API_KEY="fixture"), create_application(db_path) as app_facade:
                # 1. 非回环且无密码：fail-closed 403
                remote_app = create_web_app(
                    app_facade,
                    host="0.0.0.0",
                    system_status_config=SystemStatusConfig(),
                    admin_password="",
                )
                remote_client = TestClient(remote_app)
                self.assertEqual(remote_client.get("/api/admin/auth/status").json()["local_only_blocked"], True)
                self.assertEqual(remote_client.get("/api/admin/overview").status_code, 403)

                # 2. 配置口令后：未登录 401 -> 错误口令 401 -> 正确登录 Cookie 放行 -> 全接口读写
                secured_app = create_web_app(
                    app_facade,
                    host="127.0.0.1",
                    system_status_config=SystemStatusConfig(),
                    admin_password="super-secret-pass",
                )
                client = TestClient(secured_app)
                self.assertEqual(client.get("/api/admin/overview").status_code, 401)
                self.assertEqual(
                    client.post("/api/admin/auth/login", json={"password": "wrong"}).status_code,
                    401,
                )
                login_resp = client.post("/api/admin/auth/login", json={"password": "super-secret-pass"})
                self.assertEqual(login_resp.status_code, 200)
                self.assertTrue(login_resp.json()["authenticated"])

                overview = client.get("/api/admin/overview")
                self.assertEqual(overview.status_code, 200)
                self.assertEqual(overview.json()["system"]["database"]["message_count"], 1)

                patch_cfg = client.patch(
                    "/api/admin/config",
                    json={"models": {"web_model_id": "deepseek-flash", "max_tool_rounds": 4},
                          "revision": client.get("/api/admin/config").json()["catalog_revision"]},
                )
                self.assertEqual(patch_cfg.status_code, 200)
                self.assertEqual(patch_cfg.json()["config"]["models"]["web_model_id"], "deepseek-flash")

                patch_group = client.patch(
                    "/api/admin/groups/555666",
                    json={"ingest_enabled": True, "digest_enabled": False, "reply_mode": "admins_only"},
                )
                self.assertEqual(patch_group.status_code, 200)
                self.assertEqual(patch_group.json()["rule"]["reply_mode"], "admins_only")
                self.assertIs(patch_group.json()["rule"]["digest_enabled"], False)

                bad_digest = client.patch("/api/admin/groups/555666", json={"digest_enabled": "no"})
                self.assertEqual(bad_digest.status_code, 400)

                groups_resp = client.get("/api/admin/groups")
                self.assertEqual(groups_resp.status_code, 200)
                groups = groups_resp.json()["groups"]
                self.assertEqual(groups[0]["group_id"], "555666")
                self.assertEqual(groups[0]["message_count"], 1)
                self.assertEqual(groups[0]["rule"]["reply_mode"], "admins_only")
                self.assertIs(groups[0]["rule"]["digest_enabled"], False)

                events_resp = client.get("/api/admin/events")
                self.assertEqual(events_resp.status_code, 200)
                self.assertGreaterEqual(len(events_resp.json()["items"]), 2)

                traces_resp = client.get("/api/admin/traces")
                self.assertEqual(traces_resp.status_code, 200)
                self.assertEqual(traces_resp.json()["total"], 0)

                usage_resp = client.get("/api/admin/usage?days=7")
                self.assertEqual(usage_resp.status_code, 200)

                logout_resp = client.post("/api/admin/auth/logout")
                self.assertEqual(logout_resp.status_code, 200)
                self.assertEqual(client.get("/api/admin/overview").status_code, 401)

                # 3. 回环监听但经公网反代（含 X-Forwarded-For 或非回环 Host）且未设口令：必须 fail-closed 403
                local_no_pw_app = create_web_app(
                    app_facade,
                    host="127.0.0.1",
                    system_status_config=SystemStatusConfig(),
                    admin_password="",
                )
                local_client = TestClient(local_no_pw_app)
                self.assertEqual(local_client.get("/api/admin/overview").status_code, 200)
                self.assertEqual(
                    local_client.get("/api/admin/overview", headers={"X-Forwarded-For": "203.0.113.9"}).status_code,
                    403,
                )
                self.assertEqual(
                    local_client.get("/api/admin/overview", headers={"Host": "192.0.2.10:8888"}).status_code,
                    403,
                )
                self.assertEqual(
                    local_client.get("/api/admin/overview", headers={"Authorization": "Basic dXNlcjpwYXNz"}).status_code,
                    403,
                )

    def test_codex_regression_partial_group_patch_concurrent_updates_semantic_lock_and_trace_safety(self) -> None:
        import threading
        import time

        from trivae.capabilities.contracts import ExecutionScope
        from trivae.config.runtime_control import is_group_ingest_enabled
        from trivae.interfaces.web.admin_ops import SemanticUpdateRunner
        from trivae.observability.contracts import FailureInfo
        from trivae.query.evidence import AnswerArtifact, AnswerContentBlock

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "trivae.sqlite3"
            store = RuntimeControlStore.for_canonical_database(db_path)
            try:
                # 1. 只改 reply_mode 不得为白名单外群隐式开启采集
                store.update_config({"onebot": {"groups": {"999888": {"reply_mode": "off"}}}})
                self.assertFalse(
                    is_group_ingest_enabled(
                        "999888",
                        control_store=store,
                        startup_allowed_group_ids={"10001"},
                    )
                )

                # 2. 并发更新不同配置段不丢失任一方改动
                def _upd_model() -> None:
                    store.update_config({"models": {"max_tool_rounds": 4}})

                def _upd_pause() -> None:
                    store.update_config({"onebot": {"reply_paused": True}})

                t1 = threading.Thread(target=_upd_model)
                t2 = threading.Thread(target=_upd_pause)
                t1.start()
                t2.start()
                t1.join(timeout=5)
                t2.join(timeout=5)
                merged = store.read_config()
                self.assertEqual(merged.models.max_tool_rounds, 4)
                self.assertTrue(merged.onebot.reply_paused)

                # 3. SemanticUpdateRunner 重复触发不死锁
                runner = SemanticUpdateRunner(db_path, store)
                with runner._lock:
                    runner._running = True
                started, status_snapshot = runner.trigger()
                self.assertFalse(started)
                self.assertTrue(status_snapshot["running"])
                with runner._lock:
                    runner._running = False
                time.sleep(0)
            finally:
                store.close()

            # 4. 引用核验失败的候选正文不得被标为 final_answer；成功会话的 process_projection 思考摘要可见
            with create_application(db_path) as app_facade:
                conv = app_facade.create_conversation(ExecutionScope())
                artifact = AnswerArtifact(
                    content_blocks=(AnswerContentBlock(block_id="b1", text="核验通过的正式回复"),),
                )
                app_facade.conversation_store.commit_turn(
                    conv.conversation_id,
                    "测试思考摘要",
                    artifact,
                    trace_id="trace-with-thinking",
                    process_projection={"steps": [{"kind": "thinking", "text": "先确认时间范围再检索"}]},
                )

                ok_trace = TraceCollector(app_facade._trace_store, trace_id="trace-with-thinking", request_id="req-web-1")
                ok_trace.emit(stage="query", operation="query.received", phase="started", operation_id="query", payload={"query": "测试思考摘要"})
                ok_trace.emit(stage="citation", operation="answer.finalization.completed", phase="completed", operation_id="fin", outcome="ok", payload={"answer_text": "核验通过的正式回复"})
                ok_trace.emit(stage="query", operation="query.completed", phase="completed", operation_id="query", outcome="ok", payload={})

                detail_ok = project_trace_admin_detail(
                    app_facade._trace_store.read_trace("trace-with-thinking"),
                    canonical_database_path=db_path,
                )
                self.assertEqual(detail_ok["final_answer"], "核验通过的正式回复")
                steps_ok = detail_ok["steps"]
                assert isinstance(steps_ok, list)
                self.assertTrue(any(s.get("kind") == "thinking" and "先确认时间范围" in str(s.get("text")) for s in steps_ok))

                bad_trace = TraceCollector(app_facade._trace_store, trace_id="trace-rejected-citation", request_id="req-web-2")
                bad_trace.emit(stage="query", operation="query.received", phase="started", operation_id="query", payload={"query": "假引用"})
                bad_trace.emit(stage="runtime", operation="runtime.run", phase="completed", operation_id="run", outcome="ok", payload={"final_answer": "包含未核验引用的候选文本"})
                bad_trace.emit(
                    stage="citation",
                    operation="answer.finalization.failed",
                    phase="failed",
                    operation_id="fin",
                    outcome="error",
                    payload={"error_code": "INVALID_CITATION"},
                    failure=FailureInfo(
                        error_code="INVALID_CITATION",
                        origin_stage="citation",
                        observed_stage="citation",
                        category="validation",
                        handling="returned_to_caller",
                    ),
                )
                bad_trace.emit(stage="query", operation="query.failed", phase="failed", operation_id="query", outcome="error", payload={"error_code": "INVALID_CITATION"})
                detail_bad = project_trace_admin_detail(
                    app_facade._trace_store.read_trace("trace-rejected-citation"),
                    canonical_database_path=db_path,
                )
                self.assertIsNone(detail_bad["final_answer"])


if __name__ == "__main__":
    unittest.main()
