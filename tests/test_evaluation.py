"""M7 Evaluation contract、生产链路复用与独立 Store 回归。"""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from trivae.bootstrap.application import create_application
from trivae.capabilities.contracts import ExecutionScope
from trivae.evaluation import (
    CaseProvenance,
    ControlledVariant,
    DatasetSnapshot,
    EvaluationCaseBundle,
    EvaluationContractError,
    EvaluationReview,
    EvaluationRunner,
    ReferenceEvidence,
    ReferenceFinding,
    ReferenceProvenance,
    SQLiteEvaluationStore,
    create_failure_diagnosis,
    create_paired_comparison,
    run_deterministic_checks,
    scope_identity,
)
from trivae.evaluation.checks import (
    operational_measurements,
    query_result_snapshot,
)
from trivae.observability.contracts import TraceMetrics, TraceProjection, TraceTimelineItem
from trivae.query.contracts import ExecutionOverride, QueryRequest, QueryResult
from trivae.query.evidence import (
    AnswerArtifact,
    AnswerContentBlock,
    FinalizationDiagnostics,
    FinalizationErrorInfo,
    ToolResultRecord,
)
from trivae.query.planner import Plan, PlannerResult, PlanStep
from trivae.query.router import RouteDecision
from trivae.query.runtime.contracts import RuntimeResult, RuntimeToolCall


def _snapshot(snapshot_id: str = "snapshot:test") -> DatasetSnapshot:
    """构造不含聊天正文的确定性测试 Snapshot。"""

    return DatasetSnapshot(
        snapshot_id=snapshot_id,
        canonical_database_identity="sqlite-canonical:test",
        schema_version="canonical-m1-v1",
        source_identity="source:test",
        message_count=3,
        relevant_time_range=(100, 300),
        deterministic_fingerprint="manifest:test",
        created_at="2026-08-23T00:00:00+00:00",
        manifest={"message_count": 3},
    )


def _case(snapshot: DatasetSnapshot | None = None, case_id: str = "case-test") -> EvaluationCaseBundle:
    """建立带多态 Reference Finding 的最小 Case Bundle。"""

    effective_snapshot = snapshot or _snapshot()
    scope = ExecutionScope(allowed_session_ids=("session:test",), max_results=5)
    provenance = ReferenceProvenance(
        source="human:test",
        created_at="2026-08-23T00:00:00+00:00",
        method="manual enumeration",
        snapshot_id=effective_snapshot.snapshot_id,
        scope_identity=scope_identity(scope),
    )
    evidence = ReferenceEvidence(
        evidence_id="evidence-1",
        relation="supports",
        source_type="message",
        locator={"message_id": "message:test"},
        why_relevant="该消息直接支持 finding criterion。",
        provenance=provenance,
    )
    finding = ReferenceFinding(
        finding_id="finding-1",
        criterion="关键词是否在指定 session 出现",
        expected_semantics="应报告出现与否，并保留来源关系。",
        reference_evidence=(evidence,),
        annotation_completeness="partial",
        provenance=provenance,
        known_limitations=("只标记已知代表性消息。",),
        critical=True,
    )
    return EvaluationCaseBundle(
        case_id=case_id,
        version=1,
        suite_tags=("core", "simple_keyword_retrieval"),
        dataset_snapshot=effective_snapshot,
        data_access_scope=scope,
        query="查找关键词并说明证据。",
        reference_findings=(finding,),
        uncertainty_constraints=("证据不完整时必须明确说明。",),
        negative_constraints=("不得引用 scope 外消息。",),
        critical_requirements=("保留 citation provenance。",),
        provenance=CaseProvenance("test", "fixture", "2026-08-23T00:00:00+00:00"),
    )


def _variant(route: str | None = None, variant_id: str = "variant-test") -> ControlledVariant:
    """构造不含 secret 的 Variant；forced route 只作为实验条件。"""

    return ControlledVariant(
        variant_id=variant_id,
        code_version="commit:test",
        provider="test-provider",
        model="test-model",
        role="forced_standard" if route == "standard_execution" else "candidate",
        prompt_identity="prompt:test-v1",
        router_configuration={"implementation": "rule-router"},
        planner_configuration={"implementation": "soft-planner"},
        runtime_configuration={"trace_profile": "normal"},
        retrieval_configuration={"strategy": "lexical"},
        index_identity="index:test",
        evidence_citation_version="m5:test",
        budget={"max_turns": 4},
        execution_override=ExecutionOverride(route),
    )


