"""WeFlow exports must use the real chat path and its scoped evidence contract."""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call

from tests.test_weflow_cli import _message
from trivae.bootstrap.application import create_application
from trivae.bootstrap.weflow import import_weflow
from trivae.capabilities.contracts import (
    ExecutionScope,
    GetMessageContextInput,
    GetRecentMessagesInput,
    SearchMessagesInput,
)
from trivae.data.model import IngestionError
from trivae.interfaces.cli import main
from trivae.interfaces.web.server import create_web_app
from trivae.query.contracts import QueryContractError, QueryRequest
from trivae.query.evidence import SourceInspectionError
from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter

START = 1_800_000_000
A = "a@chatroom"
B = "b@chatroom"
SID = f"wechat:{A}"
ANCHOR = "9007199254740993"
REPLY = "9007199254740994"
CUTOFF = (START + 4) * 1000


def add_export(path: Path, database: Path, group: str, messages: list[dict]):
    path.write_text(json.dumps({
        "chatlab": {"version": "0.0.2", "exportedAt": START + 60},
        "meta": {"platform": "wechat", "type": "group", "name": "读书会", "groupId": group, "ownerId": "owner"},
        "members": [{"platformId": "u1", "accountName": "小林"}],
        "messages": messages,
    }, ensure_ascii=False), encoding="utf-8")
    return import_weflow(path, database, account="synthetic", merge=True, progress=lambda _: None)


@pytest.fixture
def db(tmp_path):
    database = tmp_path / "private" / "demo.sqlite3"
    add_export(tmp_path / "a1.json", database, A, [
        _message(ANCHOR, "这次在哪儿集合？", sender="u1", timestamp=START),
    ])
    add_export(tmp_path / "a2.json", database, A, [
        _message(REPLY, "在北门等", type=25, replyToMessageId=ANCHOR, sender="u2", timestamp=START + 2),
        _message("later", "未来通知：北门关闭", sender="u1", timestamp=START + 4),
    ])
    add_export(tmp_path / "b.json", database, B, [
        _message(ANCHOR, "另一个群也在北门", sender="u1", groupNickname="绝密群昵称", timestamp=START + 1),
    ])
    return database


def install_model(app):
    model = ScriptedModel([
        ModelStep(output=[function_call("lexical_search", {"keyword": "北门"}, call_id="wx1")]),
        ModelStep(output=[assistant_message("在北门集合 [m1-1]。")]),
        ModelStep(output=[function_call("get_recent_messages", {"limit": 4}, call_id="wx2")]),
        ModelStep(output=[assistant_message("最初有人询问集合地点 [m1-1]。")]),
    ])
    app._agent_runtime = OpenAIAgentsRuntimeAdapter(app.capability_registry, model=model, max_turns=4)
    return model


def test_native_query_binds_wechat_reply_and_reads_its_parent_across_exports(db):
    digest = hashlib.sha256(db.read_bytes()).digest()
    with pytest.raises(IngestionError):
        create_application(db)
    with create_application(db, weflow=True) as app:
        assert app.store.connection.execute("PRAGMA query_only").fetchone()[0] == 1
        assert {s.session_id for s in app.list_sessions()} == {SID, f"wechat:{B}"}
        model = install_model(app)
        scope = ExecutionScope(allowed_session_ids=(SID,), end_timestamp=CUTOFF)
        result = asyncio.run(app.query(QueryRequest("在哪儿等？", scope)))
        assert result.is_successful and result.finalization_status == "valid"
        assert {tool.name for tool in model.calls[0].tools} == {
            "lexical_search", "get_message_context", "get_recent_messages",
        }
        visible = str(model.calls[1].input)
        assert "这次在哪儿集合" in visible and "在北门等" in visible
        assert all(word not in visible for word in ("另一个群", "未来通知", "绝密群昵称", "a2.json"))
        source = result.answer_artifact.evidence_items[0].sources[0].reference
        assert source.internal_message_id == f"{SID}:{REPLY}"
        assert result.trace_id and app.read_trace(result.trace_id).trace_id == result.trace_id
        saved = app.read_conversation(result.conversation_id)
        assert saved.scope == scope
        assert saved.messages[-1].answer_artifact == result.answer_artifact
        assert {m.source_message_id for m in app.inspect_message_source(source, scope, before=3, after=3)} == {
            ANCHOR, REPLY,
        }
        with pytest.raises(SourceInspectionError):
            app.inspect_message_source(source, ExecutionScope(allowed_session_ids=(f"wechat:{B}",)))
    assert hashlib.sha256(db.read_bytes()).digest() == digest
    with create_application(db, weflow=True) as app:
        assert app.read_conversation(result.conversation_id).scope == scope


