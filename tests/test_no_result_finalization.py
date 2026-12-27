from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.test_ingestion import make_message, write_export
from trivae.capabilities.contracts import ExecutionScope, GetRecentMessagesInput
from trivae.capabilities.recent_messages import RecentMessagesCapability
from trivae.capabilities.tools import RecentMessagesTool
from trivae.data.ingestion.importer import SharedImporter
from trivae.data.storage.sqlite import SQLiteCanonicalStore
from trivae.data.storage.sqlite_read import SQLiteCanonicalReadRepository
from trivae.query.evidence import (
    AnswerArtifact,
    ToolResultRecord,
    ToolStructuredItem,
    build_tool_result_record,
    finalize_answer,
    finalize_answer_gracefully,
    has_verified_zero_result_evidence,
    scope_snapshot,
    tool_results_have_result_facts,
)
from trivae.retrieval.structured import StructuredRetrieval

SESSION = "qq:930"

HONEST_NO_RESULT = (
    '{"kind": "no_result",'
    ' "summary": "在解析的时间范围 1786671390000–1786844190001 内没有找到任何消息，'
    '覆盖状态为 complete，因此没有可引用的正面主题结论。",'
    ' "limitations": ["该时间窗内无消息，主题总结不适用。"]}'
)

BYPASS_NO_RESULT = '{"kind": "no_result", "summary": "最近大家在讨论 Agent 和 RAG。", "limitations": []}'


class NoResultFinalizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        directory = Path(self.temporary.name)
        self.database_path = directory / "no-result.sqlite3"
        base = 1_786_700_000_000
        messages = [make_message("r1", 1, base, "第一条", sender_uid="u_a")]
        export = write_export(
            directory,
            "NoResult Window(930).json",
            messages,
            chat_name="NoResult Window",
            peer_uid=None,
            version="5.5.64",
        )
        self.store = SQLiteCanonicalStore(self.database_path)
        SharedImporter(self.store).import_paths([export])
        self.repository = SQLiteCanonicalReadRepository(self.database_path)
        self.tool = RecentMessagesTool(RecentMessagesCapability(StructuredRetrieval(self.repository)))
        self.scope = ExecutionScope(allowed_session_ids=(SESSION,), start_timestamp=None, end_timestamp=None)

    def tearDown(self) -> None:
        self.repository.close()
        self.store.close()
        self.temporary.cleanup()

    def _record(self, *, empty_window: bool, tool_call_id: str) -> ToolResultRecord:
        if empty_window:
            request = GetRecentMessagesInput(start_timestamp=1_000_000, end_timestamp=1_000_500, limit=10)
        else:
            request = GetRecentMessagesInput(limit=5)
        envelope = self.tool.invoke(request, self.scope)
        return build_tool_result_record(
            run_id="run-x",
            tool_call_id=tool_call_id,
            tool_result_id=f"{tool_call_id}/result",
            tool_name="get_recent_messages",
            envelope=envelope,
            scope=self.scope,
        )

    def _record_with_envelope(self, *, status: str, data: object, tool_call_id: str) -> ToolResultRecord:
        from trivae.capabilities.contracts import ToolEnvelope, ToolError

        envelope = ToolEnvelope(
            status=status,  # type: ignore[arg-type]
            data=data,
            meta={"truncated": False},
            error=ToolError(code="RETRIEVAL_ERROR", message="injected failure") if status == "error" else None,
        )
        return build_tool_result_record(
            run_id="run-x",
            tool_call_id=tool_call_id,
            tool_result_id=f"{tool_call_id}/result",
            tool_name="lexical_search",
            envelope=envelope,
            scope=self.scope,
        )

    def test_markdown_and_explicit_outcomes_require_the_same_retrieval_proof(self) -> None:
        complete = self._record(empty_window=True, tool_call_id="tc-empty")
        partial = self._record_with_envelope(status="partial", data=None, tool_call_id="tc-partial")
        failed = self._record_with_envelope(status="error", data=None, tool_call_id="tc-failed")
        hit = self._record(empty_window=False, tool_call_id="tc-hit")
        summary = "没有检索到匹配消息。"
        for records, expected in (
            ((complete,), "no_result"),
            ((partial,), "insufficient_evidence"),
            ((complete, partial), "insufficient_evidence"),
            ((partial, failed), None),
            ((hit, partial), None),
        ):
            with self.subTest(records=[r.tool_call_id for r in records]):
                markdown = finalize_answer_gracefully(summary, run_id="run-x", tool_results=records, scope=self.scope)
                self.assertEqual(markdown.diagnostics.status == "valid", expected is not None)
                for kind in ("no_result", "insufficient_evidence"):
                    payload = json.dumps({"summary": summary, "kind": kind})
                    explicit = finalize_answer_gracefully(payload, run_id="run-x", tool_results=records, scope=self.scope)
                    if kind == expected:
                        self.assertEqual(explicit.artifact, markdown.artifact)
                        self.assertEqual(explicit.diagnostics.status, "valid")
                    else:
                        self.assertIsNone(explicit.artifact)
                        self.assertEqual(explicit.diagnostics.error_code, "INVALID_FINAL_OUTPUT")

    def test_unverified_or_incomplete_tool_results_reject_no_result(self) -> None:
        from types import SimpleNamespace

        from trivae.query.evidence import AnswerFinalizationError
        from trivae.retrieval.structured import Coverage

        error_record = self._record_with_envelope(status="error", data=None, tool_call_id="tc-err")
        partial_record = self._record_with_envelope(status="partial", data=None, tool_call_id="tc-part")
        incomplete_data = SimpleNamespace(
            partial=False,
            truncated=False,
            coverage=Coverage(status="none", basis="canonical_plus_semantic_index"),
        )
        incomplete_record = self._record_with_envelope(status="ok", data=incomplete_data, tool_call_id="tc-cov")
        self.assertIn("coverage:none", incomplete_record.limitations)
        empty_record = self._record(empty_window=True, tool_call_id="tc-ok1")
        schema_record = ToolResultRecord(
            run_id="run-x",
            tool_call_id="tc-schema",
            tool_result_id="tc-schema/result",
            tool_name="get_schema",
            status="ok",
            scope_snapshot=scope_snapshot(self.scope),
            query_scope_snapshot={},
            message_items=(),
            structured_items=(ToolStructuredItem("row", "tables[0]", {"name": "messages"}),),
            limitations=(),
        )
        self.assertFalse(tool_results_have_result_facts((schema_record,)))

        cases = (
            ("error", (error_record,)),
            ("partial", (partial_record,)),
            ("incomplete_coverage", (incomplete_record,)),
            ("mixed_empty_and_error", (empty_record, error_record)),
            ("no_tool_results", ()),
            ("schema_only", (schema_record,)),
        )
        for name, records in cases:
            with self.subTest(name=name):
                self.assertFalse(has_verified_zero_result_evidence(records))
                with self.assertRaises(AnswerFinalizationError):
                    finalize_answer(HONEST_NO_RESULT, run_id="run-x", tool_results=records, scope=self.scope)
                result = finalize_answer_gracefully(
                    HONEST_NO_RESULT, run_id="run-x", tool_results=records, scope=self.scope
                )
                self.assertIsNone(result.artifact)
                self.assertIsNotNone(result.error)
                assert result.error is not None
                self.assertEqual(result.error.code, "INVALID_FINAL_OUTPUT")

    def test_complete_empty_window_with_sql_statistics_is_accepted(self) -> None:
        recent = self._record(empty_window=True, tool_call_id="tc-recent")
        start = recent.query_scope_snapshot["start_timestamp"]
        end = recent.query_scope_snapshot["end_timestamp"]
        count = self._sql_record(
            "SELECT COUNT(*) AS n, COUNT(DISTINCT sender_user_id) AS senders "
            f"FROM messages WHERE timestamp >= {start} AND timestamp < {end}",
            {"n": 0, "senders": 0},
        )
        global_stats = self._sql_record(
            "SELECT MIN(timestamp) AS first_ts, MAX(timestamp) AS last_ts, COUNT(*) AS total FROM messages",
            {"first_ts": 1, "last_ts": 2, "total": 10},
            call_id="tc-global",
        )
        self.assertTrue(tool_results_have_result_facts((recent, count)))
        self.assertTrue(has_verified_zero_result_evidence((recent, count, global_stats)))
        artifact = finalize_answer(
            HONEST_NO_RESULT,
            run_id="run-x",
            tool_results=(recent, count, global_stats),
            scope=self.scope,
        )
        self.assertIsInstance(artifact, AnswerArtifact)

    def test_sql_statistics_cannot_replace_or_contradict_empty_retrieval(self) -> None:
        recent = self._record(empty_window=True, tool_call_id="tc-recent")
        start = recent.query_scope_snapshot["start_timestamp"]
        end = recent.query_scope_snapshot["end_timestamp"]
        zero = self._sql_record("SELECT COUNT(*) AS n FROM messages", {"n": 0})
        conflicting = self._sql_record(
            f"SELECT COUNT(*) AS n FROM messages WHERE timestamp >= {start} AND timestamp < {end}",
            {"n": 1},
        )
        message_row = self._sql_record(
            "SELECT content_text FROM messages", {"content_text": "真实消息"}
        )
        self.assertFalse(has_verified_zero_result_evidence((zero,)))
        self.assertFalse(has_verified_zero_result_evidence((recent, conflicting)))
        self.assertFalse(has_verified_zero_result_evidence((recent, message_row)))

    def test_numeric_columns_do_not_prove_a_global_aggregate(self) -> None:
        recent = self._record(empty_window=True, tool_call_id="tc-recent")
        for sql in (
            "SELECT COUNT(*) AS n FROM messages GROUP BY sender_user_id",
            "SELECT COUNT(*) AS n FROM messages UNION ALL SELECT timestamp FROM messages",
            "SELECT MIN(timestamp, 0) AS n FROM messages",
            "SELECT COUNT(*) OVER () AS n FROM messages",
            "SELECT COUNT(*) AS n FROM messages WHERE timestamp >= 1",
        ):
            with self.subTest(sql=sql):
                self.assertFalse(has_verified_zero_result_evidence((recent, self._sql_record(sql, {"n": 1}))))

    def _sql_record(
        self, sql: str, row: dict[str, object], *, call_id: str = "tc-sql"
    ) -> ToolResultRecord:
        return ToolResultRecord(
            run_id="run-x",
            tool_call_id=call_id,
            tool_result_id=f"{call_id}/result",
            tool_name="execute_sql",
            status="ok",
            scope_snapshot=scope_snapshot(self.scope),
            query_scope_snapshot={"query": {"sql": sql}},
            structured_items=(ToolStructuredItem("row", "rows[0]", row),),
        )

    def test_no_result_cannot_carry_claims(self) -> None:
        from trivae.query.evidence import AnswerFinalizationError

        record = self._record(empty_window=True, tool_call_id="tc-m")
        with_claims_array = '{"kind": "no_result", "claims": [], "summary": "s", "limitations": []}'
        with_positive_claim = (
            '{"kind": "no_result",'
            ' "claims": [{"text":"x","finding":"f","criterion":"c","sufficiency":"sufficient",'
            '"sources":[],"limitations":[]}],'
            ' "summary": "s"}'
        )
        for payload in (with_claims_array, with_positive_claim):
            with self.subTest(payload=payload[:40]):
                with self.assertRaises(AnswerFinalizationError) as raised:
                    finalize_answer(payload, run_id="run-x", tool_results=(record,), scope=self.scope)
                self.assertEqual(raised.exception.code, "INVALID_MODEL_CANDIDATE")
                self.assertEqual(raised.exception.path, "claims")
        for kind in ("no_result", "insufficient_evidence"):
            raw = json.dumps({"kind": kind, "claims": [{"text": "无证据断言"}]})
            result = finalize_answer_gracefully(raw, run_id="run-x", tool_results=(), scope=self.scope)
            self.assertIsNone(result.artifact)
            self.assertIsNotNone(result.error)


