"""用合成 ChatLab 导出验证本地 CLI、消息事务和真实词法检索。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

from trivae.data.storage.sqlite import SQLiteCanonicalStore
from trivae.data.storage.sqlite_lexical import SQLiteLexicalIndex
from trivae.data.storage.sqlite_read import SQLiteCanonicalReadRepository
from trivae.interfaces.cli import main
from trivae.retrieval.structured import LexicalIndexError, LexicalQuery, ScopeFilters


def _message(identity, text="收到", **changes):
    return {
        "platformMessageId": identity,
        "sender": "private-sender",
        "accountName": "private-name",
        "timestamp": 1_703_001_600,
        "type": 0,
        "content": text,
        **changes,
    }


@pytest.fixture
def weflow(tmp_path, capsys):
    database = tmp_path / "private" / "wechat.sqlite3"

    def run(messages, *, name="private-group", filename="private-export.json", expected=0):
        path = tmp_path / filename
        export = {
            "chatlab": {"version": "0.0.2", "generator": "WeFlow", "exportedAt": 1_703_001_800},
            "meta": {"platform": "wechat", "type": "group", "groupId": "100", "name": name, "ownerId": "private-owner"},
            "members": [{"platformId": "private-sender", "accountName": "private-name"}],
            "messages": messages,
        }
        path.write_text(json.dumps(export, ensure_ascii=False), encoding="utf-8")
        code = main(["import-weflow", "--file", str(path), "--database", str(database), "--merge"])
        out, err = capsys.readouterr()
        assert code == expected, (out, err)
        assert "private-" not in out + err
        return json.loads(out)

    return database, run


def test_replay_and_overlap_preserve_occurrences_and_resolve_reply(weflow):
    database, run = weflow
    # 同一人在同一秒连发，长 ID 不允许经过浮点转换。
    original = "98765432109876543210"
    first = [_message(original), _message("98765432109876543211"), _message("m3", "private-text")]
    reply = _message("m4", "private-keyword", type=25, timestamp=1_703_001_601, replyToMessageId=original)
    a = run(first)
    replay = run(first, filename="private-copy.json")
    b = run([*first[1:], reply], name="private-renamed")
    assert [(r["inserted_count"], r["duplicate_count"]) for r in (a, replay, b)] == [(3, 0), (0, 3), (1, 2)]
    assert replay["index_action"] == "reused"
    assert all(r["index_status"] == "ready" and r["conflict_count"] == r["error_count"] == 0 for r in (a, replay, b))
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone() == (4,)
        assert db.execute("SELECT COUNT(*) FROM message_sources").fetchone() == (6,)
        assert db.execute("SELECT session_id, name FROM chat_sessions").fetchall() == [
            ("wechat:100", "private-renamed")
        ]
    with closing(SQLiteCanonicalReadRepository(database)) as reader:
        (hit,) = reader.read_lexical_hits(LexicalQuery(keyword="keyword", session_ids=("wechat:100",)))
        assert hit.message.source_message_id == "m4"
        (parent,) = reader.read_message_reply_targets_for_anchors((hit.message,), ScopeFilters(), limit=2)
        assert (parent.source_message_id, parent.normalized_content, parent.timestamp) == (
            original,
            "收到",
            1_703_001_600_000,
        )


def test_conflict_is_counted_within_duplicates_and_keeps_first_text(weflow):
    database, run = weflow
    run([_message("m1", "private-first")])
    conflict = run([_message("m1", "private-changed")], expected=1)
    assert conflict["duplicate_count"] == conflict["conflict_count"] == 1
    assert conflict["error_count"] == conflict["inserted_count"] == 0
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT content_text FROM messages").fetchall() == [("private-first",)]
        assert db.execute("SELECT variant_kind FROM message_variants").fetchall() == [("conflict",)]


def test_bad_record_keeps_original_offsets_for_diagnostics_and_search(weflow):
    database, run = weflow
    partial = run([_message("m1"), _message("bad", timestamp=True), _message("m3", "private-valid")], expected=1)
    assert partial["inserted_count"] == 2 and partial["error_count"] == 1
    with closing(sqlite3.connect(database)) as db:
        rows = db.execute("SELECT source_record_index FROM import_errors WHERE batch_id=?", (partial["batch_id"],))
        assert rows.fetchall() == [(1,)]
        assert db.execute(
            "SELECT canonical_source_record_index FROM messages WHERE source_message_id='m3'"
        ).fetchone() == (2,)
    with closing(SQLiteCanonicalReadRepository(database)) as reader:
        assert reader.count_lexical_hits(LexicalQuery(keyword="valid")) == 1


def test_failed_index_can_be_rebuilt_by_replaying_committed_file(weflow):
    database, run = weflow
    messages = [_message("m1", "private-recover")]
    with patch.object(SQLiteLexicalIndex, "rebuild", side_effect=LexicalIndexError("private-error")):
        failed = run(messages, expected=1)
    assert failed["index_status"] == "failed" and failed["inserted_count"] == 1
    retried = run(messages)
    assert retried["index_action"] == "repaired"
    assert retried["index_status"] == "ready" and retried["inserted_count"] == 0
    with closing(SQLiteCanonicalReadRepository(database)) as reader:
        assert reader.count_lexical_hits(LexicalQuery(keyword="recover")) == 1


def test_failed_write_rolls_back_only_the_current_file(weflow):
    database, run = weflow
    run([_message("m1")])
    write = SQLiteCanonicalStore.write_message

    def fail_second(store, message):
        if message.source_message_id == "m3":
            raise sqlite3.OperationalError("private-error")
        return write(store, message)

    incoming = [_message("m2"), _message("m3")]
    with patch.object(SQLiteCanonicalStore, "write_message", fail_second):
        run(incoming, expected=1)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT source_message_id FROM messages").fetchall() == [("m1",)]
        assert db.execute("SELECT COUNT(*) FROM sources").fetchone() == (1,)
        assert db.execute("SELECT COUNT(*) FROM import_batches").fetchone() == (1,)
    assert run(incoming)["inserted_count"] == 2