@pytest.mark.parametrize("sessions", [None, ("qq:100",), ("wechat:unknown",), (SID, f"wechat:{B}")])
def test_rejects_implicit_unknown_and_multiple_groups_before_model_or_history(db, sessions):
    with create_application(db, weflow=True) as app:
        model = install_model(app)
        scope = ExecutionScope(allowed_session_ids=sessions)
        with pytest.raises(QueryContractError):
            asyncio.run(app.query(QueryRequest("谁说的？", scope)))
        with pytest.raises(QueryContractError):
            app.invoke_tool("lexical_search", SearchMessagesInput(keyword="北门"), scope)
        with pytest.raises(QueryContractError):
            app.create_conversation(scope)
        assert not model.calls
        assert not app.list_conversations(10)


def test_weflow_requires_existing_dedicated_store_and_rejects_unrelated_entrypoints(db, tmp_path):
    missing = tmp_path / "new" / "absent.sqlite3"
    with pytest.raises(IngestionError):
        create_application(missing, weflow=True)
    assert not missing.parent.exists()
    with create_application(tmp_path / "qq.sqlite3"):
        pass
    with pytest.raises(IngestionError):
        create_application(tmp_path / "qq.sqlite3", weflow=True)
    with pytest.raises(IngestionError):
        create_application(db, weflow=True, runtime_channel="onebot")
    with create_application(db, weflow=True) as app:
        with pytest.raises(IngestionError):
            app.import_directory(tmp_path)
        with pytest.raises(IngestionError):
            app.rebuild_lexical_index()
        with pytest.raises(QueryContractError):
            asyncio.run(app.query(QueryRequest("跨端", ExecutionScope(allowed_session_ids=(SID,)),
                                               available_capabilities=("execute_sql",))))
    with closing(sqlite3.connect(db)) as con:
        con.execute("UPDATE messages SET platform='qq' WHERE source_message_id='later'")
        con.commit()
    with pytest.raises(IngestionError):
        create_application(db, weflow=True)


def test_loopback_only_and_explicit_weflow_option(db, capsys):
    with patch("uvicorn.Server.serve", side_effect=AssertionError("must not serve")):
        assert main(["web", "--weflow", "--database", str(db), "--host", "0.0.0.0", "--no-open"]) != 0
        assert main(["web", "--database", str(db), "--no-open"]) != 0
    assert "微信" in capsys.readouterr().out
    with patch("uvicorn.Server.serve") as serve:
        assert main(["web", "--weflow", "--database", str(db), "--no-open"]) == 0
        serve.assert_awaited_once()
    assert "当前配置的模型" in capsys.readouterr().out
    with create_application(db, weflow=True) as app:
        with pytest.raises(IngestionError):
            create_web_app(app, host="0.0.0.0")


