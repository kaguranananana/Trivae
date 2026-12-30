"""Synthetic-only tests for local search isolation, evidence binding and cutoff semantics."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

from tests.test_weflow_cli import _message
from trivae.bootstrap.weflow_search import search_weflow
from trivae.data.storage.sqlite import SQLiteCanonicalStore
from trivae.interfaces.cli import main

# Two adjacent seconds straddling midnight local time.
BEFORE = 1_703_001_599
AFTER = BEFORE + 1


@pytest.fixture
def fixture(tmp_path, capsys):
    database = tmp_path / "dedicated" / "wechat.sqlite3"

    def add(rows, group="100", name="private-room"):
        path = tmp_path / "private-records.json"
        path.write_text(json.dumps({
            "chatlab": {"version": "0.0.2", "exportedAt": AFTER + 600},
            "meta": {"platform": "wechat", "type": "group", "groupId": group,
                     "name": name, "ownerId": "private-owner"},
            "members": [{"platformId": "private-sender", "accountName": "private-name"}],
            "messages": rows,
        }), encoding="utf-8")
        assert main(["import-weflow", "--file", str(path), "--database", str(database), "--merge"]) == 0
        return json.loads(capsys.readouterr().out)

    def find(*args, path=database, expected=0):
        with (
            patch("trivae.interfaces.cli.create_application", side_effect=AssertionError("writable Application")),
            patch("socket.socket.connect", side_effect=AssertionError("unexpected network")),
        ):
            rc = main(["search-weflow", "--database", str(path), *args])
        out, err = capsys.readouterr()
        assert not err
        assert rc == expected, out
        if "--show-text" not in args or expected:
            assert "private-" not in out
        return json.loads(out)

    return database, add, find


def test_literal_and_question_modes_are_distinct_and_replay_has_no_side_effects(fixture):
    database, add, find = fixture
    source = add([_message("p", "票据提交到办公室 private-one"), _message("v", "改好了 private-two")])
    original = database.read_bytes()
    assert find("--keyword", "票据 会议")["returned"] == 0
    assert find("--keyword", "票据要提交到哪里？")["returned"] == 0
    report = find("--query", "票据要提交到哪里？")
    assert report["mode"] == "query" and report["terms_with_hits"] >= 2
    first, = report["matches"]
    assert "sender" not in first and "text" not in first
    assert first["record_index"] == 0 and first["snapshot"] == source["snapshot"]
    assert find("--keyword", "办公室 票据", "--show-text")["matches"][0]["text"].endswith("private-one")
    assert database.read_bytes() == original
    assert list(database.parent.glob("*.sqlite3")) == [database]


def test_scope_applies_to_match_parent_and_neighbors_and_preserves_alias_at_send_time(fixture):
    database, add, find = fixture
    add([_message("a", "原通知", timestamp=BEFORE-1), _message("b", "确认改期", type=25,
        replyToMessageId="a", groupNickname="当时昵称", timestamp=BEFORE)])
    args = ("--query", "改期", "--as-of", "2023-12-19", "--show-text", "--context", "3")
    before = find(*args)
    add([_message("c", "确认改期 private-future", groupNickname="private-new", timestamp=AFTER)],
        name="private-renamed")
    assert find(*args) == before
    assert find("--query", "改期", "--as-of", "2023-12-19T15:59:59Z", "--show-text", "--context", "3") == before
    assert find("--query", "改期", "--as-of", "2023-12-19T23:59:58+08:00")["returned"] == 0
    hit, = before["matches"]
    assert hit["sender"] == "当时昵称" and hit["reply_to"]["text"] == "原通知"
    assert hit["context"] == []
    projected = search_weflow(database, "改期", literal=False, end_ms=AFTER * 1000, context=3)
    assert "private-renamed" not in repr(projected)
    assert find("--query", "改期", "--limit", "1")["truncated"]
    assert find("--query", "改期", "--show-text")["matches"][0]["sender"] == "private-new"


def test_replies_never_escape_group_or_time_window(fixture):
    _, add, find = fixture
    add([_message("target", "private-wrong-group")], group="other")
    add([_message("child", "定位回复", type=25, replyToMessageId="target", timestamp=BEFORE),
         _message("target", "private-later", timestamp=AFTER)])
    args = ("--keyword", "定位回复", "--show-text")
    find(*args, expected=1)
    find(*args, "--group-id", "private-unknown", expected=1)
    assert find(*args, "--group-id", "other")["returned"] == 0
    first, = find(*args, "--group-id", "100", "--as-of", "2023-12-19")["matches"]
    assert first["reply_to"] is None
    hit, = find(*args, "--group-id", "100")["matches"]
    assert hit["reply_to"]["text"] == "private-later"


def test_non_target_and_missing_database_do_not_create_sqlite_files(fixture, tmp_path):
    _, _, find = fixture
    missing = tmp_path / "absent" / "chat.sqlite3"
    find("--keyword", "文", path=missing, expected=1)
    assert not missing.parent.exists()
    qq = tmp_path / "qq.sqlite3"
    with SQLiteCanonicalStore(qq):
        pass
    original, names = qq.read_bytes(), set(tmp_path.iterdir())
    find("--keyword", "消息", path=qq, expected=1)
    assert original == qq.read_bytes() and names == set(tmp_path.iterdir())


def test_mixed_links_and_missing_fts_fail_closed(fixture, tmp_path):
    database, add, find = fixture
    add([_message("only", "private-text")])
    alias = tmp_path / "link.sqlite3"
    alias.symlink_to(database)
    find("--keyword", "private-text", path=alias, expected=1)
    with closing(sqlite3.connect(database)) as con:
        con.execute("UPDATE chat_sessions SET platform='qq'")
        con.commit()
        find("--keyword", "private-text", expected=1)
        con.execute("UPDATE chat_sessions SET platform='wechat'")
        con.execute("DROP TABLE messages_fts")
        con.commit()
    assert "索引" in find("--keyword", "private-text", expected=1)["error"]


def test_snapshot_only_duplicates_distinguishable_and_missing_reply_not_guessed(fixture):
    _, add, find = fixture
    add([_message(None, "到"), _message(None, "到"), _message("c", "排期", type=25, replyToMessageId="x")])
    hits = find("--query", "到")["matches"]
    assert len(hits) == 2 and {r["record_index"] for r in hits} == {0, 1}
    assert "reply_to" not in find("--keyword", "排期")["matches"][0]


@pytest.mark.parametrize("args", [
    ("--query", "？"), ("--keyword", ""), ("--query", "x" * 257), ("--query", " ".join(map(str, range(52)))),
    ("--query", "查询", "--limit", "0"), ("--query", "查询", "--context", "4"),
    ("--keyword", "查询", "--as-of", "2026-03-01T03:00:00"),
    ("--keyword", "查询", "--as-of", "2026-02-29"),
])
def test_invalid_filters_never_fall_back_to_unbounded_search(fixture, args):
    _, add, find = fixture
    add([_message("a", "private-value 查询")])
    assert find(*args, expected=1)["status"] == "error"


def test_duplicate_nicknames_include_only_contemporaneous_account_names_on_opt_in(fixture):
    _, add, find = fixture
    add([_message("a", "签到", groupNickname="同学", accountName="private-甲"),
         _message("b", "签到", groupNickname="同学", accountName="private-乙", sender="u2")])
    assert all("account_name" not in item for item in find("--keyword", "签到")["matches"])
    results = find("--keyword", "签到", "--show-text")["matches"]
    assert {r["account_name"] for r in results} == {"private-甲", "private-乙"}


def test_per_term_candidate_limit_is_visible_and_cutoff_precedes_truncation(fixture):
    _, add, find = fixture
    add([_message(str(i), "答复", timestamp=BEFORE + i) for i in range(530)])
    newest = find("--keyword", "答复", "--limit", "2")
    assert newest["truncated"] and [m["record_index"] for m in newest["matches"]] == [529, 528]
    old = find("--keyword", "答复", "--as-of", "2023-12-19")
    assert not old["truncated"] and [m["record_index"] for m in old["matches"]] == [0]


def test_rank_uses_combined_rare_terms_is_stable_and_ignores_hidden_groups(fixture):
    _, add, find = fixture
    add([_message("f", "账单日期"), _message("c", "账单放在抽屉", timestamp=BEFORE)])
    query = ("--query", "账单在抽屉吗", "--group-id", "100")
    result = find(*query)
    assert result["matches"][0]["record_index"] == 1
    add([_message("g", "private-other 账单在抽屉吗")], group="200")
    assert find(*query) == result
