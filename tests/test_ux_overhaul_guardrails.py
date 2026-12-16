"""Wave 1–4 性能与体验回归护栏：索引计划、防 3N+1、事件循环非阻塞、热前缀 Patch 校准与推理 Token 采集。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests.test_ingestion import make_message, write_export
from tests.test_semantic_retrieval import _DeterministicProvider
from trivae.bootstrap.application import create_application
from trivae.capabilities.contracts import ExecutionScope, ToolEnvelope
from trivae.observability.contracts import NormalizedQueryEvent
from trivae.query.calibration import EvidenceAnswerCalibrator
from trivae.query.calibration_patch import apply_calibration_patch
from trivae.query.completion import CompletionObservation, CompletionResult
from trivae.query.contracts import QueryRequest
from trivae.query.evidence import build_tool_result_record, finalize_answer_gracefully
from trivae.query.runtime.runtime_projection import _project_usage_mapping
from trivae.query.streaming import QueryStreamAdapter, QueryStreamEvent
from trivae.retrieval.structured import (
    Coverage,
    MessageProjection,
    MessageQuery,
    RetrievalMetadata,
    StructuredMessageResult,
)


class UXOverhaulGuardrailsTests(unittest.TestCase):
    def test_sql_indexes_and_no_3n1_for_conversation_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "raw"
            raw.mkdir()
            write_export(
                raw,
                "g(100).json",
                [make_message("m1", 1, 1_700_000_000_000, "hello index check")],
                chat_name="索引群",
                peer_uid=None,
                version="5.5.64",
            )
            with create_application(root / "messages.sqlite3", semantic_provider=_DeterministicProvider()) as app:
                app.import_directory(raw)
                repo = app.read_repository
                # 1. 全局 MAX(timestamp) 走 idx_messages_time 索引，不扫全表。
                plan = " ".join(
                    str(row["detail"])
                    for row in repo._connection.execute(
                        "EXPLAIN QUERY PLAN SELECT MAX(timestamp) FROM messages"
                    ).fetchall()
                )
                self.assertIn("idx_messages_time", plan)
                # 2. 转发根消息扫描走部分索引 idx_messages_forward_roots。
                fwd_plan = " ".join(
                    str(row["detail"])
                    for row in repo._connection.execute(
                        """EXPLAIN QUERY PLAN SELECT internal_message_id FROM messages
                           WHERE instr(content_json, '"type":"forward"') > 0"""
                    ).fetchall()
                )
                self.assertIn("idx_messages_forward_roots", fwd_plan)
                # 3. 5 个会话 list_summaries 仅执行 1 条 CTE SQL（杜绝 3N+1）。
                for _ in range(5):
                    app.create_conversation(ExecutionScope())
                sql_log: list[str] = []
                app.conversation_store.connection.set_trace_callback(sql_log.append)  # type: ignore[attr-defined]
                try:
                    summaries = app.list_conversations(limit=50)
                finally:
                    app.conversation_store.connection.set_trace_callback(None)  # type: ignore[attr-defined]
                self.assertEqual(len(summaries), 5)
                self.assertLessEqual(len(sql_log), 2, f"list_summaries regressed to N+1 queries: {sql_log}")
                # 4. O(1) canonical_message_count 不执行全表 COUNT(*)。
                count_sql: list[str] = []
                repo._unfiltered_count_cache = None
                repo._connection.set_trace_callback(count_sql.append)
                try:
                    self.assertEqual(repo.count_messages(MessageQuery(limit=1)), 1)
                finally:
                    repo._connection.set_trace_callback(None)
                self.assertFalse(
                    any("COUNT(*)" in sql.upper() for sql in count_sql),
                    f"unfiltered count should use O(1) derived meta: {count_sql}",
                )

    def test_warm_prefix_surgical_patch_calibration_and_stream_events(self) -> None:
        msg = MessageProjection(
            internal_message_id="qq:100:m1",
            source_message_id="m1",
            session_id="qq:100",
            session_display="测试群",
            sender_user_id="u1",
            sender_platform_id="p1",
            sender_uin=None,
            sender_name="Alice",
            timestamp=1_700_000_000_000,
            seq=1,
            message_type="text",
            normalized_content="单人反馈：用 TUN 模式后连接稳定了不少。",
            reply_to_source_message_id=None,
            recalled=False,
            system=False,
        )
        envelope = ToolEnvelope(
            status="ok",
            data=StructuredMessageResult(
                query=MessageQuery(limit=5),
                strategy="structured",
                messages=(msg,),
                total_hits=1,
                returned_count=1,
                coverage=Coverage(status="complete", basis="canonical_store"),
                partial=False,
                truncated=False,
                metadata=RetrievalMetadata(filters={}, ordering="asc", latency_ms=1.0, details={}),
            ),
            meta={"truncated": False},
            error=None,
        )
        scope = ExecutionScope(allowed_session_ids=("qq:100",))
        record = build_tool_result_record(
            run_id="run-1",
            tool_call_id="1",
            tool_result_id="tr-1",
            tool_name="lexical_search",
            envelope=envelope,
            scope=scope,
        )
        msg_ref = "m1-1"
        draft_raw = json.dumps(
            {
                "claims": [{"text": "大家一致认为 TUN 模式是群里共识。", "sources": [msg_ref], "limitations": []}],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        draft_fin = finalize_answer_gracefully(draft_raw, run_id="run-1", tool_results=(record,), scope=scope)
        assert draft_fin.artifact is not None
        req = QueryRequest(query="TUN 模式怎么样？", scope=scope)
        captured_prompts: list[str] = []

        async def cold_patch_fn(audit_prompt: str) -> CompletionResult:
            captured_prompts.append(audit_prompt)
            patch = json.dumps(
                {
                    "ok": False,
                    "replace": [{"index": 0, "text": "群友 Alice 反馈切到 TUN 模式后连接稳定了不少。", "sources": [msg_ref], "limitations": []}],
                    "drop": [],
                    "add": [],
                    "limitations": None,
                },
                ensure_ascii=False,
            )
            return CompletionResult(
                patch,
                CompletionObservation(provider="deepseek", model="deepseek-flash", request={}, latency_ms=120.0, finish_reason="stop", usage={"input_tokens": 1000, "cached_input_tokens": 900, "output_tokens": 80}),
            )

        calibrator = EvidenceAnswerCalibrator(cold_patch_fn)
        outcome = asyncio.run(
            calibrator.calibrate(
                request=req,
                draft_finalization=draft_fin,
                run_id="run-1",
                tool_results=(record,),
            )
        )
        self.assertEqual(outcome.status, "applied")
        self.assertEqual(outcome.reason, "calibrated_patch")
        assert outcome.finalization.artifact is not None
        self.assertIn("Alice", outcome.finalization.artifact.answer_text)
        self.assertIn("OVERGENERALIZE", captured_prompts[0])

        # {"ok": true} 零改动直通
        kind, patched, ops = apply_calibration_patch('{"ok": true}', {"claims": [{"text": "a", "sources": ["m1-1"], "limitations": []}], "limitations": []})
        self.assertEqual((kind, patched, ops), ("unchanged", None, 0))

        # Patch 省略 sources、仅在正文写行内 [m1-1] 时，校准仍严格提取校验并编译为 [[cite:1]]
        async def inline_only_patch(_prompt: str) -> CompletionResult:
            return CompletionResult(
                json.dumps({"ok": False, "replace": [{"index": 0, "text": f"Alice 仅个人提到值得关注 [{msg_ref}]。"}]}, ensure_ascii=False),
                CompletionObservation(provider="deepseek", model="deepseek-flash", request={}, latency_ms=40.0, finish_reason="stop", usage={}),
            )

        inline_out = asyncio.run(
            EvidenceAnswerCalibrator(inline_only_patch).calibrate(
                request=req, draft_finalization=draft_fin, run_id="run-1", tool_results=(record,),
            )
        )
        self.assertEqual(inline_out.status, "applied")
        self.assertEqual(inline_out.reason, "calibrated_patch")
        assert inline_out.finalization.artifact is not None
        self.assertEqual(inline_out.finalization.artifact.answer_text, "Alice 仅个人提到值得关注[[cite:1]]。")
        self.assertEqual(inline_out.finalization.diagnostics.validated_citation_count, 1)

        # Patch 仅改顶层 limitations 时，未修改声明的 contradicts / sufficient 语义必须完整保留
        contra_raw = json.dumps(
            {
                "claims": [{
                    "text": "该说法存在反例。",
                    "sufficiency": "sufficient",
                    "sources": [{"source_id": msg_ref, "relation": "contradicts"}],
                    "limitations": [],
                }],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        contra_fin = finalize_answer_gracefully(contra_raw, run_id="run-1", tool_results=(record,), scope=scope)
        assert contra_fin.artifact is not None

        async def lims_only_patch(_prompt: str) -> CompletionResult:
            return CompletionResult(
                json.dumps({"ok": False, "replace": [], "drop": [], "add": [], "limitations": ["补充范围限制"]}, ensure_ascii=False),
                CompletionObservation(provider="deepseek", model="deepseek-flash", request={}, latency_ms=50.0, finish_reason="stop", usage={}),
            )

        contra_out = asyncio.run(
            EvidenceAnswerCalibrator(lims_only_patch).calibrate(
                request=req, draft_finalization=contra_fin, run_id="run-1", tool_results=(record,),
            )
        )
        self.assertEqual(contra_out.status, "applied")
        assert contra_out.finalization.artifact is not None
        self.assertEqual(contra_out.finalization.artifact.evidence_items[0].sufficiency, "sufficient")
        self.assertEqual(contra_out.finalization.artifact.evidence_items[0].sources[0].relation, "contradicts")

        # 流式适配器透传 calibration.started / calibration.completed
        emitted: list[QueryStreamEvent] = []
        adapter = QueryStreamAdapter(emitted.append, trace_id="t1")
        for seq, op, phase in ((1, "answer.calibration.started", "started"), (2, "answer.calibration.completed", "completed")):
            adapter.handle_normalized_event(
                NormalizedQueryEvent(
                    schema_version=1, event_id=f"e{seq}", trace_id="t1", request_id="r1", sequence=seq,
                    occurred_at="2026-12-09T00:00:00Z", observed_at="2026-12-09T00:00:00Z",
                    stage="answer", operation=op, phase=phase, operation_id="answer.calibration",
                    parent_operation_id="answer.finalization", outcome="ok" if phase == "completed" else None,
                    payload={},
                )
            )
        self.assertEqual([e.type for e in emitted], ["calibration.started", "calibration.completed"])

    def test_worker_pool_reclaims_connections_and_count_survives_rollback_writes(self) -> None:
        import sqlite3
        from concurrent.futures import ThreadPoolExecutor

        from trivae.data.storage.sqlite import SQLiteCanonicalStore
        from trivae.data.storage.sqlite_read import SQLiteCanonicalReadRepository
        from trivae.retrieval.structured import MessageQuery

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "raw"
            raw.mkdir()
            write_export(
                raw,
                "g(100).json",
                [make_message("m1", 1, 1_700_000_000_000, "first msg")],
                chat_name="回滚群",
                peer_uid=None,
                version="1.0",
            )
            db_path = root / "trivae.sqlite3"
            with create_application(db_path, semantic_provider=_DeterministicProvider()) as app:
                app.import_directory(raw)
                # 1. 模拟 hybrid_search 多次建短期线程池后，只读连接在线程退出时被确定性回收
                repo = app.read_repository
                assert isinstance(repo, SQLiteCanonicalReadRepository)
                for _ in range(6):
                    with ThreadPoolExecutor(max_workers=2) as ex:
                        ex.submit(repo.count_messages, MessageQuery()).result()
                self.assertLessEqual(len(repo._pool._entries), 1)

            # 2. 模拟回滚到旧版触发器（仅推进 canonical_revision 不更新 canonical_message_count_revision）后的写入
            con = sqlite3.connect(db_path)
            con.row_factory = sqlite3.Row
            try:
                con.execute("DROP TRIGGER trivae_canonical_revision_insert")
                con.execute(
                    """CREATE TRIGGER trivae_canonical_revision_insert AFTER INSERT ON messages BEGIN
                        UPDATE trivae_derived_meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'canonical_revision';
                    END"""
                )
                row = dict(con.execute("SELECT * FROM messages LIMIT 1").fetchone())
                row["internal_message_id"] = "qq:100:m2"
                row["source_message_id"] = "m2"
                row["fallback_identity_key"] = None
                row["seq"] = 2
                row["timestamp"] = 1_700_000_001_000
                row["canonical_source_record_index"] = 1
                cols = ", ".join(row.keys())
                placeholders = ", ".join("?" for _ in row)
                con.execute(f"INSERT INTO messages ({cols}) VALUES ({placeholders})", tuple(row.values()))
                # 即使随后发生群名更新（触发已保留的 trivae_canonical_session_name），也不得把失步的旧计数重新标为有效
                con.execute("UPDATE chat_sessions SET name = '回滚后改名' WHERE session_id = ?", (row["session_id"],))
                con.commit()
            finally:
                con.close()

            # 读端必须识别水位失步并回退实时 COUNT(*)，不返回过期的 1
            ro = SQLiteCanonicalReadRepository(db_path)
            try:
                self.assertEqual(ro.count_messages(MessageQuery()), 2)
            finally:
                ro.close()

            # 重新升级打开写端后必须自动重建触发器并重算对齐 canonical_message_count = 2
            upgraded = SQLiteCanonicalStore(db_path)
            try:
                meta = dict(upgraded.connection.execute("SELECT key, value FROM trivae_derived_meta").fetchall())
                self.assertEqual(meta["canonical_message_count"], "2")
                self.assertEqual(meta["canonical_message_count_revision"], meta["canonical_revision"])
            finally:
                upgraded.close()

    def test_runtime_projection_extracts_sdk_output_tokens_details_reasoning(self) -> None:
        sdk_usage = SimpleNamespace(
            requests=1,
            input_tokens=500,
            output_tokens=300,
            total_tokens=800,
            input_tokens_details=SimpleNamespace(cached_tokens=400),
            output_tokens_details=SimpleNamespace(reasoning_tokens=180),
        )
        projected = _project_usage_mapping(sdk_usage)
        self.assertEqual(projected["cached_input_tokens"], 400)
        self.assertEqual(projected["reasoning_tokens"], 180)

    def test_sync_tool_offloaded_does_not_block_event_loop_and_stops_trace_writes_after_abort(self) -> None:
        import threading

        from agents.testing import ModelStep, ScriptedModel, function_call

        from trivae.bootstrap.application import TrivaeApplication
        from trivae.capabilities import CapabilityRegistry, LexicalSearchCapability, LexicalSearchTool
        from trivae.observability.collector import TraceCollector
        from trivae.query.orchestrator import QueryOrchestrator
        from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter

        class _MemoryTraceStore:
            def __init__(self) -> None:
                self.operations: list[str] = []

            def create_trace(self, *_args: object) -> None:
                return None

            def append_event(self, event: NormalizedQueryEvent) -> None:
                self.operations.append(event.operation)

            def mark_terminal(self, *_args: object) -> None:
                return None

            def get_trace(self, _trace_id: str) -> object | None:
                return None

        async def _run() -> tuple[float, list[str], list[str]]:
            loop = asyncio.get_running_loop()
            tool_started = asyncio.Event()
            release_worker = threading.Event()

            class _SlowLexical:
                def search(self, _query: object) -> object:
                    loop.call_soon_threadsafe(tool_started.set)
                    release_worker.wait(timeout=2.0)
                    raise RuntimeError("late worker failure after abort")

            registry = CapabilityRegistry()
            registry.register(LexicalSearchTool(LexicalSearchCapability(_SlowLexical())))  # type: ignore[arg-type]
            runtime = OpenAIAgentsRuntimeAdapter(
                registry,
                model=ScriptedModel([ModelStep(output=[function_call("lexical_search", {"keyword": "alpha"}, call_id="c1")])]),
            )
            store = _MemoryTraceStore()
            trace = TraceCollector(store, trace_id="t-abort", request_id="r-abort")  # type: ignore[arg-type]
            abort = asyncio.Event()
            orchestrator = QueryOrchestrator(runtime, capability_names=registry.names())
            task = asyncio.create_task(
                orchestrator.run(
                    QueryRequest("search alpha", ExecutionScope(), available_capabilities=("lexical_search",)),
                    trace=trace,
                    abort_event=abort,
                )
            )
            try:
                await asyncio.wait_for(tool_started.wait(), 2.0)
                t0 = time.perf_counter()
                await asyncio.sleep(0.01)
                tick_latency = time.perf_counter() - t0
                abort.set()
                result = await asyncio.wait_for(task, 2.0)
                TrivaeApplication._emit_unsuccessful_terminal(trace, result)
                before_release = list(store.operations)
            finally:
                release_worker.set()
            await asyncio.sleep(0.08)
            after_release = list(store.operations)
            await runtime.aclose()
            return tick_latency, before_release, after_release

        tick_latency, before_release, after_release = asyncio.run(_run())
        self.assertLess(tick_latency, 0.08)
        self.assertEqual(before_release[-1], "query.aborted")
        self.assertEqual(after_release, before_release)

    def test_web_ndjson_stream_preserves_event_order_across_worker_thread_and_abort(self) -> None:
        import threading

        from trivae.interfaces.web.streaming import QueryStopRegistry, _event_generator
        from trivae.observability.collector import TraceCollector
        from trivae.query.contracts import QueryResult

        class _MemoryStore:
            def __init__(self) -> None:
                self.ops: list[str] = []

            def create_trace(self, *_args: object) -> None:
                return None

            def append_event(self, event: NormalizedQueryEvent) -> None:
                self.ops.append(event.operation)

            def mark_terminal(self, *_args: object) -> None:
                return None

        class _FakeApp:
            def __init__(self) -> None:
                self.store = _MemoryStore()

            async def query(self, _req: object, *, on_event: object, **_kwargs: object) -> QueryResult:
                adapter = QueryStreamAdapter(on_event, trace_id="t-ord")  # type: ignore[arg-type]
                collector = TraceCollector(
                    self.store,  # type: ignore[arg-type]
                    trace_id="t-ord",
                    request_id="r-ord",
                    event_observer=adapter.handle_normalized_event,
                )
                collector.emit(stage="query", operation="query.received", phase="started", operation_id="q")

                def worker_emit() -> None:
                    collector.emit(
                        stage="retrieval",
                        operation="retrieval.search.started",
                        phase="started",
                        operation_id="r1",
                        parent_operation_id="q",
                    )

                thread = threading.Thread(target=worker_emit)
                thread.start()
                thread.join()
                collector.emit(
                    stage="query",
                    operation="query.aborted",
                    phase="aborted",
                    operation_id="q",
                    outcome="aborted",
                )
                return QueryResult(
                    answer="",
                    execution_status="aborted",
                    trace_id="t-ord",
                    request_id="r-ord",
                )

        async def _run() -> tuple[list[str], list[int]]:
            app = _FakeApp()

            async def not_disconnected() -> bool:
                return False

            rows = [
                json.loads(chunk)
                async for chunk in _event_generator(
                    app,  # type: ignore[arg-type]
                    SimpleNamespace(is_disconnected=not_disconnected),  # type: ignore[arg-type]
                    SimpleNamespace(conversation_id=None, query="demo"),  # type: ignore[arg-type]
                    ExecutionScope(),
                    "req-ord",
                    QueryStopRegistry(),
                )
            ]
            seqs = [row["sequence"] for row in rows if "sequence" in row]
            return app.store.ops, seqs

        persisted, seqs = asyncio.run(_run())
        self.assertEqual(persisted, ["query.received", "retrieval.search.started", "query.aborted"])
        self.assertEqual(seqs, [1, 2, 3])


if __name__ == "__main__":
    unittest.main()


def test_calibration_rejects_ambiguous_or_missing_operations() -> None:
    draft = {"claims": [{"text": "original"}, {"text": "second"}]}
    replace = {"index": 0, "text": "changed"}
    for patch in (
        {}, {"ok": False}, {"ok": True, "drop": False}, {"ok": True, "drop": [0]},
        {"ok": False, "drop": [0, 0]}, {"ok": False, "replace": [replace, replace]},
        {"ok": False, "drop": [0], "replace": [replace]},
    ):
        assert apply_calibration_patch(json.dumps(patch), draft) == ("invalid", None, 0)
    assert draft["claims"][0]["text"] == "original"


def test_calibration_uses_sender_identity_and_reply_edges_independent_of_wording() -> None:
    from dataclasses import replace

    from tests.test_evidence import _record
    from trivae.query.calibration_evidence import _index_tool_results
    from trivae.query.calibration_patch import build_static_risk_flags
    from trivae.query.evidence import ToolMessageItem

    record = _record()
    first = record.message_items[0]
    reply = replace(
        first.message, internal_message_id="qq:100:m2", source_message_id="m2",
        sender_user_id="qq:u2", sender_platform_id="u2", sender_uin="10002", reply_to_source_message_id="m1",
    )
    record = replace(record, message_items=(first, ToolMessageItem("message/qq:100:m2", reply)))
    index = _index_tool_results((record,))
    claims = [
        {"text": "原文", "sources": ["m1-1", "m1-2"]},
        {"text": "回复", "sources": ["m1-2"]},
    ]
    flags = build_static_risk_flags({"claims": claims}, index)
    assert "speakers=2" in flags
    assert flags.count("m1-2->m1-1") == 1
    claims[0]["text"] = "最省事的套餐是免费套餐"
    assert build_static_risk_flags({"claims": claims}, index) == flags


def test_calibration_repair_preserves_adjacent_limitations() -> None:
    raw = '{"ok":false,"limitations":["仅测 27" 显示器","仅测 "低耗" 档位"]}'
    kind, patched, ops = apply_calibration_patch(raw, {"claims": [{"text": "原文"}]})
    assert kind == "patched" and ops == 1 and patched is not None
    assert json.loads(patched)["limitations"] == ['仅测 27" 显示器', '仅测 "低耗" 档位']


def test_admin_group_stats_uses_o1_session_counts_and_detects_rollback_drift(tmp_path: Path) -> None:
    import sqlite3
    from unittest.mock import patch

    from trivae.data.storage.sqlite import SQLiteCanonicalStore
    from trivae.interfaces.web.admin_ops import _read_per_session_canonical_stats

    raw = tmp_path / "raw"
    raw.mkdir()
    day1 = 1_796_800_000_000
    today = 1_796_900_000_000
    write_export(
        raw,
        "g1(100).json",
        [
            make_message("m1", 1, day1, "历史消息1"),
            make_message("m2", 2, today + 1000, "今日消息1"),
        ],
        chat_name="群一",
        peer_uid=None,
        version="5.5.64",
    )
    write_export(
        raw,
        "g2(200).json",
        [make_message("m3", 1, day1 + 500, "群二历史消息")],
        chat_name="群二",
        peer_uid=None,
        version="5.5.64",
    )
    db_path = tmp_path / "trivae.sqlite3"
    with create_application(db_path) as app:
        app.import_directory(raw)
        # 插入一个空群验证 0 条会话不产生无效时间范围
        app.store.connection.execute(
            "INSERT INTO chat_sessions(session_id, platform, external_chat_id, name, chat_type) "
            "VALUES ('qq:300', 'qq', '300', '空群', 'group')"
        )
        app.store.connection.commit()

    # 1. O(1) 路径不得执行全会话 COUNT(*)（只允许带 timestamp >= 的今日计数）
    executed_sql: list[str] = []
    real_connect = sqlite3.connect

    def _traced_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)  # type: ignore[arg-type]
        conn.set_trace_callback(executed_sql.append)
        return conn

    with patch("trivae.interfaces.web.admin_ops.sqlite3.connect", side_effect=_traced_connect):
        stats = _read_per_session_canonical_stats(db_path, today)

    assert stats["qq:100"] == {
        "message_count": 2,
        "earliest_timestamp_ms": day1,
        "latest_timestamp_ms": today + 1000,
        "today_message_count": 1,
    }
    assert stats["qq:200"]["message_count"] == 1
    assert stats["qq:200"]["today_message_count"] == 0
    assert stats["qq:300"] == {
        "message_count": 0,
        "earliest_timestamp_ms": None,
        "latest_timestamp_ms": None,
        "today_message_count": 0,
    }
    full_session_counts = [
        sql for sql in executed_sql if "COUNT(*)" in sql.upper() and "TIMESTAMP >=" not in sql.upper()
    ]
    assert full_session_counts == [], f"expected O(1) session counts without full COUNT(*): {full_session_counts}"

    # 2. DELETE 与跨会话 UPDATE 后触发器保持 O(1) 分群计数精确同步
    with SQLiteCanonicalStore(db_path) as store:
        store.connection.execute("UPDATE messages SET session_id = 'qq:200' WHERE internal_message_id = 'qq:100:m1'")
        store.connection.execute("DELETE FROM message_sources WHERE internal_message_id = 'qq:100:m2'")
        store.connection.execute("DELETE FROM messages WHERE internal_message_id = 'qq:100:m2'")
        store.connection.commit()

    after_mut = _read_per_session_canonical_stats(db_path, today)
    assert after_mut["qq:100"]["message_count"] == 0
    assert after_mut["qq:100"]["latest_timestamp_ms"] is None
    assert after_mut["qq:200"]["message_count"] == 2

    # 3. 模拟旧版回滚触发器导致 session_message_counts_revision 失步：只读端回退实时 COUNT(*)，重新打开写端自愈
    con = sqlite3.connect(db_path)
    try:
        con.execute("UPDATE trivae_derived_meta SET value = '0' WHERE key = 'session_message_counts_revision'")
        con.execute("UPDATE session_message_counts SET message_count = 999 WHERE session_id = 'qq:200'")
        con.commit()
    finally:
        con.close()

    fallback_stats = _read_per_session_canonical_stats(db_path, today)
    assert fallback_stats["qq:200"]["message_count"] == 2

    with SQLiteCanonicalStore(db_path) as healed:
        row = healed.connection.execute(
            "SELECT message_count FROM session_message_counts WHERE session_id = 'qq:200'"
        ).fetchone()
        assert row is not None and int(row[0]) == 2

    # 4. 直接丢弃派生分群计数表但保留版本记录：重新打开写端必须识别表缺失并强制回填，随后新增同步 +1
    con2 = sqlite3.connect(db_path)
    try:
        con2.execute("DROP TABLE session_message_counts")
        con2.commit()
    finally:
        con2.close()

    with SQLiteCanonicalStore(db_path) as rebuilt:
        row_after_drop = rebuilt.connection.execute(
            "SELECT message_count FROM session_message_counts WHERE session_id = 'qq:200'"
        ).fetchone()
        assert row_after_drop is not None and int(row_after_drop[0]) == 2

    extra_raw = tmp_path / "extra_raw"
    extra_raw.mkdir()
    write_export(
        extra_raw,
        "g2_extra(200).json",
        [make_message("m4", 2, today + 2000, "丢表恢复后新增消息")],
        chat_name="群二",
        peer_uid=None,
        version="5.5.64",
    )
    with create_application(db_path) as app:
        app.import_directory(extra_raw)

    after_rebuilt_insert = _read_per_session_canonical_stats(db_path, today)
    assert after_rebuilt_insert["qq:200"]["message_count"] == 3
    assert after_rebuilt_insert["qq:200"]["today_message_count"] == 1
