"""get_recent_messages capability/contract/ordering regression（Failure A）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.test_ingestion import make_message, write_export
from trivae.capabilities.contracts import (
    CapabilityContractError,
    ExecutionScope,
    GetRecentMessagesInput,
)
from trivae.capabilities.recent_messages import RecentMessagesCapability
from trivae.data.storage.sqlite import SQLiteCanonicalStore
from trivae.data.storage.sqlite_read import SQLiteCanonicalReadRepository
from trivae.retrieval.structured import MessageQuery, StructuredRetrieval


class RecentMessagesOrderingTests(unittest.TestCase):
    """§4.4 ordering contract：先选窗口内最新 limit 条，再按阅读顺序返回。"""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        directory = Path(self.temporary.name)
        self.database_path = directory / "recent.sqlite3"
        messages = [
            make_message(f"m{index}", index, base + index * 60_000, f"message {index}", sender_uid="u_a")
            for index, base in enumerate((1_786_780_800_000,) * 4, start=1)
        ]
        export = write_export(
            directory,
            "Recent(910).json",
            messages,
            chat_name="Recent",
            peer_uid=None,
            version="5.5.64",
        )
        self.store = SQLiteCanonicalStore(self.database_path)
        from trivae.data.ingestion.importer import SharedImporter

        SharedImporter(self.store).import_paths([export])
        self.repository = SQLiteCanonicalReadRepository(self.database_path)
        self.retrieval = StructuredRetrieval(self.repository)

    def tearDown(self) -> None:
        self.repository.close()
        self.store.close()
        self.temporary.cleanup()

    def _retrieve(self, limit: int):
        return self.retrieval.retrieve_recent_messages(MessageQuery(limit=limit))

    def test_latest_limit_selection_returns_chronologically(self) -> None:
        result = self._retrieve(2)
        contents = [m.normalized_content for m in result.messages]
        self.assertEqual(contents, ["message 3", "message 4"])
        self.assertEqual(result.total_hits, 4)
        self.assertEqual(result.returned_count, 2)
        self.assertTrue(result.truncated)


class RecentMessagesCapabilityTests(unittest.TestCase):
    """输入契约、trusted scope、archive_latest resolve 与 zero-result ok。"""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        directory = Path(self.temporary.name)
        self.database_path = directory / "recent-cap.sqlite3"
        base = 1_786_700_000_000
        messages = [
            make_message("r1", 1, base, "第一条", sender_uid="u_a"),
            make_message("r2", 2, base + 86_400_000, "第二条", sender_uid="u_b"),
        ]
        export = write_export(
            directory,
            "Recent Cap(920).json",
            messages,
            chat_name="Recent Cap",
            peer_uid=None,
            version="5.5.64",
        )
        self.store = SQLiteCanonicalStore(self.database_path)
        from trivae.data.ingestion.importer import SharedImporter

        SharedImporter(self.store).import_paths([export])
        self.repository = SQLiteCanonicalReadRepository(self.database_path)
        self.capability = RecentMessagesCapability(StructuredRetrieval(self.repository))
        self.latest = base + 86_400_000

    def tearDown(self) -> None:
        self.repository.close()
        self.store.close()
        self.temporary.cleanup()

    def test_no_args_defaults_to_recent_two_days_archive_latest(self) -> None:
        # B1 contract：SDK `{}` 合法调用 ≡ relative 2 days；不再出现 SDK 合法/Capability 拒绝。
        scope = ExecutionScope(allowed_session_ids=("qq:920",))
        request = GetRecentMessagesInput()
        result = self.capability.execute(request, scope)
        self.assertEqual(result.total_hits, 2)
        query_end = result.query.to_dict()["end_timestamp"]
        self.assertEqual(query_end, self.latest + 1)

    def test_relative_anchor_uses_sender_filtered_archive_latest(self) -> None:
        """成员 recent 的 archive_latest 必须来自该成员，而不是全体成员。"""

        scope = ExecutionScope(allowed_session_ids=("qq:920",))
        request = GetRecentMessagesInput(
            time_range={"kind": "relative", "amount": 1, "unit": "hour", "anchor": "archive_latest"},
            sender_user_ids=("qq:uid:u_a",),
            limit=10,
        )
        result = self.capability.execute(request, scope)

        # u_b 的更晚消息不能把 u_a 的一小时窗口向后拖移。
        sender_latest = self.latest - 86_400_000
        self.assertEqual(result.query.sender_user_ids, ("qq:uid:u_a",))
        self.assertEqual(result.total_hits, 1)
        self.assertEqual([message.internal_message_id for message in result.messages], ["qq:920:r1"])
        self.assertEqual(result.query.end_timestamp, sender_latest + 1)
        self.assertEqual(result.metadata.details["resolved_time_range"]["anchor_timestamp"], sender_latest)

    def test_reversed_range_and_invalid_inputs_are_contract_errors(self) -> None:
        with self.assertRaises(CapabilityContractError):
            GetRecentMessagesInput(start_timestamp=200, end_timestamp=100)
        with self.assertRaises(CapabilityContractError):
            GetRecentMessagesInput(start_timestamp=100, limit=0)
        with self.assertRaises(CapabilityContractError):
            GetRecentMessagesInput(time_range={"kind": "relative", "amount": 1, "unit": "hour"}, limit=10)
        with self.assertRaises(CapabilityContractError):
            GetRecentMessagesInput(limit=-1)

    def test_relative_anchor_missing_in_empty_scope_is_legal_zero_result(self) -> None:
        # trusted session 无消息时 archive_latest 不存在；zero-result 契约下这是合法空结果
        # 而不是参数错误（旧实现曾抛 CapabilityContractError 导致模型进入无效重试）。
        scope = ExecutionScope(allowed_session_ids=("qq:999",))
        request = GetRecentMessagesInput(
            time_range={"kind": "relative", "amount": 1, "unit": "week", "anchor": "archive_latest"},
            limit=10,
        )
        result = self.capability.execute(request, scope)
        self.assertEqual(result.total_hits, 0)
        self.assertEqual(len(result.messages), 0)
        self.assertFalse(result.truncated)
        self.assertEqual(result.coverage.status, "complete")

    def test_min_chars_filters_short_chatter_and_persists_in_cursor(self) -> None:
        scope = ExecutionScope(allowed_session_ids=("qq:920",))
        all_msgs = self.capability.execute(
            GetRecentMessagesInput(
                time_range={"kind": "relative", "amount": 30, "unit": "day", "anchor": "archive_latest"},
                limit=10,
            ),
            scope,
        )
        max_len = max(len(m.normalized_content) for m in all_msgs.messages)
        filtered = self.capability.execute(
            GetRecentMessagesInput(
                time_range={"kind": "relative", "amount": 30, "unit": "day", "anchor": "archive_latest"},
                min_chars=max_len,
                limit=1,
            ),
            scope,
        )
        self.assertGreaterEqual(filtered.total_hits, 1)
        self.assertTrue(all(len(m.normalized_content) >= max_len for m in filtered.messages))
        if filtered.metadata.details.get("next_cursor") is not None:
            cursor = filtered.metadata.details["next_cursor"]
            self.assertEqual(cursor["min_chars"], max_len)
            with self.assertRaises(CapabilityContractError):
                GetRecentMessagesInput(cursor=cursor, min_chars=max_len + 1, limit=1)
            next_page = self.capability.execute(GetRecentMessagesInput(cursor=cursor, limit=1), scope)
            self.assertTrue(all(len(m.normalized_content) >= max_len for m in next_page.messages))
        with self.assertRaises(CapabilityContractError):
            GetRecentMessagesInput(min_chars=0, limit=5)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