def _trace(trace_id: str = "trace:test", status: str = "failed") -> TraceProjection:
    """构造最小 Trace projection，明确 terminal 与 QueryResult 对齐。"""

    return TraceProjection(
        trace_id=trace_id,
        request_id="request:test",
        profile="normal",
        started_at="2026-08-23T00:00:00+00:00",
        terminal_at="2026-08-23T00:00:01+00:00",
        terminal_status=status,
        completeness="complete",
        timeline=(),
        failures=(),
        metrics=TraceMetrics(1.0, {}, (), (), {}, 0, 0),
    )


class _FailedExecutor:
    """只返回显式失败，验证 Runner 不会把 Query failure 包装成成功。"""

    def __init__(self) -> None:
        self.requests = []

    async def __call__(self, request):
        self.requests.append(request)
        return QueryResult(
            runtime_result=RuntimeResult(
                final_answer=None,
                provider="test-provider",
                model="test-model",
                termination="failed",
                tool_calls=(),
            ),
            route_decision=RouteDecision(
                route="standard_execution",
                confidence=1.0,
                source="evaluation_override",
                reason="forced test route",
            ),
            trace_id="trace:test",
        )


class _RecordingRuntime:
    """Application 集成测试使用的生产 Runtime 替身。"""

    def __init__(self) -> None:
        self.requests = []

    async def run(self, request):
        self.requests.append(request)
        return RuntimeResult(
            final_answer=None,
            provider="test-provider",
            model="test-model",
            termination="failed",
            tool_calls=(),
        )


class _RejectingRouter:
    """forced route 测试中若 Router 被调用就显式失败。"""

    def __init__(self) -> None:
        self.calls = 0

    async def route(self, context):
        self.calls += 1
        raise AssertionError("forced Evaluation route must bypass Router")


