"""Local Web API 测试：NDJSON streaming、取消、scope 契约、conversation 管理与 trace reveal 安全边界。

使用 httpx ASGITransport 在同一事件循环内驱动 app，与 SQLite 同线程约束一致。
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, AsyncIterator

import httpx

from tests.test_ingestion import make_message, write_export
from trivae.bootstrap.application import TrivaeApplication, create_application
from trivae.interfaces.web.server import create_web_app
from trivae.query.runtime.contracts import AgentRunRequest, RuntimeEvent, RuntimeResult


def _runtime_event(event_type: str, **kwargs: object) -> RuntimeEvent:
    values: dict[str, object] = {"provider": "test", "model": "test-model", "sequence": 1}
    values.update(kwargs)
    return RuntimeEvent(type=event_type, **values)  # type: ignore[arg-type]


def _completed_result() -> RuntimeResult:
    return RuntimeResult(
        final_answer="ok",
        provider="test",
        model="test-model",
        termination="completed",
        tool_calls=(),
        run_id="run-1",
    )


class _ScriptedRuntime:
    """流式 fake runtime：持续发 token delta，abort 置位后返回 aborted 终态。"""

    def stream(self, request: AgentRunRequest, abort_event: object | None = None) -> Any:
        async def _iterator() -> AsyncIterator[RuntimeEvent]:
            yield _runtime_event("run_started")
            for index in range(200):
                if abort_event is not None and getattr(abort_event, "is_set", lambda: False)():
                    yield _runtime_event("aborted", result=self._aborted())
                    return
                yield _runtime_event("content_delta", text=f"片段{index}\n")
                await asyncio.sleep(0.01)
            yield _runtime_event("completed", result=_completed_result())

        return _iterator()

    def _aborted(self) -> RuntimeResult:
        return RuntimeResult(
            final_answer=None,
            provider="test",
            model="test-model",
            termination="aborted",
            tool_calls=(),
        )

    async def run(self, request: AgentRunRequest) -> RuntimeResult:
        return _completed_result()


class _CompletedRuntime:
    """流式 completed runtime：plain-text 答案走真实 Finalizer。"""

    def stream(self, request: AgentRunRequest, abort_event: object | None = None) -> Any:
        async def _iterator() -> AsyncIterator[RuntimeEvent]:
            yield _runtime_event("run_started")
            yield _runtime_event("content_delta", text="ok")
            yield _runtime_event("completed", result=_completed_result())

        return _iterator()

    async def run(self, request: AgentRunRequest) -> RuntimeResult:
        return _completed_result()


class _FailingRuntime:
    """在 stream 中途抛出真实异常，验证 error 终态信封。"""

    def stream(self, request: AgentRunRequest, abort_event: object | None = None) -> Any:
        async def _iterator() -> AsyncIterator[RuntimeEvent]:
            yield _runtime_event("run_started")
            raise RuntimeError("provider exploded")

        return _iterator()

    async def run(self, request: AgentRunRequest) -> RuntimeResult:
        raise RuntimeError("provider exploded")


def _scope_all() -> Any:
    from trivae.capabilities.contracts import ExecutionScope

    return ExecutionScope(allowed_session_ids=None, max_results=5)


def _scope_session(session_id: str) -> Any:
    from trivae.capabilities.contracts import ExecutionScope

    return ExecutionScope(allowed_session_ids=(session_id,), max_results=5)


class WebApiTests(unittest.TestCase):
    """覆盖 API contract 的核心行为。"""

    def _run(self, coroutine: Any) -> Any:
        return asyncio.run(coroutine)

    def _app(self, database: Path, runtime: object) -> TrivaeApplication:
        return create_application(database, agent_runtime=runtime)

    # ---------- static endpoints ----------

    def test_readiness_and_source_sessions(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                application = self._app(Path(directory) / "web.sqlite3", _CompletedRuntime())
                try:
                    app = create_web_app(application, host="127.0.0.1")
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        readiness = (await client.get("/api/readiness")).json()
                        self.assertEqual(readiness["database"]["status"], "ready")
                        sessions = (await client.get("/api/source-sessions")).json()
                        self.assertEqual(sessions, [])
                    app_readiness = application.readiness()
                    self.assertEqual(app_readiness.database_status, "ready")
                    self.assertEqual(app_readiness.session_count, 0)
                    self.assertEqual(app_readiness.message_count, 0)
                    self.assertIsNotNone(app_readiness.semantic)
                    assert app_readiness.semantic is not None
                    self.assertEqual(app_readiness.semantic.status, "missing")
                finally:
                    await application.aclose()

        self._run(scenario())

    def test_conversation_lifecycle(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                application = self._app(Path(directory) / "web.sqlite3", _CompletedRuntime())
                try:
                    app = create_web_app(application, host="127.0.0.1")
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        created = (await client.post("/api/conversations", json={"scope": {"mode": "all"}})).json()
                        conversation_id = created["conversation_id"]
                        self.assertEqual(created["scope"]["mode"], "all")

                        renamed = (
                            await client.patch(
                                f"/api/conversations/{conversation_id}",
                                json={"title": "自定义名"},
                            )
                        ).json()
                        self.assertEqual(renamed["scope"]["mode"], "all")

                        listing = (await client.get("/api/conversations?scope_mode=all")).json()
                        self.assertEqual(listing[0]["title"], "自定义名")

                        deleted = (await client.delete(f"/api/conversations/{conversation_id}")).json()
                        self.assertEqual(deleted["status"], "deleted")
                        missing = await client.get(f"/api/conversations/{conversation_id}")
                        self.assertEqual(missing.status_code, 404)
                        self.assertEqual(missing.json()["detail"]["error_code"], "CONVERSATION_NOT_FOUND")
                finally:
                    await application.aclose()

        self._run(scenario())

    def test_invalid_scope_is_rejected(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                application = self._app(Path(directory) / "web.sqlite3", _CompletedRuntime())
                try:
                    app = create_web_app(application, host="127.0.0.1")
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        response = await client.post(
                            "/api/conversations",
                            json={"scope": {"mode": "sessions", "session_ids": []}},
                        )
                        self.assertEqual(response.status_code, 422)
                finally:
                    await application.aclose()

        self._run(scenario())

    # ---------- streaming ----------

    async def _stream(self, client: httpx.AsyncClient, payload: dict[str, Any]) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        async with client.stream("POST", "/api/query/stream", json=payload) as response:
            response.raise_for_status()
            request_id = response.headers["X-Request-Id"]
            async for line in response.aiter_lines():
                if line.strip():
                    events.append(json.loads(line))
        for event in events:
            event.setdefault("request_id", request_id)
        return events

    def test_stream_query_completes_with_sources_and_end(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                application = self._app(Path(directory) / "web.sqlite3", _CompletedRuntime())
                try:
                    app = create_web_app(application, host="127.0.0.1")
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        events = await self._stream(client, {"query": "最近大家聊了什么", "scope": {"mode": "all"}})
                        types = [event["type"] for event in events]
                        self.assertEqual(types[0], "stream.started")
                        self.assertIn("query.started", types)
                        self.assertIn("answer.delta", types)
                        end = events[-1]
                        self.assertEqual(end["type"], "stream.end")
                        self.assertEqual(end["status"], "completed")
                        self.assertTrue(str(end["conversation_id"]))
                        self.assertTrue(str(end["trace_id"]).startswith("trace-"))
                        # 测试 runtime 不产生 tool/evidence，sources 为空列表而不是伪造。
                        self.assertEqual(end.get("sources"), [])
                        # conversation 已在 backend 持久化一问一答。
                        listing = (await client.get("/api/conversations?scope_mode=all")).json()
                        self.assertEqual(listing[0]["message_count"], 2)
                finally:
                    await application.aclose()

        self._run(scenario())

    def test_stream_follow_up_reuses_conversation_and_rejects_scope_change(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                application = self._app(Path(directory) / "web.sqlite3", _CompletedRuntime())
                try:
                    app = create_web_app(application, host="127.0.0.1")
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        events = await self._stream(client, {"query": "第一问", "scope": {"mode": "all"}})
                        conversation_id = events[-1]["conversation_id"]
                        follow_up = await self._stream(
                            client,
                            {"query": "第二问", "scope": {"mode": "all"}, "conversation_id": conversation_id},
                        )
                        self.assertEqual(follow_up[-1]["conversation_id"], conversation_id)

                        mismatch = await client.post(
                            "/api/query/stream",
                            json={
                                "query": "第三问",
                                "scope": {"mode": "sessions", "session_ids": ["qq:other"]},
                                "conversation_id": conversation_id,
                            },
                        )
                        self.assertEqual(mismatch.status_code, 409)
                        self.assertEqual(mismatch.json()["detail"]["error_code"], "SCOPE_MISMATCH")
                finally:
                    await application.aclose()

        self._run(scenario())

    def test_stream_stop_cancels_backend_query(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                runtime = _ScriptedRuntime()
                application = self._app(Path(directory) / "stop.sqlite3", runtime)
                try:
                    app = create_web_app(application, host="127.0.0.1")
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        request_id = "web-request-stop-test"
                        stream_task = asyncio.create_task(
                            self._stream(
                                client,
                                {"query": "长问题", "scope": {"mode": "all"}, "request_id": request_id},
                            )
                        )
                        # 等待 stream.started 出现后再 Stop。
                        await asyncio.sleep(0.05)
                        stop = await client.post("/api/query/stop", json={"request_id": request_id})
                        self.assertEqual(stop.status_code, 200)
                        events = await stream_task
                    end = events[-1]
                    self.assertEqual(end["type"], "stream.end")
                    self.assertEqual(end["status"], "aborted")
                    self.assertTrue(all(summary.message_count == 0 for summary in application.list_conversations()))
                    # Stop 之后 backend registry 释放，重复 stop 404。
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        again = await client.post("/api/query/stop", json={"request_id": request_id})
                        self.assertEqual(again.status_code, 404)
                finally:
                    await application.aclose()

        self._run(scenario())

    def test_stream_error_envelope_when_runtime_fails(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                application = self._app(Path(directory) / "fail.sqlite3", _FailingRuntime())
                try:
                    app = create_web_app(application, host="127.0.0.1")
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        events = await self._stream(client, {"query": "问题", "scope": {"mode": "all"}})
                    end = events[-1]
                    self.assertEqual(end["status"], "error")
                    self.assertIn("RuntimeError", end["error_message"])
                finally:
                    await application.aclose()

        self._run(scenario())

    # ---------- trace reveal ----------

    def test_reveal_rejects_unknown_trace(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                application = self._app(Path(directory) / "web.sqlite3", _CompletedRuntime())
                try:
                    app = create_web_app(application, host="127.0.0.1")
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        response = await client.post("/api/traces/trace-does-not-exist/reveal")
                        self.assertEqual(response.status_code, 404)
                finally:
                    await application.aclose()

        self._run(scenario())

    def test_reveal_is_forbidden_on_remote_bind(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                application = self._app(Path(directory) / "remote.sqlite3", _CompletedRuntime())
                try:
                    app = create_web_app(application, host="0.0.0.0")
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        response = await client.post("/api/traces/trace-x/reveal")
                        self.assertEqual(response.status_code, 403)
                        self.assertEqual(response.json()["detail"]["error_code"], "REVEAL_LOCAL_ONLY")
                finally:
                    await application.aclose()

        self._run(scenario())

    def test_reveal_invokes_open_dash_r_with_array_args(self) -> None:
        from trivae.interfaces.web import trace_actions

        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                application = self._app(Path(directory) / "web.sqlite3", _CompletedRuntime())
                try:
                    app = create_web_app(application, host="127.0.0.1")
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        events = await self._stream(client, {"query": "产生 trace", "scope": {"mode": "all"}})
                        trace_id = events[-1]["trace_id"]
                        detail = (await client.get(f"/api/conversations/{events[-1]['conversation_id']}")).json()
                        assistant_trace = next(
                            message["trace_id"] for message in detail["messages"] if message["role"] == "assistant"
                        )
                        self.assertEqual(assistant_trace, trace_id)

                        calls: list[list[str]] = []

                        def fake_run(cmd: list[str], **kwargs: object) -> object:
                            calls.append(cmd)

                            class _Completed:
                                returncode = 0

                            return _Completed()

                        original_run = trace_actions.subprocess.run
                        try:
                            trace_actions.subprocess.run = fake_run
                            result = await client.post(f"/api/traces/{trace_id}/reveal")
                            self.assertEqual(result.status_code, 200)
                            self.assertEqual(result.json()["status"], "revealed")
                        finally:
                            trace_actions.subprocess.run = original_run
                        # 参数数组调用 open -R，不是 shell string；trace_id 无法注入路径。
                        self.assertEqual(calls[0][0], "open")
                        self.assertEqual(calls[0][1], "-R")
                        self.assertTrue(calls[0][2].endswith(f"{trace_id}.log"))
                finally:
                    await application.aclose()

        self._run(scenario())


class ConversationListSelectorApiTests(unittest.TestCase):
    """GET /api/conversations 的 bounded selector contract：filter-before-limit + 稳定错误信封。"""

    def _run(self, coroutine: Any) -> Any:
        return asyncio.run(coroutine)

    def _app_with_sessions_and_conversations(self, database: Path) -> TrivaeApplication:
        """canonical catalog 提供真实 session qq:100；conversation 混合三种 scope。"""

        application = create_application(database)
        raw_directory = database.parent / "raw"
        raw_directory.mkdir(parents=True, exist_ok=True)
        write_export(
            raw_directory,
            "web-selector(100).json",
            [make_message("m1", 1, 1_768_435_200_000, "selector fixture")],
            chat_name="Web Selector",
            peer_uid=None,
            version="5.5.64",
        )
        application.import_directory(raw_directory)
        application.create_conversation(_scope_all())
        application.create_conversation(_scope_session("qq:100"))
        application.create_conversation(_scope_session("qq:100"))
        return application

    def _list(self, client: httpx.AsyncClient, query: str) -> httpx.Response:
        return client.get(f"/api/conversations{query}")

    def test_single_session_mode_returns_exact_identity(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                application = self._app_with_sessions_and_conversations(Path(directory) / "web.sqlite3")
                try:
                    app = create_web_app(application, host="127.0.0.1")
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        all_resp = await self._list(client, "?scope_mode=all&limit=100")
                        self.assertEqual(all_resp.status_code, 200)
                        all_listing = all_resp.json()
                        self.assertEqual(len(all_listing), 1)
                        self.assertEqual(all_listing[0]["scope"]["mode"], "all")

                        penetrated = (
                            await self._list(
                                client,
                                "?scope_mode=all&limit=100&start_timestamp=1&end_timestamp=2&max_results=1",
                            )
                        ).json()
                        self.assertEqual(all_listing, penetrated)

                        response = await self._list(client, "?scope_mode=sessions&session_id=qq:100&limit=100")
                        self.assertEqual(response.status_code, 200)
                        listing = response.json()
                        self.assertEqual(len(listing), 2)
                        for item in listing:
                            self.assertEqual(item["scope"]["mode"], "sessions")
                            self.assertEqual(item["scope"]["session_ids"], ["qq:100"])
                finally:
                    await application.aclose()

        self._run(scenario())

    def test_invalid_selector_combinations_return_stable_error(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                application = self._app_with_sessions_and_conversations(Path(directory) / "web.sqlite3")
                try:
                    app = create_web_app(application, host="127.0.0.1")
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        for query in (
                            "",
                            "?scope_mode=all&session_id=qq:100",
                            "?scope_mode=sessions",
                            "?scope_mode=sessions&session_id=%20%20",
                            "?scope_mode=everything",
                        ):
                            response = await self._list(client, query)
                            self.assertEqual(response.status_code, 422, query)
                            self.assertEqual(
                                response.json()["detail"]["error_code"],
                                "CONVERSATION_SCOPE_SELECTOR_INVALID",
                                query,
                            )
                finally:
                    await application.aclose()

        self._run(scenario())

    def test_unknown_session_returns_stable_error(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                application = self._app_with_sessions_and_conversations(Path(directory) / "web.sqlite3")
                try:
                    app = create_web_app(application, host="127.0.0.1")
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        response = await self._list(client, "?scope_mode=sessions&session_id=qq:missing")
                        self.assertEqual(response.status_code, 404)
                        self.assertEqual(
                            response.json()["detail"]["error_code"],
                            "SOURCE_SESSION_NOT_FOUND",
                        )
                finally:
                    await application.aclose()

        self._run(scenario())

    def test_answer_blocks_use_evidence_bindings_not_source_order(self) -> None:
        """两段各绑定不同证据，不能把全体来源塞给每一段。"""
        from tests.test_conversation import _artifact
        from trivae.interfaces.web.projection import project_answer_blocks

        artifact = _artifact()
        blocks = project_answer_blocks(artifact)
        self.assertEqual(
            blocks,
            [
                {"block_id": "claim-1", "text": artifact.content_blocks[0].text, "source_indices": [1]},
                {"block_id": "claim-2", "text": artifact.content_blocks[1].text, "source_indices": [2]},
            ],
        )

    def test_history_api_searches_old_full_text_before_scope_and_page_limit(self) -> None:
        """目标在最近100条以外、标题与摘要之外，仍应被全文检索命中。"""
        from tests.test_conversation import _artifact
        from trivae.capabilities.contracts import ExecutionScope

        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                application = create_application(Path(directory) / "history.sqlite3")
                try:
                    scope = ExecutionScope()
                    target = application.create_conversation(scope)
                    application.conversation_store.commit_turn(
                        target.conversation_id, "背景" * 120 + " needle%_", _artifact()
                    )
                    for _ in range(101):
                        application.create_conversation(scope)
                    other = application.create_conversation(ExecutionScope(allowed_session_ids=("other",)))
                    application.conversation_store.commit_turn(other.conversation_id, "needle%_", _artifact())
                    app = create_web_app(application, host="127.0.0.1")
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        first = (await client.get("/api/conversations", params={"scope_mode": "all", "limit": 100})).json()
                        self.assertEqual(len(first), 100)
                        self.assertNotIn(target.conversation_id, {item["conversation_id"] for item in first})
                        search = await client.get("/api/conversations", params={"scope_mode": "all", "query": "NEEDLE%_"})
                        self.assertEqual(search.status_code, 200)
                        self.assertEqual([item["conversation_id"] for item in search.json()], [target.conversation_id])
                        second = (
                            await client.get("/api/conversations", params={"scope_mode": "all", "limit": 100, "offset": 100})
                        ).json()
                        self.assertEqual(len(second), 2)
                        self.assertFalse(
                            {item["conversation_id"] for item in first}.intersection(
                                item["conversation_id"] for item in second
                            )
                        )
                finally:
                    await application.aclose()

        self._run(scenario())

    def test_archive_and_unarchive_conversation_via_http_api(self) -> None:
        from trivae.capabilities.contracts import ExecutionScope

        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                application = create_application(Path(directory) / "archive.sqlite3")
                try:
                    c1 = application.create_conversation(ExecutionScope())
                    c2 = application.create_conversation(ExecutionScope())
                    app = create_web_app(application, host="127.0.0.1")
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        # 空 PATCH 显式 422
                        bad = await client.patch(f"/api/conversations/{c1.conversation_id}", json={})
                        self.assertEqual(bad.status_code, 422)

                        # 归档 c1：默认列表隐藏，archived=true 可查
                        arch = await client.patch(f"/api/conversations/{c1.conversation_id}", json={"archived": True})
                        self.assertEqual(arch.status_code, 200)
                        self.assertIsNotNone(arch.json()["archived_at"])

                        active = (await client.get("/api/conversations", params={"scope_mode": "all"})).json()
                        self.assertEqual([item["conversation_id"] for item in active], [c2.conversation_id])

                        archived = (
                            await client.get("/api/conversations", params={"scope_mode": "all", "archived": "true"})
                        ).json()
                        self.assertEqual([item["conversation_id"] for item in archived], [c1.conversation_id])

                        # 取消归档 c1：回到默认列表
                        unarch = await client.patch(f"/api/conversations/{c1.conversation_id}", json={"archived": False})
                        self.assertEqual(unarch.status_code, 200)
                        self.assertIsNone(unarch.json()["archived_at"])
                        active_after = (await client.get("/api/conversations", params={"scope_mode": "all"})).json()
                        self.assertEqual(
                            {item["conversation_id"] for item in active_after},
                            {c1.conversation_id, c2.conversation_id},
                        )
                finally:
                    await application.aclose()

        self._run(scenario())

    def test_forwarded_source_context_includes_outer_group_neighbors_and_quote_followup_hint(self) -> None:
        """转发子消息上下文应带出外层触发群聊邻居；引用追问应将锚点注入 runtime 且不污染落库正文。"""
        from trivae.capabilities.contracts import ExecutionScope
        from trivae.query.evidence import (
            AnswerArtifact,
            AnswerContentBlock,
            CitationBinding,
            EvidenceItem,
            EvidenceSource,
            MessageDisplaySnapshot,
            MessageSource,
        )
        from trivae.retrieval.structured import ForwardProvenance

        captured_runtime_queries: list[str] = []

        class _CapturingRuntime:
            def stream(self, request: AgentRunRequest, abort_event: object | None = None) -> Any:
                captured_runtime_queries.append(request.query)

                async def _iterator() -> AsyncIterator[RuntimeEvent]:
                    yield _runtime_event("run_started")
                    yield _runtime_event("content_delta", text="ok")
                    yield _runtime_event("completed", result=_completed_result())

                return _iterator()

            async def run(self, request: AgentRunRequest) -> RuntimeResult:
                captured_runtime_queries.append(request.query)
                return _completed_result()

        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                raw = root / "raw"
                raw.mkdir()
                fwd_msg = make_message("m-fwd", 2, 1_768_435_200_000, "")
                fwd_msg["type"] = "forward"
                fwd_msg["sender"] = {"uid": "u-bot", "uin": "10002", "name": "副校长Bot"}
                fwd_msg["content"] = {
                    "text": "[转发消息]",
                    "elements": [
                        {
                            "type": "forward",
                            "data": {
                                "messages": [
                                    {
                                        "messageId": "inner-1",
                                        "timestamp": 1_768_435_199_000,
                                        "sender": {"uid": "u-joye", "uin": "10003", "name": "JoyeBot"},
                                        "content": {"text": "Agent 趋势核心四条线正文", "elements": [{"type": "text", "data": {"text": "Agent 趋势核心四条线正文"}}]},
                                    },
                                    {
                                        "messageId": "inner-2",
                                        "timestamp": 1_768_435_199_500,
                                        "sender": {"uid": "u-joye", "uin": "10003", "name": "JoyeBot"},
                                        "content": {"text": "第四条：C端与C-pro割裂", "elements": [{"type": "text", "data": {"text": "第四条：C端与C-pro割裂"}}]},
                                    },
                                ]
                            },
                        }
                    ],
                }
                q_msg = make_message("m-q", 1, 1_768_435_190_000, "@副校长Bot 现在agent发展趋势是什么")
                after_msg = make_message("m-after", 3, 1_768_435_210_000, "讲得挺透彻")
                write_export(
                    raw,
                    "g(100).json",
                    [q_msg, fwd_msg, after_msg],
                    chat_name="技术群",
                    peer_uid="100",
                    version="5.5.64",
                )

                application = create_application(root / "web.sqlite3", agent_runtime=_CapturingRuntime())
                try:
                    application.import_directory(raw)
                    session_id = application.list_sessions()[0].session_id
                    root_id = f"{session_id}:m-fwd"
                    child_id = f"{root_id}#forward:0.0"
                    scope = ExecutionScope(allowed_session_ids=(session_id,))
                    conv = application.create_conversation(scope)
                    artifact = AnswerArtifact(
                        content_blocks=(AnswerContentBlock("claim-1", "核心趋势是四条线[[cite:1]]。"),),
                        citation_bindings=(CitationBinding("claim-1", ("ev-1",)),),
                        evidence_items=(
                            EvidenceItem(
                                evidence_id="ev-1",
                                finding="JoyeBot 四条线分析",
                                criterion="direct",
                                sufficiency="sufficient",
                                sources=(
                                    EvidenceSource(
                                        "supports",
                                        MessageSource(
                                            run_id="r0",
                                            tool_call_id="r0/tc/1",
                                            tool_result_id="r0/tr/1",
                                            result_item_id="msg/1",
                                            session_id=session_id,
                                            internal_message_id=child_id,
                                            snapshot=MessageDisplaySnapshot(
                                                session_display="技术群",
                                                author_display="JoyeBot",
                                                timestamp_ms=1_768_435_200_000,
                                                timezone="UTC",
                                                excerpt="Agent 趋势核心四条线",
                                                excerpt_truncated=False,
                                                source_message_id=None,
                                                forward=ForwardProvenance(
                                                    root_message_id=root_id,
                                                    parent_message_id=root_id,
                                                    path="content.elements[0].data.messages[0]",
                                                    original_timestamp=1_768_435_199_000,
                                                    root_source_message_id="m-fwd",
                                                ),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                        limitations=(),
                    )
                    application.conversation_store.commit_turn(conv.conversation_id, "agent 趋势", artifact)

                    app = create_web_app(application, host="127.0.0.1")
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        # 1. 转发子消息上下文带出外层前后群聊邻居（且不含外层壳子自身）。
                        ctx_resp = await client.get(
                            f"/api/conversations/{conv.conversation_id}/messages/1/sources/1/context?before=2&after=2"
                        )
                        self.assertEqual(ctx_resp.status_code, 200)
                        ctx_json = ctx_resp.json()
                        self.assertEqual([m["content"] for m in ctx_json["outer_before"]], ["@副校长Bot 现在agent发展趋势是什么"])
                        self.assertEqual([m["content"] for m in ctx_json["outer_after"]], ["讲得挺透彻"])
                        self.assertTrue(any(m["is_target"] and "四条线正文" in m["content"] for m in ctx_json["messages"]))
                        self.assertFalse(any(m["internal_message_id"] == root_id for m in ctx_json["outer_before"] + ctx_json["outer_after"]))

                        # 2. 携带 quote 追问时，后端注入可信锚点（含外层 root_message_id）到 runtime，且落库消息保持干净。
                        stream_resp = await client.post(
                            "/api/query/stream",
                            json={
                                "query": "> 核心趋势是四条线\n\n帮我详细解释",
                                "scope": {"mode": "sessions", "session_ids": [session_id]},
                                "conversation_id": conv.conversation_id,
                                "quote": {
                                    "text": "核心趋势是四条线",
                                    "source_message_ordinal": 1,
                                    "source_indices": [1],
                                },
                            },
                        )
                        self.assertEqual(stream_resp.status_code, 200)
                        self.assertEqual(len(captured_runtime_queries), 1)
                        self.assertIn(child_id, captured_runtime_queries[0])
                        self.assertIn("no platform id; do not set include_replies=true", captured_runtime_queries[0])
                        self.assertIn(
                            f'outer root_message_id="{root_id}" (replies supported)',
                            captured_runtime_queries[0],
                        )
                        self.assertIn("NOT citable evidence until retrieved via tools in this run", captured_runtime_queries[0])
                        persisted = application.read_conversation(conv.conversation_id)
                        self.assertEqual(persisted.messages[2].content, "> 核心趋势是四条线\n\n帮我详细解释")
                        self.assertNotIn(child_id, persisted.messages[2].content)
                finally:
                    await application.aclose()

        self._run(scenario())

    def test_source_messages_endpoint_returns_full_canonical_content(self) -> None:
        from trivae.capabilities.contracts import ExecutionScope
        from trivae.query.evidence import (
            AnswerArtifact,
            AnswerContentBlock,
            CitationBinding,
            EvidenceItem,
            EvidenceSource,
            MessageDisplaySnapshot,
            MessageSource,
            StructuredSource,
        )

        long_text = "长消息头：" + ("A" * 1300) + "：长消息尾"

        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                raw = root / "raw"
                raw.mkdir()
                write_export(
                    raw,
                    "g(101).json",
                    [make_message("m-long", 1, 1_768_435_200_000, long_text)],
                    chat_name="长消息群",
                    peer_uid="101",
                    version="5.5.64",
                )
                application = create_application(root / "web.sqlite3")
                try:
                    application.import_directory(raw)
                    session_id = application.list_sessions()[0].session_id
                    msg_id = f"{session_id}:m-long"
                    scope = ExecutionScope(allowed_session_ids=(session_id,))
                    conv = application.create_conversation(scope)
                    resolved_range = {
                        "kind": "relative",
                        "anchor_timestamp": 1_768_435_200_000,
                        "resolved_start_timestamp": 1_768_348_800_000,
                        "resolved_end_timestamp": 1_768_435_200_001,
                        "unit": "day",
                        "amount": 1,
                    }
                    artifact = AnswerArtifact(
                        content_blocks=(AnswerContentBlock("claim-1", "总结[[cite:1]][[cite:2]]。"),),
                        citation_bindings=(CitationBinding("claim-1", ("ev-1",)),),
                        evidence_items=(
                            EvidenceItem(
                                evidence_id="ev-1",
                                finding="长消息与统计",
                                criterion="direct",
                                sufficiency="sufficient",
                                sources=(
                                    EvidenceSource(
                                        "supports",
                                        MessageSource(
                                            run_id="r0",
                                            tool_call_id="r0/tc/1",
                                            tool_result_id="r0/tr/1",
                                            result_item_id="msg/1",
                                            session_id=session_id,
                                            internal_message_id=msg_id,
                                            snapshot=MessageDisplaySnapshot(
                                                session_display="长消息群",
                                                author_display="发送者",
                                                timestamp_ms=1_768_435_200_000,
                                                timezone="UTC",
                                                excerpt=long_text[:999] + "…",
                                                excerpt_truncated=True,
                                                source_message_id="m-long",
                                            ),
                                        ),
                                    ),
                                    EvidenceSource(
                                        "context",
                                        StructuredSource(
                                            run_id="r0",
                                            tool_call_id="r0/tc/2",
                                            tool_result_id="r0/tr/2",
                                            locator_kind="aggregate",
                                            locator="total_count",
                                            value_snapshot=1,
                                        ),
                                    ),
                                ),
                            ),
                        ),
                        resolved_time_range=resolved_range,
                    )
                    application.conversation_store.commit_turn(conv.conversation_id, "长消息", artifact)
                    app = create_web_app(application, host="127.0.0.1")
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        resp = await client.get(f"/api/conversations/{conv.conversation_id}/messages/1/sources/messages")
                        self.assertEqual(resp.status_code, 200)
                        body = resp.json()
                        self.assertEqual(body["messages"], [{"index": 1, "content": long_text, "truncated": False}])

                        conv_resp = await client.get(f"/api/conversations/{conv.conversation_id}")
                        self.assertEqual(conv_resp.status_code, 200)
                        assistant_msg = conv_resp.json()["messages"][1]
                        self.assertEqual(assistant_msg["resolved_time_range"], resolved_range)
                finally:
                    await application.aclose()

        self._run(scenario())

    def test_system_status_and_onebot_qrcode_contracts(self) -> None:
        from datetime import datetime
        from unittest.mock import patch

        from trivae.digest.contracts import TIMEZONE
        from trivae.interfaces.web.system_status import SystemStatusConfig

        # 拒绝非回环 health URL 与非法容器名。
        with self.assertRaises(ValueError):
            SystemStatusConfig(onebot_health_url="http://example.com:8711/healthz")
        with self.assertRaises(ValueError):
            SystemStatusConfig(qr_docker_container="napcat; rm -rf /")

        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                raw = root / "raw"
                raw.mkdir()
                now_ms = int(datetime.now(TIMEZONE).timestamp() * 1000)
                yesterday_ms = now_ms - 36 * 3_600_000
                write_export(
                    raw,
                    "status(900).json",
                    [
                        make_message("old-1", 1, yesterday_ms, "昨天消息"),
                        make_message("today-1", 2, now_ms - 10_000, "今天第一条消息"),
                        make_message("today-2", 3, now_ms - 5_000, "今天第二条消息"),
                    ],
                    chat_name="状态测试群",
                    peer_uid=None,
                    version="5.5.64",
                )
                qr_file = root / "qrcode.png"
                png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
                qr_file.write_bytes(png_bytes)

                application = create_application(root / "canonical.sqlite3")
                try:
                    application.import_directory(raw)
                    config = SystemStatusConfig(
                        onebot_health_url="http://127.0.0.1:8711/healthz",
                        qr_path=qr_file,
                    )
                    app = create_web_app(application, host="127.0.0.1", system_status_config=config)
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        # 离线态：返回今日新增 2 条、qr_available=True，并允许读取二维码 PNG。
                        offline_payload = {"configured": True, "status": "offline", "ws_connections": 0, "inserted": 2}
                        with patch("trivae.interfaces.web.system_status.probe_onebot_health", return_value=offline_payload), \
                             patch("trivae.interfaces.web.routes.probe_onebot_health", return_value=offline_payload):
                            status_resp = await client.get("/api/system/status")
                            self.assertEqual(status_resp.status_code, 200)
                            body = status_resp.json()
                            self.assertEqual(body["database"]["message_count"], 3)
                            self.assertEqual(body["database"]["today_message_count"], 2)
                            self.assertEqual(body["database"]["latest_message_timestamp_ms"], now_ms - 5_000)
                            self.assertEqual(body["onebot"]["status"], "offline")
                            self.assertTrue(body["onebot"]["qr_available"])

                            qr_resp = await client.get("/api/system/onebot-qrcode")
                            self.assertEqual(qr_resp.status_code, 200)
                            self.assertEqual(qr_resp.headers["content-type"], "image/png")
                            self.assertEqual(qr_resp.headers["cache-control"], "no-store")
                            self.assertTrue(qr_resp.headers.get("x-qr-updated-at", "").isdigit())
                            self.assertEqual(qr_resp.content, png_bytes)

                            refresh_resp = await client.post("/api/system/onebot-qrcode/refresh")
                            self.assertEqual(refresh_resp.status_code, 200)
                            self.assertEqual(refresh_resp.headers["content-type"], "image/png")
                            self.assertEqual(refresh_resp.content, png_bytes)

                        # 在线态：qr_available=False，请求二维码与刷新均返回 409 ONEBOT_ALREADY_ONLINE。
                        online_payload = {"configured": True, "status": "online", "ws_connections": 1, "inserted": 5}
                        with patch("trivae.interfaces.web.system_status.probe_onebot_health", return_value=online_payload), \
                             patch("trivae.interfaces.web.routes.probe_onebot_health", return_value=online_payload):
                            status_resp = await client.get("/api/system/status")
                            self.assertEqual(status_resp.status_code, 200)
                            self.assertEqual(status_resp.json()["onebot"]["status"], "online")
                            self.assertFalse(status_resp.json()["onebot"]["qr_available"])

                            qr_resp = await client.get("/api/system/onebot-qrcode")
                            self.assertEqual(qr_resp.status_code, 409)
                            self.assertEqual(qr_resp.json()["detail"]["error_code"], "ONEBOT_ALREADY_ONLINE")

                            refresh_resp = await client.post("/api/system/onebot-qrcode/refresh")
                            self.assertEqual(refresh_resp.status_code, 409)
                            self.assertEqual(refresh_resp.json()["detail"]["error_code"], "ONEBOT_ALREADY_ONLINE")

                    # 非回环直接监听时必须禁用二维码读取与刷新入口（防止无反向代理鉴权暴露登录二维码）。
                    remote_app = create_web_app(application, host="0.0.0.0", system_status_config=config)
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=remote_app), base_url="http://test") as client:
                        with patch("trivae.interfaces.web.system_status.probe_onebot_health", return_value=offline_payload):
                            status_resp = await client.get("/api/system/status")
                            self.assertEqual(status_resp.status_code, 200)
                            self.assertFalse(status_resp.json()["onebot"]["qr_available"])
                        qr_resp = await client.get("/api/system/onebot-qrcode")
                        self.assertEqual(qr_resp.status_code, 403)
                        self.assertEqual(qr_resp.json()["detail"]["error_code"], "QR_LOCAL_ONLY")
                        refresh_resp = await client.post("/api/system/onebot-qrcode/refresh")
                        self.assertEqual(refresh_resp.status_code, 403)
                        self.assertEqual(refresh_resp.json()["detail"]["error_code"], "QR_LOCAL_ONLY")
                finally:
                    await application.aclose()

        self._run(scenario())

    def test_refresh_onebot_qrcode_calls_napcat_webui_and_waits_for_new_png(self) -> None:
        import hashlib
        import subprocess
        from unittest.mock import patch

        from trivae.interfaces.web.system_status import (
            OneBotQRCodeError,
            SystemStatusConfig,
            refresh_onebot_qrcode,
        )

        old_png = b"\x89PNG\r\n\x1a\n" + b"\x01" * 24
        new_png = b"\x89PNG\r\n\x1a\n" + b"\x02" * 24
        config = SystemStatusConfig(qr_docker_container="napcat")

        reads = [
            (old_png, 1_700_000_000_000),
            (old_png, 1_700_000_000_000),
            (new_png, 1_700_000_120_000),
        ]
        posted: list[tuple[str, str, dict[str, object], str | None]] = []

        def fake_post(
            base_url: str,
            path: str,
            payload: dict[str, object],
            *,
            credential: str | None = None,
            timeout: float,
        ) -> dict[str, object]:
            posted.append((base_url, path, payload, credential))
            if path == "/api/auth/login":
                return {"code": 0, "data": {"Credential": "cred-token"}, "message": "success"}
            return {"code": 0, "data": {"qrcodeurl": "https://txz.qq.com/p?k=new"}, "message": "success"}

        webui_proc = subprocess.CompletedProcess(
            args=["docker"],
            returncode=0,
            stdout='{"host":"127.0.0.1","port":6099,"token":"secret-webui-token"}',
            stderr="",
        )
        with (
            patch("trivae.interfaces.web.system_status.read_onebot_qrcode", side_effect=reads),
            patch("trivae.interfaces.web.system_status.subprocess.run", return_value=webui_proc),
            patch("trivae.interfaces.web.system_status._napcat_webui_post", side_effect=fake_post),
            patch("trivae.interfaces.web.system_status.time.sleep", return_value=None),
        ):
            png, updated_ms = refresh_onebot_qrcode(config)

        self.assertEqual(png, new_png)
        self.assertEqual(updated_ms, 1_700_000_120_000)
        expected_hash = hashlib.sha256(b"secret-webui-token.napcat").hexdigest()
        self.assertEqual(
            posted,
            [
                ("http://127.0.0.1:6099", "/api/auth/login", {"hash": expected_hash}, None),
                ("http://127.0.0.1:6099", "/api/QQLogin/RefreshQRcode", {}, "cred-token"),
            ],
        )

        # 非回环 WebUI host 必须被拒绝。
        bad_host_proc = subprocess.CompletedProcess(
            args=["docker"],
            returncode=0,
            stdout='{"host":"192.168.1.9","port":6099,"token":"secret-webui-token"}',
            stderr="",
        )
        with (
            patch("trivae.interfaces.web.system_status.read_onebot_qrcode", return_value=(old_png, 1_700_000_000_000)),
            patch("trivae.interfaces.web.system_status.subprocess.run", return_value=bad_host_proc),
        ):
            with self.assertRaises(OneBotQRCodeError) as ctx:
                refresh_onebot_qrcode(config)
            self.assertEqual(ctx.exception.error_code, "QR_REFRESH_UNSAFE_HOST")

        # NapCat 未写入新 PNG 时必须显式报 QR_REFRESH_STALE，不得静默返回旧码。
        with (
            patch("trivae.interfaces.web.system_status.read_onebot_qrcode", return_value=(old_png, 1_700_000_000_000)),
            patch("trivae.interfaces.web.system_status.subprocess.run", return_value=webui_proc),
            patch("trivae.interfaces.web.system_status._napcat_webui_post", side_effect=fake_post),
            patch("trivae.interfaces.web.system_status._QR_FILE_SYNC_TIMEOUT_SECONDS", 0.0),
        ):
            with self.assertRaises(OneBotQRCodeError) as ctx:
                refresh_onebot_qrcode(config)
            self.assertEqual(ctx.exception.error_code, "QR_REFRESH_STALE")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
