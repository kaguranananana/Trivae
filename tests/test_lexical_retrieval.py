from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path

from tests.test_ingestion import make_message, write_export
from tests.test_structured_retrieval import _StructuredRetrievalFixture
from trivae.data.ingestion.importer import SharedImporter
from trivae.data.storage.sqlite_lexical import SQLiteLexicalIndex
from trivae.retrieval.lexical import LexicalRetrieval
from trivae.retrieval.structured import InvalidRetrievalQuery, LexicalIndexError, LexicalQuery


class _LexicalRetrievalFixture(_StructuredRetrievalFixture):
    """在 Structured fixture 上构建 FTS derived index 与自动 context。"""

    def setUp(self) -> None:
        super().setUp()
        self.index = SQLiteLexicalIndex(self.database_path)
        self.stats = self.index.rebuild()
        self.lexical = LexicalRetrieval(self.repository)

    def tearDown(self) -> None:
        self.index.close()
        super().tearDown()


class LexicalRetrievalTests(_LexicalRetrievalFixture, unittest.TestCase):
    """在 Structured fixture 上验证 FTS derived index 与自动 context。"""

    def test_fts5_rebuild_and_session_scoped_bounded_hits(self) -> None:
        self.assertTrue(self.stats.fts5_available)
        self.assertEqual(self.stats.indexed_messages, 8)

        result = self.lexical.search(
            LexicalQuery(keyword="alpha", session_ids=("qq:100",), limit=3, context_before=0, context_after=0)
        )

        self.assertEqual(result.total_hits, 5)
        self.assertEqual(len(result.hits), 3)
        self.assertEqual(result.returned_messages, 3)
        self.assertTrue(result.partial)
        self.assertTrue(result.truncated)
        self.assertTrue(all(hit.message.session_id == "qq:100" for hit in result.hits))
        self.assertTrue(all(message.session_id == "qq:100" for message in result.expanded_messages))

    def test_context_merge_dedup_and_hit_preservation(self) -> None:
        query = LexicalQuery(keyword="alpha", session_ids=("qq:100",), limit=5, context_before=2, context_after=2)
        full = self.lexical.search(query)
        self.assertEqual(len(full.hits), 5)
        self.assertEqual(full.returned_messages, 6)
        self.assertIn("qq:100:shared-source", {m.internal_message_id for m in full.expanded_messages})
        self.assertFalse(full.truncated)
        result = self.lexical.search(replace(query, message_limit=5))
        hit_ids = {hit.message.internal_message_id for hit in result.hits}
        expanded_ids = [message.internal_message_id for message in result.expanded_messages]

        self.assertEqual(len(expanded_ids), len(set(expanded_ids)))
        self.assertTrue(hit_ids.issubset(set(expanded_ids)))
        self.assertTrue(result.truncated)
        self.assertFalse(result.partial)
        self.assertEqual(result.returned_messages, 5)

    def test_adjacent_hits_share_context_without_duplicate_messages(self) -> None:
        result = self.lexical.search(
            LexicalQuery(keyword="missing", session_ids=("qq:100",), limit=10, context_before=2, context_after=2)
        )
        expanded_ids = [message.internal_message_id for message in result.expanded_messages]

        self.assertEqual(result.total_hits, 2)
        self.assertEqual(len(expanded_ids), len(set(expanded_ids)))
        self.assertEqual(
            {hit.message.internal_message_id for hit in result.hits},
            {"qq:100:a-missing-1", "qq:100:a-missing-2"},
        )

    def test_deleting_derived_index_preserves_canonical_and_exposes_unavailable(self) -> None:
        self.index.drop()
        self.assertEqual(self.store.count("messages"), 8)

        with self.assertRaises(LexicalIndexError):
            self.lexical.search(LexicalQuery(keyword="alpha"))

        rebuilt = self.index.rebuild()
        self.assertEqual(rebuilt.indexed_messages, 8)

    def test_new_canonical_message_requires_explicit_rebuild(self) -> None:
        """导入新增 canonical fact 后，旧 FTS 必须显式暴露 stale 并 rebuild。"""

        new_export = write_export(
            Path(self.temporary.name),
            "session-a-followup(100).json",
            [make_message("a-rebuild", 7, 1_769_904_000_001, "rebuild marker")],
            chat_name="Session A",
            peer_uid=None,
            version="5.5.64",
        )
        SharedImporter(self.store).import_paths([new_export])

        self.assertEqual(self.store.count("messages"), 9)
        with self.assertRaises(LexicalIndexError):
            self.lexical.search(LexicalQuery(keyword="rebuild", context_before=0, context_after=0))

        rebuilt = self.index.rebuild()
        self.assertEqual(rebuilt.indexed_messages, 9)
        result = self.lexical.search(
            LexicalQuery(keyword="rebuild", session_ids=("qq:100",), context_before=0, context_after=0)
        )
        self.assertEqual(result.total_hits, 1)

    def test_empty_keyword_and_unbounded_lexical_query_are_invalid(self) -> None:
        with self.assertRaises(InvalidRetrievalQuery):
            LexicalQuery(keyword="")
        with self.assertRaises(InvalidRetrievalQuery):
            LexicalQuery(keyword="alpha", limit=None)

    def test_missing_derived_meta_reports_lexical_index_error_before_canonical_revision(self) -> None:
        """缺少 trivae_derived_meta 时，必须先抛出 LexicalIndexError 而非被 canonical_revision 抢先报错。"""

        import sqlite3

        from trivae.data.storage.sqlite_read import SQLiteCanonicalReadRepository

        legacy_db = Path(self.temporary.name) / "legacy-fts.sqlite3"
        with sqlite3.connect(legacy_db) as conn:
            conn.execute("CREATE VIRTUAL TABLE messages_fts USING fts5(internal_message_id, content)")
            conn.commit()
        repo = SQLiteCanonicalReadRepository(legacy_db)
        try:
            query = LexicalQuery(keyword="alpha")
            with self.assertRaisesRegex(LexicalIndexError, "rebuild the derived index"):
                repo.count_lexical_hits(query)
            with self.assertRaisesRegex(LexicalIndexError, "rebuild the derived index"):
                repo.read_lexical_hits(query)
        finally:
            repo.close()

    def test_lexical_whitespace_terms_match_nonadjacent_and_reversed_terms(self) -> None:
        """空格分隔词在 SQLite FTS5 中按非相邻、乱序 AND 匹配，而非整句短语。"""
        from trivae.bootstrap.application import create_application

        texts = ["alpha", "beta", "alpha middle beta", "beta alpha"]
        raw = Path(self.temporary.name) / "terms_raw"
        raw.mkdir()
        messages = [
            make_message(f"m{index}", index, 1_768_435_200_000 + index, text)
            for index, text in enumerate(texts, 1)
        ]
        write_export(raw, "terms(100).json", messages, chat_name="Terms", peer_uid=None, version="5.5.64")
        with create_application(Path(self.temporary.name) / "terms.sqlite3") as application:
            application.import_directory(raw)
            application.rebuild_lexical_index()
            result = application.lexical_retrieval.search(
                LexicalQuery(keyword="alpha beta", limit=10, context_before=0, context_after=0)
            )
        self.assertEqual(result.total_hits, 2)
        self.assertEqual({message.normalized_content for message in result.expanded_messages}, set(texts[2:]))