class EvaluationContractTests(unittest.TestCase):
    """验证 Case、Snapshot、Variant 和 Suite 的稳定身份。"""

    def test_case_round_trip_and_version_identity(self) -> None:
        case = _case()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "case.json"
            case.to_json(path)
            restored = EvaluationCaseBundle.from_json(path)
        self.assertEqual(restored, case)
        self.assertEqual(restored.identity, "case-test@v1")
        self.assertEqual(restored.reference_findings[0].annotation_completeness, "partial")

    def test_invalid_case_version_completeness_and_reference_are_rejected(self) -> None:
        bad_version = _case().to_dict()
        bad_version["schema_version"] = 2
        with self.assertRaisesRegex(EvaluationContractError, "schema_version"):
            EvaluationCaseBundle.from_dict(bad_version)

        bad_completeness = _case().to_dict()
        finding = bad_completeness["reference_findings"][0]
        assert isinstance(finding, dict)
        finding["annotation_completeness"] = "guessed"
        with self.assertRaisesRegex(EvaluationContractError, "annotation_completeness"):
            EvaluationCaseBundle.from_dict(bad_completeness)

        bad_locator = _case().to_dict()
        locator_finding = bad_locator["reference_findings"][0]
        assert isinstance(locator_finding, dict)
        evidence = locator_finding["reference_evidence"][0]
        assert isinstance(evidence, dict)
        evidence["locator"] = {}
        with self.assertRaisesRegex(EvaluationContractError, "locator"):
            EvaluationCaseBundle.from_dict(bad_locator)

        mismatched = _case().to_dict()
        mismatched_finding = mismatched["reference_findings"][0]
        assert isinstance(mismatched_finding, dict)
        mismatched_provenance = mismatched_finding["provenance"]
        assert isinstance(mismatched_provenance, dict)
        mismatched_provenance["snapshot_id"] = "snapshot:other"
        with self.assertRaisesRegex(EvaluationContractError, "(?i)snapshot"):
            EvaluationCaseBundle.from_dict(mismatched)

    def test_snapshot_identity_is_stable_and_changes_with_dataset(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first_path = Path(directory) / "first.sqlite3"
            second_path = Path(directory) / "second.sqlite3"
            for path in (first_path, second_path):
                connection = sqlite3.connect(path)
                connection.executescript(
                    """
                    CREATE TABLE sources(source_id TEXT PRIMARY KEY, file_name TEXT, adapter TEXT, format_version TEXT,
                        platform TEXT, external_chat_id TEXT, chat_name TEXT, created_at TEXT);
                    CREATE TABLE messages(message_id TEXT PRIMARY KEY, timestamp INTEGER);
                    CREATE TABLE import_batches(batch_id TEXT PRIMARY KEY);
                    """
                )
                connection.commit()
                connection.close()
            first = DatasetSnapshot.from_database(first_path)
            again = DatasetSnapshot.from_database(first_path)
            self.assertEqual(first.snapshot_id, again.snapshot_id)
            self.assertNotIn("content", first.manifest)
            self.assertNotIn("normalized_content", first.manifest)
            connection = sqlite3.connect(second_path)
            connection.execute(
                "INSERT INTO sources VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("source-1", "fixture.json", "test", "1", "qq", "chat", "fixture", "now"),
            )
            connection.commit()
            connection.close()
            second = DatasetSnapshot.from_database(second_path)
        self.assertNotEqual(first.snapshot_id, second.snapshot_id)
        for status in ("invalid", "restricted", "unavailable"):
            marked = replace(first, status=status)
            self.assertEqual(marked.status, status)

    def test_variant_fingerprint_is_stable_and_secret_is_rejected(self) -> None:
        first = _variant()
        second = _variant()
        self.assertEqual(first.fingerprint, second.fingerprint)
        with self.assertRaises(EvaluationContractError):
            ControlledVariant(
                variant_id="bad",
                code_version="commit:test",
                provider="test",
                model="model",
                extra_configuration={"api_key": "secret"},
            )

    def test_agent_tool_behavior_is_recorded_as_observation_not_quality_judgement(self) -> None:
        """Evaluation 保存 visible/selected sequence，preferred tool 仍留给诊断与 Review。"""

        result = QueryResult(
            runtime_result=RuntimeResult(
                final_answer=None,
                provider="test-provider",
                model="test-model",
                termination="failed",
                tool_calls=(
                    RuntimeToolCall("find_members", "ok", round=1),
                    RuntimeToolCall("lexical_search", "ok", round=2),
                    RuntimeToolCall("semantic_search", "error", error_code="CAPABILITY_UNAVAILABLE", round=3),
                    RuntimeToolCall("get_message_context", "ok", round=4),
                ),
                tool_rounds=4,
            ),
            route_decision=RouteDecision("standard_execution", 1.0, "rule", "test"),
        )

        snapshot = query_result_snapshot(result)
        measurements = operational_measurements(result, None)

        self.assertEqual(
            snapshot["runtime"]["tool_behavior"],
            {
                "first_selected_tool": "find_members",
                "tool_sequence": ["find_members", "lexical_search", "semantic_search", "get_message_context"],
                "retrieval_tool_sequence": ["lexical_search", "semantic_search"],
                "context_tool_sequence": ["get_message_context"],
                "member_tool_sequence": ["find_members"],
                "schema_tool_sequence": [],
                "sql_tool_sequence": [],
                "tool_call_count": 4,
                "tool_rounds": 4,
                "tool_errors": [
                    {
                        "name": "semantic_search",
                        "status": "error",
                        "error_code": "CAPABILITY_UNAVAILABLE",
                    }
                ],
            },
        )
        self.assertEqual(measurements["agent_tool_behavior"]["tool_rounds"], 4)
        self.assertNotIn("human_verified", measurements["agent_tool_behavior"])

    def test_structured_sql_measurements_record_schema_rows_truncation_and_scope(self) -> None:
        """Evaluation 从公开 Trace 摘要保存 Stage C SQL 行为，而不保存 SQL 正文。"""

        trace = replace(
            _trace(status="completed"),
            timeline=(
                TraceTimelineItem(
                    sequence=1,
                    stage="retrieval",
                    operation="schema.inspect.completed",
                    phase="completed",
                    operation_id="schema",
                    parent_operation_id="tool:schema",
                    outcome="ok",
                    duration_ms=1.0,
                    limitations=(),
                    payload={"returned_tables": 4},
                ),
                TraceTimelineItem(
                    sequence=2,
                    stage="retrieval",
                    operation="sql.execute.completed",
                    phase="completed",
                    operation_id="sql",
                    parent_operation_id="tool:sql",
                    outcome="ok",
                    duration_ms=2.0,
                    limitations=(),
                    payload={
                        "returned_rows": 2,
                        "truncated": True,
                        "scope_enforcement": "scope_filtered_temp_tables_and_sqlite_authorizer",
                    },
                ),
            ),
        )

        structured = operational_measurements(None, trace)["structured_sql"]

        self.assertEqual(
            structured,
            {
                "schema_calls": 1,
                "schema_returned_tables": (4,),
                "sql_calls": 1,
                "sql_returned_rows": (2,),
                "sql_truncated": (True,),
                "sql_scope_enforcement": ("scope_filtered_temp_tables_and_sqlite_authorizer",),
                "sql_errors": (),
            },
        )


class EvaluationRunnerTests(unittest.TestCase):
    """验证 Runner 只调用生产 callable、保存单次 Run 并保留失败。"""

    def test_case_as_of_reaches_router_and_runtime_without_changing_query(self) -> None:
        from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter

        executor = _FailedExecutor()
        case = replace(_case(), time_context={"as_of": "2026-10-28T12:00:00+08:00"})
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteEvaluationStore(Path(directory) / "evaluation.sqlite3")
            runner = EvaluationRunner(query_executor=executor, trace_reader=lambda tid: _trace(tid),
                                      store=store, snapshot_resolver=lambda: _snapshot())
            run = asyncio.run(runner.run_case(case, _variant()))[0]
            request = executor.requests[0]
            self.assertEqual(request.query, case.query)
            self.assertEqual(request.to_context().data_snapshot["time_context"], case.time_context)
            self.assertIn("2026-10-28T12:00:00+08:00", request.to_context().prior_context[0].content)
            items = OpenAIAgentsRuntimeAdapter._build_input(request.to_runtime_request())
            self.assertIn("2026-10-28T12:00:00+08:00", items[0]["content"])
            self.assertEqual(items[-1]["content"], case.query)
            self.assertEqual(run.query_request["prior_context"][0]["content"], items[0]["content"])
            naive_case = replace(_case(), time_context={"as_of": "2026-10-28"})
            with self.assertRaisesRegex(EvaluationContractError, "timezone"):
                asyncio.run(runner.run_case(naive_case, _variant()))
            store.close()

    def test_runner_repetitions_and_store_reopen(self) -> None:
        executor = _FailedExecutor()
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "evaluation.sqlite3"
            store = SQLiteEvaluationStore(database_path)
            runner = EvaluationRunner(
                query_executor=executor,
                trace_reader=lambda trace_id: _trace(trace_id),
                store=store,
                snapshot_resolver=lambda: _snapshot(),
            )
            runs = asyncio.run(runner.run_case(_case(), _variant("standard_execution"), repetitions=2))
            self.assertEqual(len(runs), 2)
            self.assertEqual(len(executor.requests), 2)
            self.assertEqual(executor.requests[0].execution_override.forced_route, "standard_execution")
            self.assertTrue(all(run.terminal_status == "failed" for run in runs))
            first_id = runs[0].run_id
            store.close()
            reopened = SQLiteEvaluationStore(database_path)
            restored = reopened.get_run(first_id)
            reopened.close()
        self.assertEqual(restored.run_id, first_id)
        self.assertEqual(restored.trace_id, "trace:test")

    def test_runner_exception_is_persisted_and_re_raised(self) -> None:
        async def raise_query(request):
            error = RuntimeError("provider failure")
            setattr(error, "trace_id", "trace:exception")
            raise error

        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteEvaluationStore(Path(directory) / "evaluation.sqlite3")
            runner = EvaluationRunner(
                query_executor=raise_query,
                trace_reader=lambda trace_id: _trace(trace_id),
                store=store,
                snapshot_resolver=lambda: _snapshot(),
            )
            with self.assertRaises(RuntimeError):
                asyncio.run(runner.run_case(_case(), _variant(), repetitions=1))
            persisted = store.list_runs()
            store.close()
        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0].terminal_status, "exception")
        self.assertEqual(persisted[0].exception_type, "RuntimeError")
        self.assertEqual(persisted[0].trace_id, "trace:exception")

    def test_store_persists_result_review_and_diagnosis_across_reopen(self) -> None:
        executor = _FailedExecutor()
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "evaluation.sqlite3"
            store = SQLiteEvaluationStore(database_path)
            runner = EvaluationRunner(
                query_executor=executor,
                trace_reader=lambda trace_id: _trace(trace_id),
                store=store,
                snapshot_resolver=lambda: _snapshot(),
            )
            run = asyncio.run(runner.run_case(_case(), _variant()))[0]
            review = EvaluationReview(
                review_id="review:test",
                run_id=run.run_id,
                reviewer_type="human",
                rubric_version="m7-v1",
                quality_axes={"task_finding_correctness": {"label": "needs_review", "confidence": 0.5}},
                confidence=0.5,
                notes="人工 Review contract smoke。",
                disagreement=None,
                needs_adjudication=False,
                created_at="2026-08-23T00:00:00+00:00",
            )
            store.save_review(review)
            diagnosis = create_failure_diagnosis(
                run_id=run.run_id,
                primary_cause="runtime",
                contributing_factors=("scripted failure",),
                evidence_references=("check:query_terminal_state",),
                trace_event_references=("trace:test",),
                confidence=0.9,
                status="confirmed",
            )
            store.save_diagnosis(diagnosis)
            result = store.get_result(f"result:{run.run_id}")
            store.close()
            reopened = SQLiteEvaluationStore(database_path)
            restored_review = reopened.get_review(review.review_id)
            restored_diagnosis = reopened.get_diagnosis(diagnosis.diagnosis_id)
            reopened.close()
        self.assertEqual(result.run_id, run.run_id)
        self.assertEqual(restored_review.reviewer_type, "human")
        self.assertEqual(restored_diagnosis.status, "confirmed")

    def test_limitation_check_maps_trace_payload_facts_without_mutating_trace(self) -> None:
        case = _case()
        request = QueryRequest(case.query, case.data_access_scope)
        tool_record = ToolResultRecord(
            run_id="run:limitation",
            tool_call_id="run:limitation/tool/1",
            tool_result_id="run:limitation/tool/1/result",
            tool_name="search_messages",
            status="partial",
            scope_snapshot={"max_results": 1},
            query_scope_snapshot={},
            limitations=("tool_result_partial", "retrieval_partial", "retrieval_truncated"),
        )
        result = QueryResult(
            runtime_result=RuntimeResult(
                final_answer=None,
                provider="test-provider",
                model="test-model",
                termination="failed",
                tool_calls=(),
                tool_results=(tool_record,),
            ),
            route_decision=RouteDecision("standard_execution", 1.0, "rule", "test"),
        )
        trace = TraceProjection(
            trace_id="trace:limitation",
            request_id="request:limitation",
            profile="normal",
            started_at="2026-08-23T00:00:00+00:00",
            terminal_at="2026-08-23T00:00:01+00:00",
            terminal_status="failed",
            completeness="complete",
            timeline=(
                TraceTimelineItem(
                    sequence=1,
                    stage="retrieval",
                    operation="retrieval.search.completed",
                    phase="completed",
                    operation_id="retrieval",
                    parent_operation_id=None,
                    outcome="partial",
                    duration_ms=1.0,
                    limitations=(),
                    payload={"partial": True, "truncated": True},
                ),
            ),
            failures=(),
            metrics=TraceMetrics(1.0, {}, (), (), {}, 0, 1),
        )
        checks = run_deterministic_checks(
            case=case,
            snapshot=case.dataset_snapshot,
            variant=_variant(),
            request=request,
            result=result,
            trace=trace,
        )
        limitation_check = next(check for check in checks if check.name == "limitation_preservation")
        self.assertEqual(limitation_check.status, "passed")

    def test_invalid_citation_is_a_hard_deterministic_failure(self) -> None:
        case = _case()
        result = QueryResult(
            runtime_result=RuntimeResult(
                final_answer='{"answer":"candidate"}',
                provider="test-provider",
                model="test-model",
                termination="completed",
                tool_calls=(),
            ),
            route_decision=RouteDecision("standard_execution", 1.0, "rule", "test"),
            finalization_error=FinalizationErrorInfo("UNRESOLVED_MESSAGE_SOURCE", "invalid source"),
        )
        checks = run_deterministic_checks(
            case=case,
            snapshot=case.dataset_snapshot,
            variant=_variant(),
            request=QueryRequest(case.query, case.data_access_scope),
            result=result,
            trace=_trace("trace:invalid-citation", "failed"),
        )
        citation_check = next(check for check in checks if check.name == "citation_provenance")
        self.assertEqual(citation_check.status, "failed")
        self.assertEqual(citation_check.severity, "hard")

    def test_degraded_artifact_is_deliverable_but_not_grounded_pass(self) -> None:
        """Evaluation 区分可交付性与 citation grounded quality，不把 degraded 当作通过。"""

        case = _case()
        result = QueryResult(
            runtime_result=RuntimeResult(
                final_answer="可读答案",
                provider="test-provider",
                model="test-model",
                termination="completed",
                tool_calls=(),
            ),
            route_decision=RouteDecision("standard_execution", 1.0, "rule", "test"),
            answer_artifact=AnswerArtifact((AnswerContentBlock("answer", "可读答案"),)),
            finalization_status="degraded",
            finalization_diagnostics=FinalizationDiagnostics(
                status="degraded",
                user_answer_preserved=True,
                error_code="INVALID_MODEL_CANDIDATE",
                error_path="limitations",
                degradation_codes=("limitations_normalized",),
                normalization_count=1,
            ),
            trace_id="trace:degraded",
        )

        checks = run_deterministic_checks(
            case=case,
            snapshot=case.dataset_snapshot,
            variant=_variant(),
            request=QueryRequest(case.query, case.data_access_scope, request_id="request:degraded"),
            result=result,
            trace=_trace("trace:degraded", "completed"),
        )
        finalization_check = next(check for check in checks if check.name == "finalization_state")
        citation_check = next(check for check in checks if check.name == "citation_provenance")
        self.assertEqual(finalization_check.status, "degraded")
        self.assertEqual(citation_check.status, "degraded")
        self.assertEqual(citation_check.severity, "diagnostic")
        measurements = operational_measurements(result, None)
        self.assertEqual(measurements["finalization_status"], "degraded")
        self.assertEqual(measurements["normalization_count"], 1)


