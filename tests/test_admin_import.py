"""网页只接收当前管理员的单份 QCE 文件，不加载真实群聊或向量模型。"""
from contextlib import closing
from unittest.mock import patch
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from trivae.bootstrap.application import create_application
from trivae.bootstrap.ingestion import import_lock
from trivae.data.storage.sqlite_read import SQLiteCanonicalReadRepository
from trivae.interfaces.web.server import create_web_app
from trivae.retrieval.structured import LexicalIndexError, LexicalQuery

URL = "/api/admin/imports/qce"
HEADERS = {"X-Trivae-Filename": quote("读书会(100).json"), "Authorization": "Bearer local-fixture"}


@pytest.fixture
def site(tmp_path):
    path = tmp_path / "sample.sqlite3"
    with create_application(path) as app, TestClient(create_web_app(app, admin_password="local-fixture")) as client:
        yield client, path


def sample(*ids):
    return {
        "metadata": {"version": "5.5.64"}, "chatInfo": {"type": "group", "name": "读书会"},
        "messages": [
            {"id": str(i), "timestamp": 1797011200000 + i, "sender": {"uin": "101"},
             "content": {"text": f"sample{i}", "elements": [{"type": "text", "data": {"text": f"sample{i}"}}]}}
            for i in ids
        ],
    }


def test_web_import_reuses_group_and_indexes_overlap(site):
    client, path = site
    first = client.post(URL, headers=HEADERS, json=sample(1)).json()
    assert first["inserted"] == first["indexed"] == 1
    assert first["session_id"] == "qq:100"
    second = client.post(URL, headers=HEADERS, json=sample(1, 2)).json()
    assert second["inserted"] == second["duplicates"] == 1
    assert second["indexed"] == 2
    retry = client.post(URL, headers=HEADERS, json=sample(1, 2)).json()
    assert retry["inserted"] == 0 and retry["duplicates"] == 2
    with closing(SQLiteCanonicalReadRepository(path)) as reader:
        hits = reader.read_lexical_hits(LexicalQuery(keyword="sample2", session_ids=("qq:100",), limit=5))
        assert [hit.message.internal_message_id for hit in hits] == ["qq:100:2"]


def test_import_gate_and_invalid_uploads(site):
    client, path = site
    assert client.post(URL, json=sample(1)).status_code == 401
    assert client.post(URL, headers=HEADERS, content=b"{}").status_code == 415
    for name in ("../file.json", "wrong.txt", "%2Fsecret.json", "foo%00.json"):
        assert client.post(URL, headers={**HEADERS, "X-Trivae-Filename": name}, json=sample(1)).status_code == 400
    for payload in [sample(), {}, {**sample(1), "chatInfo": {"type": "friend"}}]:
        assert client.post(URL, headers=HEADERS, json=payload).status_code == 422
    with patch("trivae.interfaces.web.admin_import.MAX_BYTES", 16):
        assert client.post(URL, headers=HEADERS, json=sample(1)).status_code == 413
    with import_lock(path):
        assert client.post(URL, headers=HEADERS, json=sample(1)).status_code == 409
    assert client.get("/api/source-sessions").json() in ([], {"sessions": []})


def test_partial_import_and_separate_index_recovery(site):
    client, _ = site
    data = sample(1)
    data["messages"].append({})
    with patch("trivae.interfaces.web.admin_import._index", side_effect=LexicalIndexError("fixture")):
        report = client.post(URL, headers=HEADERS, json=data).json()
    assert report["errors"] == report["inserted"] == 1
    assert report["indexed"] is None and report["index_error"]
    url = "/api/admin/imports/lexical"
    assert client.post(url, json={}).status_code == 401
    assert client.post(url, headers=HEADERS, json={}).json() == {"indexed": 1}
