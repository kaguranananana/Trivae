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
from trivae.capabilities.contracts import ExecutionScope
from trivae.observability.contracts import NormalizedQueryEvent
from trivae.query.contracts import QueryRequest
from trivae.query.runtime.runtime_projection import _project_usage_mapping
from trivae.query.streaming import QueryStreamAdapter
from trivae.retrieval.structured import MessageQuery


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
                plan = " ".join(
                    str(row["detail"])
                    for row in repo._connection.execute(
                        "EXPLAIN QUERY PLAN SELECT MAX(timestamp) FROM messages"
                    ).fetchall()
                )
                self.assertIn("idx_messages_time", plan)
                fwd_plan = " ".join(
                    str(row["detail"])
                    for row in repo._connection.execute(
                        """EXPLAIN QUERY PLAN SELECT internal_message_id FROM messages
                           WHERE instr(content_json, '"type":"forward"') > 0"""
                    ).fetchall()
                )
                self.assertIn("idx_messages_forward_roots", fwd_plan)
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
                repo = app.read_repository
                assert isinstance(repo, SQLiteCanonicalReadRepository)
                for _ in range(6):
                    with ThreadPoolExecutor(max_workers=2) as ex:
                        ex.submit(repo.count_messages, MessageQuery()).result()
                self.assertLessEqual(len(repo._pool._entries), 1)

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
                con.execute("UPDATE chat_sessions SET name = '回滚后改名' WHERE session_id = ?", (row["session_id"],))
                con.commit()
            finally:
                con.close()

            ro = SQLiteCanonicalReadRepository(db_path)
            try:
                self.assertEqual(ro.count_messages(MessageQuery()), 2)
            finally:
                ro.close()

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
                from trivae.bootstrap.query_lifecycle import _emit_unsuccessful_terminal

                _emit_unsuccessful_terminal(trace, result)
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
        app.store.connection.execute(
            "INSERT INTO chat_sessions(session_id, platform, external_chat_id, name, chat_type) "
            "VALUES ('qq:300', 'qq', '300', '空群', 'group')"
        )
        app.store.connection.commit()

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

    with SQLiteCanonicalStore(db_path) as store:
        store.connection.execute("UPDATE messages SET session_id = 'qq:200' WHERE internal_message_id = 'qq:100:m1'")
        store.connection.execute("DELETE FROM message_sources WHERE internal_message_id = 'qq:100:m2'")
        store.connection.execute("DELETE FROM messages WHERE internal_message_id = 'qq:100:m2'")
        store.connection.commit()

    after_mut = _read_per_session_canonical_stats(db_path, today)
    assert after_mut["qq:100"]["message_count"] == 0
    assert after_mut["qq:100"]["latest_timestamp_ms"] is None
    assert after_mut["qq:200"]["message_count"] == 2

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
