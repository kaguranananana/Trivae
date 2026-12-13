"""定时入口的真实 sqlite-vec 扫描边界、跨进程水位和损坏回滚。"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.test_semantic_incremental import assert_full_equivalent, builder, import_messages, messages, rows
from tests.test_semantic_resume import _ResumeProvider
from trivae.bootstrap.application import create_application
from trivae.interfaces.cli import main
from trivae.retrieval.semantic import validation
from trivae.retrieval.semantic.contracts import SemanticIndexStorageError, SemanticIndexUnavailable
from trivae.retrieval.semantic.index import SQLiteSemanticIndex


def test_scheduled_checks_only_changed_ids_across_restarts(tmp_path: Path) -> None:
    database = tmp_path / "app.sqlite3"
    with create_application(database, semantic_provider=_ResumeProvider()) as app:
        import_messages(app, tmp_path, messages(0, 10) + messages(100, 80))
        builder(app)
        _, report = app.scheduled_semantic_update()
        assert (report["scope"], report["reason"]) == ("full", "rebuild")
    with create_application(database, semantic_provider=_ResumeProvider()) as app:
        current = builder(app)
        import_messages(app, tmp_path, messages(10, 3), "next.json")
        statements: list[str] = []
        c = current.store._connection
        c.set_trace_callback(statements.append)
        try:
            stats, report = app.scheduled_semantic_update()
            idle_sql: list[str] = []
            c.set_trace_callback(idle_sql.append)
            _, idle = app.scheduled_semantic_update()
        finally:
            c.set_trace_callback(None)
        assert 0 < stats.retained_chunk_count < stats.affected_chunk_count < stats.chunk_count
        assert stats.removed_chunk_count == 0
        assert stats.retained_chunk_count == 8
        assert report == {
            "scope": "incremental", "status": "valid", "checked_removed": stats.removed_chunk_count,
            "checked_inserted": stats.affected_chunk_count - stats.retained_chunk_count,
            "checked_retained": stats.retained_chunk_count,
        }
        assert idle == {
            "scope": "unchanged", "status": "valid", "checked_removed": 0, "checked_inserted": 0, "checked_retained": 0,
        }
        assert "semantic_vectors_" not in " ".join(idle_sql).lower()
        deletes = [q.lower() for q in statements if q.lower().startswith("delete from semantic_vectors_")]
        assert len(deletes) == stats.removed_chunk_count
        assert all(q.partition("where vector_id=")[2].isdigit() for q in deletes)
        # 包含 sqlite-vec 的内部 SQL。IN 子查询在 vec0 上会退化为整个 rowids 表排序扫描。
        sql = " ".join(" ".join(statements).lower().split())
        for forbidden in (
            "intersect", "count(distinct parent_id)", "count(*) from semantic_chunks",
            "from semantic_chunks where embedding_input is null", "order by chunk_id, chunk_offset",
        ):
            assert forbidden not in sql
        assert_full_equivalent(app, tmp_path, current)


def test_append_keeps_unchanged_pairs_across_batches(tmp_path: Path) -> None:
    with create_application(tmp_path / "app.sqlite3", semantic_provider=_ResumeProvider()) as app:
        import_messages(app, tmp_path, messages(0, 103))
        current = builder(app)
        app.scheduled_semantic_update()
        db = current.store._connection
        before = set(db.execute("SELECT * FROM semantic_chunks"))
        import_messages(app, tmp_path, messages(103, 3), "more.json")
        statements: list[str] = []
        db.set_trace_callback(statements.append)
        try:
            stats, report = app.scheduled_semantic_update()
        finally:
            db.set_trace_callback(None)
        after = set(db.execute("SELECT * FROM semantic_chunks"))
        assert len(before & after) == 80
        assert stats.retained_chunk_count == report["checked_retained"] == 80
        assert stats.removed_chunk_count == report["checked_removed"] == len(before - after) == 2
        assert stats.affected_chunk_count == 85
        assert report["checked_inserted"] == len(after - before) == 5
        sql = [q.lstrip().lower() for q in statements]
        for table in ("semantic_vectors_3", "semantic_chunks"):
            assert sum(q.startswith(f"delete from {table} ") for q in sql) == 2
            assert sum(q.startswith(f"insert into {table}(") for q in sql) == 5
        assert_full_equivalent(app, tmp_path, current)


def test_daily_check_even_when_unchanged_and_catch_up(tmp_path: Path) -> None:
    with patch.object(validation, "datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2026, 12, 12, 2, 59, tzinfo=timezone(timedelta(hours=8)))
        assert validation.validation_day() == "2026-12-11"
        clock.now.return_value = clock.now.return_value.replace(hour=3, minute=0)
        assert validation.validation_day() == "2026-12-12"
    with create_application(tmp_path / "app.sqlite3", semantic_provider=_ResumeProvider()) as app:
        import_messages(app, tmp_path, messages(0, 10))
        current = builder(app)
        current.update()
        with patch.object(validation, "validation_day", return_value="2026-12-11"):
            assert app.scheduled_semantic_update()[1]["reason"] == "baseline"
        with patch.object(validation, "validation_day", return_value="2026-12-14"):
            assert app.scheduled_semantic_update()[1]["reason"] == "daily"
            assert app.scheduled_semantic_update()[1]["scope"] == "unchanged"
            current.rebuild()
            assert app.scheduled_semantic_update()[1]["scope"] == "full"


def test_untouched_damage_not_certified_and_daily_rejects_before_commit(tmp_path: Path) -> None:
    with create_application(tmp_path / "app.sqlite3", semantic_provider=_ResumeProvider()) as app:
        import_messages(app, tmp_path, messages(0, 10) + messages(100, 10))
        current = builder(app)
        app.scheduled_semantic_update()
        c = current.store._connection
        with c:
            c.execute("DELETE FROM semantic_vectors_3 WHERE vector_id=1")
        import_messages(app, tmp_path, messages(110, 2), "new.json")
        assert app.scheduled_semantic_update()[1]["scope"] == "incremental"
        before = rows(current.store)
        rev = current.store.state().canonical_revision
        import_messages(app, tmp_path, messages(112, 2), "next.json")
        with patch.object(validation, "validation_day", return_value="2099-01-01"):
            with pytest.raises(SemanticIndexStorageError, match="missing=1"):
                app.scheduled_semantic_update()
        assert current.store.state().canonical_revision == rev
        assert rows(current.store) == before
        with pytest.raises(SemanticIndexStorageError, match="missing=1"):
            app.scheduled_semantic_update()


@pytest.mark.parametrize("damage", ["old", "new", "deleted", "input", "retained_norm"])
def test_reject_changed_pair_damage(tmp_path: Path, damage: str) -> None:
    with create_application(tmp_path / "app.sqlite3", semantic_provider=_ResumeProvider()) as app:
        import_messages(app, tmp_path, messages(0, 10))
        current = builder(app)
        app.scheduled_semantic_update()
        c = current.store._connection
        with c:
            if damage == "old":
                c.execute("DELETE FROM semantic_vectors_3 WHERE vector_id=1")
            if damage == "input":
                c.execute("UPDATE semantic_chunks SET embedding_input=NULL WHERE vector_id=1")
        before = rows(current.store)
        revision = current.store.state().canonical_revision
        import_messages(app, tmp_path, messages(10, 1), "new.json")
        removed_id = c.execute("SELECT MAX(vector_id) FROM semantic_chunks").fetchone()[0]
        if damage == "deleted":
            with app.store.connection as db:
                db.execute("UPDATE messages SET content_text='改变旧块输入' WHERE source_message_id='m9'")
        finish = current.store.finish

        def corrupt(status):
            finish(status)
            if damage == "new":
                c.execute("DELETE FROM semantic_vectors_3 WHERE vector_id=(SELECT MAX(vector_id) FROM semantic_chunks)")
            if damage == "deleted":
                c.execute("INSERT INTO semantic_vectors_3 VALUES (?, '[1,0,0]')", (removed_id,))
            if damage == "retained_norm":
                c.execute("UPDATE semantic_vectors_3 SET embedding='[2,0,0]' WHERE vector_id=1")

        with patch.object(current.store, "finish", side_effect=corrupt):
            with pytest.raises(SemanticIndexStorageError, match="semantic incremental (missing|deletion|invalid vector)"):
                app.scheduled_semantic_update()
        assert current.store.state().canonical_revision == revision
        assert rows(current.store) == before
        if damage in ("new", "deleted"):
            assert app.scheduled_semantic_update()[1]["reason"] == "baseline"


def test_scheduled_cli_does_not_change_manual_full_validation(tmp_path: Path, capsys) -> None:
    database = tmp_path / "app.sqlite3"
    with create_application(database, semantic_provider=_ResumeProvider()) as app:
        import_messages(app, tmp_path, messages(0, 12))
    args = ["semantic", "update", "--database", str(database)]
    with patch("trivae.interfaces.cli.semantic.create_embedding_provider", return_value=_ResumeProvider()):
        assert main([*args, "--scheduled"]) == 0
        assert json.loads(capsys.readouterr().out)["integrity"]["scope"] == "full"
        assert main([*args, "--scheduled"]) == 0
        assert json.loads(capsys.readouterr().out)["integrity"]["scope"] == "unchanged"
        assert main(args) == 0
        assert json.loads(capsys.readouterr().out)["integrity"]["vector_count"] > 0


@pytest.mark.parametrize("daily", [False, True])
def test_zero_chunks_are_valid_but_not_searchable(tmp_path: Path, daily: bool) -> None:
    database = tmp_path / "app.sqlite3"
    with create_application(database, semantic_provider=_ResumeProvider()) as app:
        current = builder(app)
        if not daily:
            stats, report = app.scheduled_semantic_update()
            assert stats.chunk_count == report["vector_count"] == 0
        import_messages(app, tmp_path, messages(0, 2))
        assert app.scheduled_semantic_update()[0].chunk_count == 1
        with sqlite3.connect(database) as connection:
            connection.execute("DELETE FROM messages")
        day = "2099-01-01" if daily else validation.validation_day()
        with patch.object(validation, "validation_day", return_value=day):
            stats, report = app.scheduled_semantic_update()
            assert stats.removed_chunk_count == 1 and stats.chunk_count == 0
            assert report["scope"] == ("full" if daily else "incremental")
            assert app.scheduled_semantic_update()[1]["scope"] == "unchanged"
        with pytest.raises(SemanticIndexUnavailable, match="no vector chunks"):
            current.store.dense_search(current.identity, (0., 0., 1.), 1)


def test_failed_scheduled_rebuild_never_publishes_bad_vectors(tmp_path: Path) -> None:
    class BadProvider(_ResumeProvider):
        @staticmethod
        def _vector(text):
            return (0., 0., 2.)

    with create_application(tmp_path / "app.sqlite3", semantic_provider=BadProvider()) as app:
        import_messages(app, tmp_path, messages(0, 2))
        current = builder(app)
        reader = SQLiteSemanticIndex(current.store.database_path)
        try:
            for mode in ("full", "resume"):
                with pytest.raises(SemanticIndexStorageError, match="full check failed"):
                    app.scheduled_semantic_update()
                assert reader.state().status == "failed", mode
                with pytest.raises(SemanticIndexUnavailable):
                    reader.dense_search(current.identity, (0., 0., 1.), 1)
        finally:
            reader.close()
