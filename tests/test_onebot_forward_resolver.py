from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from trivae.data.ingestion.onebot import OneBotIngestService
from trivae.data.storage.sqlite import SQLiteCanonicalStore
from trivae.data.storage.sqlite_lexical import SQLiteLexicalIndex
from trivae.interfaces.onebot_backfill import OneBotBackfillSettings, OneBotWsActionClient
from trivae.interfaces.onebot_cli import create_onebot_app
from trivae.interfaces.onebot_forward_resolver import (
    backfill_unresolved_forwards,
    event_has_unresolved_forward,
    resolve_event_forwards,
)


def _forward_event(message_id: int, forward_id: str, *, group_id: int = 831907794, ts: int = 1796900000) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": group_id,
        "group_name": "测试群",
        "user_id": 123456,
        "self_id": 999999,
        "message_id": message_id,
        "message_seq": message_id,
        "time": ts,
        "sender": {"user_id": 123456, "nickname": "Alice"},
        "message": [{"type": "forward", "data": {"id": forward_id}}],
        "raw_message": f"[CQ:forward,id={forward_id}]",
    }


class _FakeActionClient(OneBotWsActionClient):
    def __init__(self, responses: dict[str, dict[str, Any] | Exception]) -> None:
        async def _noop(_payload: dict[str, Any]) -> None:
            return None

        super().__init__(_noop)
        self._responses = responses
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_action(
        self,
        action: str,
        params: dict[str, Any],
        *,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        del timeout
        self.calls.append((action, params))
        fid = str(params.get("id", ""))
        item = self._responses.get(fid)
        if isinstance(item, Exception):
            raise item
        if item is None:
            return {"status": "ok", "retcode": 0, "data": {"messages": []}}
        return item


class OneBotForwardResolverTests(unittest.TestCase):
    def _init_db(self, root: Path) -> Path:
        db_path = root / "trivae.sqlite3"
        with SQLiteCanonicalStore(db_path):
            pass
        SQLiteLexicalIndex(db_path).rebuild()
        return db_path

    def test_event_has_unresolved_forward_detection(self) -> None:
        self.assertTrue(event_has_unresolved_forward(_forward_event(1, "fwd-1")))
        already_expanded = _forward_event(2, "fwd-2")
        already_expanded["message"] = [
            {"type": "forward", "data": {"id": "fwd-2", "messages": [{"content": {"text": "hi", "elements": []}}]}}
        ]
        self.assertFalse(event_has_unresolved_forward(already_expanded))
        normal_msg = _forward_event(3, "fwd-3")
        normal_msg["message"] = [{"type": "text", "data": {"text": "hello"}}]
        self.assertFalse(event_has_unresolved_forward(normal_msg))

    def test_backfill_enriches_nested_and_syncs_fts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = self._init_db(Path(tmp))
            with OneBotIngestService(db_path, allowed_group_ids={"831907794"}) as service:
                raw_event = _forward_event(1001, "fwd-root")
                first = service.ingest_event(raw_event)
                self.assertEqual(first.status, "inserted")

                client = _FakeActionClient(
                    {
                        "fwd-root": {
                            "status": "ok",
                            "retcode": 0,
                            "data": {
                                "messages": [
                                    {
                                        "type": "node",
                                        "data": {
                                            "user_id": 111,
                                            "nickname": "Bob",
                                            "time": 1796899000,
                                            "content": [{"type": "text", "data": {"text": "外层正文关键词Alpha"}}],
                                        },
                                    },
                                    {
                                        "type": "node",
                                        "data": {
                                            "user_id": 222,
                                            "nickname": "Carol",
                                            "time": 1796899005,
                                            "content": [{"type": "forward", "data": {"id": "fwd-inner"}}],
                                        },
                                    },
                                ]
                            },
                        },
                        "fwd-inner": {
                            "status": "ok",
                            "retcode": 0,
                            "data": {
                                "messages": [
                                    {
                                        "type": "node",
                                        "data": {
                                            "user_id": 333,
                                            "nickname": "Dave",
                                            "time": 1796899010,
                                            "content": [{"type": "text", "data": {"text": "内层正文关键词Beta"}}],
                                        },
                                    }
                                ]
                            },
                        },
                    }
                )
                summary = asyncio.run(backfill_unresolved_forwards(service, client, delay_seconds=0))
                self.assertEqual(summary.candidates, 1)
                self.assertEqual(summary.enriched, 1)
                self.assertEqual(summary.failed, 0)
                self.assertEqual(summary.api_calls, 2)

                remaining = service.list_unresolved_forward_events(limit=10)
                self.assertEqual(remaining, [])

            conn = sqlite3.connect(db_path)
            rows = conn.execute(
                "SELECT content_text FROM forwarded_messages WHERE root_message_id = ? ORDER BY seq",
                ("qq:831907794:onebot:1001",),
            ).fetchall()
            fts_alpha = conn.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'Alpha'").fetchone()[0]
            fts_beta = conn.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'Beta'").fetchone()[0]
            conn.close()
            texts = [r[0] for r in rows]
            self.assertIn("外层正文关键词Alpha", texts)
            self.assertIn("内层正文关键词Beta", texts)
            self.assertEqual(fts_alpha, 1)
            self.assertEqual(fts_beta, 1)

    def test_cycle_and_empty_forward_do_not_loop_or_raise(self) -> None:
        event = _forward_event(2001, "fwd-loop")
        client = _FakeActionClient(
            {
                "fwd-loop": {
                    "status": "ok",
                    "retcode": 0,
                    "data": {
                        "messages": [
                            {
                                "type": "node",
                                "data": {
                                    "user_id": 111,
                                    "nickname": "Bob",
                                    "content": [{"type": "forward", "data": {"id": "fwd-loop"}}],
                                },
                            }
                        ]
                    },
                }
            }
        )
        result = asyncio.run(resolve_event_forwards(event, client, max_calls=4))
        self.assertEqual(result.api_calls, 1)
        self.assertEqual(result.resolved_forwards, 1)
        self.assertEqual(result.failed_forwards, 0)

    def test_live_ws_enriches_without_blocking_read_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = self._init_db(Path(tmp))
            with OneBotIngestService(db_path, allowed_group_ids={"831907794"}) as service:
                app = create_onebot_app(
                    service,
                    token="secret-token",
                    backfill_settings=OneBotBackfillSettings(enabled=False),
                )
                with TestClient(app) as client:
                    with client.websocket_connect("/onebot/v11/ws?access_token=secret-token") as ws:
                        ws.send_json(_forward_event(3001, "fwd-live"))
                        action_req = ws.receive_json()
                        self.assertEqual(action_req["action"], "get_forward_msg")
                        self.assertEqual(action_req["params"], {"id": "fwd-live"})
                        ws.send_json(
                            {
                                "status": "ok",
                                "retcode": 0,
                                "echo": action_req["echo"],
                                "data": {
                                    "messages": [
                                        {
                                            "type": "node",
                                            "data": {
                                                "user_id": 555,
                                                "nickname": "Eve",
                                                "time": 1796900001,
                                                "content": [{"type": "text", "data": {"text": "实时拆解正文Gamma"}}],
                                            },
                                        }
                                    ]
                                },
                            }
                        )
                        # Send a ping-like event to flush event loop before closing WS
                        ws.send_json({"post_type": "meta_event", "meta_event_type": "heartbeat", "status": {"online": True}})
                        import time
                        deadline = time.time() + 3.0
                        count = 0
                        while time.time() < deadline:
                            conn = sqlite3.connect(db_path)
                            count = conn.execute(
                                "SELECT COUNT(*) FROM forwarded_messages WHERE root_message_id = ?",
                                ("qq:831907794:onebot:3001",),
                            ).fetchone()[0]
                            conn.close()
                            if count > 0:
                                break
                            time.sleep(0.05)
                        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