def test_next_model_input_receives_actual_finalizer_eligibility(tmp_path) -> None:
    import asyncio

    import pytest
    from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call

    from tests.test_tool_result_budget import _dynamic_settings
    from trivae.capabilities import CapabilityRegistry
    from trivae.capabilities.execute_sql import ExecuteSQLCapability
    from trivae.capabilities.tools import ExecuteSQLTool, RecentMessagesTool
    from trivae.query.evidence import AnswerFinalizationError
    from trivae.query.runtime.contracts import AgentRunRequest
    from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter

    cases = (
        (None, True, True),
        ("SELECT COUNT(*) AS n, timestamp FROM messages", True, False),
        ("SELECT /* global */ COUNT(*) AS n FROM messages; -- total", True, True),
        ("SELECT MIN(timestamp), MAX(timestamp), COUNT(*) FROM messages LIMIT 1", True, True),
        ("SELECT MIN(timestamp), MAX(timestamp), COUNT(*) FROM messages WHERE timestamp < 1000", True, True),
        ("SELECT COUNT(*) AS n FROM messages WHERE timestamp < 1000", True, True),
        ("SELECT COUNT(1) AS n FROM messages WHERE timestamp < 1000", True, True),
        ("SELECT date(timestamp / 1000, 'unixepoch') AS day, COUNT(*) AS n FROM messages GROUP BY day", True, False),
        ("SELECT COUNT(*) AS n FROM messages WHERE timestamp < 1000", False, False),
    )
    database = tmp_path / "messages.sqlite3"
    export = write_export(
        tmp_path,
        "messages(930).json",
        [make_message("m1", 1, 1_786_700_000_000, "已有消息")],
        chat_name="格式契约测试",
        peer_uid=None,
        version="5.5.64",
    )
    store = SQLiteCanonicalStore(database)
    SharedImporter(store).import_paths([export])
    store.close()
    repository = SQLiteCanonicalReadRepository(database)
    try:
        registry = CapabilityRegistry()
        registry.register(ExecuteSQLTool(ExecuteSQLCapability(repository)))
        registry.register(RecentMessagesTool(RecentMessagesCapability(StructuredRetrieval(repository))))
        final = '{"kind":"no_result","summary":"目标时间窗内没有消息。","limitations":[]}'
        for sql, read_empty, allowed in cases:
            steps = []
            if sql is not None:
                steps.append(ModelStep(output=[function_call("execute_sql", {"sql": sql}, call_id="sql")]))
            if read_empty:
                steps.append(
                    ModelStep(
                        output=[
                            function_call(
                                "get_recent_messages",
                                {"start_timestamp": 1_000_000, "end_timestamp": 1_000_500, "limit": 10},
                                call_id="recent",
                            )
                        ]
                    )
                )
            steps.append(ModelStep(output=[assistant_message(final)]))
            model = ScriptedModel(steps)
            runtime = OpenAIAgentsRuntimeAdapter(registry, model=model, settings=_dynamic_settings())
            request = AgentRunRequest(
                "检查目标时间窗是否为空",
                ExecutionScope(),
                available_capabilities=("execute_sql", "get_recent_messages"),
            )
            result = asyncio.run(runtime.run(request))
            assert result.termination == "completed"
            assert all(call.error_code is None for call in result.tool_calls)
            assert has_verified_zero_result_evidence(result.tool_results) is allowed
            expected = "allowed" if allowed else "unavailable"
            assert f"Host-verified no_result eligibility: {expected}." in model.calls[-1].input[-1]["content"]
            if allowed:
                assert finalize_answer(
                    result.final_answer,
                    run_id=result.run_id,
                    tool_results=result.tool_results,
                    scope=request.scope,
                ).answer_text
            else:
                with pytest.raises(AnswerFinalizationError, match="verified complete-and-empty"):
                    finalize_answer(
                        result.final_answer,
                        run_id=result.run_id,
                        tool_results=result.tool_results,
                        scope=request.scope,
                    )
    finally:
        repository.close()