def test_existing_web_stream_retains_citations_and_locks_follow_up_scope(db):
    async def run():
        app = create_application(db, weflow=True)
        try:
            model = install_model(app)
            server = create_web_app(app)
            assert not any(getattr(r, "path", "").startswith(("/api/admin", "/api/digests")) for r in server.routes)
            transport = httpx.ASGITransport(app=server)
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                for headers in ({"Host": "another.example"}, {"Origin": "https://another.example"}):
                    assert (await client.get("/api/source-sessions", headers=headers)).status_code == 403
                assert (await client.get("/api/conversations?scope_mode=all")).status_code == 422
                assert (await client.get("/api/system/onebot-qrcode")).status_code == 403
                sessions = (await client.get("/api/source-sessions")).json()
                assert {s["platform"] for s in sessions} == {"wechat"}
                assert {s["adapter"] for s in sessions} == {"weflow_chatlab"}
                assert (await client.get("/api/readiness")).json()["web_search"]["available"] is False
                assert (await client.get("/api/digests")).status_code == 404
                # With a built SPA the fallback StaticFiles mount rejects POST with 405.
                assert (await client.post("/api/admin/imports/qce")).status_code in (404, 405)
                for scope in ({"mode": "all"}, {"mode": "sessions", "session_ids": ["qq:100"]}):
                    bad = {"query": "在哪儿？", "scope": scope}
                    assert (await client.post("/api/query/stream", json=bad)).status_code == 422
                    assert (await client.post("/api/conversations", json={"scope": scope})).status_code == 422
                assert not model.calls
                scope = {"mode": "sessions", "session_ids": [SID], "end_timestamp": CUTOFF}
                req = {"query": "在哪儿等？", "scope": scope}
                response = await client.post("/api/query/stream", json=req)
                assert response.status_code == 200
                events = [json.loads(line) for line in response.text.splitlines()]
                last = events[-1]
                assert last["type"] == "stream.end" and last["status"] == "completed"
                assert len(last["sources"]) == 1
                cid = last["conversation_id"]
                saved = (await client.get(f"/api/conversations/{cid}")).json()
                ordinal = saved["messages"][-1]["ordinal"]
                details = await client.get(f"/api/conversations/{cid}/messages/{ordinal}/sources/1/context")
                assert details.status_code == 200 and "这次在哪儿集合" in details.text
                for body in (response.text, details.text):
                    assert "未来通知" not in body and "另一个群" not in body
                follow = {**req, "query": "那原问题呢？", "conversation_id": cid}
                other = {**follow, "scope": {**scope, "session_ids": [f"wechat:{B}"]}}
                assert (await client.post("/api/query/stream", json=other)).status_code == 409
                assert len(model.calls) == 2
                ok = await client.post("/api/query/stream", json=follow)
                assert json.loads(ok.text.splitlines()[-1])["status"] == "completed"
                assert len(model.calls) == 4 and "在哪儿等" in str(model.calls[2].input)
        finally:
            await app.aclose()
    asyncio.run(run())


def test_registered_message_tools_reject_out_of_group_and_future_arguments(db):
    other = f"wechat:{B}"
    scope = ExecutionScope(allowed_session_ids=(SID,), end_timestamp=CUTOFF)
    with create_application(db, weflow=True) as app:
        for name, request in (
            ("lexical_search", SearchMessagesInput(keyword="北门", session_ids=(other,))),
            ("get_recent_messages", GetRecentMessagesInput(end_timestamp=CUTOFF + 1)),
            ("get_message_context", GetMessageContextInput(f"{other}:{ANCHOR}")),
            ("get_message_context", GetMessageContextInput(f"{SID}:later")),
        ):
            response = app.invoke_tool(name, request, scope)
            assert response.status == "error" and response.error.code == "SCOPE_VIOLATION"
            assert response.data is None and "另一个群" not in str(response.meta)


def test_stale_or_empty_database_rejected_before_creating_state(db, tmp_path):
    with closing(sqlite3.connect(db)) as con:
        con.execute("DELETE FROM trivae_derived_meta WHERE key='lexical_canonical_revision'")
        con.commit()
    with pytest.raises(IngestionError, match="索引"):
        create_application(db, weflow=True)
    assert not list(db.parent.glob("weflow-history-*"))
    outcome = import_weflow(tmp_path / "a2.json", db, account="synthetic", merge=False, progress=lambda _: None)
    assert outcome["index_action"] == "repaired"
    with create_application(db, weflow=True) as app:
        assert app.readiness().message_count == 4

    empty = tmp_path / "second" / "empty.sqlite3"
    add_export(tmp_path / "invalid.json", empty, A, [_message("1", timestamp=False)])
    with pytest.raises(IngestionError, match="没有有效消息"):
        create_application(empty, weflow=True)


