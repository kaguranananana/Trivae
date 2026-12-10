from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from trivae.data.ingestion.importer import SharedImporter
from trivae.data.ingestion.onebot import OneBotIngestService
from trivae.data.model import RecordValidationError
from trivae.data.storage.sqlite import SQLiteCanonicalStore
from trivae.data.storage.sqlite_lexical import SQLiteLexicalIndex
from trivae.data.storage.sqlite_read import SQLiteCanonicalReadRepository
from trivae.interfaces.cli import main as cli_main
from trivae.interfaces.onebot_cli import create_onebot_app
from trivae.interfaces.onebot_reply import OneBotPrivateReplyHandler
from trivae.retrieval.structured import LexicalQuery


def _write_qce_sample(path: Path) -> None:
    payload = {
        "metadata": {"version": "5.0.0"},
        "chatInfo": {
            "name": "小奶龙AI群",
            "type": "group",
            "peerUid": "831907794",
            "selfUin": "999999",
        },
        "messages": [
            {
                "id": "7400000000000000001",
                "seq": 100,
                "timestamp": 1765300000000,
                "type": "text",
                "sender": {
                    "uid": "u_alice_hist",
                    "uin": "10001",
                    "name": "Alice群名片",
                    "nickname": "Alice",
                    "groupCard": "Alice群名片",
                    "remark": "老朋友Alice",
                },
                "content": {
                    "text": "历史消息：先用 SQLite FTS5",
                    "elements": [{"type": "text", "data": {"text": "历史消息：先用 SQLite FTS5"}}],
                },
            }
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


class OneBotIngestionTests(unittest.TestCase):
    def test_qce_history_and_onebot_live_share_session_user_and_incremental_fts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "trivae.sqlite3"
            raw_dir = root / "raw"
            raw_dir.mkdir()
            _write_qce_sample(raw_dir / "group_831907794.json")

            with SQLiteCanonicalStore(db_path) as store:
                summary = SharedImporter(store).import_directory(raw_dir)
                self.assertEqual(summary.batches[0].inserted_count, 1)

            lexical = SQLiteLexicalIndex(db_path)
            try:
                stats = lexical.rebuild()
                self.assertEqual(stats.indexed_messages, 1)
            finally:
                lexical.close()

            with OneBotIngestService(db_path) as service:
                outcome = service.ingest_event(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "self_id": 888888,
                        "group_id": 831907794,
                        "user_id": 10001,
                        "time": 1765334400,
                        "message_id": 5001,
                        "message_seq": 101,
                        "sender": {"user_id": 10001, "nickname": "Alice新昵称", "card": "Alice新名片"},
                        "message": [
                            {"type": "text", "data": {"text": "实时消息：已接入"}},
                            {"type": "text", "data": {"text": "猫"}},
                        ],
                    }
                )
                self.assertEqual(outcome.status, "inserted")
                self.assertEqual(outcome.session_id, "qq:831907794")
                self.assertEqual(outcome.internal_message_id, "qq:831907794:onebot:5001")
                self.assertTrue(outcome.lexical_synced)

                # 重复投递保持幂等，不重复入库且不破坏词法水位。
                dup = service.ingest_event(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "self_id": 888888,
                        "group_id": 831907794,
                        "user_id": 10001,
                        "time": 1765334400,
                        "message_id": 5001,
                        "message_seq": 101,
                        "sender": {"user_id": 10001, "nickname": "Alice新昵称", "card": "Alice新名片"},
                        "message": [
                            {"type": "text", "data": {"text": "实时消息：已接入"}},
                            {"type": "text", "data": {"text": "猫"}},
                        ],
                    }
                )
                self.assertEqual(dup.status, "duplicate")

            with SQLiteCanonicalStore(db_path) as store:
                session_row = store.connection.execute(
                    "SELECT name, last_message_timestamp FROM chat_sessions WHERE session_id = 'qq:831907794'"
                ).fetchone()
                self.assertEqual(session_row["name"], "小奶龙AI群")
                self.assertEqual(session_row["last_message_timestamp"], 1765334400000)

                users = store.connection.execute("SELECT user_id, platform_uin, remark FROM users").fetchall()
                self.assertEqual(len(users), 1)
                self.assertEqual(users[0]["user_id"], "qq:uid:u_alice_hist")
                self.assertEqual(users[0]["platform_uin"], "10001")
                self.assertEqual(users[0]["remark"], "老朋友Alice")

                plan_text = "\n".join(
                    str(row["detail"])
                    for row in store.connection.execute(
                        "EXPLAIN QUERY PLAN SELECT COALESCE(MAX(source_record_index), -1) + 1 "
                        "FROM message_sources WHERE source_id = 'onebot11:qq:831907794'"
                    ).fetchall()
                )
                self.assertIn("idx_message_sources_source_record", plan_text)
                self.assertIn("source_id=?", plan_text)

            repo = SQLiteCanonicalReadRepository(db_path)
            try:
                hits = repo.read_lexical_hits(
                    LexicalQuery(
                        keyword="实时消息",
                        session_ids=("qq:831907794",),
                        limit=5,
                    )
                )
                self.assertEqual([hit.message.internal_message_id for hit in hits], ["qq:831907794:onebot:5001"])

                han_hits = repo.read_lexical_hits(
                    LexicalQuery(
                        keyword="猫",
                        session_ids=("qq:831907794",),
                        limit=5,
                    )
                )
                self.assertEqual(
                    [hit.message.internal_message_id for hit in han_hits],
                    ["qq:831907794:onebot:5001"],
                )
            finally:
                repo.close()

    def test_reply_segments_forward_recall_and_full_rebuild_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "trivae.sqlite3"
            with SQLiteCanonicalStore(db_path):
                pass
            lexical = SQLiteLexicalIndex(db_path)
            try:
                lexical.rebuild()
            finally:
                lexical.close()

            with OneBotIngestService(db_path, allowed_group_ids={"123456"}) as service:
                ignored = service.ingest_event(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "group_id": 999999,
                        "user_id": 20001,
                        "time": 1765334400,
                        "message_id": 1,
                        "message": [{"type": "text", "data": {"text": "非白名单群"}}],
                    }
                )
                self.assertEqual(ignored.status, "ignored")
                self.assertEqual(ignored.reason, "group_not_allowed")

                first = service.ingest_event(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "group_id": 123456,
                        "group_name": "测试群",
                        "user_id": 20001,
                        "time": 1765334401,
                        "message_id": 6001,
                        "sender": {"nickname": "Bob"},
                        "message": [{"type": "text", "data": {"text": "原问题：如何部署 NapCat"}}],
                    }
                )
                self.assertEqual(first.status, "inserted")
                self.assertTrue(first.lexical_synced)

                reply = service.ingest_event(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "group_id": 123456,
                        "user_id": 20002,
                        "time": 1765334405,
                        "message_id": 6002,
                        "sender": {"nickname": "Carol"},
                        "message": [
                            {"type": "reply", "data": {"id": "6001"}},
                            {"type": "at", "data": {"qq": "20001", "name": "Bob"}},
                            {"type": "text", "data": {"text": " 用 docker load 即可"}},
                            {"type": "image", "data": {"file": "demo.png"}},
                        ],
                    }
                )
                self.assertEqual(reply.status, "inserted")
                self.assertTrue(reply.lexical_synced)

                forward_msg = service.ingest_event(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "group_id": 123456,
                        "user_id": 20002,
                        "time": 1765334410,
                        "message_id": 6003,
                        "sender": {"nickname": "Carol"},
                        "message": [{"type": "forward", "data": {"id": "fwd_abc"}}],
                    }
                )
                self.assertEqual(forward_msg.status, "inserted")
                self.assertTrue(forward_msg.lexical_synced)

                recalled = service.ingest_event(
                    {
                        "post_type": "notice",
                        "notice_type": "group_recall",
                        "group_id": 123456,
                        "user_id": 20001,
                        "operator_id": 20001,
                        "message_id": 6001,
                    }
                )
                self.assertEqual(recalled.status, "recalled")
                self.assertTrue(recalled.lexical_synced)

                with self.assertRaises(RecordValidationError):
                    service.ingest_event(
                        {
                            "post_type": "message",
                            "message_type": "group",
                            "group_id": 123456,
                            "user_id": 20001,
                            "time": 0,
                            "message_id": 6004,
                            "message": [],
                        }
                    )

            with SQLiteCanonicalStore(db_path) as store:
                row = store.connection.execute(
                    "SELECT message_type, reply_to_source_message_id, content_text FROM messages "
                    "WHERE internal_message_id = 'qq:123456:onebot:6002'"
                ).fetchone()
                self.assertEqual(row["message_type"], "reply")
                self.assertEqual(row["reply_to_source_message_id"], "onebot:6001")
                self.assertIn("@Bob", row["content_text"])
                self.assertIn("[图片]", row["content_text"])

                recalled_row = store.connection.execute(
                    "SELECT recalled FROM messages WHERE internal_message_id = 'qq:123456:onebot:6001'"
                ).fetchone()
                self.assertEqual(recalled_row["recalled"], 1)

            # 撤回后词法索引依然就绪，且后续全量 rebuild 与未展开 forward 兼容。
            repo = SQLiteCanonicalReadRepository(db_path)
            try:
                hits = repo.read_lexical_hits(
                    LexicalQuery(
                        keyword="docker",
                        session_ids=("qq:123456",),
                        limit=5,
                    )
                )
                self.assertEqual([hit.message.internal_message_id for hit in hits], ["qq:123456:onebot:6002"])
            finally:
                repo.close()

            lexical_after = SQLiteLexicalIndex(db_path)
            try:
                rebuilt = lexical_after.rebuild()
                self.assertEqual(rebuilt.canonical_messages, 3)
                self.assertEqual(rebuilt.unexpanded_forward_nodes, 1)
            finally:
                lexical_after.close()

    def test_fresh_db_without_lexical_index_ingests_without_faking_readiness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "fresh.sqlite3"
            with OneBotIngestService(db_path) as service:
                outcome = service.ingest_event(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "group_id": 555666,
                        "user_id": 30001,
                        "time": 1765334500,
                        "message_id": 7001,
                        "message": "纯文本回退测试",
                    }
                )
                self.assertEqual(outcome.status, "inserted")
                self.assertFalse(outcome.lexical_synced)

    def test_http_post_and_reverse_ws_auth_and_ingestion(self) -> None:
        token = "secret-onebot-token-123"
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "receiver.sqlite3"
            with OneBotIngestService(db_path) as service:
                app = create_onebot_app(service, token=token)
                client = TestClient(app)

                # 1. HTTP POST 鉴权拒绝
                unauth = client.post("/onebot/v11/events", json={"post_type": "meta_event"})
                self.assertEqual(unauth.status_code, 401)

                # 2. HTTP POST Bearer 鉴权成功
                http_event = {
                    "post_type": "message",
                    "message_type": "group",
                    "group_id": 777888,
                    "user_id": 40001,
                    "time": 1765334600,
                    "message_id": 8001,
                    "sender": {"nickname": "HTTPUser"},
                    "message": [{"type": "text", "data": {"text": "通过 HTTP 推入的消息"}}],
                }
                ok_bearer = client.post(
                    "/onebot/v11/events",
                    json=http_event,
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(ok_bearer.status_code, 200)
                self.assertEqual(ok_bearer.json()["result"], "inserted")

                # 3. HTTP POST HMAC-SHA1 X-Signature 鉴权成功
                hmac_event = dict(http_event, message_id=8002)
                raw_body = json.dumps(hmac_event).encode("utf-8")
                sig = hmac.new(token.encode("utf-8"), raw_body, hashlib.sha1).hexdigest()
                ok_hmac = client.post(
                    "/onebot/v11/events",
                    content=raw_body,
                    headers={"Content-Type": "application/json", "X-Signature": f"sha1={sig}"},
                )
                self.assertEqual(ok_hmac.status_code, 200)
                self.assertEqual(ok_hmac.json()["result"], "inserted")

                # 4. Reverse WebSocket 拒绝错误 token 与浏览器 Origin
                with self.assertRaises(WebSocketDisconnect) as bad_token_ctx:
                    with client.websocket_connect("/onebot/v11/ws?access_token=wrong"):
                        pass
                self.assertEqual(bad_token_ctx.exception.code, 4001)

                with self.assertRaises(WebSocketDisconnect) as origin_ctx:
                    with client.websocket_connect(
                        f"/onebot/v11/ws?access_token={token}",
                        headers={"Origin": "https://evil.example"},
                    ):
                        pass
                self.assertEqual(origin_ctx.exception.code, 4001)

                # 5. Reverse WebSocket 正常连接、接收心跳、坏 JSON 与群消息
                with client.websocket_connect(
                    "/onebot/v11/ws",
                    headers={"Authorization": f"Bearer {token}"},
                ) as ws:
                    ws.send_text(json.dumps({"post_type": "meta_event", "meta_event_type": "heartbeat"}))
                    ws.send_text(json.dumps({"status": "ok", "retcode": 0, "echo": "c-1"}))
                    ws.send_text("{invalid json")
                    ws.send_text(
                        json.dumps(
                            {
                                "post_type": "message",
                                "message_type": "group",
                                "group_id": 777888,
                                "user_id": 40002,
                                "time": 1765334605,
                                "message_id": 8003,
                                "sender": {"nickname": "WSUser"},
                                "message": [{"type": "text", "data": {"text": "通过反向 WS 推入的消息"}}],
                            }
                        )
                    )
                    # 等待异步线程完成入库再关闭 WS，避免 TestClient 抢跑断连。
                    health = client.get("/healthz").json()
                    for _ in range(20):
                        if health["inserted"] >= 3:
                            break
                        health = client.get("/healthz").json()
                    self.assertEqual(health["ws_connections"], 1)

                health_after = client.get("/healthz").json()
                self.assertEqual(health_after["status"], "ok")
                self.assertEqual(health_after["inserted"], 3)
                self.assertEqual(health_after["ignored"], 1)
                self.assertEqual(health_after["errors"], 1)
                self.assertEqual(health_after["ws_connections"], 0)

    def test_cli_requires_explicit_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "empty.env"
            env_file.write_text("", encoding="utf-8")
            with patch.dict(os.environ, {"TRIVAE_ONEBOT_TOKEN": ""}, clear=False):
                exit_code = cli_main(
                    [
                        "onebot",
                        "serve",
                        "--database",
                        str(Path(tmp) / "db.sqlite3"),
                        "--env-file",
                        str(env_file),
                    ]
                )
            self.assertEqual(exit_code, 1)

    def test_empty_or_invalid_group_allowlist_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "allowlist.sqlite3"
            with self.assertRaises(ValueError):
                OneBotIngestService(db_path, allowed_group_ids=set())
            with self.assertRaises(ValueError):
                OneBotIngestService(db_path, allowed_group_ids={"not-a-number"})

            env_file = Path(tmp) / "onebot.env"
            env_file.write_text("TRIVAE_ONEBOT_TOKEN=tok\nTRIVAE_ONEBOT_GROUP_IDS=123456\n", encoding="utf-8")
            # 显式传空 --group-id 不得静默回退为放开所有群。
            exit_code = cli_main(
                [
                    "onebot",
                    "serve",
                    "--database",
                    str(db_path),
                    "--env-file",
                    str(env_file),
                    "--group-id",
                    "",
                ]
            )
            self.assertEqual(exit_code, 1)

    def test_cq_string_message_preserves_reply_and_rich_elements(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cq.sqlite3"
            with OneBotIngestService(db_path) as service:
                outcome = service.ingest_event(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "group_id": 123456,
                        "user_id": 20002,
                        "time": 1765334700,
                        "message_id": 9001,
                        "sender": {"nickname": "Carol"},
                        "message": "[CQ:reply,id=6001][CQ:at,qq=20001,name=Bob] 谢谢&#91;OK&#93;[CQ:image,file=a.png]",
                    }
                )
                self.assertEqual(outcome.status, "inserted")

            with SQLiteCanonicalStore(db_path) as store:
                row = store.connection.execute(
                    "SELECT message_type, reply_to_source_message_id, content_text FROM messages "
                    "WHERE internal_message_id = 'qq:123456:onebot:9001'"
                ).fetchone()
                self.assertEqual(row["message_type"], "reply")
                self.assertEqual(row["reply_to_source_message_id"], "onebot:6001")
                self.assertEqual(row["content_text"], "@Bob 谢谢[OK][图片]")

    def test_onebot_first_then_qce_backfill_redelivery_stays_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "reverse_order.sqlite3"
            raw_dir = root / "raw"
            raw_dir.mkdir()
            _write_qce_sample(raw_dir / "group_831907794.json")

            live_event = {
                "post_type": "message",
                "message_type": "group",
                "group_id": 831907794,
                "user_id": 10001,
                "time": 1765334800,
                "message_id": 9101,
                "sender": {"nickname": "Alice"},
                "message": [{"type": "text", "data": {"text": "先到的一条实时消息"}}],
            }
            with OneBotIngestService(db_path) as service:
                first = service.ingest_event(live_event)
                self.assertEqual(first.status, "inserted")

            with SQLiteCanonicalStore(db_path) as store:
                SharedImporter(store).import_directory(raw_dir)

            with OneBotIngestService(db_path) as service:
                redelivered = service.ingest_event(live_event)
                self.assertEqual(redelivered.status, "duplicate")

                # UID 历史 + OneBot 入库后，再补采仅含 UIN 的 QCE 记录，原样重投仍保持 duplicate。
                uid_live = dict(live_event, message_id=9102, time=1765334810)
                self.assertEqual(service.ingest_event(uid_live).status, "inserted")

            uin_only_dir = root / "raw_uin_only"
            uin_only_dir.mkdir()
            (uin_only_dir / "group_831907794_uin.json").write_text(
                json.dumps(
                    {
                        "metadata": {"version": "5.0.0"},
                        "chatInfo": {"name": "小奶龙AI群", "type": "group", "peerUid": "831907794"},
                        "messages": [
                            {
                                "id": "7400000000000000002",
                                "seq": 102,
                                "timestamp": 1765300010000,
                                "type": "text",
                                "sender": {"uin": "10001", "nickname": "Alice"},
                                "content": {"text": "仅含 UIN 历史补采", "elements": [{"type": "text", "data": {"text": "仅含 UIN 历史补采"}}]},
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            with SQLiteCanonicalStore(db_path) as store:
                SharedImporter(store).import_directory(uin_only_dir)

            with OneBotIngestService(db_path) as service:
                self.assertEqual(service.ingest_event(uid_live).status, "duplicate")

    def test_storage_busy_returns_503_and_keeps_ws_connected_with_error_count(self) -> None:
        token = "lock-test-token"
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "busy.sqlite3"
            with OneBotIngestService(db_path) as service:
                app = create_onebot_app(service, token=token)
                client = TestClient(app)

                event = {
                    "post_type": "message",
                    "message_type": "group",
                    "group_id": 123456,
                    "user_id": 20001,
                    "time": 1765334900,
                    "message_id": 9201,
                    "message": [{"type": "text", "data": {"text": "锁竞争消息"}}],
                }
                with patch.object(service, "ingest_event", side_effect=sqlite3.OperationalError("database is locked")):
                    resp = client.post(
                        "/onebot/v11/events",
                        json=event,
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    self.assertEqual(resp.status_code, 503)

                    with client.websocket_connect(f"/onebot/v11/ws?access_token={token}") as ws:
                        ws.send_text(json.dumps(event))
                        # 锁异常不应断开 WebSocket，后续心跳仍可正常处理。
                        ws.send_text(json.dumps({"post_type": "meta_event", "meta_event_type": "heartbeat"}))
                        health = client.get("/healthz").json()
                        self.assertEqual(health["ws_connections"], 1)

                health_after = client.get("/healthz").json()
                self.assertEqual(health_after["errors"], 3)

    def test_incremental_sync_avoids_full_count_scans_on_subsequent_lexical_queries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "perf.sqlite3"
            with SQLiteCanonicalStore(db_path):
                pass
            lexical = SQLiteLexicalIndex(db_path)
            try:
                lexical.rebuild()
            finally:
                lexical.close()

            with OneBotIngestService(db_path) as service:
                service.ingest_event(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "group_id": 123456,
                        "user_id": 20001,
                        "time": 1765335000,
                        "message_id": 9301,
                        "message": [{"type": "text", "data": {"text": "初始热缓存命中词"}}],
                    }
                )
                repo = SQLiteCanonicalReadRepository(db_path)
                try:
                    # 首次查询完成全量计数校验并填充 ready_cache。
                    first_hits = repo.read_lexical_hits(LexicalQuery(keyword="热缓存", session_ids=("qq:123456",)))
                    self.assertEqual(len(first_hits), 1)

                    # 增量写入第二条实时消息。
                    outcome = service.ingest_event(
                        {
                            "post_type": "message",
                            "message_type": "group",
                            "group_id": 123456,
                            "user_id": 20002,
                            "time": 1765335010,
                            "message_id": 9302,
                            "message": [{"type": "text", "data": {"text": "第二条热缓存增量消息"}}],
                        }
                    )
                    self.assertTrue(outcome.lexical_synced)

                    executed_sql: list[str] = []
                    repo._connection.set_trace_callback(executed_sql.append)
                    try:
                        second_hits = repo.read_lexical_hits(
                            LexicalQuery(keyword="热缓存", session_ids=("qq:123456",))
                        )
                    finally:
                        repo._connection.set_trace_callback(None)

                    self.assertEqual(len(second_hits), 2)
                    count_queries = [sql for sql in executed_sql if "COUNT(*)" in sql.upper()]
                    self.assertEqual(count_queries, [], f"Unexpected full COUNT(*) scans: {count_queries}")
                finally:
                    repo.close()

    def test_private_chat_reply_only_answers_whitelisted_users_over_ws(self) -> None:
        token = "private-reply-token"
        seen_questions: list[str] = []

        async def fake_runner(question: str) -> str:
            seen_questions.append(question)
            return f"已检索到关于「{question}」的结论"

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "private_reply.sqlite3"
            handler = OneBotPrivateReplyHandler(
                allowed_user_ids={"10086"},
                query_runner=fake_runner,
            )
            try:
                with OneBotIngestService(db_path) as service:
                    app = create_onebot_app(service, token=token, private_reply_handler=handler)
                    client = TestClient(app)

                    with client.websocket_connect(f"/onebot/v11/ws?access_token={token}") as ws:
                        # 非白名单陌生人私聊必须被忽略，不触发查询也不回发。
                        ws.send_text(
                            json.dumps(
                                {
                                    "post_type": "message",
                                    "message_type": "private",
                                    "self_id": 2529876084,
                                    "user_id": 99999,
                                    "time": 1765336000,
                                    "message_id": 1001,
                                    "message": [{"type": "text", "data": {"text": "陌生人提问"}}],
                                }
                            )
                        )
                        # 白名单用户私聊触发查询并通过同一 WS 发回 send_private_msg。
                        ws.send_text(
                            json.dumps(
                                {
                                    "post_type": "message",
                                    "message_type": "private",
                                    "self_id": 2529876084,
                                    "user_id": 10086,
                                    "time": 1765336005,
                                    "message_id": 1002,
                                    "message": [{"type": "text", "data": {"text": "小奶龙群今天聊了啥"}}],
                                }
                            )
                        )
                        outbound = json.loads(ws.receive_text())
                        self.assertEqual(outbound["action"], "send_private_msg")
                        self.assertEqual(outbound["params"]["user_id"], 10086)
                        self.assertEqual(
                            outbound["params"]["message"],
                            [{"type": "text", "data": {"text": "已检索到关于「小奶龙群今天聊了啥」的结论"}}],
                        )

                    health = client.get("/healthz").json()
                    self.assertEqual(health["replied"], 1)
                    self.assertEqual(health["ignored"], 1)
                    self.assertEqual(seen_questions, ["小奶龙群今天聊了啥"])
            finally:
                handler.close()

    def test_onebot_merged_forward_normalizes_and_syncs_lexical_incrementally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "trivae.sqlite3"
            raw_dir = root / "raw"
            raw_dir.mkdir()
            _write_qce_sample(raw_dir / "group_831907794.json")

            with SQLiteCanonicalStore(db_path) as store:
                SharedImporter(store).import_directory(raw_dir)
            lexical = SQLiteLexicalIndex(db_path)
            try:
                lexical.rebuild()
            finally:
                lexical.close()

            repo = SQLiteCanonicalReadRepository(db_path)
            try:
                # 先热身读取，验证增量写入含子树的合并转发后不触发全表重扫且子消息立即命中。
                self.assertEqual(
                    len(repo.read_lexical_hits(LexicalQuery(keyword="FTS5", session_ids=("qq:831907794",), limit=5))),
                    1,
                )
                with OneBotIngestService(db_path) as service:
                    outcome = service.ingest_event(
                        {
                            "post_type": "message",
                            "message_type": "group",
                            "self_id": 888888,
                            "group_id": 831907794,
                            "user_id": 10001,
                            "time": 1765334500,
                            "message_id": 6001,
                            "message_seq": 102,
                            "sender": {"user_id": 10001, "nickname": "JoyeBot"},
                            "message": [
                                {
                                    "type": "forward",
                                    "data": {
                                        "id": "fwd-abc",
                                        "content": [
                                            {
                                                "message_id": 9001,
                                                "time": 1765334490,
                                                "user_id": 10002,
                                                "sender": {"user_id": 10002, "nickname": "副校长"},
                                                "message": [
                                                    {
                                                        "type": "text",
                                                        "data": {
                                                            "text": "群里推荐的 yetone/magpie 是本机 LLM 网关，详见 https://example.com/magpie"
                                                        },
                                                    }
                                                ],
                                            }
                                        ],
                                    },
                                }
                            ],
                        }
                    )
                    self.assertEqual(outcome.status, "inserted")
                    self.assertTrue(outcome.lexical_synced)

                sql_log: list[str] = []
                repo._connection.set_trace_callback(sql_log.append)
                try:
                    hits = repo.read_lexical_hits(
                        LexicalQuery(keyword="magpie", session_ids=("qq:831907794",), limit=5)
                    )
                finally:
                    repo._connection.set_trace_callback(None)
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0].message.internal_message_id, "qq:831907794:onebot:6001#forward:0.0")
                self.assertIn("yetone/magpie", hits[0].message.normalized_content)
                self.assertFalse(
                    any("SELECT COUNT(*) AS total FROM messages_fts" in sql for sql in sql_log),
                    f"incremental forward sync should stay on O(1) cache path: {sql_log}",
                )

                # 先入库未展开转发，再重投带 content 的完整转发（enriched）须增量同步 FTS 而不致索引过期。
                with OneBotIngestService(db_path) as service:
                    unexpanded_out = service.ingest_event(
                        {
                            "post_type": "message",
                            "message_type": "group",
                            "self_id": 888888,
                            "group_id": 831907794,
                            "user_id": 10001,
                            "time": 1765334520,
                            "message_id": 6002,
                            "message_seq": 103,
                            "sender": {"user_id": 10001, "nickname": "JoyeBot"},
                            "message": [{"type": "forward", "data": {"id": "fwd-enrich"}}],
                        }
                    )
                    self.assertEqual(unexpanded_out.status, "inserted")
                    self.assertTrue(unexpanded_out.lexical_synced)
                    enriched_out = service.ingest_event(
                        {
                            "post_type": "message",
                            "message_type": "group",
                            "self_id": 888888,
                            "group_id": 831907794,
                            "user_id": 10001,
                            "time": 1765334520,
                            "message_id": 6002,
                            "message_seq": 103,
                            "sender": {"user_id": 10001, "nickname": "JoyeBot"},
                            "message": [
                                {
                                    "type": "forward",
                                    "data": {
                                        "id": "fwd-enrich",
                                        "content": [
                                            {
                                                "message_id": 9002,
                                                "time": 1765334510,
                                                "user_id": 10002,
                                                "sender": {"user_id": 10002, "nickname": "副校长"},
                                                "message": [{"type": "text", "data": {"text": "补齐后的转发干货词条"}}],
                                            }
                                        ],
                                    },
                                }
                            ],
                        }
                    )
                    self.assertEqual(enriched_out.status, "duplicate")
                    self.assertTrue(enriched_out.lexical_synced)
                enriched_hits = repo.read_lexical_hits(
                    LexicalQuery(keyword="补齐后的转发干货词条", session_ids=("qq:831907794",), limit=5)
                )
                self.assertEqual(len(enriched_hits), 1)
                self.assertEqual(enriched_hits[0].message.internal_message_id, "qq:831907794:onebot:6002#forward:0.0")
            finally:
                repo.close()

            # 模拟旧版数据库里已落盘的 data.content（无 data.messages）转发，rebuild 与重投均须一致无过期。
            legacy_content = json.dumps(
                {
                    "text": "[合并转发]",
                    "elements": [
                        {
                            "type": "forward",
                            "data": {
                                "id": "fwd-legacy",
                                "content": [
                                    {
                                        "message_id": 9003,
                                        "time": 1765334530,
                                        "user_id": 10002,
                                        "sender": {"user_id": 10002, "nickname": "副校长"},
                                        "message": [{"type": "text", "data": {"text": "旧版落盘转发正文"}}],
                                    }
                                ],
                            },
                        }
                    ],
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    "UPDATE messages SET content_json = ? WHERE internal_message_id = 'qq:831907794:onebot:6001'",
                    (legacy_content,),
                )
                conn.commit()
            finally:
                conn.close()
            lexical2 = SQLiteLexicalIndex(db_path)
            try:
                stats = lexical2.rebuild()
                self.assertGreaterEqual(stats.forwarded_messages, 2)
            finally:
                lexical2.close()
            repo2 = SQLiteCanonicalReadRepository(db_path)
            try:
                legacy_hits = repo2.read_lexical_hits(
                    LexicalQuery(keyword="旧版落盘转发正文", session_ids=("qq:831907794",), limit=5)
                )
                self.assertEqual(len(legacy_hits), 1)
            finally:
                repo2.close()

    def test_lexical_ready_cache_survives_concurrent_write_and_shares_across_threads(self) -> None:
        import concurrent.futures

        import trivae.data.storage.sqlite_lexical_read as lex_read_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "trivae.sqlite3"
            raw_dir = root / "raw"
            raw_dir.mkdir()
            _write_qce_sample(raw_dir / "group_831907794.json")
            with SQLiteCanonicalStore(db_path) as store:
                SharedImporter(store).import_directory(raw_dir)
            lexical = SQLiteLexicalIndex(db_path)
            try:
                lexical.rebuild()
            finally:
                lexical.close()

            repo = SQLiteCanonicalReadRepository(db_path)
            service = OneBotIngestService(db_path)
            try:
                orig_count = lex_read_mod._count_fts_rows
                injected = False

                def _count_with_concurrent_onebot_insert(conn: sqlite3.Connection) -> int:
                    nonlocal injected
                    total = orig_count(conn)
                    if not injected:
                        injected = True
                        outcome = service.ingest_event(
                            {
                                "post_type": "message",
                                "message_type": "group",
                                "self_id": 888888,
                                "group_id": 831907794,
                                "user_id": 10001,
                                "time": 1765334600,
                                "message_id": 7001,
                                "message_seq": 103,
                                "sender": {"user_id": 10001, "nickname": "Alice"},
                                "message": [{"type": "text", "data": {"text": "并发期间到达的新消息"}}],
                            }
                        )
                        self.assertTrue(outcome.lexical_synced)
                    return total

                with patch.object(lex_read_mod, "_count_fts_rows", side_effect=_count_with_concurrent_onebot_insert):
                    self.assertEqual(
                        repo.count_lexical_hits(LexicalQuery(keyword="FTS5", session_ids=("qq:831907794",), limit=5)),
                        1,
                    )
                    # 并发写已改变 data_version，紧随其后的同线程与跨线程检索均不应再次全表计数。
                    sql_log: list[str] = []
                    repo._connection.set_trace_callback(sql_log.append)
                    try:
                        hits = repo.read_lexical_hits(
                            LexicalQuery(keyword="并发期间", session_ids=("qq:831907794",), limit=5)
                        )
                    finally:
                        repo._connection.set_trace_callback(None)
                    self.assertEqual(len(hits), 1)
                    self.assertFalse(any("SELECT COUNT(*) AS total FROM messages_fts" in sql for sql in sql_log))

                    def _worker_search() -> list[str]:
                        worker_sql: list[str] = []
                        repo._connection.set_trace_callback(worker_sql.append)
                        try:
                            res = repo.read_lexical_hits(
                                LexicalQuery(keyword="并发期间", session_ids=("qq:831907794",), limit=5)
                            )
                            self.assertEqual(len(res), 1)
                        finally:
                            repo._connection.set_trace_callback(None)
                        return worker_sql

                    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                        worker_sql = pool.submit(_worker_search).result()
                    self.assertFalse(any("SELECT COUNT(*) AS total FROM messages_fts" in sql for sql in worker_sql))

                    # 有范围约束的 forward_content_gaps 直接按 scope 下推且在单快照内不受并发写入打断。
                    from trivae.retrieval.structured import ScopeFilters

                    orig_iter = repo._iter_forward_trees

                    def _iter_with_concurrent_write(batch_size: int = 256, scope: ScopeFilters | None = None):
                        service.ingest_event(
                            {
                                "post_type": "message",
                                "message_type": "group",
                                "self_id": 888888,
                                "group_id": 831907794,
                                "user_id": 10001,
                                "time": 1765334700,
                                "message_id": 7002,
                                "message_seq": 104,
                                "sender": {"user_id": 10001, "nickname": "Alice"},
                                "message": [{"type": "text", "data": {"text": "遍历转发期间并发到达"}}],
                            }
                        )
                        return orig_iter(batch_size, scope)

                    with patch.object(repo, "_iter_forward_trees", side_effect=_iter_with_concurrent_write):
                        self.assertEqual(repo.forward_content_gaps(ScopeFilters(session_ids=("qq:831907794",))), ())
                        self.assertEqual(repo.forward_content_gaps(ScopeFilters()), ())
            finally:
                service.close()
                repo.close()

    def test_ws_reconnect_backfills_missed_group_messages_and_deduplicates(self) -> None:
        import time
        from typing import Any

        from starlette.testclient import TestClient

        from trivae.interfaces.onebot_backfill import OneBotBackfillSettings

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "canonical.sqlite3"
            base_sec = int(time.time()) - 300
            with OneBotIngestService(db_path, allowed_group_ids=("831907794",)) as service:
                # 断线前数据库已有的一条旧消息。
                first = service.ingest_event(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "self_id": 888888,
                        "group_id": 831907794,
                        "user_id": 10001,
                        "time": base_sec,
                        "message_id": 9001,
                        "message_seq": 10,
                        "sender": {"user_id": 10001, "nickname": "Alice"},
                        "message": [{"type": "text", "data": {"text": "断线前已有消息"}}],
                    }
                )
                self.assertEqual(first.status, "inserted")
                SQLiteLexicalIndex(db_path).rebuild()

                app = create_onebot_app(
                    service,
                    token="backfill-secret",
                    backfill_settings=OneBotBackfillSettings(
                        enabled=True,
                        initial_delay_seconds=0.0,
                        page_size=2,
                        max_messages_per_group=10,
                        max_lookback_hours=48,
                        overlap_seconds=60,
                        page_delay_seconds=0.0,
                        action_timeout_seconds=5.0,
                    ),
                )

                # 模拟 NapCat 在 WS 重连后响应两页 get_group_msg_history（跨页去重 + 命中已有消息后停止）。
                page_1 = [
                    {
                        "group_id": 831907794,
                        "user_id": 10002,
                        "time": base_sec + 200,
                        "message_id": 9003,
                        "message_seq": 12,
                        "sender": {"user_id": 10002, "nickname": "Bob"},
                        "message": [{"type": "text", "data": {"text": "离线期间漏掉消息B"}}],
                    },
                    {
                        "group_id": 831907794,
                        "user_id": 10002,
                        "time": base_sec + 100,
                        "message_id": 9002,
                        "message_seq": 11,
                        "sender": {"user_id": 10002, "nickname": "Bob"},
                        "message": [{"type": "text", "data": {"text": "离线期间漏掉消息A"}}],
                    },
                ]
                page_2 = [
                    {
                        "group_id": 831907794,
                        "user_id": 10001,
                        "time": base_sec - 120,
                        "message_id": 9000,
                        "message_seq": 9,
                        "sender": {"user_id": 10001, "nickname": "Alice"},
                        "message": [{"type": "text", "data": {"text": "更早历史边界消息"}}],
                    },
                    {
                        "group_id": 831907794,
                        "user_id": 10001,
                        "time": base_sec,
                        "message_id": 9001,
                        "message_seq": 10,
                        "sender": {"user_id": 10001, "nickname": "Alice"},
                        "message": [{"type": "text", "data": {"text": "断线前已有消息"}}],
                    },
                ]

                with TestClient(app) as client:
                    with client.websocket_connect("/onebot/v11/ws?access_token=backfill-secret") as ws:
                        # 抢在补采收到历史之前先推送一条最新实时消息，验证它不会抬高重连前的基线水位。
                        ws.send_json(
                            {
                                "post_type": "message",
                                "message_type": "group",
                                "self_id": 888888,
                                "group_id": 831907794,
                                "user_id": 10002,
                                "time": base_sec + 280,
                                "message_id": 9004,
                                "message_seq": 13,
                                "sender": {"user_id": 10002, "nickname": "Bob"},
                                "message": [{"type": "text", "data": {"text": "重连后实时到达消息"}}],
                            }
                        )
                        req1 = ws.receive_json()
                        self.assertEqual(req1["action"], "get_group_msg_history")
                        self.assertEqual(req1["params"]["group_id"], "831907794")
                        self.assertNotIn("message_seq", req1["params"])
                        ws.send_json({"status": "ok", "retcode": 0, "echo": req1["echo"], "data": {"messages": page_1}})

                        req2 = ws.receive_json()
                        self.assertEqual(req2["action"], "get_group_msg_history")
                        self.assertEqual(req2["params"]["message_seq"], "9002")
                        self.assertIs(req2["params"]["reverse_order"], True)
                        ws.send_json({"status": "ok", "retcode": 0, "echo": req2["echo"], "data": {"messages": page_2}})

                        # 等待后台补录写完并核对 /healthz 计数器。
                        deadline = time.monotonic() + 5.0
                        health: dict[str, Any] = {}
                        while time.monotonic() < deadline:
                            health = client.get("/healthz").json()
                            if health.get("backfill_runs", 0) >= 1:
                                break
                            time.sleep(0.05)
                        self.assertEqual(health["backfill_runs"], 1)
                        self.assertEqual(health["backfill_inserted"], 2)
                        self.assertIsNotNone(health["last_backfill_at"])

                        # 发送 QQ 已离线但 WS 仍连接的心跳，验证 /healthz 准确标记 bot_online=False。
                        ws.send_json(
                            {
                                "post_type": "meta_event",
                                "meta_event_type": "heartbeat",
                                "status": {"online": False, "good": False},
                            }
                        )
                        hb_deadline = time.monotonic() + 5.0
                        while time.monotonic() < hb_deadline:
                            health = client.get("/healthz").json()
                            if health.get("bot_online") is False:
                                break
                            time.sleep(0.05)
                        self.assertEqual(health["ws_connections"], 1)
                        self.assertIs(health["bot_online"], False)

                        # 同 WS 恢复场景：离线心跳冻结水位后，即便实时消息先于在线心跳到达，也不应跳过离线期间漏收的消息。
                        ws.send_json(
                            {
                                "post_type": "message",
                                "message_type": "group",
                                "self_id": 888888,
                                "group_id": 831907794,
                                "user_id": 10002,
                                "time": base_sec + 600,
                                "message_id": 9006,
                                "message_seq": 15,
                                "sender": {"user_id": 10002, "nickname": "Bob"},
                                "message": [{"type": "text", "data": {"text": "恢复瞬间抢先到达实时消息"}}],
                            }
                        )
                        ws.send_json(
                            {
                                "post_type": "meta_event",
                                "meta_event_type": "heartbeat",
                                "status": {"online": True, "good": True},
                            }
                        )
                        req3 = ws.receive_json()
                        self.assertEqual(req3["action"], "get_group_msg_history")
                        ws.send_json(
                            {
                                "status": "ok",
                                "retcode": 0,
                                "echo": req3["echo"],
                                "data": {
                                    "messages": [
                                        {
                                            "group_id": 831907794,
                                            "user_id": 10002,
                                            "time": base_sec + 400,
                                            "message_id": 9005,
                                            "message_seq": 14,
                                            "sender": {"user_id": 10002, "nickname": "Bob"},
                                            "message": [{"type": "text", "data": {"text": "同连接离线漏收消息"}}],
                                        },
                                        {
                                            "group_id": 831907794,
                                            "user_id": 10002,
                                            "time": base_sec + 200,
                                            "message_id": 9003,
                                            "message_seq": 12,
                                            "sender": {"user_id": 10002, "nickname": "Bob"},
                                            "message": [{"type": "text", "data": {"text": "离线期间漏掉消息B"}}],
                                        },
                                    ]
                                },
                            }
                        )
                        hb_rec_deadline = time.monotonic() + 5.0
                        while time.monotonic() < hb_rec_deadline:
                            health = client.get("/healthz").json()
                            if health.get("backfill_runs", 0) >= 2:
                                break
                            time.sleep(0.05)
                        self.assertEqual(health["backfill_runs"], 2)
                        self.assertEqual(health["backfill_inserted"], 3)

            repo = SQLiteCanonicalReadRepository(db_path)
            try:
                hits_a = repo.read_lexical_hits(LexicalQuery(keyword="漏掉消息A", session_ids=("qq:831907794",), limit=5))
                hits_b = repo.read_lexical_hits(LexicalQuery(keyword="漏掉消息B", session_ids=("qq:831907794",), limit=5))
                hits_c = repo.read_lexical_hits(LexicalQuery(keyword="同连接离线漏收消息", session_ids=("qq:831907794",), limit=5))
                self.assertEqual(len(hits_a), 1)
                self.assertEqual(len(hits_b), 1)
                self.assertEqual(len(hits_c), 1)
            finally:
                repo.close()

    def test_backfill_new_group_respects_max_lookback_hours(self) -> None:
        import asyncio
        import time

        from trivae.interfaces.onebot_backfill import (
            OneBotBackfillSettings,
            OneBotWsActionClient,
            backfill_allowed_groups,
        )

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "canonical.sqlite3"
            now_sec = int(time.time())
            with OneBotIngestService(db_path, allowed_group_ids=("831907794",)) as service:

                async def scenario() -> None:
                    client_holder: list[OneBotWsActionClient] = []

                    async def fake_send(payload: dict[str, object]) -> None:
                        client_holder[0].resolve_response(
                            {
                                "status": "ok",
                                "retcode": 0,
                                "echo": payload["echo"],
                                "data": {
                                    "messages": [
                                        {
                                            "group_id": 831907794,
                                            "user_id": 10001,
                                            "time": now_sec - 72 * 3600,
                                            "message_id": 9100,
                                            "sender": {"user_id": 10001, "nickname": "Old"},
                                            "message": [{"type": "text", "data": {"text": "72小时前旧消息"}}],
                                        },
                                        {
                                            "group_id": 831907794,
                                            "user_id": 10002,
                                            "time": now_sec - 3600,
                                            "message_id": 9101,
                                            "sender": {"user_id": 10002, "nickname": "New"},
                                            "message": [{"type": "text", "data": {"text": "1小时前新消息"}}],
                                        },
                                    ]
                                },
                            }
                        )

                    action_client = OneBotWsActionClient(fake_send)
                    client_holder.append(action_client)
                    summary = await backfill_allowed_groups(
                        service,
                        action_client,
                        OneBotBackfillSettings(
                            enabled=True,
                            initial_delay_seconds=0.0,
                            max_lookback_hours=48,
                            page_delay_seconds=0.0,
                        ),
                        now_ms_fn=lambda: now_sec * 1000,
                    )
                    self.assertEqual(summary.inserted, 1)

                asyncio.run(scenario())

    def test_onebot_monitor_debounce_alert_and_recovery_mail(self) -> None:
        from datetime import datetime, timedelta

        from trivae.digest.contracts import TIMEZONE
        from trivae.interfaces.onebot_monitor import OneBotMonitorSettings, check_onebot_health_and_notify

        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "monitor-state.json"
            mail_env = Path(tmp) / ".env.alert"
            mail_env.write_text(
                "\n".join(
                    [
                        "TRIVAE_SMTP_HOST=smtp.qq.com",
                        "TRIVAE_SMTP_PORT=465",
                        "TRIVAE_SMTP_USERNAME=sender@qq.com",
                        "TRIVAE_SMTP_PASSWORD=secret-auth-code",
                        "TRIVAE_MAIL_FROM=sender@qq.com",
                        "TRIVAE_MAIL_TO=2813288477@qq.com",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            settings = OneBotMonitorSettings(
                health_url="http://127.0.0.1:8711/healthz",
                state_file=state_file,
                offline_minutes=15,
                mail_env_file=mail_env,
                webui_url="http://47.117.164.61:8888",
            )
            sent: list[tuple[str, str, str]] = []

            def fake_send(mail_settings: object, *, subject: str, text: str, document: str) -> str:
                sent.append((str(getattr(mail_settings, "recipient")), subject, text))
                return f"<msg-{len(sent)}@qq.com>"

            t0 = datetime(2026, 12, 11, 1, 0, 0, tzinfo=TIMEZONE)

            def offline_probe(_url: str) -> dict[str, object]:
                return {"status": "offline", "ws_connections": 0, "inserted": 649}

            def online_probe(_url: str) -> dict[str, object]:
                return {"status": "online", "ws_connections": 1, "backfill_inserted": 5}

            # 首次发现离线 -> 等待阈值，不发信。
            r1 = check_onebot_health_and_notify(settings, now=t0, probe_fn=offline_probe, send_mail_fn=fake_send)
            self.assertEqual(r1.action, "waiting_threshold")
            self.assertEqual(len(sent), 0)

            # 持续离线 16 分钟 -> 发一次告警邮件。
            r2 = check_onebot_health_and_notify(
                settings, now=t0 + timedelta(minutes=16), probe_fn=offline_probe, send_mail_fn=fake_send
            )
            self.assertEqual(r2.action, "alert_sent")
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], "2813288477@qq.com")
            self.assertIn("http://47.117.164.61:8888", sent[0][2])

            # 持续离线 30 分钟 -> 防抖不重复发送。
            r3 = check_onebot_health_and_notify(
                settings, now=t0 + timedelta(minutes=30), probe_fn=offline_probe, send_mail_fn=fake_send
            )
            self.assertEqual(r3.action, "already_alerted")
            self.assertEqual(len(sent), 1)

            # 重新上线 -> 发一封恢复通知并重置状态。
            r4 = check_onebot_health_and_notify(
                settings, now=t0 + timedelta(minutes=35), probe_fn=online_probe, send_mail_fn=fake_send
            )
            self.assertEqual(r4.action, "recovery_sent")
            self.assertEqual(len(sent), 2)
            self.assertIn("已重新上线", sent[1][1])


if __name__ == "__main__":
    unittest.main()