class ApplicationEvaluationTests(unittest.TestCase):
    """验证 Evaluation facade 进入生产 QueryOrchestrator，而非第二套 Runtime。"""

    def test_forced_routes_bypass_router_and_keep_evaluation_tables_isolated(self) -> None:
        class RecordingPlanner:
            def __init__(self) -> None:
                self.calls = 0

            async def plan(self, context):
                self.calls += 1
                return PlannerResult(
                    Plan(1, "test", "evidence", (PlanStep("inspect"),), ("answer",)),
                )

        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "canonical.sqlite3"
            runtime = _RecordingRuntime()
            router = _RejectingRouter()
            planner = RecordingPlanner()
            with create_application(
                database_path,
                agent_runtime=runtime,
                router=router,
                planner=planner,
                evaluation_database_path=Path(directory) / "evaluation.sqlite3",
            ) as application:
                snapshot = DatasetSnapshot.from_database(database_path)
                case = _case(snapshot)
                standard_runs = asyncio.run(application.evaluate_case(case, _variant("standard_execution")))
                self.assertEqual(planner.calls, 0)
                standard_trace = application.read_trace(standard_runs[0].trace_id or "")
                planned_runs = asyncio.run(application.evaluate_case(case, _variant("planned_execution")))
                self.assertEqual(planner.calls, 1)
            self.assertEqual(router.calls, 0)
            self.assertEqual(len(runtime.requests), 2)
            self.assertEqual(runtime.requests[0].query, case.query)
            self.assertIsNone(runtime.requests[0].plan_guidance)
            self.assertIsNotNone(runtime.requests[1].plan_guidance)
            self.assertEqual(standard_runs[0].execution_override["forced_route"], "standard_execution")
            self.assertTrue(any(item.operation == "router.bypassed" for item in standard_trace.timeline))
            self.assertEqual(planned_runs[0].execution_override["forced_route"], "planned_execution")
            connection = sqlite3.connect(database_path)
            table_names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            connection.close()
            self.assertNotIn("evaluation_runs", table_names)