def test_query_state_is_stable_across_merges_but_not_database_replacement(db, tmp_path):
    scope = ExecutionScope(allowed_session_ids=(SID,))
    with create_application(db, weflow=True) as app:
        saved = app.create_conversation(scope)
        path = app.conversation_store.database_path
    add_export(tmp_path / "a3.json", db, A, [_message("new")])
    with create_application(db, weflow=True) as app:
        assert app.read_conversation(saved.conversation_id).scope == scope
        assert app.conversation_store.database_path == path

    replacement = tmp_path / "replacement" / "demo.sqlite3"
    add_export(tmp_path / "next.json", replacement, A, [_message("next")])
    shutil.copyfile(replacement, db)
    with create_application(db, weflow=True) as app:
        assert app.conversation_store.database_path != path
        assert not app.list_conversations()


def test_query_rejects_linked_history_and_corrupt_store(db, tmp_path, capsys):
    with create_application(db, weflow=True) as app:
        history = app.conversation_store.database_path
    target = tmp_path / "other.sqlite3"
    history.rename(target)
    history.symlink_to(target)
    with pytest.raises(IngestionError):
        create_application(db, weflow=True)

    broken = tmp_path / "invalid.sqlite3"
    broken.write_bytes(b"not SQLite" * 32)
    assert main(["web", "--weflow", "--database", str(broken), "--no-open"]) == 1
    assert "微信专库" in capsys.readouterr().out


def test_follow_up_resolves_last_citation_only_through_a_fresh_scoped_tool_call(db):
    scope = ExecutionScope(allowed_session_ids=(SID,), end_timestamp=CUTOFF)
    with create_application(db, weflow=True) as app:
        model = ScriptedModel([
            ModelStep(output=[function_call("lexical_search", {"keyword": "北门"}, call_id="first")]),
            ModelStep(output=[assistant_message("在北门等 [m1-1]。")]),
            ModelStep(output=[function_call("get_message_context", {
                "message_id": "previous-1", "context_before": 0, "context_after": 0,
            }, call_id="reread")]),
            ModelStep(output=[assistant_message("答复的原话是「在北门等」[m1-1]。")]),
            ModelStep(output=[assistant_message("沿用上次编号 [m1-1]。")]),
            ModelStep(output=[assistant_message("请说明要核实哪一天的通知。")]),
        ])
        app._agent_runtime = OpenAIAgentsRuntimeAdapter(app.capability_registry, model=model, max_turns=4)
        first = asyncio.run(app.query(QueryRequest("在哪里等？", scope)))
        cid = first.conversation_id
        second = asyncio.run(app.query(QueryRequest("请核对上一条原话", scope, conversation_id=cid)))
        assert second.is_successful and second.finalization_status == "valid"
        assert [r.tool_name for r in second.runtime_result.tool_results] == ["get_message_context"]
        seen = str(model.calls[2].input)
        assert "previous-1" in seen and SID not in seen and REPLY not in seen
        ref = second.answer_artifact.evidence_items[0].sources[0].reference
        assert ref.internal_message_id == f"{SID}:{REPLY}"
        assert second.runtime_result.run_id != first.runtime_result.run_id
        assert "未来通知" not in str(model.calls[3].input)
        assert app.read_conversation(cid).messages[-2].content == "请核对上一条原话"
        stale = asyncio.run(app.query(QueryRequest("再引用一次", scope, conversation_id=cid)))
        assert not stale.is_successful and stale.finalization_status == "failed"
        assert len(app.read_conversation(cid).messages) == 4
        clarification = asyncio.run(app.query(QueryRequest("还有吗？", scope, conversation_id=cid)))
        assert clarification.is_successful and len(app.read_conversation(cid).messages) == 6