def test_partial_empty_retrieval_has_a_valid_insufficient_evidence_outcome(tmp_path):
    from contextlib import closing
    from dataclasses import replace

    from tests.test_forward_retrieval import make_forward_message
    from trivae.capabilities import SearchMessagesInput
    from trivae.capabilities.search_messages import SearchMessagesCapability
    from trivae.capabilities.tools import LexicalSearchTool
    from trivae.data.storage.sqlite_lexical import SQLiteLexicalIndex
    from trivae.retrieval.lexical import LexicalRetrieval

    source = write_export(tmp_path, "partial(100).json", [make_forward_message("outer", 10_000, []),
                          make_message("normal", 1, 11_000, "已知的正常讨论")],
                          chat_name="测试群", peer_uid="100", version="0.1.0")
    database = tmp_path / "messages.sqlite3"
    scope = ExecutionScope(max_results=50)
    with SQLiteCanonicalStore(database) as store, closing(SQLiteCanonicalReadRepository(database)) as reader:
        SharedImporter(store).import_paths([source])
        with closing(SQLiteLexicalIndex(database)) as index:
            index.rebuild()
        envelope = LexicalSearchTool(SearchMessagesCapability(LexicalRetrieval(reader))).invoke(
            SearchMessagesInput(keyword="量子香蕉数据库", limit=50, context_before=0, context_after=0), scope,
        )
        assert envelope.data.total_hits == 0 and envelope.data.coverage.status == "partial"
        record = build_tool_result_record(run_id="partial-empty", tool_call_id="partial-empty/tool-call/1",
                                          tool_result_id="partial-empty/tool-call/1/result", tool_name="lexical_search",
                                          envelope=envelope, scope=scope)
        output = json.dumps({"kind": "insufficient_evidence", "summary": "可恢复文本中未命中；转发正文缺失，无法确定完整范围。",
                             "limitations": []}, ensure_ascii=False)
        result = finalize_answer_gracefully(output, run_id=record.run_id, tool_results=(record,), scope=scope)
        assert result.diagnostics.status == "valid"
        assert result.artifact.content_blocks[0].block_id == "insufficient-evidence"
        assert "coverage:partial" in result.artifact.limitations
        assert "unexpanded_forward_content" in result.artifact.limitations
        assert result.artifact.evidence_items == ()
        wrong = json.dumps({"kind": "no_result", "summary": "范围内没有任何消息", "limitations": []})
        assert finalize_answer_gracefully(wrong, run_id=record.run_id, tool_results=(record,), scope=scope).diagnostics.status == "failed"
        positive = LexicalSearchTool(SearchMessagesCapability(LexicalRetrieval(reader))).invoke(
            SearchMessagesInput(keyword="正常", limit=50), scope,
        )
        positive_record = build_tool_result_record(run_id=record.run_id, tool_call_id="partial-empty/tool-call/2",
                                                   tool_result_id="partial-empty/tool-call/2/result",
                                                   tool_name="lexical_search", envelope=positive, scope=scope)
        error_record = replace(record, status="error", limitations=("tool_error:EXECUTION_ERROR",))
        for history in ((positive_record,), (error_record,), ()):
            assert finalize_answer_gracefully(output, run_id=record.run_id, tool_results=history,
                                              scope=scope).diagnostics.status == "failed"