class ComparisonTests(unittest.TestCase):
    """比较只接受同 Case/Snapshot/Scope，并保留单次 Run identity。"""

    def test_same_case_snapshot_scope_comparison_persists_blind_assignment(self) -> None:
        executor = _FailedExecutor()
        case = _case()
        baseline_variant = _variant(variant_id="baseline")
        candidate_variant = replace(
            _variant(variant_id="candidate"),
            model_parameters={"temperature": 0, "top_p": 0.9},
        )
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "evaluation.sqlite3"
            store = SQLiteEvaluationStore(database_path)
            runner = EvaluationRunner(
                query_executor=executor,
                trace_reader=lambda trace_id: _trace(trace_id),
                store=store,
                snapshot_resolver=lambda: _snapshot(),
            )
            baseline_runs = asyncio.run(runner.run_case(case, baseline_variant))
            candidate_runs = asyncio.run(runner.run_case(case, candidate_variant))
            with self.assertRaises(EvaluationContractError):
                create_paired_comparison(
                    case=case,
                    baseline_variant=baseline_variant,
                    candidate_variant=candidate_variant,
                    baseline_runs=baseline_runs,
                    candidate_runs=[replace(candidate_runs[0], snapshot_id="snapshot:other")],
                    randomization_seed="seed:test",
                )
            comparison = create_paired_comparison(
                case=case,
                baseline_variant=baseline_variant,
                candidate_variant=candidate_variant,
                baseline_runs=baseline_runs,
                candidate_runs=candidate_runs,
                randomization_seed="seed:comparison",
            )
            store.save_comparison(comparison)
            store.close()
            reopened = SQLiteEvaluationStore(database_path)
            restored = reopened.get_comparison(comparison.comparison_id)
            reopened.close()
        self.assertEqual(restored.blind_order, ("A", "B"))
        self.assertEqual(set(restored.blind_assignment.values()), {"baseline", "candidate"})
        self.assertEqual(restored.baseline_run_ids, (baseline_runs[0].run_id,))