def test_quoted_older_turn_uses_its_own_lookup_without_disclosing_platform_ids(db):
    async def run():
        async with create_application(db, weflow=True) as app:
            model = ScriptedModel([
                ModelStep(output=[function_call("lexical_search", {"keyword": "北门"}, call_id="reply")]),
                ModelStep(output=[assistant_message("在北门等 [m1-1]。")]),
                ModelStep(output=[function_call("lexical_search", {"keyword": "集合"}, call_id="question")]),
                ModelStep(output=[assistant_message("有人询问集合地点 [m1-1]。")]),
                ModelStep(output=[function_call("get_message_context", {
                    "message_id": "previous-1", "context_before": 0, "context_after": 0,
                }, call_id="old")]),
                ModelStep(output=[assistant_message("原话是「在北门等」[m1-1*]。")]),
            ])
            app._agent_runtime = OpenAIAgentsRuntimeAdapter(app.capability_registry, model=model, max_turns=4)
            scope = {"mode": "sessions", "session_ids": [SID], "end_timestamp": CUTOFF}
            transport = httpx.ASGITransport(app=create_web_app(app))
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                async def ask(question, **kwargs):
                    body = {"query": question, "scope": scope, **kwargs}
                    stream = await client.post("/api/query/stream", json=body)
                    last = json.loads(stream.text.splitlines()[-1])
                    assert last["status"] == "completed"
                    return last

                first = await ask("在哪儿？")
                cid = first["conversation_id"]
                second = await ask("刚开始问了什么？", conversation_id=cid)
                assert second["sources"][0]["internal_message_id"] == f"{SID}:{ANCHOR}"
                quote = {"text": "在北门等", "source_message_ordinal": first["message_ordinal"], "source_indices": [1]}
                third = await ask("再核实这句", conversation_id=cid, quote=quote)
                assert third["sources"][0]["internal_message_id"] == f"{SID}:{REPLY}"
                assert "previous-1" in str(model.calls[4].input)
                for call in model.calls:
                    assert all(k not in str(call.input) for k in (SID, ANCHOR, REPLY, "另一个群", "未来通知"))

    asyncio.run(run())


def test_weflow_web_refuses_nested_frozen_tree_before_creating_history(db, tmp_path):
    root = tmp_path / "freeze"
    nested = root / "nested" / "unused"
    nested.mkdir(parents=True)
    (root / "freeze.json").write_text(json.dumps({"role": "master", "canonical_file": "other.sqlite3"}))
    other = nested / db.name
    shutil.copyfile(db, other)
    with pytest.raises(IngestionError):
        with create_application(other, weflow=True):
            pass
    assert set(nested.iterdir()) == {other}
    # A local role flag alone cannot make this a working copy.
    (nested / "freeze.json").write_text(json.dumps({"role": "working_copy", "canonical_file": db.name}))
    with pytest.raises(IngestionError):
        with create_application(other, weflow=True):
            pass
    assert not list(nested.glob("weflow-history-*"))


def test_only_managed_working_copy_of_frozen_import_can_host_weflow_history(db, tmp_path):
    from trivae.evaluation.frozen_data import freeze_data
    from trivae.evaluation.workspace import EvaluationWorkspace

    frozen = tmp_path / "frozen"
    freeze_data(db, None, frozen)
    master = frozen / db.name
    digest = hashlib.sha256(master.read_bytes()).digest()
    with pytest.raises(IngestionError):
        create_application(master, weflow=True)
    with EvaluationWorkspace.create(frozen / "freeze.json") as run:
        # Copying just the structure and metadata, without an active lease, is not enough.
        fake = run.root / "run-inactive"
        fake.mkdir()
        marker = json.loads((run.directory / "workspace.json").read_text())
        (fake / "workspace.json").write_text(json.dumps({**marker, "workspace_id": fake.name}))
        (fake / ".lease").touch()
        shutil.copytree(run.data_directory, fake / "data")
        with pytest.raises(IngestionError):
            create_application(fake / "data" / db.name, weflow=True)
        assert not list((fake / "data").glob("weflow-history-*"))
        with create_application(run.database_path, weflow=True) as app:
            assert app.conversation_store.database_path.is_relative_to(run.directory)
            assert app.readiness().message_count == 4
        with pytest.raises(IngestionError):
            import_weflow(tmp_path / "a1.json", run.database_path, account="synthetic", merge=False, progress=lambda _: None)
        run.mark_results_persisted()
    assert not list(frozen.glob("weflow-history-*"))
    assert hashlib.sha256(master.read_bytes()).digest() == digest