def test_sdk_incomplete_empty_outcome_is_saved_without_degradation(tmp_path):
    import asyncio
    from contextlib import closing

    from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call

    from tests.test_forward_retrieval import make_forward_message
    from tests.test_tool_result_budget import _dynamic_settings
    from trivae.bootstrap.application import create_application
    from trivae.data.storage.sqlite_lexical import SQLiteLexicalIndex
    from trivae.query.contracts import QueryRequest
    from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter

    raw = tmp_path / "raw"
    raw.mkdir()
    write_export(raw, "partial(100).json", [make_forward_message("outer", 10_000, [])],
                 chat_name="测试群", peer_uid="100", version="0.1.0")
    final = json.dumps({"kind": "insufficient_evidence", "summary": "可恢复文本未命中，但转发缺失，不能判断全范围。",
                        "limitations": []}, ensure_ascii=False)
    model = ScriptedModel([
        ModelStep(output=[function_call("lexical_search", {"keyword": "量子香蕉数据库", "limit": 50,
                                                           "context_before": 0, "context_after": 0}, call_id="search")]),
        ModelStep(output=[assistant_message(final)]),
    ])
    runtime = OpenAIAgentsRuntimeAdapter(model=model, settings=_dynamic_settings())
    with create_application(tmp_path / "messages.sqlite3", agent_runtime=runtime) as application:
        runtime.capability_registry = application.capability_registry
        application.import_directory(raw)
        with closing(SQLiteLexicalIndex(tmp_path / "messages.sqlite3")) as index:
            index.rebuild()
        result = asyncio.run(application.query(QueryRequest("查找这个不存在词", ExecutionScope())))
        assert result.is_successful and result.finalization_status == "valid"
        assert "Host-verified insufficient_evidence eligibility: allowed." in model.calls[-1].input[-1]["content"]
        saved = application.read_conversation(result.conversation_id).messages[-1].answer_artifact
        assert saved == result.answer_artifact
        assert saved.content_blocks[0].block_id == "insufficient-evidence"


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