class ReviewTests(unittest.TestCase):
    """验证 Evaluation Trace 投影与在线 Query 的边界。"""

    def test_evaluation_projection_keeps_tool_categories_and_finalization_facts(self) -> None:
        """Evaluation 从同一 Trace 投影结果计数、coverage、scope 和 Finalizer 状态。"""

        def item(sequence: int, *, stage: str, operation: str, operation_id: str, payload: dict[str, object],
                 parent_operation_id: str | None = None, outcome: str = "ok") -> TraceTimelineItem:
            return TraceTimelineItem(
                sequence=sequence,
                stage=stage,
                operation=operation,
                phase="started" if operation.endswith(".started") else "completed",
                outcome=outcome,
                operation_id=operation_id,
                parent_operation_id=parent_operation_id,
                duration_ms=1.0,
                payload=payload,
                limitations=(),
            )

        timeline = (
            item(1, stage="tool", operation="tool.call.started", operation_id="tool:lexical",
                 payload={"tool_name": "lexical_search"}),
            item(2, stage="retrieval", operation="retrieval.search.completed",
                 operation_id="tool:lexical:retrieval.search", parent_operation_id="tool:lexical", outcome="partial",
                 payload={"returned_messages": 2, "candidate_count": 2, "partial": True, "truncated": False,
                          "coverage": {"status": "partial", "basis": "test"}}),
            item(3, stage="tool", operation="tool.call.completed", operation_id="tool:lexical",
                 payload={"tool_name": "lexical_search", "status": "partial"}),
            item(4, stage="tool", operation="tool.call.started", operation_id="tool:member",
                 payload={"tool_name": "find_members"}),
            item(5, stage="tool", operation="member.lookup.completed", operation_id="tool:member:member.lookup",
                 parent_operation_id="tool:member",
                 payload={"tool_name": "find_members", "returned_candidates": 2, "partial": False, "truncated": False}),
            item(6, stage="tool", operation="tool.call.completed", operation_id="tool:member",
                 payload={"tool_name": "find_members", "status": "ok"}),
            item(7, stage="tool", operation="tool.call.started", operation_id="tool:schema",
                 payload={"tool_name": "get_schema"}),
            item(8, stage="retrieval", operation="schema.inspect.completed", operation_id="tool:schema:schema.inspect",
                 parent_operation_id="tool:schema",
                 payload={"tool_name": "get_schema", "returned_tables": 4, "partial": False, "truncated": False}),
            item(9, stage="tool", operation="tool.call.completed", operation_id="tool:schema",
                 payload={"tool_name": "get_schema", "status": "ok"}),
            item(10, stage="tool", operation="tool.call.started", operation_id="tool:sql",
                 payload={"tool_name": "execute_sql"}),
            item(11, stage="retrieval", operation="sql.execute.completed", operation_id="tool:sql:sql.execute",
                 parent_operation_id="tool:sql",
                 payload={"tool_name": "execute_sql", "returned_rows": 1, "partial": False, "truncated": False,
                          "coverage": {"status": "complete", "basis": "test"}, "scope_enforcement": "test_scope",
                          "result_bound": 5, "sql_rewritten": False}),
            item(12, stage="tool", operation="tool.call.completed", operation_id="tool:sql",
                 payload={"tool_name": "execute_sql", "status": "ok"}),
            item(13, stage="evidence", operation="evidence.prepare.completed", operation_id="evidence.prepare",
                 payload={"evidence_count": 1}),
            item(14, stage="citation", operation="citation.validation.completed", operation_id="citation.validation",
                 payload={"binding_count": 1, "unresolved_count": 0}),
            item(15, stage="answer", operation="answer.finalization.completed", operation_id="answer.finalization",
                 payload={"answer_length": 8}),
        )
        trace = TraceProjection(
            trace_id="trace:comprehensive",
            request_id="request:comprehensive",
            profile="normal",
            started_at="2026-08-23T00:00:00+00:00",
            terminal_at="2026-08-23T00:00:01+00:00",
            terminal_status="completed",
            completeness="complete",
            timeline=timeline,
            failures=(),
            metrics=TraceMetrics(1000.0, {}, ("test-provider",), ("test-model",), {"total_tokens": 12}, 4, 1),
        )
        result = QueryResult(
            runtime_result=RuntimeResult(
                final_answer=None,
                provider="test-provider",
                model="test-model",
                termination="completed",
                tool_calls=(),
                usage={"total_tokens": 12},
            ),
            route_decision=RouteDecision("standard_execution", 1.0, "rule", "test"),
        )
        measurements = operational_measurements(result, trace)
        facts = measurements["tool_result_facts"]
        assert isinstance(facts, tuple)
        self.assertEqual([fact["tool_name"] for fact in facts], ["lexical_search", "find_members", "get_schema", "execute_sql"])
        self.assertEqual(facts[0]["returned_messages"], 2)
        self.assertEqual(facts[-1]["returned_rows"], 1)
        self.assertEqual(measurements["coverage_statuses"], ("complete", "partial"))
        self.assertEqual(measurements["scope_enforcement"], ("test_scope",))
        self.assertEqual(measurements["evidence_count"], 1)
        self.assertEqual(measurements["citation_count"], 1)
        self.assertEqual(measurements["citation_state"], "passed")
        self.assertEqual(measurements["finalization_state"], "completed")
        self.assertEqual(measurements["latency_ms"], 1000.0)
        self.assertEqual(measurements["usage"], {"total_tokens": 12})


if __name__ == "__main__":
    unittest.main()
