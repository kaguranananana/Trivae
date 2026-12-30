"""微信入口的格式、身份、专用库和只读检查边界。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

from tests.test_ingestion import make_message, write_export
from tests.test_weflow_cli import _message
from trivae.bootstrap.ingestion import import_lock
from trivae.data.ingestion.auto_import import IncrementalImporter
from trivae.data.ingestion.importer import SharedImporter
from trivae.data.ingestion.weflow_chatlab import MAX_BYTES, WeFlowChatLabParser
from trivae.data.model import IngestionError, SourceFormatError
from trivae.data.storage.sqlite import SQLiteCanonicalStore
from trivae.data.storage.sqlite_digest import SQLiteDigestState, read_digest_snapshot
from trivae.data.storage.sqlite_lexical import SQLiteLexicalIndex
from trivae.data.storage.sqlite_weflow import SQLiteWeFlowStore
from trivae.interfaces.cli import main


@pytest.fixture
def payload():
    return {
        "chatlab": {"version": "0.0.2", "exportedAt": 1_703_002_000},
        "meta": {"platform": "WeChat", "type": "group", "groupId": "a:b",
                 "name": "private-group", "ownerId": "private-owner"},
        "members": [],
        "messages": [_message("c")],
    }


@pytest.fixture
def cli(tmp_path, capsys, payload):
    path = tmp_path / "private-chat.json"
    database = tmp_path / "dedicated" / "wechat.sqlite3"

    def run(*flags, target=database, expected=0):
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        args = ["--database", str(target)] if target else ["--check"]
        actual = main(["import-weflow", "--file", str(path), *args, *flags])
        out, err = capsys.readouterr()
        assert actual == expected, (out, err)
        assert "private-" not in out + err
        return json.loads(out)

    return database, run


@pytest.mark.parametrize("section,key,value", [
    ("chatlab", "version", "0.0.1"), ("chatlab", "exportedAt", 1_703_002_000_000),
    ("meta", "type", "private"), ("meta", "platform", "qq"), ("meta", "groupId", None),
    ("meta", "ownerId", 42), ("meta", "groupId", "  "), ("meta", "name", ""),
])
def test_file_rejected_before_creating_target(cli, payload, section, key, value):
    database, run = cli
    payload[section][key] = value
    assert run(expected=1)["error_code"] in ("SOURCE_FORMAT_INVALID", "SOURCE_ID_INVALID")
    assert not database.parent.exists()


def test_unknown_json_duplicate_keys_jsonl_and_size_limit(tmp_path):
    parser = WeFlowChatLabParser()
    for name, data in [
        ("plain.json", b'{"messages":[]}'), ("invalid.json", b'\xff'),
        ("chat.jsonl", b'{}\n{}'), ("duplicate.json", b'{"chatlab":null,"chatlab":{}}'),
    ]:
        file = tmp_path / name
        file.write_bytes(data)
        with pytest.raises(SourceFormatError):
            parser.parse(file)
    with file.open("wb") as stream:
        stream.truncate(MAX_BYTES + 1)
    with pytest.raises(SourceFormatError, match="32 MiB"):
        parser.parse(file)


def test_check_does_not_create_storage_and_reports_original_indices(cli, payload):
    database, run = cli
    payload["messages"] += [
        _message("m2", type=25, replyToMessageId="c"), None, _message("m3", type=False),
        _message("m4", timestamp=1_703_001_600_000), _message("m5", sender=None), _message("m6", text=None),
    ]
    report = run(target=None, expected=1)
    assert report["error_count"] == 5 and report["error_indices"] == [2, 3, 4, 5, 6]
    assert report["reply_target_id_count"] == report["reply_count"] == 1
    assert not database.parent.exists()


@pytest.mark.parametrize("message_id", ["c", 123456789123456789, 3.5, False])
def test_reject_invalid_or_ambiguous_message_id(cli, payload, message_id):
    database, run = cli
    payload["messages"].append(_message(message_id))
    assert run(expected=1)["error_code"] == "SOURCE_ID_INVALID"
    assert not database.exists()


def test_missing_ids_seal_snapshot_even_for_same_second_twins(cli, payload):
    database, run = cli
    payload["messages"] += [_message(None), _message("reply", type=25, replyToMessageId="c")]
    check = run(target=None)
    assert check["identity_mode"] == "snapshot_only" and check["missing_id_count"] == 1
    assert check["reply_count"] == check["reply_target_id_count"] == 1
    assert run()["inserted_count"] == 3
    assert run()["duplicate_count"] == 3
    payload["messages"].pop(1)
    assert run("--merge", expected=1)["error_code"] == "WEFLOW_TARGET_INVALID"
    with closing(sqlite3.connect(database)) as db:
        assert db.execute(
            "SELECT COUNT(*), COUNT(source_message_id), COUNT(reply_to_source_message_id), "
            "COUNT(DISTINCT fallback_identity_key) FROM messages"
        ).fetchone() == (3, 0, 0, 3)


def test_group_namespace_media_system_and_reply_projection(cli, payload):
    database, run = cli
    run()
    payload["meta"]["groupId"] = "a"
    payload["messages"] = [
        _message("b:c", groupNickname="private-card"), _message("i", None, type=1),
        _message("r#forward:x", type=25, replyToMessageId="c"), _message("n", type=81, sender="SYSTEM"),
        _message("f", type=26), _message("u", type=999),
    ]
    assert run()["inserted_count"] == 6
    with closing(sqlite3.connect(database)) as db:
        db.row_factory = sqlite3.Row
        rows = {row["source_message_id"]: row for row in db.execute("SELECT * FROM messages")}
        assert rows["c"]["session_id"] == "wechat:a:b" and rows["b:c"]["session_id"] == "wechat:a"
        assert rows["b:c"]["sender_name"] == "private-card"
        assert rows["i"]["message_type"] == "image" and not rows["i"]["content_text"]
        assert "#forward:" not in rows["r#forward:x"]["internal_message_id"]
        assert rows["r#forward:x"]["reply_to_source_message_id"] == "c"
        assert rows["n"]["system"] and rows["n"]["sender_user_id"] is None and not rows["c"]["recalled"]
        assert db.execute("SELECT COUNT(*) FROM forwarded_messages").fetchone()[0] == 0
        assert json.loads(rows["u"]["raw_payload_json"]) == payload["messages"][-1]


def test_account_and_merge_opt_in(cli, payload):
    database, run = cli
    del payload["meta"]["ownerId"]
    assert run(expected=1)["error_code"] == "SOURCE_ID_INVALID"
    assert not database.exists()
    flags = ("--account", "private-alias")
    run(*flags)
    run("--account", "private-other", "--merge", expected=1)
    payload["messages"].append(_message("m2"))
    run(*flags, expected=1)
    assert run(*flags, "--merge")["inserted_count"] == 1
    payload["meta"]["ownerId"] = "private-owner"
    run(*flags, "--merge", expected=1)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT COUNT(*) FROM weflow_sources").fetchone() == (2,)
        assert db.execute("SELECT self_uid FROM chat_sessions").fetchone() == (None,)


def test_default_directory_symlink_and_unmarked_qq_store_rejected(cli, tmp_path, monkeypatch):
    database, run = cli
    monkeypatch.chdir(tmp_path)
    default = tmp_path / "data" / "trivae.sqlite3"
    run(target=default, expected=1)
    run(target=default.parent / "evaluation" / "wx.sqlite3", expected=1)
    assert not default.parent.exists()
    qq = write_export(tmp_path, "qq.json", [make_message("c", 1, 1234, "qq")],
                      chat_name="qq", peer_uid="100", version="V5")
    with SQLiteCanonicalStore(database) as store:
        SharedImporter(store).import_paths([qq])
    before = database.read_bytes()
    files = set(database.parent.iterdir())
    link = tmp_path / "alias.sqlite3"
    link.symlink_to(database)
    with patch.object(SQLiteCanonicalStore, "__init__", side_effect=AssertionError("opened for writing")):
        for target in (link, database):
            assert run(target=target, expected=1)["error_code"] == "WEFLOW_TARGET_INVALID"
    assert database.read_bytes() == before and set(database.parent.iterdir()) == files


def test_reverse_qq_import_and_mixed_database_are_blocked(cli, tmp_path, capsys):
    database, run = cli
    run()
    raw = tmp_path / "raw"
    raw.mkdir()
    (raw / "private-qq.json").write_text("{}")
    assert main(["import-once", "--database", str(database), "--raw-dir", str(raw),
                 "--min-age-seconds", "0", "--settle-seconds", "0"]) == 1
    assert "private-qq" not in capsys.readouterr().out
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT COUNT(*) FROM import_batches").fetchone() == (1,)
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='auto_import_files'").fetchone()
        db.execute("UPDATE chat_sessions SET platform='qq'")
        db.commit()
    assert run(expected=1)["error_code"] == "WEFLOW_TARGET_INVALID"


def test_concurrent_import_and_two_interrupt_boundaries(cli):
    database, run = cli
    with import_lock(database):
        (database.parent / ".weflow-init-stale").mkdir()
        assert run(expected=75)["error_code"] == "IMPORT_ALREADY_RUNNING"
        assert not database.exists()
    with patch.object(SQLiteCanonicalStore, "write_message", side_effect=KeyboardInterrupt):
        run(expected=130)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT COUNT(*) FROM weflow_sources").fetchone() == (0,)
    with patch.object(SQLiteLexicalIndex, "rebuild", side_effect=KeyboardInterrupt):
        run(expected=130)
    result = run()
    assert result["inserted_count"] == 0 and result["index_action"] == "repaired"

def test_cannot_write_frozen_copy_even_with_correct_marker(cli, payload):
    database, run = cli
    run()
    before = database.read_bytes()
    (database.parent / "freeze.json").write_text(json.dumps({"role": "master", "canonical_file": database.name}))
    payload["meta"]["groupId"] = "second"
    assert run(expected=1)["error_code"] == "WEFLOW_TARGET_INVALID"
    assert database.read_bytes() == before


def test_initialization_interrupted_before_publish_is_retryable(cli):
    database, run = cli
    with patch.object(SQLiteCanonicalStore, "__init__", side_effect=KeyboardInterrupt):
        run(expected=130)
    assert not database.exists()
    assert run()["inserted_count"] == 1


def test_compare_detects_switched_id_without_collapsing_same_second_twins(cli, tmp_path, payload):
    database, run = cli
    second = tmp_path / "private-second.json"
    payload["messages"].append(_message("d"))
    other = {**payload, "messages": [_message("c"), _message("d"), _message("e", "private-new")]}
    second.write_text(json.dumps(other))
    report = run("--compare", str(second), target=None)
    assert report["shared_id_count"] == 2 and not report["needs_review"]
    other["messages"][1]["platformMessageId"] = "changed"
    second.write_text(json.dumps(other))
    report = run("--compare", str(second), target=None, expected=1)
    assert report["shared_id_count"] == report["possible_id_change_count"] == 1
    assert report["conflict_count"] == 0 and report["needs_review"]
    other["messages"][0]["content"] = "private-changed"
    second.write_text(json.dumps(other))
    assert run("--compare", str(second), target=None, expected=1)["conflict_count"] == 1
    assert not database.parent.exists()


def test_diagnostics_uses_readonly_reader_and_hides_wechat_session(cli, payload, capsys, tmp_path):
    database, run = cli
    payload["meta"]["groupId"] = "private-group-id"
    payload["messages"].append(_message("bad", timestamp=False))
    batch = run(expected=1)
    with patch("trivae.interfaces.cli.create_application", side_effect=AssertionError("writable application")):
        assert main(["import", "diagnostics", "--database", str(database), "--batch-id", batch["batch_id"]]) == 0
    out, err = capsys.readouterr()
    assert "private-" not in out + err
    result, = json.loads(out)["batches"]
    assert result["session_id"] is None and result["errors"][0]["record_index"] == 1
    assert result["errors"][0]["error_code"] == "RECORD_INVALID"
    unknown = tmp_path / "missing.sqlite3"
    assert main(["import-diagnostics", "--database", str(unknown)]) == 1
    assert not unknown.exists()


def test_qq_diagnostics_keeps_session_and_source_filename(tmp_path, capsys):
    database = tmp_path / "qq.sqlite3"
    qq = write_export(tmp_path, "qq.json", [make_message("m1", 1, 1234, "你好")],
                      chat_name="qq", peer_uid="100", version="V5")
    with SQLiteCanonicalStore(database) as store:
        SharedImporter(store).import_paths([qq])
    assert main(["import-diagnostics", "--database", str(database), "--source-file", "qq.json"]) == 0
    batch, = json.loads(capsys.readouterr().out)["batches"]
    assert batch["session_id"] == "qq:100" and batch["source_file"] == "qq.json"


def test_adapters_cannot_misroute_wechat_or_reuse_a_store_for_an_unapproved_export(tmp_path, payload):
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(payload))
    parser = WeFlowChatLabParser()
    parsed = parser.parse(path)
    with SQLiteCanonicalStore(tmp_path / "ordinary.sqlite3") as db:
        with pytest.raises(IngestionError):
            SharedImporter(db, parser=parser).import_parsed_export(parsed)
        with pytest.raises(IngestionError):
            SharedImporter(db).import_parsed_export(parsed)
        path.write_text("{}")
        with pytest.raises(IngestionError):
            SharedImporter(db, parser=parser).import_paths([path])
        with pytest.raises(IngestionError):
            SharedImporter(db, parser=parser).import_directory(tmp_path)
        with pytest.raises(IngestionError):
            IncrementalImporter(SharedImporter(db, parser=parser))
        for table in ("sources", "messages", "import_batches", "import_errors"):
            assert db.connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    with SQLiteWeFlowStore(tmp_path / "wx.sqlite3", parsed.source, None, False) as store:
        importer = SharedImporter(store, parser=parser)
        assert importer.import_parsed_export(parsed).inserted_count == 1
        payload["messages"].append(_message("m2"))
        for owner in ("private-owner", "private-other"):
            payload["meta"]["ownerId"] = owner
            path.write_text(json.dumps(payload))
            with pytest.raises(IngestionError):
                importer.import_parsed_export(parser.parse(path))
        assert store.connection.execute("SELECT count(*) FROM weflow_sources").fetchone()[0] == 1
        assert store.connection.execute("SELECT count(*) FROM messages").fetchone()[0] == 1


def test_weflow_digest_fails_before_settings_snapshot_or_delivery(cli, capsys, tmp_path):
    database, run = cli
    run()
    reports = tmp_path / "reports"
    for args in (["preview", "--date", "2023-12-20"], ["run"], ["resume", "--run-id", "x"],
                 ["send", "--run-id", "x"]):
        with patch("trivae.interfaces.digest_cli.load_environment_file", side_effect=AssertionError("loaded config")):
            assert main(["digest", *args, "--database", str(database), "--output-dir", str(reports)]) == 1
        out, err = capsys.readouterr()
        assert "private-" not in out + err and "微信专库" in json.loads(out)["error"]
    assert not reports.exists()
    assert not database.with_suffix(".digest.sqlite3").exists()
    for after in (None, 0):
        with pytest.raises(IngestionError):
            read_digest_snapshot(database, start_timestamp=0, end_timestamp=2_000_000_000_000,
                                 after_revision=after)
    with pytest.raises(IngestionError):
        SQLiteDigestState(database)
    with closing(sqlite3.connect(database)) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='digest_runs'").fetchone()


def test_digest_status_only_reads_its_independent_state(tmp_path, capsys):
    main_path = tmp_path / "broken.sqlite3"
    main_path.write_bytes(b"not a sqlite database")
    state = tmp_path / "state.sqlite3"
    SQLiteDigestState(state).close()
    assert main(["digest", "status", "--database", str(main_path), "--state-database", str(state)]) == 0
    assert json.loads(capsys.readouterr().out)["runs"] == []


def test_import_checks_all_resolved_ancestors_before_creating_directories(cli, tmp_path):
    database, run = cli
    frozen = tmp_path / "frozen"
    frozen.mkdir()
    (frozen / "freeze.json").write_text(json.dumps({"role": "master", "canonical_file": "other.sqlite3"}))
    alias = tmp_path / "link-to-frozen"
    alias.symlink_to(frozen, target_is_directory=True)
    for root in (frozen, alias):
        assert run(target=root / "nested" / "deeper" / "wx.sqlite3", expected=1)["error_code"] == "WEFLOW_TARGET_INVALID"
        assert not (frozen / "nested").exists()
    assert run(target=database)["inserted_count"] == 1
