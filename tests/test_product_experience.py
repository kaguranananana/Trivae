from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from trivae.feedback.contracts import FeedbackRecord
from trivae.feedback.sqlite import SQLiteFeedbackStore


class ProductExperienceHardeningTests(unittest.TestCase):
    """覆盖独立用户反馈存储的 upsert 与 identity 契约。"""

    def test_feedback_is_separate_and_upserts_one_query(self) -> None:
        """反馈更新 rating/note，但保留同一条 feedback identity。"""

        with tempfile.TemporaryDirectory() as temporary:
            store = SQLiteFeedbackStore(Path(temporary) / "feedback.sqlite3")
            first = FeedbackRecord(
                feedback_id="pending",
                created_at="pending",
                updated_at="pending",
                conversation_id="conversation-1",
                trace_id="trace-1",
                run_id="run-1",
                scope_snapshot={"allowed_session_ids": ("qq:1",)},
                rating="good",
                note="clear",
            )
            second = FeedbackRecord(
                feedback_id="pending",
                created_at="pending",
                updated_at="pending",
                conversation_id="conversation-1",
                trace_id="trace-1",
                run_id="run-2",
                scope_snapshot={"allowed_session_ids": ("qq:1",)},
                rating="bad",
                note="needs context",
            )

            saved_first = store.save(first)
            saved_second = store.save(second)
            restored = store.get("conversation-1", "trace-1")

            self.assertIsNotNone(restored)
            assert restored is not None
            self.assertEqual(saved_first.feedback_id, saved_second.feedback_id)
            self.assertEqual(restored.rating, "bad")
            self.assertEqual(restored.note, "needs context")
            self.assertEqual(restored.feedback_kind, "user_experiential")
            store.close()


if __name__ == "__main__":
    unittest.main()
