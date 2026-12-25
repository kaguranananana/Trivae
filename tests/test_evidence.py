from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call

from tests.test_ingestion import make_message, write_export
from trivae.bootstrap.application import create_application
from trivae.capabilities import ExecutionScope
from trivae.capabilities.contracts import ToolEnvelope, format_timestamp_beijing
from trivae.query.contracts import QueryRequest
from trivae.query.evidence import (
    MAX_FIELD_CHARS,
    MAX_SOURCE_URL_CHARS,
    MAX_SOURCE_URLS,
    AnswerArtifact,
    AnswerContentBlock,
    AnswerContractError,
    AnswerFinalizationError,
    CitationBinding,
    EvidenceItem,
    EvidenceSource,
    MessageDisplaySnapshot,
    MessageSource,
    ModelAnswerCandidate,
    ModelAnswerClaim,
    SourceHandleReference,
    StructuredSource,
    ToolMessageItem,
    ToolResultRecord,
    ToolStructuredItem,
    build_tool_result_record,
    extract_urls,
    finalize_answer,
    finalize_answer_gracefully,
    parse_model_answer_candidate,
    project_tool_result_for_model,
    scope_snapshot,
    validate_answer_artifact,
)
from trivae.query.evidence.transcript import SeenMessages
from trivae.query.orchestrator import QueryOrchestrator
from trivae.query.runtime.contracts import RuntimeResult
from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter
from trivae.retrieval.semantic.contracts import SemanticHit, SemanticQuery, SemanticRetrievalResult
from trivae.retrieval.structured import (
    Coverage,
    LexicalQuery,
    MessageHit,
    MessageProjection,
    MessageQuery,
    RetrievalMetadata,
    RetrievalResult,
    StructuredMessageResult,
)


def _message(
    *,
    internal_message_id: str = "qq:100:m1",
    session_id: str = "qq:100",
    timestamp: int = 1_000,
    content: str = "canonical content",
    session_display: str = "Trusted Session",
) -> MessageProjection:
    """构造只包含 Retrieval projection 的 deterministic message。"""

    return MessageProjection(
        internal_message_id=internal_message_id,
        session_id=session_id,
        source_message_id="m1",
        sender_user_id="qq:u1",
        sender_platform_id="u1",
        sender_uin="10001",
        sender_name="Trusted Author",
        timestamp=timestamp,
        seq=1,
        message_type="text",
        normalized_content=content,
        reply_to_source_message_id=None,
        recalled=False,
        system=False,
        session_display=session_display,
    )


def _record(
    *,
    run_id: str = "run-current",
    scope: ExecutionScope | None = None,
    message: MessageProjection | None = None,
    status: str = "ok",
) -> ToolResultRecord:
    """创建包含 message 与 aggregate locator 的 current-run Tool Result。"""

    effective_scope = scope or ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=900, end_timestamp=1_100)
    effective_message = message or _message()
    return ToolResultRecord(
        run_id=run_id,
        tool_call_id=f"{run_id}/tool-call/1",
        tool_result_id=f"{run_id}/tool-call/1/result",
        tool_name="search_messages",
        status=status,  # type: ignore[arg-type]
        scope_snapshot=scope_snapshot(effective_scope),
        query_scope_snapshot={"session_ids": ("qq:100",), "keyword": "alpha"},
        message_items=(ToolMessageItem("message/qq:100:m1", effective_message),),
        structured_items=(ToolStructuredItem("aggregate", "total_count", 182),),
        limitations=("tool_result_partial",) if status == "partial" else (),
    )


def _message_source(record: ToolResultRecord, *, snapshot: MessageDisplaySnapshot | None = None) -> MessageSource:
    """只使用 Tool Result 给模型的 locator，snapshot 仅用于验证会被 trusted hydrate 覆盖。"""

    return MessageSource(
        run_id=record.run_id,
        tool_call_id=record.tool_call_id,
        tool_result_id=record.tool_result_id,
        result_item_id="message/qq:100:m1",
        session_id="qq:100",
        internal_message_id="qq:100:m1",
        snapshot=snapshot,
    )


def _artifact(source: MessageSource | StructuredSource, *, sufficiency: str = "sufficient") -> AnswerArtifact:
    """构造一个 claim→Evidence→Source 的最小 Artifact。"""

    return AnswerArtifact(
        content_blocks=(AnswerContentBlock("claim-1", "The finding is grounded."),),
        citation_bindings=(CitationBinding("claim-1", ("e1",)),),
        evidence_items=(
            EvidenceItem(
                evidence_id="e1",
                finding="The finding is grounded.",
                criterion="The current result contains a matching source.",
                sufficiency=sufficiency,  # type: ignore[arg-type]
                sources=(EvidenceSource("supports", source),),
            ),
        ),
    )


class EvidenceContractTests(unittest.TestCase):
    """验证 Evidence/Citation domain contract 的 good/base/bad cases。"""

    def test_model_provenance_entries_use_short_handles(self) -> None:
        """模型只拿到 scope 与 structured handles；冗余 message_sources 不再发给模型。"""

        record = _record()
        provenance = record.to_model_provenance()

        self.assertEqual(provenance["tool_result_scope"], "1")
        self.assertNotIn("message_sources", provenance)

        structured_source = provenance["structured_sources"][0]
        self.assertEqual(
            structured_source,
            {
                "type": "structured",
                "source_id": "s1-1",
                "locator_kind": "aggregate",
                "locator": "total_count",
            },
        )
        self.assertNotIn("run_id", provenance)

    def test_identity_only_structured_source_hydrates_exact_tool_value(self) -> None:
        """模型只引用 source identity 时，Finalizer 仍从 current Tool Result 取可信值。"""

        record = _record()
        payload = {
            "content_blocks": [{"block_id": "claim-1", "text": "共有 182 条。"}],
            "citation_bindings": [{"content_block_id": "claim-1", "evidence_ids": ["e1"]}],
            "evidence_items": [
                {
                    "evidence_id": "e1",
                    "finding": "当前结构化结果返回总数。",
                    "criterion": "aggregate source identity 存在于当前 Tool Result。",
                    "sufficiency": "sufficient",
                    "sources": [
                        {
                            "relation": "supports",
                            "source": {
                                "type": "structured",
                                "run_id": record.run_id,
                                "tool_call_id": record.tool_call_id,
                                "tool_result_id": record.tool_result_id,
                                "source_id": "aggregate:total_count",
                                "locator_kind": "aggregate",
                                "locator": "total_count",
                            },
                        }
                    ],
                    "limitations": [],
                }
            ],
            "limitations": [],
        }

        finalized = finalize_answer(
            json.dumps(payload),
            run_id=record.run_id,
            tool_results=(record,),
            scope=ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=900, end_timestamp=1_100),
        )

        reference = finalized.evidence_items[0].sources[0].reference
        self.assertIsInstance(reference, StructuredSource)
        assert isinstance(reference, StructuredSource)
        self.assertEqual(reference.value_snapshot, 182)
        self.assertEqual(reference.source_id, "aggregate:total_count")

    def test_model_candidate_preserves_independent_answer_prose_and_citations(self) -> None:
        """独立 finding 的用户正文保持完整，Host 生成 Artifact IDs 并按 claim 绑定完整消息来源。"""

        first_record = _record()
        second_message = _message(
            internal_message_id="qq:100:m2",
            content="第二个独立主题的 canonical content",
        )
        record = replace(
            first_record,
            message_items=(
                first_record.message_items[0],
                ToolMessageItem("message/qq:100:m2", second_message),
            ),
        )
        output = json.dumps(
            {
                "claims": [
                    {
                        "text": "主题一：说明参与者、起点和代表事实。",
                        "finding": "主题一事实",
                        "criterion": "第一条当前消息来源可解析",
                        "sufficiency": "sufficient",
                        "sources": ["m1-1"],
                        "limitations": [],
                    },
                    {
                        "text": "主题二：说明差异、后续发展和具体资源链接 https://example.com/repo。",
                        "finding": "主题二事实",
                        "criterion": "第二条当前消息来源可解析",
                        "sufficiency": "sufficient",
                        "sources": ["m1-2"],
                        "limitations": [],
                    },
                ],
                "limitations": [],
            },
            ensure_ascii=False,
        )

        parsed = parse_model_answer_candidate(output)
        self.assertIsInstance(parsed, ModelAnswerCandidate)
        self.assertIsInstance(parsed.claims[0], ModelAnswerClaim)
        artifact = finalize_answer(
            output,
            run_id=record.run_id,
            tool_results=(record,),
            scope=ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=900, end_timestamp=1_100),
        )

        self.assertIn("主题一：说明参与者、起点和代表事实。", artifact.answer_text)
        self.assertIn("主题二：说明差异、后续发展和具体资源链接", artifact.answer_text)
        self.assertEqual(len(artifact.content_blocks), 2)
        self.assertEqual(artifact.content_blocks[0].block_id, "claim-1")
        self.assertEqual(artifact.evidence_items[0].evidence_id, "e1")
        self.assertEqual(tuple(item.finding for item in artifact.evidence_items), ("主题一事实", "主题二事实"))
        self.assertEqual(tuple(binding.content_block_id for binding in artifact.citation_bindings), ("claim-1", "claim-2"))
        reference = artifact.evidence_items[0].sources[0].reference
        self.assertNotIsInstance(reference, SourceHandleReference)
        self.assertIsInstance(reference, MessageSource)
        assert isinstance(reference, MessageSource)
        self.assertEqual(reference.tool_result_id, record.tool_result_id)
        self.assertEqual(reference.internal_message_id, "qq:100:m1")
        self.assertIsNotNone(reference.snapshot)
        self.assertEqual(len(artifact.evidence_items[1].sources), 1)

    def test_model_candidate_unknown_handle_fails_with_source_path(self) -> None:
        """未知 handle 必须显式失败，不能被 Host 删除或猜测成另一条来源。"""

        record = _record()
        output = json.dumps(
            {
                "claims": [
                    {
                        "text": "unsupported",
                        "finding": "missing source",
                        "criterion": "source must be current",
                        "sufficiency": "insufficient",
                        "sources": ["m99-1"],
                        "limitations": [],
                    }
                ],
                "limitations": [],
            }
        )

        with self.assertRaises(AnswerFinalizationError) as context:
            finalize_answer(
                output,
                run_id=record.run_id,
                tool_results=(record,),
                scope=ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=900, end_timestamp=1_100),
            )
        self.assertEqual(context.exception.code, "UNRESOLVED_SOURCE_HANDLE")
        self.assertEqual(context.exception.path, "evidence_items[0].sources[0].source")

    def test_expanded_messages_receive_current_run_provenance(self) -> None:
        """命中消息和 bounded context 都必须成为可验证的 source entry。"""

        hit = _message(
            internal_message_id="qq:100:hit",
            content="alpha " + ("long evidence " * 70),
        )
        expanded = _message(internal_message_id="qq:100:context", content="nearby context")
        retrieval = RetrievalResult(
            query=LexicalQuery(keyword="alpha", limit=2),
            filters={},
            strategy="lexical",
            hits=(MessageHit(hit, ("alpha",), 1.0, "test"),),
            expanded_messages=(expanded,),
            total_hits=1,
            returned_messages=2,
            coverage=Coverage("complete", "canonical_plus_lexical_index"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(filters={}, ordering="test", latency_ms=0.0),
        )
        record = build_tool_result_record(
            run_id="run-expanded",
            tool_call_id="run-expanded/tool-call/1",
            tool_result_id="run-expanded/tool-call/1/result",
            tool_name="search_messages",
            envelope=ToolEnvelope("ok", retrieval, {}, None),
            scope=ExecutionScope(),
        )

        projected = project_tool_result_for_model(ToolEnvelope("ok", retrieval, {}, None), record)
        serialized = json.dumps(projected, ensure_ascii=False)
        transcript = projected["data"]["transcript"]
        self.assertIn("[m1-1*]", transcript)
        self.assertIn("北京时间 ===", transcript)
        self.assertNotIn(" UTC ===", transcript)
        self.assertIn(format_timestamp_beijing(hit.timestamp)[11:19], transcript)
        self.assertIn(hit.sender_name, transcript)
        self.assertIn("[m1-2]", transcript)
        self.assertIn(format_timestamp_beijing(expanded.timestamp)[11:19], transcript)
        self.assertNotIn("internal_message_id", serialized)
        self.assertNotIn("run-expanded/tool-call/1", serialized)
        self.assertNotIn("message_sources", projected["provenance"])

        full: set[str] = set()
        visible: set[str] = set()
        trimmed = project_tool_result_for_model(
            ToolEnvelope("ok", retrieval, {}, None),
            record,
            token_budget=300,
            projected_message_handles=visible,
            full_message_handles=full,
        )
        self.assertIn("m1-1", visible)
        self.assertNotIn("m1-1", full)
        trimmed_transcript = trimmed["data"]["transcript"]
        self.assertIn("[m1-1*]", trimmed_transcript)
        self.assertIn("len=", trimmed_transcript)
        self.assertIn(hit.sender_name, trimmed_transcript)

        from trivae.query.evidence.transcript import build_compact_message_data

        compact_window = build_compact_message_data(
            {
                "strategy": "recent",
                "metadata": {
                    "details": {
                        "resolved_time_range": {
                            "kind": "relative",
                            "amount": 1,
                            "unit": "day",
                            "anchor": "archive_latest",
                            "anchor_timestamp": 1_765_360_800_000,
                            "resolved_start_timestamp": 1_765_274_400_000,
                            "resolved_end_timestamp": 1_765_360_800_001,
                            "anchor_utc": "2025-12-10T10:00:00.000Z",
                            "resolved_start_utc": "2025-12-09T10:00:00.000Z",
                            "resolved_end_utc": "2025-12-10T10:00:00.001Z",
                            "resolved_interval_utc": "[2025-12-09T10:00:00.000Z, 2025-12-10T10:00:00.001Z)",
                        },
                        "next_cursor": {
                            "resolved_time_range": {
                                "resolved_start_utc": "2025-12-09T10:00:00.000Z",
                            }
                        },
                    }
                },
            },
            transcript=transcript,
            detail="full",
            visible_count=2,
        )
        rtr = compact_window["resolved_time_range"]
        self.assertNotIn("resolved_start_utc", rtr)
        self.assertEqual(rtr["resolved_start_time"], format_timestamp_beijing(1_765_274_400_000, include_ms=True))
        self.assertEqual(rtr["resolved_end_time"], format_timestamp_beijing(1_765_360_800_001, include_ms=True))
        self.assertTrue(rtr["resolved_end_time"].endswith(".001"))
        self.assertEqual(
            rtr["resolved_interval"],
            f"[{format_timestamp_beijing(1_765_274_400_000, include_ms=True)}, "
            f"{format_timestamp_beijing(1_765_360_800_001, include_ms=True)}) (北京时间)",
        )
        # 翻页 next_cursor 作为 Host 校验令牌必须保持原样不改字段。
        self.assertEqual(
            compact_window["next_cursor"]["resolved_time_range"]["resolved_start_utc"],
            "2025-12-09T10:00:00.000Z",
        )

    def test_semantic_projection_preserves_core_and_omits_context(self) -> None:
        """semantic range 核心是命中，邻近消息只能作为可省略 context。"""

        messages = tuple(
            _message(
                internal_message_id=f"qq:100:semantic-{index}",
                timestamp=1_000 + index,
                content=f"semantic message {index} " + ("with enough context to exercise trimming " * 24),
            )
            for index in range(40)
        )
        semantic = SemanticRetrievalResult(
            query=SemanticQuery(query="meaning", limit=1),
            filters={},
            strategy="semantic",
            hits=(
                SemanticHit(
                    chunk_id="chunk-id-1",
                    parent_id="parent-id-1",
                    session_id="qq:100",
                    parent_start_message_id=messages[0].internal_message_id,
                    parent_end_message_id=messages[1].internal_message_id,
                    start_message_id=messages[0].internal_message_id,
                    end_message_id=messages[1].internal_message_id,
                    score=0.91,
                    score_type="cosine_similarity",
                    dense_rank=1,
                    index_identity="index-identity-must-stay-host-side",
                ),
            ),
            expanded_messages=messages,
            total_hits=1,
            returned_messages=len(messages),
            coverage=Coverage("complete", "canonical_plus_semantic_index"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(
                filters={},
                ordering="cosine distance ASC",
                latency_ms=0.0,
                details={
                    "index_identity": "index-identity-must-stay-host-side",
                    "candidate_chunk_ids": ["chunk-id-1"],
                    "candidate_parent_ids": ["parent-id-1"],
                    "candidate_scores": [0.91],
                },
            ),
            primary_message_ids=tuple(message.internal_message_id for message in messages[:2]),
        )
        envelope = ToolEnvelope("ok", semantic, {}, None)
        record = build_tool_result_record(
            run_id="run-semantic",
            tool_call_id="run-semantic/tool-call/1",
            tool_result_id="run-semantic/tool-call/1/result",
            tool_name="semantic_search",
            envelope=envelope,
            scope=ExecutionScope(),
        )

        projected = project_tool_result_for_model(envelope, record, token_budget=3_000)
        serialized = json.dumps(projected, ensure_ascii=False)
        transcript = projected["data"]["transcript"]
        shown = projected["data"]["shown_messages"]

        # 新规则仅省略超额邻居；核心必须全保留，仍装得下的普通上下文无需整批删除。
        self.assertIn("[m1-1*]", transcript)
        self.assertIn("[m1-2*]", transcript)
        self.assertGreater(shown, 2)
        self.assertLess(shown, len(messages))
        self.assertIn(format_timestamp_beijing(messages[0].timestamp)[11:19], transcript)
        self.assertIn(messages[0].sender_name, transcript)
        self.assertEqual(projected["model_projection"]["omitted_context_messages"], len(messages) - shown)
        self.assertTrue(projected["model_projection"]["truncated"])
        self.assertEqual(projected["model_projection"]["projected_messages"], shown)
        self.assertNotIn("[m1-40]", transcript)
        self.assertNotIn("internal_message_id", serialized)
        self.assertNotIn("chunk-id-1", serialized)
        self.assertNotIn("index-identity-must-stay-host-side", serialized)

    def test_duplicate_ids_invalid_relation_and_invalid_sufficiency_are_explicit(self) -> None:
        source = EvidenceSource("supports", _message_source(_record()))
        item = EvidenceItem("e1", "finding", "criterion", "partial", (source,))
        self.assertEqual(
            {EvidenceSource(relation, _message_source(_record())).relation for relation in ("supports", "contradicts", "context")},
            {"supports", "contradicts", "context"},
        )
        self.assertEqual(
            {EvidenceItem("e1", "finding", "criterion", sufficiency).sufficiency for sufficiency in ("sufficient", "partial", "insufficient")},
            {"sufficient", "partial", "insufficient"},
        )
        with self.assertRaises(AnswerContractError):
            AnswerArtifact(
                (AnswerContentBlock("claim", "text"),),
                evidence_items=(item, item),
            )
        with self.assertRaises(AnswerContractError):
            EvidenceSource("included", _message_source(_record()))  # type: ignore[arg-type]
        with self.assertRaises(AnswerContractError):
            EvidenceItem("e1", "finding", "criterion", "unknown")  # type: ignore[arg-type]
        with self.assertRaises(AnswerContractError):
            EvidenceItem("e1", "", "criterion", "insufficient")
        with self.assertRaises(AnswerContractError):
            EvidenceItem("e1", "finding", "", "insufficient")
        with self.assertRaises(AnswerContractError):
            EvidenceSource("supports", object())  # type: ignore[arg-type]

    def test_dangling_binding_and_oversized_text_are_rejected(self) -> None:
        with self.assertRaises(AnswerContractError):
            AnswerArtifact(
                (AnswerContentBlock("claim", "text"),),
                citation_bindings=(CitationBinding("claim", ("missing",)),),
            )
        with self.assertRaises(AnswerContractError):
            AnswerContentBlock("claim", "x" * (MAX_FIELD_CHARS + 1))

    def test_plain_non_data_answer_is_still_a_structured_artifact(self) -> None:
        artifact = finalize_answer(
            "A general explanation that uses no chat facts.",
            run_id=None,
            tool_results=(),
            scope=ExecutionScope(),
        )
        self.assertEqual(artifact.answer_text, "A general explanation that uses no chat facts.")
        self.assertEqual(artifact.citation_bindings, ())

    def test_tool_execution_requires_cited_evidence_in_markdown_answer(self) -> None:
        record = _record()
        with self.assertRaises(AnswerFinalizationError) as raised:
            finalize_answer(
                "The tool result says Alpha was found.",
                run_id=record.run_id,
                tool_results=(record,),
                scope=ExecutionScope(),
            )
        self.assertEqual(raised.exception.code, "MISSING_EVIDENCE")

    def test_tool_backed_json_answer_requires_claim_evidence(self) -> None:
        record = _record()
        output = json.dumps(
            {
                "content_blocks": [{"block_id": "claim", "text": "工具返回了结果。"}],
                "citation_bindings": [],
                "evidence_items": [],
                "limitations": [],
            }
        )

        with self.assertRaises(AnswerFinalizationError) as raised:
            finalize_answer(
                output,
                run_id=record.run_id,
                tool_results=(record,),
                scope=ExecutionScope(),
            )

        self.assertEqual(raised.exception.code, "MISSING_EVIDENCE")
        self.assertEqual(raised.exception.path, "evidence_items")

    def test_malformed_citation_array_and_structured_value_are_rejected(self) -> None:
        malformed_binding = json.dumps(
            {
                "content_blocks": [{"block_id": "claim", "text": "text"}],
                "citation_bindings": [{"content_block_id": "claim", "evidence_ids": "e1"}],
                "evidence_items": [],
            }
        )
        with self.assertRaises(AnswerFinalizationError) as binding_error:
            finalize_answer(malformed_binding, run_id=None, tool_results=(), scope=ExecutionScope())
        self.assertEqual(binding_error.exception.code, "INVALID_CITATION_BINDING")

        with self.assertRaises(AnswerContractError):
            ToolStructuredItem("scalar", "value", object())


class GracefulFinalizationTests(unittest.TestCase):
    """验证 strict contract 发现问题后，用户侧仍能获得安全的 bounded 结果。"""

    def setUp(self) -> None:
        self.scope = ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=900, end_timestamp=1_100)
        self.record = _record(scope=self.scope)

    def _candidate(self, *, sources: list[str] | None = None, **claim_fields: object) -> str:
        """构造 semantic candidate；测试只改变一个最终化故障变量。"""

        claim: dict[str, object] = {
            "text": "当前答案保留了可读结论。",
            "finding": "当前 Tool Result 中存在匹配事实。",
            "criterion": "source handle 可以在本轮 Tool Result 中解析。",
            "sufficiency": "sufficient",
            "sources": ["m1-1"] if sources is None else sources,
            "limitations": [],
        }
        claim.update(claim_fields)
        return json.dumps({"claims": [claim], "limitations": []}, ensure_ascii=False)

    def test_legal_candidate_remains_valid(self) -> None:
        result = finalize_answer_gracefully(
            self._candidate(),
            run_id=self.record.run_id,
            tool_results=(self.record,),
            scope=self.scope,
        )

        self.assertEqual(result.diagnostics.status, "valid")
        self.assertIsNotNone(result.artifact)
        self.assertIsNone(result.error)
        self.assertEqual(result.diagnostics.validated_citation_count, 1)

    def test_string_limitations_are_deterministically_normalized(self) -> None:
        payload = json.loads(self._candidate())
        payload["limitations"] = "部分内容证据有限"

        result = finalize_answer_gracefully(
            json.dumps(payload, ensure_ascii=False),
            run_id=self.record.run_id,
            tool_results=(self.record,),
            scope=self.scope,
        )

        self.assertEqual(result.diagnostics.status, "degraded")
        self.assertEqual(result.artifact.limitations, ("部分内容证据有限",))
        self.assertEqual(result.diagnostics.normalization_count, 1)
        self.assertEqual(result.diagnostics.validated_citation_count, 1)
        self.assertEqual(result.artifact.answer_text, "当前答案保留了可读结论。")

    def test_missing_optional_evidence_metadata_preserves_answer_without_fake_citation(self) -> None:
        result = finalize_answer_gracefully(
            self._candidate(finding=None, criterion=None, sufficiency=None),  # type: ignore[arg-type]
            run_id=self.record.run_id,
            tool_results=(self.record,),
            scope=self.scope,
        )

        self.assertEqual(result.diagnostics.status, "degraded")
        self.assertEqual(result.artifact.answer_text, "当前答案保留了可读结论。")
        self.assertEqual(result.artifact.evidence_items, ())
        self.assertEqual(result.artifact.citation_bindings, ())
        self.assertEqual(result.diagnostics.dropped_citation_count, 1)

    def test_one_invalid_citation_is_dropped_while_valid_citation_survives(self) -> None:
        for sources, expected_valid in ((["m1-1", "m99-1"], 1), (["m99-1"], 0)):
            with self.subTest(sources=sources):
                result = finalize_answer_gracefully(
                    self._candidate(sources=sources),
                    run_id=self.record.run_id,
                    tool_results=(self.record,),
                    scope=self.scope,
                )
                self.assertEqual(result.diagnostics.status, "degraded")
                self.assertEqual(result.artifact.answer_text, "当前答案保留了可读结论。")
                self.assertEqual(result.diagnostics.dropped_citation_count, 1)
                self.assertEqual(result.diagnostics.validated_citation_count, expected_valid)
                if expected_valid:
                    self.assertEqual(len(result.artifact.citation_bindings), 1)
                    self.assertIsInstance(result.artifact.evidence_items[0].sources[0].reference, MessageSource)
                else:
                    self.assertEqual(result.artifact.citation_bindings, ())
                    self.assertEqual(result.artifact.evidence_items, ())

    def test_empty_answer_is_still_fatal(self) -> None:
        result = finalize_answer_gracefully(
            "",
            run_id=self.record.run_id,
            tool_results=(self.record,),
            scope=self.scope,
        )

        self.assertEqual(result.diagnostics.status, "failed")
        self.assertEqual(result.error.code, "INVALID_FINAL_OUTPUT")
        self.assertIsNone(result.artifact)

    def test_trusted_provenance_failure_is_not_downgraded(self) -> None:
        payload = {
            "content_blocks": [{"block_id": "claim-1", "text": "可信边界失败。"}],
            "citation_bindings": [{"content_block_id": "claim-1", "evidence_ids": ["e1"]}],
            "evidence_items": [
                {
                    "evidence_id": "e1",
                    "finding": "旧 run source",
                    "criterion": "必须属于当前 run",
                    "sufficiency": "sufficient",
                    "sources": [
                        {
                            "relation": "supports",
                            "source": {
                                "type": "message",
                                "run_id": "run-old",
                                "tool_call_id": self.record.tool_call_id,
                                "tool_result_id": self.record.tool_result_id,
                                "result_item_id": "message/qq:100:m1",
                                "session_id": "qq:100",
                                "internal_message_id": "qq:100:m1",
                            },
                        }
                    ],
                }
            ],
            "limitations": [],
        }

        result = finalize_answer_gracefully(
            json.dumps(payload),
            run_id=self.record.run_id,
            tool_results=(self.record,),
            scope=self.scope,
        )

        self.assertEqual(result.diagnostics.status, "failed")
        self.assertEqual(result.error.code, "INVALID_PROVENANCE")
        self.assertIsNone(result.artifact)

    def test_diagnostics_do_not_copy_invalid_payload_or_unknown_optional_fields(self) -> None:
        secret = "provider-secret-must-not-be-recorded"
        payload = {
            "answer": "可读但限制字段损坏。",
            "limitations": {"secret": secret},
            "provider_raw_payload": secret,
        }

        result = finalize_answer_gracefully(
            json.dumps(payload),
            run_id=None,
            tool_results=(),
            scope=ExecutionScope(),
        )

        self.assertEqual(result.diagnostics.status, "degraded")
        self.assertNotIn(secret, json.dumps(result.diagnostics.to_dict(), ensure_ascii=False))
        self.assertEqual(result.artifact.answer_text, "可读但限制字段损坏。")


class ProvenanceValidationTests(unittest.TestCase):
    """验证 current-run provenance、scope、locator 与 trusted hydration。"""

    def setUp(self) -> None:
        self.scope = ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=900, end_timestamp=1_100)
        self.record = _record(scope=self.scope)

    def test_model_metadata_is_replaced_by_trusted_projection(self) -> None:
        fake_snapshot = MessageDisplaySnapshot(
            session_display="model-invented-session",
            author_display="model-invented-author",
            timestamp_ms=9,
            timezone="PST",
            excerpt="model-invented-excerpt",
            excerpt_truncated=False,
            source_message_id="fake",
        )
        result = validate_answer_artifact(
            _artifact(_message_source(self.record, snapshot=fake_snapshot)),
            run_id=self.record.run_id,
            tool_results=(self.record,),
            scope=self.scope,
        )
        snapshot = result.evidence_items[0].sources[0].reference.snapshot
        self.assertEqual(snapshot.session_display, "Trusted Session")
        self.assertEqual(snapshot.author_display, "Trusted Author")
        self.assertEqual(snapshot.timestamp_ms, 1_000)
        self.assertEqual(snapshot.timezone, "UTC")
        self.assertEqual(snapshot.excerpt, "canonical content")

    def test_fabricated_run_tool_result_item_and_old_run_fail(self) -> None:
        empty_record = replace(
            self.record,
            tool_call_id="run-current/tool-call/2",
            tool_result_id="run-current/tool-call/2/result",
            message_items=(),
        )
        cases = (
            ("run_id", "INVALID_PROVENANCE", replace(_message_source(self.record), run_id="old")),
            ("tool_result_id", "INVALID_PROVENANCE", replace(_message_source(self.record), tool_result_id="fake-result")),
            ("result_item_id", "UNRESOLVED_MESSAGE_SOURCE", replace(_message_source(self.record), result_item_id="message/fake")),
            ("message_id", "MESSAGE_SOURCE_MISMATCH", replace(_message_source(self.record), internal_message_id="qq:100:fake")),
            (
                "mixed_tool_result",
                "UNRESOLVED_MESSAGE_SOURCE",
                replace(
                    _message_source(self.record),
                    tool_call_id=empty_record.tool_call_id,
                    tool_result_id=empty_record.tool_result_id,
                ),
            ),
        )
        for name, expected_code, source in cases:
            with self.subTest(name=name):
                with self.assertRaises(AnswerFinalizationError) as raised:
                    validate_answer_artifact(
                        _artifact(source),
                        run_id=self.record.run_id,
                        tool_results=(self.record, empty_record),
                        scope=self.scope,
                    )
                self.assertEqual(raised.exception.code, expected_code)

    def test_structured_source_has_independent_locator_and_trusted_scope(self) -> None:
        source = StructuredSource(
            run_id=self.record.run_id,
            tool_call_id=self.record.tool_call_id,
            tool_result_id=self.record.tool_result_id,
            locator_kind="aggregate",
            locator="total_count",
            value_snapshot=182,
            query_scope_snapshot={"fake": True},
        )
        artifact = _artifact(source)
        validated = validate_answer_artifact(
            artifact,
            run_id=self.record.run_id,
            tool_results=(self.record,),
            scope=self.scope,
        )
        hydrated = validated.evidence_items[0].sources[0].reference
        self.assertIsInstance(hydrated, StructuredSource)
        self.assertEqual(hydrated.value_snapshot, 182)
        self.assertEqual(hydrated.query_scope_snapshot, self.record.query_scope_snapshot)
        self.assertNotEqual(hydrated.query_scope_snapshot, {"fake": True})

        with self.assertRaises(AnswerFinalizationError) as mismatch:
            validate_answer_artifact(
                _artifact(
                    StructuredSource(
                        run_id=self.record.run_id,
                        tool_call_id=self.record.tool_call_id,
                        tool_result_id=self.record.tool_result_id,
                        locator_kind="aggregate",
                        locator="total_count",
                        value_snapshot=183,
                    )
                ),
                run_id=self.record.run_id,
                tool_results=(self.record,),
                scope=self.scope,
            )
        self.assertEqual(mismatch.exception.code, "STRUCTURED_VALUE_MISMATCH")
        self.assertEqual(mismatch.exception.path, "evidence_items[0].sources[0].source.value_snapshot")

        with self.assertRaises(AnswerFinalizationError) as raised:
            validate_answer_artifact(
                _artifact(
                    StructuredSource(
                        run_id=self.record.run_id,
                        tool_call_id=self.record.tool_call_id,
                        tool_result_id=self.record.tool_result_id,
                        locator_kind="aggregate",
                        locator="missing",
                        value_snapshot=182,
                    )
                ),
                run_id=self.record.run_id,
                tool_results=(self.record,),
                scope=self.scope,
            )
        self.assertEqual(raised.exception.code, "UNRESOLVED_STRUCTURED_SOURCE")

    def test_message_snapshot_keeps_trusted_urls_before_excerpt_truncation(self) -> None:
        """URL 从完整 canonical message 提取，即使出现在 1,000 字截断点之后也不能丢失。"""

        message = _message(
            content=(("x" * 1_200) + " 资源 https://github.com/example/project，后面有补充。")
        )
        result = StructuredMessageResult(
            query=MessageQuery(session_ids=("qq:100",), limit=1),
            strategy="structured",
            messages=(message,),
            total_hits=1,
            returned_count=1,
            coverage=Coverage("complete", "canonical_store"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(filters={}, ordering="timestamp ASC", latency_ms=0.0),
        )
        record = build_tool_result_record(
            run_id="run-current",
            tool_call_id="run-current/tool-call/1",
            tool_result_id="run-current/tool-call/1/result",
            tool_name="retrieve_messages",
            envelope=ToolEnvelope("ok", result, {}, None),
            scope=self.scope,
        )
        self.assertTrue(record.message_items[0].content_truncated)
        self.assertEqual(len(record.message_items[0].message.normalized_content), 1_000)
        validated = validate_answer_artifact(
            _artifact(_message_source(record)),
            run_id=record.run_id,
            tool_results=(record,),
            scope=self.scope,
        )
        reference = validated.evidence_items[0].sources[0].reference
        self.assertIsInstance(reference, MessageSource)
        assert isinstance(reference, MessageSource)
        assert reference.snapshot is not None
        self.assertEqual(reference.snapshot.urls, ("https://github.com/example/project",))
        self.assertTrue(reference.snapshot.excerpt_truncated)

    def test_extract_urls_deduplicates_strips_boundaries_and_enforces_bounds(self) -> None:
        cases = (
            (
                "dedup_and_punctuation",
                "https://example.com/a, https://example.com/a。 https://github.com/a/b",
                ("https://example.com/a", "https://github.com/a/b"),
            ),
            (
                "chinese_and_fullwidth",
                (
                    "中文（https://github.com/example/repo）【https://example.net/a】"
                    "《https://example.org/b》“https://example.com/docs?x=a%20b#readme”，"
                    "资源https://example.org/path随后；https://example.org/c："
                    "https://example.org/d！https://example.org/e？结束。"
                ),
                (
                    "https://github.com/example/repo",
                    "https://example.net/a",
                    "https://example.org/b",
                    "https://example.com/docs?x=a%20b#readme",
                    "https://example.org/path",
                    "https://example.org/c",
                    "https://example.org/d",
                    "https://example.org/e",
                ),
            ),
            (
                "balanced_markdown_parens",
                "[说明](https://example.com/a_(nested))，以及 https://example.net/a",
                ("https://example.com/a_(nested)", "https://example.net/a"),
            ),
            (
                "reject_malformed_and_non_http",
                (
                    "ftp://example.com/file https://? https:///path "
                    "https://example.com/%ZZ http://example.com:bad "
                    "http://example.com/valid"
                ),
                ("http://example.com/valid",),
            ),
            (
                "max_urls_bound",
                " ".join(f"https://example.com/{index}" for index in range(MAX_SOURCE_URLS + 2)),
                tuple(f"https://example.com/{index}" for index in range(MAX_SOURCE_URLS)),
            ),
            (
                "max_url_chars_bound",
                f"https://example.com/{'x' * MAX_SOURCE_URL_CHARS}",
                (),
            ),
        )
        for name, text, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(extract_urls(text), expected)

    def test_tool_partial_and_evidence_sufficiency_remain_independent(self) -> None:
        structured = StructuredMessageResult(
            query=MessageQuery(session_ids=("qq:100",), limit=1),
            strategy="structured",
            messages=(_message(),),
            total_hits=5,
            returned_count=1,
            coverage=Coverage("partial", "canonical_store"),
            partial=True,
            truncated=True,
            metadata=RetrievalMetadata(filters={}, ordering="timestamp ASC", latency_ms=0.0),
        )
        partial_record = build_tool_result_record(
            run_id="run-current",
            tool_call_id="run-current/tool-call/1",
            tool_result_id="run-current/tool-call/1/result",
            tool_name="retrieve_messages",
            envelope=ToolEnvelope("partial", structured, {"truncated": True}, None),
            scope=self.scope,
        )
        result = validate_answer_artifact(
            _artifact(_message_source(partial_record)),
            run_id=partial_record.run_id,
            tool_results=(partial_record,),
            scope=self.scope,
        )
        self.assertEqual(result.evidence_items[0].sufficiency, "sufficient")
        self.assertIn("tool_result_partial", partial_record.limitations)

    def test_slim_model_claim_omits_finding_criterion_sufficiency_and_rejects_explicit_empty(self) -> None:
        """精简后的最终输出允许省略 finding/criterion/sufficiency，但显式传空串仍被拒绝。"""

        raw = json.dumps(
            {
                "claims": [
                    {"text": "群里讨论了 MCP 重连问题。", "sources": ["m1-1"], "limitations": []},
                ],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        candidate = parse_model_answer_candidate(raw)
        self.assertEqual(candidate.claims[0].finding, "群里讨论了 MCP 重连问题。")
        self.assertEqual(candidate.claims[0].criterion, "cited_sources")
        self.assertEqual(candidate.claims[0].sufficiency, "partial")

        artifact = finalize_answer(
            raw,
            run_id=self.record.run_id,
            tool_results=(self.record,),
            scope=self.scope,
        )
        self.assertEqual(artifact.evidence_items[0].finding, "群里讨论了 MCP 重连问题。")
        self.assertEqual(artifact.evidence_items[0].criterion, "cited_sources")
        self.assertEqual(artifact.evidence_items[0].sufficiency, "partial")

        explicit_empty = json.dumps(
            {
                "claims": [
                    {"text": "结论。", "finding": "", "sources": ["m1-1"], "limitations": []},
                ],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        with self.assertRaises(AnswerContractError):
            parse_model_answer_candidate(explicit_empty)

    def test_more_than_twenty_claims_finalize_valid_and_compile_contract_errors_stay_structured(self) -> None:
        """21..40 条 claims 应正常完成编译校验，其余编译期合同溢出应转为 AnswerFinalizationError 而非未捕获异常。"""
        raw_25 = json.dumps(
            {
                "claims": [
                    {"text": f"开源项目条目 {i}", "sources": ["m1-1"], "limitations": []}
                    for i in range(1, 26)
                ],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        res = finalize_answer_gracefully(
            raw_25,
            run_id=self.record.run_id,
            tool_results=(self.record,),
            scope=self.scope,
        )
        self.assertIsNone(res.error)
        self.assertEqual(res.diagnostics.status, "valid")
        assert res.artifact is not None
        self.assertEqual(len(res.artifact.content_blocks), 25)
        self.assertEqual(len(res.artifact.evidence_items), 25)

        # 总字数超过 MAX_ANSWER_CHARS 时，应返回结构化 finalization error，而非泄漏未捕获 AnswerContractError。
        raw_too_long = json.dumps(
            {
                "claims": [
                    {"text": f"段{i}：" + ("长内容" * 400), "sources": ["m1-1"], "limitations": []}
                    for i in range(1, 20)
                ],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        with self.assertRaises(AnswerFinalizationError):
            finalize_answer(
                raw_too_long,
                run_id=self.record.run_id,
                tool_results=(self.record,),
                scope=self.scope,
            )
        graceful = finalize_answer_gracefully(
            raw_too_long,
            run_id=self.record.run_id,
            tool_results=(self.record,),
            scope=self.scope,
        )
        self.assertIsNotNone(graceful.error)
        self.assertEqual(graceful.diagnostics.status, "failed")

    def test_cross_call_seen_messages_dedup_handles_same_as_expansion_and_budget_omission(self) -> None:
        """跨工具调用消息去重：重复消息返回 same_as，更长全文展开不折叠，被预算裁掉的不标记已见。"""

        msg_a = _message(internal_message_id="qq:100:a", content="甲" * 600)
        msg_b = _message(internal_message_id="qq:100:b", content="乙" * 600)

        def _make_structured(messages: tuple[MessageProjection, ...], call_index: int):
            result = StructuredMessageResult(
                query=MessageQuery(session_ids=("qq:100",), limit=len(messages)),
                strategy="structured",
                messages=messages,
                total_hits=len(messages),
                returned_count=len(messages),
                coverage=Coverage("complete", "canonical_store"),
                partial=False,
                truncated=False,
                metadata=RetrievalMetadata(filters={}, ordering="timestamp ASC", latency_ms=0.0),
            )
            env = ToolEnvelope("ok", result, {}, None)
            rec = build_tool_result_record(
                run_id="run-dedup",
                tool_call_id=f"run-dedup/tool-call/{call_index}",
                tool_result_id=f"run-dedup/tool-call/{call_index}/result",
                tool_name="retrieve_messages",
                envelope=env,
                scope=self.scope,
            )
            return env, rec

        seen: SeenMessages = {}
        # First call: msg_a is a hit, msg_b is an expanded neighbor omitted by budget → msg_b must NOT be marked seen.
        search1 = RetrievalResult(
            query=LexicalQuery(keyword="甲"),
            filters={},
            strategy="lexical",
            hits=(MessageHit(msg_a, ("甲",), 1.0, "test"),),
            expanded_messages=(msg_b,),
            total_hits=1,
            returned_messages=2,
            coverage=Coverage("complete", "canonical_store"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(filters={}, ordering="test", latency_ms=0.0),
        )
        env1 = ToolEnvelope("ok", search1, {}, None)
        rec1 = build_tool_result_record(
            run_id="run-dedup",
            tool_call_id="run-dedup/tool-call/1",
            tool_result_id="run-dedup/tool-call/1/result",
            tool_name="lexical_search",
            envelope=env1,
            scope=self.scope,
        )
        full1 = project_tool_result_for_model(env1, rec1, token_budget=16_000)
        proj1 = project_tool_result_for_model(
            env1,
            rec1,
            token_budget=full1["model_projection"]["estimated_tokens"] - 100,
            seen_messages=seen,
        )
        self.assertEqual(proj1["model_projection"]["omitted_context_messages"], 1)
        self.assertIn("甲" * 600, proj1["data"]["transcript"])
        self.assertIn(("qq:100:a", 0), seen)
        self.assertNotIn(("qq:100:b", 0), seen)

        # Second call returns both msg_a and msg_b: msg_a collapses to same_as, msg_b renders in full!
        env2, rec2 = _make_structured((msg_a, msg_b), 2)
        full: set[str] = set()
        proj2 = project_tool_result_for_model(env2, rec2, token_budget=16_000, seen_messages=seen, full_message_handles=full)
        self.assertEqual(full, {"m2-2"})
        self.assertIn("same_as=m1-1", proj2["data"]["transcript"])
        self.assertNotIn("甲" * 600, proj2["data"]["transcript"])
        self.assertIn("乙" * 600, proj2["data"]["transcript"])

        # Third call is get_message_context anchor with longer 900-char page: must NOT collapse!
        from trivae.retrieval.context import MessageContextResult

        msg_a_long = _message(internal_message_id="qq:100:a", content="甲" * 900)
        ctx3 = MessageContextResult(
            strategy="context",
            message_id="qq:100:a",
            session_id="qq:100",
            messages=(msg_a_long,),
            requested_before=0,
            requested_after=0,
            coverage=Coverage("complete", "canonical_store"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(filters={}, ordering="timestamp ASC", latency_ms=0.0),
        )
        env3 = ToolEnvelope("ok", ctx3, {}, None)
        rec3 = build_tool_result_record(
            run_id="run-dedup",
            tool_call_id="run-dedup/tool-call/3",
            tool_result_id="run-dedup/tool-call/3/result",
            tool_name="get_message_context",
            envelope=env3,
            scope=self.scope,
        )
        proj3 = project_tool_result_for_model(env3, rec3, token_budget=16_000, seen_messages=seen)
        self.assertIn("甲" * 900, proj3["data"]["transcript"])
        self.assertNotIn("same_as=", proj3["data"]["transcript"])


class RuntimeEvidenceIntegrationTests(unittest.TestCase):
    """验证 SQLite search_messages 到 Validated Answer Artifact 的完整 M5 主链。"""

    def test_multi_window_query_commits_answer_and_trace_facts(self) -> None:
        """经过真实 SDK 工具回合的多窗答案必须完成提交，并在 Trace 保存逐窗事实。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "raw"
            raw.mkdir()
            write_export(
                raw,
                "runtime(100).json",
                [
                    make_message("m1", 1, 1_000, "早期学习讨论"),
                    make_message("m2", 2, 3_000, "后续学习讨论"),
                ],
                chat_name="Runtime Session",
                peer_uid=None,
                version="5.5.64",
            )
            application = create_application(root / "runtime.sqlite3")
            try:
                application.import_directory(raw)
                # 第一窗口完整，第二窗口只有一条；使用同回合多工具调用复现生产路径。
                model = ScriptedModel(
                    [
                        ModelStep(
                            output=[
                                function_call(
                                    "get_recent_messages",
                                    {
                                        "start_timestamp": 0,
                                        "end_timestamp": 4_000,
                                        "limit": 10,
                                    },
                                    call_id="window-1",
                                ),
                                function_call(
                                    "get_recent_messages",
                                    {
                                        "start_timestamp": 2_000,
                                        "end_timestamp": 4_000,
                                        "limit": 10,
                                    },
                                    call_id="window-2",
                                ),
                            ]
                        ),
                        ModelStep(
                            output=[
                                assistant_message(
                                    json.dumps(
                                        {
                                            "claims": [
                                                {
                                                    "text": "两个窗口都存在学习讨论。",
                                                    "finding": "不同时间窗有消息",
                                                    "criterion": "来源属于各自检索窗口",
                                                    "sufficiency": "sufficient",
                                                    "sources": ["m1-1", "m2-1"],
                                                    "limitations": [],
                                                }
                                            ],
                                            "limitations": [],
                                        }
                                    )
                                )
                            ]
                        ),
                    ]
                )
                application._agent_runtime = OpenAIAgentsRuntimeAdapter(
                    application.capability_registry,
                    model=model,
                    max_turns=4,
                )
                result = asyncio.run(
                    application.query(
                        QueryRequest(
                            "查看两个时期的学习讨论",
                            ExecutionScope(allowed_session_ids=("qq:100",)),
                            available_capabilities=("get_recent_messages",),
                        )
                    )
                )
                self.assertTrue(result.is_successful)
                artifact = result.answer_artifact
                assert artifact is not None
                self.assertEqual(len(artifact.retrieval_windows), 2)
                conversation = application.read_conversation(result.conversation_id or "")
                self.assertEqual(
                    conversation.messages[-1].answer_artifact.retrieval_windows, artifact.retrieval_windows
                )
                # 最终 Trace 与持久化使用同一投影，不能只保存空的单窗字段。
                event = next(
                    event
                    for event in application.read_trace(result.trace_id).timeline
                    if event.operation == "evidence.prepare.completed"
                )
                self.assertEqual(
                    event.payload["retrieval_windows"], [window.to_dict() for window in artifact.retrieval_windows]
                )
            finally:
                application.close()


    def test_search_result_provenance_reaches_validated_query_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "raw"
            raw.mkdir()
            write_export(
                raw,
                "runtime(100).json",
                [make_message("m1", 1, 1_000, "Alpha was deployed")],
                chat_name="Runtime Session",
                peer_uid=None,
                version="5.5.64",
            )
            application = create_application(root / "runtime.sqlite3")
            try:
                application.import_directory(raw)
                application.rebuild_lexical_index()
                payload = {
                    "content_blocks": [{"block_id": "claim-1", "text": "Alpha was found."}],
                    "citation_bindings": [{"content_block_id": "claim-1", "evidence_ids": ["e1"]}],
                    "evidence_items": [
                        {
                            "evidence_id": "e1",
                            "finding": "Alpha appears in the current result.",
                            "criterion": "A returned canonical message contains the finding.",
                            "sufficiency": "sufficient",
                            "sources": [
                                {
                                    "relation": "supports",
                                    "source": {
                                        "type": "message",
                                        "run_id": "m5-run",
                                        "tool_call_id": "m5-run/tool-call/1",
                                        "tool_result_id": "m5-run/tool-call/1/result",
                                        "result_item_id": "message/qq:100:m1",
                                        "session_id": "qq:100",
                                        "internal_message_id": "qq:100:m1",
                                    },
                                }
                            ],
                        }
                    ],
                    "limitations": [],
                }
                model = ScriptedModel(
                    [
                        ModelStep(
                            output=[
                                function_call(
                                    "search_messages",
                                    {"keyword": "Alpha", "limit": 5},
                                    call_id="provider-call-1",
                                )
                            ]
                        ),
                        ModelStep(output=[assistant_message(json.dumps(payload))]),
                    ]
                )
                runtime = OpenAIAgentsRuntimeAdapter(
                    application.capability_registry,
                    model=model,
                    max_turns=4,
                )
                application._agent_runtime = runtime
                result = asyncio.run(
                    application.query(
                        QueryRequest(
                            "Where is Alpha?",
                            ExecutionScope(allowed_session_ids=("qq:100",), max_results=5),
                            request_id="m5-run",
                            available_capabilities=("search_messages",),
                        )
                    )
                )

                self.assertTrue(result.is_successful)
                self.assertIsNotNone(result.answer_artifact)
                assert result.answer_artifact is not None
                reference = result.answer_artifact.evidence_items[0].sources[0].reference
                self.assertIsInstance(reference, MessageSource)
                assert isinstance(reference, MessageSource)
                self.assertEqual(reference.snapshot.session_display, "Runtime Session")
                self.assertEqual(reference.snapshot.author_display, "Sender")
                self.assertEqual(reference.snapshot.timestamp_ms, 1_000)
                self.assertEqual(result.runtime_result.tool_results[0].tool_result_id, "m5-run/tool-call/1/result")
            finally:
                application.close()

    def test_orchestrator_exposes_degraded_plain_answer_without_fake_artifact_evidence(self) -> None:
        record = _record()

        class InvalidCitationRuntime:
            async def run(self, request: object) -> RuntimeResult:
                return RuntimeResult(
                    final_answer="plain answer after a tool call",
                    provider="test",
                    model="test-model",
                    termination="completed",
                    tool_calls=(),
                    run_id=record.run_id,
                    tool_results=(record,),
                )

        result = asyncio.run(
            QueryOrchestrator(
                InvalidCitationRuntime(),  # type: ignore[arg-type]
                capability_names=("search_messages",),
            ).run(
                QueryRequest(
                    "investigate",
                    ExecutionScope(),
                    request_id=record.run_id,
                    available_capabilities=("search_messages",),
                )
            )
        )
        self.assertIsNotNone(result.answer_artifact)
        self.assertEqual(result.final_answer, "plain answer after a tool call")
        self.assertEqual(result.runtime_answer, "plain answer after a tool call")
        self.assertIsNone(result.finalization_error)
        self.assertEqual(result.finalization_status, "degraded")
        self.assertEqual(result.finalization_diagnostics.dropped_citation_count, 0)

    def test_orchestrator_keeps_malformed_json_as_finalization_failure(self) -> None:
        """Provider 非法 JSON 不能被 Evaluation 或 Finalizer 修补成成功。"""

        record = _record()

        class MalformedJsonRuntime:
            async def run(self, request: object) -> RuntimeResult:
                return RuntimeResult(
                    final_answer='{"content_blocks":[',
                    provider="deepseek",
                    model="deepseek-v4-flash",
                    termination="completed",
                    tool_calls=(),
                    run_id=record.run_id,
                    tool_results=(record,),
                )

        result = asyncio.run(
            QueryOrchestrator(
                MalformedJsonRuntime(),  # type: ignore[arg-type]
                capability_names=("search_messages",),
            ).run(
                QueryRequest(
                    "investigate",
                    ExecutionScope(),
                    request_id=record.run_id,
                    available_capabilities=("search_messages",),
                )
            )
        )

        self.assertFalse(result.is_successful)
        self.assertIsNone(result.answer_artifact)
        self.assertEqual(result.finalization_error.code, "INVALID_ANSWER_ARTIFACT")

    def test_real_query_trace_keeps_structured_failure_path_and_degrades_without_commit_failure(self) -> None:
        """真实 Application 主链保留 citation path，并且只丢弃不匹配的结构化 citation。"""

        scope = ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=900, end_timestamp=1_100)
        record = _record(scope=scope)
        payload = {
            "content_blocks": [{"block_id": "claim-1", "text": "共有 183 条。"}],
            "citation_bindings": [{"content_block_id": "claim-1", "evidence_ids": ["e1"]}],
            "evidence_items": [
                {
                    "evidence_id": "e1",
                    "finding": "错误结构化值。",
                    "criterion": "用于重现真实 citation failure。",
                    "sufficiency": "sufficient",
                    "sources": [
                        {
                            "relation": "supports",
                            "source": {
                                "type": "structured",
                                "run_id": record.run_id,
                                "tool_call_id": record.tool_call_id,
                                "tool_result_id": record.tool_result_id,
                                "source_id": "aggregate:total_count",
                                "locator_kind": "aggregate",
                                "locator": "total_count",
                                "value_snapshot": 183,
                            },
                        }
                    ],
                    "limitations": [],
                }
            ],
            "limitations": [],
        }

        class InvalidStructuredCitationRuntime:
            async def run(self, request: object) -> RuntimeResult:
                return RuntimeResult(
                    final_answer=json.dumps(payload),
                    provider="test",
                    model="test-model",
                    termination="completed",
                    tool_calls=(),
                    run_id=record.run_id,
                    tool_results=(record,),
                )

        with tempfile.TemporaryDirectory() as directory:
            application = create_application(
                Path(directory) / "structured-failure.sqlite3",
                agent_runtime=InvalidStructuredCitationRuntime(),
            )
            try:
                result = asyncio.run(
                    application.query(
                        QueryRequest("重现结构化引用失败", scope),
                    )
                )
                self.assertTrue(result.is_successful)
                self.assertIsNotNone(result.answer_artifact)
                self.assertEqual(result.finalization_status, "degraded")
                self.assertIsNone(result.finalization_error)
                self.assertEqual(
                    result.finalization_diagnostics.error_path,
                    "evidence_items[0].sources[0].source.value_snapshot",
                )
                operations = [event.operation for event in application.read_trace(result.trace_id).timeline]
                self.assertIn("answer.commit.completed", operations)
                failed = next(event for event in application.read_trace(result.trace_id).timeline if event.operation == "citation.validation.completed")
                self.assertEqual(
                    failed.payload["finalization_status"],
                    "degraded",
                )
            finally:
                application.close()

    def test_projection_compaction_emits_defaults_and_preserves_non_default_fields(self) -> None:
        """投影精简通过 message_defaults 去除重复默认值，但保留非默认字段和完整引用身份。"""
        base = _message()
        messages = tuple(
            replace(
                base,
                internal_message_id=f"qq:100:m{i}",
                source_message_id=f"m{i}",
                timestamp=1_000 + i,
                seq=i,
                normalized_content="长正文" * 300 if i == 0 else "项目反馈的完整正文",
            )
            for i in range(6)
        )
        messages = (
            *messages,
            replace(
                base,
                internal_message_id="qq:100:m31",
                source_message_id="m31",
                timestamp=1_031,
                seq=31,
                message_type="image",
                normalized_content="图片资料 https://example.test/figure",
            ),
        )
        data = RetrievalResult(
            query=LexicalQuery(keyword="项目", limit=100, context_before=0, context_after=0),
            filters={},
            strategy="lexical",
            hits=tuple(MessageHit(message, ("项目",), 1.0, "test") for message in messages),
            expanded_messages=(),
            total_hits=len(messages),
            returned_messages=len(messages),
            coverage=Coverage("complete", "canonical_plus_lexical_index"),
            partial=False,
            truncated=False,
            metadata=RetrievalMetadata(filters={}, ordering="test", latency_ms=0),
        )
        envelope = ToolEnvelope("ok", data, {}, None)
        record = build_tool_result_record(
            run_id="run",
            tool_call_id="run/tool-call/1",
            tool_result_id="result",
            tool_name="lexical_search",
            envelope=envelope,
            scope=ExecutionScope(),
        )
        projected = project_tool_result_for_model(envelope, record)
        index_projected = project_tool_result_for_model(envelope, record, detail="index")
        transcript = projected["data"]["transcript"]
        self.assertIn("[m1-1*]", transcript)
        self.assertIn("len=", transcript)
        self.assertIn("(image)", transcript)
        self.assertNotIn("message_defaults", projected["data"])
        self.assertEqual(record.message_items[-1].message.message_type, "image")
        self.assertEqual(record.message_items[-1].urls, ("https://example.test/figure",))
        self.assertEqual(projected["provenance"], index_projected["provenance"])
        self.assertLess(
            index_projected["model_projection"]["estimated_tokens"],
            projected["model_projection"]["estimated_tokens"],
        )

    def test_traced_fatal_finalization_failure_records_citation_error_events(self) -> None:
        """有消息证据时声称 no_result 会触发致命 finalization_error，并在 debug trace 中落盘失败事件。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "raw"
            raw.mkdir()
            write_export(
                raw,
                "discussion(100).json",
                [make_message("m1", 1, 1_768_435_200_000, "Agent 后训练有教程推荐吗？")],
                chat_name="Discussion",
                peer_uid=None,
                version="5.5.64",
            )
            application = create_application(root / "fatal-finalization.sqlite3")
            try:
                application.import_directory(raw)
                application.rebuild_lexical_index()
                model = ScriptedModel(
                    [
                        ModelStep(
                            output=[
                                function_call(
                                    "lexical_search",
                                    {"keyword": "Agent 后训练", "limit": 10, "context_before": 0, "context_after": 0},
                                    call_id="anchor",
                                )
                            ]
                        ),
                        ModelStep(
                            output=[
                                assistant_message(
                                    json.dumps({"kind": "no_result", "summary": "没有推荐。", "limitations": []})
                                )
                            ]
                        ),
                    ]
                )
                application._agent_runtime = OpenAIAgentsRuntimeAdapter(application.capability_registry, model=model)
                result = asyncio.run(
                    application.query(
                        QueryRequest(
                            "Agent后训练有教程推荐吗？",
                            ExecutionScope(max_results=10),
                            available_capabilities=("lexical_search",),
                            trace_profile="debug",
                        )
                    )
                )
                self.assertEqual(result.runtime_result.termination, "completed")
                self.assertFalse(result.is_successful)
                self.assertEqual(result.finalization_status, "failed")
                self.assertIsNotNone(result.finalization_error)
                trace = application.read_trace(result.trace_id)
                operations = [event.operation for event in trace.timeline]
                self.assertIn("citation.validation.failed", operations)
                self.assertIn("answer.finalization.failed", operations)
                self.assertIn("query.failed", operations)
            finally:
                application.close()

    def test_source_summaries_are_deterministic_and_deduplicated(self) -> None:
        """同一 canonical message 即使来自不同 tool provenance 也只显示一次。"""
        from dataclasses import replace

        from trivae.query.evidence import (
            AnswerSourceSummary,
            MessageDisplaySnapshot,
            answer_source_summaries,
        )

        source = MessageSource(
            run_id="run-1",
            tool_call_id="run-1/tool-call/1",
            tool_result_id="run-1/tool-call/1/result",
            result_item_id="message/qq:1:m1",
            session_id="qq:1",
            internal_message_id="qq:1:m1",
            snapshot=MessageDisplaySnapshot(
                session_display="Test chat",
                author_display="Author",
                timestamp_ms=1_700_000_000_000,
                timezone="UTC",
                excerpt="source excerpt",
                excerpt_truncated=False,
                source_message_id="m1",
            ),
        )
        duplicate_source = replace(
            source,
            run_id="run-2",
            tool_call_id="run-2/tool-call/1",
            tool_result_id="run-2/tool-call/1/result",
            result_item_id="message/qq:1:m1-copy",
        )
        artifact = AnswerArtifact(
            content_blocks=(AnswerContentBlock("answer", "bounded answer"),),
            citation_bindings=(CitationBinding("answer", ("e1",)),),
            evidence_items=(
                EvidenceItem("e1", "first finding", "first criterion", "sufficient", (EvidenceSource("supports", source),)),
                EvidenceItem("e2", "second finding", "second criterion", "partial", (EvidenceSource("context", source),)),
                EvidenceItem("e3", "same canonical message", "deduplication", "sufficient", (EvidenceSource("context", duplicate_source),)),
            ),
        )
        summaries = answer_source_summaries(artifact)
        self.assertEqual(len(summaries), 1)
        self.assertIsInstance(summaries[0], AnswerSourceSummary)
        self.assertEqual(summaries[0].index, 1)
        self.assertEqual(summaries[0].evidence_ids, ("e1", "e2", "e3"))
        self.assertEqual(summaries[0].relations, ("supports", "context"))

    def test_inline_citations_compile_valid_handles_strip_unknown_and_restore(self) -> None:
        from trivae.query.evidence.inline_citations import (
            compile_inline_citations_text,
            restore_inline_citation_handles,
        )

        compiled = compile_inline_citations_text(
            "群友提到「跟里面的大牛交流」[m3-5]，并分享 https://github.com/a/m3-5-demo （m3-5、m3-6），忽略 (m99-9) 与 m88-1。",
            {"m3-5": 1, "m3-6": 2},
        )
        self.assertEqual(
            compiled,
            "群友提到「跟里面的大牛交流」[[cite:1]]，并分享 https://github.com/a/m3-5-demo[[cite:1]][[cite:2]]，忽略 与 。",
        )
        restored = restore_inline_citation_handles(compiled, {1: "m3-5", 2: "m3-6"})
        self.assertIn("[m3-5]", restored)
        self.assertIn("[m3-5, m3-6]", restored)

    def test_inline_only_claims_without_sources_pass_strict_finalization_and_compile_message_and_structured(self) -> None:
        scope = ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=900, end_timestamp=1_100)
        record = _record(scope=scope)
        # 复现真实线上故障：正文带未转义英文双引号 + 行内 [m1-1, s1-1]，完全省略 sources 字段。
        raw = '{"claims":[{"text":"群友说"Agent 进入工程化阶段" [m1-1, s1-1]。"}],"limitations":[]}'

        result = finalize_answer_gracefully(raw, run_id=record.run_id, tool_results=(record,), scope=scope)

        self.assertEqual(result.diagnostics.status, "valid")
        self.assertEqual(result.diagnostics.degradation_codes, ("repaired_unescaped_json_quotes",))
        self.assertEqual(result.diagnostics.validated_citation_count, 2)
        assert result.artifact is not None
        self.assertEqual(result.artifact.content_blocks[0].text, '群友说"Agent 进入工程化阶段"[[cite:1]][[cite:2]]。')
        self.assertEqual(len(result.artifact.evidence_items), 1)
        self.assertIsInstance(result.artifact.evidence_items[0].sources[0].reference, MessageSource)
        self.assertIsInstance(result.artifact.evidence_items[0].sources[1].reference, StructuredSource)

    def test_inline_only_forged_handle_is_rejected_strictly_and_stripped_on_degraded_recovery(self) -> None:
        scope = ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=900, end_timestamp=1_100)
        record = _record(scope=scope)

        # 1. 纯伪造行内 handle：strict 拒绝；degraded 丢弃引用且正文 0 残留 [m99-9]
        forged_only = json.dumps({"claims": [{"text": "据称存在某方案 [m99-9]。"}], "limitations": []}, ensure_ascii=False)
        with self.assertRaises(AnswerFinalizationError) as raised:
            finalize_answer(forged_only, run_id=record.run_id, tool_results=(record,), scope=scope)
        self.assertEqual(raised.exception.code, "UNRESOLVED_SOURCE_HANDLE")

        degraded = finalize_answer_gracefully(forged_only, run_id=record.run_id, tool_results=(record,), scope=scope)
        self.assertEqual(degraded.diagnostics.status, "degraded")
        self.assertEqual(degraded.diagnostics.validated_citation_count, 0)
        assert degraded.artifact is not None
        self.assertEqual(degraded.artifact.evidence_items, ())
        self.assertEqual(degraded.artifact.answer_text, "据称存在某方案。")
        self.assertNotIn("m99-9", degraded.artifact.answer_text)

        # 2. 合法 + 伪造混合行内 handle：degraded 保留合法来源编译为 [[cite:1]]，伪造 handle 被清理
        mixed = json.dumps({"claims": [{"text": "实测结论 [m1-1, m99-9]。"}], "limitations": []}, ensure_ascii=False)
        mixed_res = finalize_answer_gracefully(mixed, run_id=record.run_id, tool_results=(record,), scope=scope)
        self.assertEqual(mixed_res.diagnostics.status, "degraded")
        self.assertEqual(mixed_res.diagnostics.validated_citation_count, 1)
        assert mixed_res.artifact is not None
        self.assertEqual(mixed_res.artifact.answer_text, "实测结论[[cite:1]]。")
        self.assertNotIn("m99-9", mixed_res.artifact.answer_text)

    def test_degraded_zero_evidence_artifact_never_leaks_raw_inline_handles(self) -> None:
        scope = ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=900, end_timestamp=1_100)
        record = _record(scope=scope)
        # 无效 finding 导致 recovery 放弃该 evidence，唯一出口仍必须剥离正文中的 [m1-1]
        raw = json.dumps(
            {
                "claims": [{"text": "保留正文 [m1-1]。", "finding": None, "sources": ["m1-1"], "limitations": []}],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        result = finalize_answer_gracefully(raw, run_id=record.run_id, tool_results=(record,), scope=scope)
        self.assertEqual(result.diagnostics.status, "degraded")
        assert result.artifact is not None
        self.assertEqual(result.artifact.evidence_items, ())
        self.assertEqual(result.artifact.answer_text, "保留正文。")

    def test_explicit_source_relation_is_preserved_when_merged_with_inline_handles(self) -> None:
        scope = ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=900, end_timestamp=1_100)
        record = _record(scope=scope)
        raw = json.dumps(
            {
                "claims": [
                    {
                        "text": "该观点有反例 [m1-1] 且统计显示 [s1-1]。",
                        "sources": [{"source_id": "m1-1", "relation": "contradicts"}],
                        "limitations": [],
                    }
                ],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        artifact = finalize_answer(raw, run_id=record.run_id, tool_results=(record,), scope=scope)
        self.assertEqual(artifact.content_blocks[0].text, "该观点有反例[[cite:1]] 且统计显示[[cite:2]]。")
        self.assertEqual(len(artifact.evidence_items[0].sources), 2)
        self.assertEqual(artifact.evidence_items[0].sources[0].relation, "contradicts")
        self.assertEqual(artifact.evidence_items[0].sources[1].relation, "supports")

    def test_model_injected_cite_tokens_are_stripped_and_markdown_indent_preserved(self) -> None:
        scope = ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=900, end_timestamp=1_100)
        record = _record(scope=scope)
        raw = json.dumps(
            {
                "claims": [
                    {"text": "See https://example.com/guide[m1-1].", "limitations": []},
                    {
                        "text": '示例：\n\n    printf "a  b"\n        return 1  \n- See https://example.com/guide[[cite:1]]. [s1-1]。',
                        "limitations": [],
                    },
                ],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        artifact = finalize_answer(raw, run_id=record.run_id, tool_results=(record,), scope=scope)
        self.assertEqual(artifact.content_blocks[0].text, "See https://example.com/guide[[cite:1]].")
        # 紧贴 URL+句号的预写 [[cite:1]] 必须剥离，同时代码块内双空格、缩进和行尾硬换行全部原样保留
        self.assertEqual(
            artifact.content_blocks[1].text,
            '示例：\n\n    printf "a  b"\n        return 1  \n- See https://example.com/guide.[[cite:2]]。',
        )

        # 无工具结果时也剥离预写 [[cite:1]]；正文仅剩 [[cite:1]] 时拒绝而不是回退泄露
        no_tool = finalize_answer("结论 [[cite:1]] 说明。", run_id=None, tool_results=(), scope=scope)
        self.assertEqual(no_tool.answer_text, "结论 说明。")
        cite_only = finalize_answer_gracefully("[[cite:1]]", run_id=None, tool_results=(), scope=scope)
        self.assertEqual(cite_only.diagnostics.status, "failed")
        self.assertIsNone(cite_only.artifact)

    def test_url_citation_and_multipage_same_message_survive_calibration_roundtrip(self) -> None:
        from trivae.query.calibration_evidence import build_calibration_evidence_pack
        from trivae.query.calibration_patch import apply_calibration_patch

        scope = ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=900, end_timestamp=1_100)
        page1_msg = _message(internal_message_id="qq:100:long", content="page-1 https://example.com/resource")
        page2_msg = _message(internal_message_id="qq:100:long", content="page-2 counterexample")
        record1 = ToolResultRecord(
            run_id="run-current",
            tool_call_id="run-current/tool-call/1",
            tool_result_id="run-current/tool-call/1/result",
            tool_name="get_message_context",
            status="ok",
            scope_snapshot=scope_snapshot(scope),
            query_scope_snapshot={"session_ids": ("qq:100",)},
            message_items=(ToolMessageItem("message/qq:100:long", page1_msg, content_offset=0, content_total_chars=200),),
        )
        record2 = ToolResultRecord(
            run_id="run-current",
            tool_call_id="run-current/tool-call/2",
            tool_result_id="run-current/tool-call/2/result",
            tool_name="get_message_context",
            status="ok",
            scope_snapshot=scope_snapshot(scope),
            query_scope_snapshot={"session_ids": ("qq:100",)},
            message_items=(ToolMessageItem("message/qq:100:long", page2_msg, content_offset=100, content_total_chars=200),),
        )
        raw = json.dumps(
            {
                "claims": [
                    {"text": "详见 https://example.com/resource [m1-1]", "limitations": []},
                    {
                        "text": "后半页存在反例 [m2-1]。",
                        "sources": [{"source_id": "m2-1", "relation": "contradicts"}],
                        "limitations": [],
                    },
                    {
                        "text": "同条消息两页引用 [m2-1]。",
                        "sources": [{"source_id": "m1-1", "relation": "context"}],
                        "limitations": [],
                    },
                ],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        first = finalize_answer(raw, run_id="run-current", tool_results=(record1, record2), scope=scope)
        self.assertEqual(first.content_blocks[0].text, "详见 https://example.com/resource[[cite:1]]")
        self.assertEqual(first.content_blocks[1].text, "后半页存在反例[[cite:1]]。")

        _, draft_payload, _, _, _ = build_calibration_evidence_pack(first, (record1, record2))
        claims = draft_payload["claims"]
        assert isinstance(claims, list)
        # URL 还原后必须保留空格，跨 claim 与同 claim 多分页均不丢页
        self.assertEqual(claims[0]["text"], "详见 https://example.com/resource [m1-1]")
        self.assertEqual(claims[1]["text"], "后半页存在反例[m2-1]。")
        self.assertEqual(claims[2]["text"], "同条消息两页引用[m1-1, m2-1]。")

        # 模拟校准器沿用草稿正文并省略 sources 发起 replace，两页与 context 关系都必须保留
        patch_raw = json.dumps(
            {"ok": False, "replace": [{"index": 2, "text": f"补充说明：{claims[2]['text']}"}], "limitations": ["补充范围说明"]},
            ensure_ascii=False,
        )
        patch_kind, patched_json, _ = apply_calibration_patch(patch_raw, draft_payload)
        self.assertEqual(patch_kind, "patched")
        assert patched_json is not None
        second = finalize_answer(patched_json, run_id="run-current", tool_results=(record1, record2), scope=scope)
        self.assertEqual(second.content_blocks[0].text, "详见 https://example.com/resource[[cite:1]]")
        self.assertEqual(second.content_blocks[1].text, "后半页存在反例[[cite:1]]。")
        self.assertEqual(len(second.evidence_items[1].sources), 1)
        self.assertEqual(second.evidence_items[1].sources[0].relation, "contradicts")
        self.assertEqual(second.evidence_items[1].sources[0].reference.tool_result_id, record2.tool_result_id)
        self.assertEqual(
            [(s.reference.tool_result_id, s.relation) for s in second.evidence_items[2].sources],
            [(record1.tool_result_id, "context"), (record2.tool_result_id, "supports")],
        )

    def test_structured_markdown_sections_survive_streaming_finalization_and_calibration(self) -> None:
        from trivae.query.calibration_evidence import build_calibration_evidence_pack
        from trivae.query.calibration_patch import apply_calibration_patch
        from trivae.query.runtime.contracts import RuntimeEvent
        from trivae.query.runtime.prompt import CALIBRATION_AUDIT_PROMPT
        from trivae.query.streaming import QueryStreamAdapter, QueryStreamEvent

        scope = ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=900, end_timestamp=1_100)
        msg1 = _message(internal_message_id="qq:100:m1", content="harness 变轻，参考 https://example.com/harness")
        msg2 = _message(internal_message_id="qq:100:m2", content="沙箱回归 OS 原生原语")
        record = ToolResultRecord(
            run_id="run-current",
            tool_call_id="run-current/tool-call/1",
            tool_result_id="run-current/tool-call/1/result",
            tool_name="lexical_search",
            status="ok",
            scope_snapshot=scope_snapshot(scope),
            query_scope_snapshot={"session_ids": ("qq:100",)},
            message_items=(
                ToolMessageItem("message/qq:100:m1", msg1),
                ToolMessageItem("message/qq:100:m2", msg2),
            ),
        )
        block0 = '核心结论：未来 Agent 架构向"轻 harness、厚沙箱"收敛 [m1-1, m1-2]。'
        block1 = (
            "### 架构与运行层分工\n\n"
            "群内讨论聚焦两条收口方向：\n\n"
            "- **Harness 变轻**：减少常驻提示词，详见 https://example.com/harness [m1-1]\n"
            "- **沙箱变厚**：隔离收敛到 OS 原生原语 [m1-2]\n\n"
            "```python\n"
            "# 代码块里的标题不能被误切分\n"
            "cfg = {'mode': 'sandbox'}\n"
            "```"
        )
        raw = f"\n  {block0}\n\n{block1}  \n"

        # 原生 Markdown 流式透传：跨任意分片边界保留标题、引号与代码块，绝不触发 JSON 解析失败
        stream_events: list[QueryStreamEvent] = []
        adapter = QueryStreamAdapter(stream_events.append, provisional_answer_streaming=True)
        adapter.handle_runtime_event(RuntimeEvent("turn_started", "deepseek", "deepseek-flash", 1))
        seq = 2
        for i in range(0, len(raw), 7):
            adapter.handle_runtime_event(RuntimeEvent("content_delta", "deepseek", "deepseek-flash", seq, text=raw[i : i + 7]))
            seq += 1
        adapter.handle_runtime_event(RuntimeEvent("turn_completed", "deepseek", "deepseek-flash", seq))
        streamed = "".join(ev.content or "" for ev in stream_events if ev.type == "answer.delta")
        self.assertEqual(streamed, f"{block0}\n\n{block1}")

        # Finalization 按 ### 确定性切块并编译行内引用，同时保持代码块与列表完整
        artifact = finalize_answer(raw, run_id="run-current", tool_results=(record,), scope=scope)
        self.assertEqual(len(artifact.content_blocks), 2)
        self.assertEqual(artifact.content_blocks[1].text.splitlines()[0], "### 架构与运行层分工")
        self.assertIn("- **Harness 变轻**：减少常驻提示词，详见 https://example.com/harness[[cite:1]]", artifact.content_blocks[1].text)
        self.assertIn("- **沙箱变厚**：隔离收敛到 OS 原生原语[[cite:2]]", artifact.content_blocks[1].text)
        self.assertIn("# 代码块里的标题不能被误切分", artifact.content_blocks[1].text)

        # Calibration 证据包往返与提示词模板格式化均保持 Markdown 分节完整
        evidence_pack, draft_payload, _, _, _ = build_calibration_evidence_pack(artifact, (record,))
        rendered_prompt = CALIBRATION_AUDIT_PROMPT.format(
            query="未来趋势",
            prior_context="(none)",
            risk_flags="(none)",
            draft_json=json.dumps(draft_payload, ensure_ascii=False),
            evidence_pack=evidence_pack,
        )
        self.assertIn("### 架构与运行层分工", rendered_prompt)
        patch_kind, patched_json, _ = apply_calibration_patch(
            json.dumps({"ok": False, "replace": [{"index": 1, "text": draft_payload["claims"][1]["text"]}]}, ensure_ascii=False),
            draft_payload,
        )
        self.assertEqual(patch_kind, "patched")
        assert patched_json is not None
        final_artifact = finalize_answer(patched_json, run_id="run-current", tool_results=(record,), scope=scope)
        self.assertEqual(final_artifact.content_blocks[1].text, artifact.content_blocks[1].text)

    def test_empty_canonical_excerpt_hydrates_deterministic_placeholder_instead_of_crashing(self) -> None:
        scope = ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=900, end_timestamp=1_100)
        unexpanded_forward = replace(
            _message(internal_message_id="qq:100:fwd-empty", content=""),
            message_type="forward",
            unexpanded_forward_paths=("content.elements[0]",),
        )
        empty_onebot = _message(internal_message_id="qq:100:empty-msg", content="")
        record = ToolResultRecord(
            run_id="run-current",
            tool_call_id="run-current/tool-call/1",
            tool_result_id="run-current/tool-call/1/result",
            tool_name="get_recent_messages",
            status="ok",
            scope_snapshot=scope_snapshot(scope),
            query_scope_snapshot={"session_ids": ("qq:100",)},
            message_items=(
                ToolMessageItem("message/qq:100:fwd-empty", unexpanded_forward),
                ToolMessageItem("message/qq:100:empty-msg", empty_onebot),
            ),
        )
        raw = json.dumps(
            {
                "claims": [
                    {
                        "text": "群里发过一条未展开转发 [m1-1]，还有一条空消息 [m1-2]。",
                        "limitations": [],
                    }
                ],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        artifact = finalize_answer(
            raw,
            run_id="run-current",
            tool_results=(record,),
            scope=scope,
        )
        excerpts = [
            src.reference.snapshot.excerpt
            for item in artifact.evidence_items
            for src in item.sources
            if isinstance(src.reference, MessageSource) and src.reference.snapshot is not None
        ]
        self.assertEqual(excerpts, ["[未展开合并转发]", "[空消息]"])

    def test_native_markdown_finalization_recovery_overflow_and_empty_outcomes(self) -> None:
        """原生 Markdown 回答的切块、>20 引用自动拆段、伪造引用剥离与空结果归类不变量。"""

        scope = ExecutionScope(allowed_session_ids=("qq:100",), start_timestamp=900, end_timestamp=2_000)
        items = tuple(
            ToolMessageItem(
                f"message/qq:100:m{i}",
                _message(internal_message_id=f"qq:100:m{i}", content=f"消息内容 {i}"),
            )
            for i in range(1, 24)
        )
        record = ToolResultRecord(
            run_id="run-md",
            tool_call_id="run-md/tool-call/1",
            tool_result_id="run-md/tool-call/1/result",
            tool_name="hybrid_search",
            status="ok",
            scope_snapshot=scope_snapshot(scope),
            query_scope_snapshot={"session_ids": ("qq:100",)},
            message_items=items,
        )

        # 1. 多节 Markdown：超过 20 个引用的章节自动按空行拆段，每段均有引用时通过 strict 校验
        para_a = "第一批证据：" + " ".join(f"[m1-{i}]" for i in range(1, 13))
        para_b = "第二批证据：" + " ".join(f"[m1-{i}]" for i in range(13, 24))
        md_overflow = f"### 综合梳理\n\n{para_a}\n\n{para_b}"
        artifact = finalize_answer(md_overflow, run_id="run-md", tool_results=(record,), scope=scope)
        self.assertEqual(len(artifact.content_blocks), 2)
        self.assertEqual(len(artifact.evidence_items), 2)
        self.assertEqual(sum(len(ev.sources) for ev in artifact.evidence_items), 23)
        self.assertIn("[[cite:1]]", artifact.content_blocks[0].text)
        self.assertIn("[[cite:23]]", artifact.content_blocks[1].text)
        self.assertNotIn("[m1-", artifact.answer_text)

        # 1b. 无引用的事实章节绝不能静默通过 strict 校验；graceful recovery 标为 degraded 并保留已有合法引用，且校准补丁可正常应用
        from trivae.query.calibration import EvidenceAnswerCalibrator
        from trivae.query.completion import CompletionObservation, CompletionResult
        from trivae.query.contracts import QueryRequest

        md_uncited_section = "### 体验反馈\n\n有群友反馈实际用过 [m1-1]。\n\n### 规模估计\n\n群里至少有 50 人使用。"
        with self.assertRaises(AnswerFinalizationError) as uncited_err:
            finalize_answer(md_uncited_section, run_id="run-md", tool_results=(record,), scope=scope)
        self.assertEqual(uncited_err.exception.code, "MISSING_EVIDENCE")
        degraded_draft = finalize_answer_gracefully(md_uncited_section, run_id="run-md", tool_results=(record,), scope=scope)
        self.assertEqual(degraded_draft.diagnostics.status, "degraded")
        self.assertEqual(degraded_draft.diagnostics.validated_citation_count, 1)

        async def _patch_completion(_prompt: str) -> CompletionResult:
            patch = json.dumps(
                {
                    "ok": False,
                    "replace": [{"index": 0, "text": "### 体验反馈\n\n有一位群友提到实际用过 [m1-1]。"}],
                    "drop": [],
                    "add": [],
                    "limitations": None,
                },
                ensure_ascii=False,
            )
            return CompletionResult(
                patch,
                CompletionObservation(provider="deepseek", model="deepseek-flash", request={}, latency_ms=1.0, finish_reason="stop"),
            )

        calibrator = EvidenceAnswerCalibrator(completion=_patch_completion)
        cal_outcome = asyncio.run(
            calibrator.calibrate(
                request=QueryRequest("有人用过吗", scope),
                draft_finalization=degraded_draft,
                run_id="run-md",
                tool_results=(record,),
            )
        )
        self.assertEqual(cal_outcome.status, "applied")
        assert cal_outcome.finalization.artifact is not None
        self.assertIn("有一位群友提到实际用过", cal_outcome.finalization.artifact.answer_text)

        # 1c. 超过 4000 字的单节 Markdown（含连续无空行长列表）自动拆块且不拆出孤立标题、[[cite:N]] 展开不超 4000 字符上限
        long_bullets = "\n".join(
            f"- 第 {i} 条部署细节：" + ("丙" * 170) + f" [m1-{(i % 23) + 1}]"
            for i in range(26)
        )
        long_md = f"### 部署清单\n\n{long_bullets}"
        self.assertGreater(len(long_md), 4500)
        long_artifact = finalize_answer(long_md, run_id="run-md", tool_results=(record,), scope=scope)
        self.assertGreaterEqual(len(long_artifact.content_blocks), 2)
        self.assertTrue(long_artifact.content_blocks[0].text.startswith("### 部署清单\n\n- "))
        self.assertTrue(all(len(block.text) <= 4000 for block in long_artifact.content_blocks))
        self.assertIn("[[cite:1]]", long_artifact.answer_text)

        # 1d. 以原样 JSON 配置片段（含常见 "kind": "Deployment"）开头的 Markdown 不被误判为旧版结构化 JSON 信封
        for snippet in (
            '{"mode": "sandbox"}\n\n群友分享的沙箱配置示例 [m1-1]。',
            '{"kind": "Deployment", "apiVersion": "apps/v1"}\n\n群友分享的 K8s 配置示例 [m1-1]。',
        ):
            snippet_artifact = finalize_answer(snippet, run_id="run-md", tool_results=(record,), scope=scope)
            self.assertIn("[[cite:1]]", snippet_artifact.answer_text)
            self.assertEqual(len(snippet_artifact.evidence_items), 1)

        # 2. 伪造引用 [m99-99] 在 strict 下必败，在 graceful recovery 下必须被丢弃并从正文彻底剥离，同时保留合法 [m1-1]
        md_forged = "### 结论\n\n合法证据 [m1-1] 与伪造证据 [m99-99]。"
        with self.assertRaises(AnswerFinalizationError) as strict_err:
            finalize_answer(md_forged, run_id="run-md", tool_results=(record,), scope=scope)
        self.assertEqual(strict_err.exception.code, "UNRESOLVED_SOURCE_HANDLE")
        recovered = finalize_answer_gracefully(md_forged, run_id="run-md", tool_results=(record,), scope=scope)
        self.assertIsNone(recovered.error)
        assert recovered.artifact is not None
        self.assertEqual(recovered.diagnostics.status, "degraded")
        self.assertEqual(recovered.diagnostics.dropped_citation_count, 1)
        self.assertEqual(recovered.diagnostics.validated_citation_count, 1)
        self.assertIn("[[cite:1]]", recovered.artifact.answer_text)
        self.assertNotIn("m99-99", recovered.artifact.answer_text)

        # 3. 经 Host 验证的完整空检索窗口：纯 Markdown 无句柄归类为合法 no_result
        empty_complete = ToolResultRecord(
            run_id="run-md",
            tool_call_id="run-md/tool-call/2",
            tool_result_id="run-md/tool-call/2/result",
            tool_name="get_recent_messages",
            status="ok",
            scope_snapshot=scope_snapshot(scope),
            query_scope_snapshot={"session_ids": ("qq:100",), "coverage": {"status": "complete", "basis": "canonical_store"}},
            message_items=(),
        )
        no_res = finalize_answer("所选时间范围内未检索到任何发言。", run_id="run-md", tool_results=(empty_complete,), scope=scope)
        self.assertEqual(len(no_res.content_blocks), 1)
        self.assertEqual(no_res.content_blocks[0].block_id, "answer")
        self.assertEqual(no_res.evidence_items, ())

        # 4. 不完整空检索：纯 Markdown 无句柄归类为合法 insufficient_evidence
        empty_partial = ToolResultRecord(
            run_id="run-md",
            tool_call_id="run-md/tool-call/3",
            tool_result_id="run-md/tool-call/3/result",
            tool_name="lexical_search",
            status="partial",
            scope_snapshot=scope_snapshot(scope),
            query_scope_snapshot={"session_ids": ("qq:100",), "coverage": {"status": "partial", "basis": "canonical_store"}},
            message_items=(),
            limitations=("coverage:partial",),
        )
        insuff = finalize_answer("当前可恢复记录中未检索到匹配内容。", run_id="run-md", tool_results=(empty_partial,), scope=scope)
        self.assertEqual(len(insuff.content_blocks), 1)
        self.assertEqual(insuff.content_blocks[0].block_id, "insufficient-evidence")
        self.assertIn("insufficient_evidence", insuff.limitations)

        # 5. 超 20 引用无标题长答复：贪心合段并把粗体小标题与收尾总结绑定到相邻有引用段落，不误触发 MISSING_EVIDENCE
        md_over_20 = (
            "先说结论：群里反馈比较集中，下面分两块整理。\n\n"
            "**群里实际用过的几类问法**\n\n"
            + "- 第一类：" + " ".join(f"[m1-{i}]" for i in range(1, 13)) + "\n\n"
            "**分寸和避雷**\n\n"
            + "- 第二类：" + " ".join(f"[m1-{i}]" for i in range(13, 24)) + "\n\n"
            "所以综合来看，按具体岗位临场调整即可。"
        )
        packed_artifact = finalize_answer(md_over_20, run_id="run-md", tool_results=(record,), scope=scope)
        self.assertEqual(len(packed_artifact.content_blocks), 2)
        self.assertEqual(len(packed_artifact.evidence_items), 2)
        self.assertIn("**群里实际用过的几类问法**", packed_artifact.content_blocks[0].text)
        self.assertIn("**分寸和避雷**", packed_artifact.content_blocks[1].text)
        self.assertIn("按具体岗位临场调整即可", packed_artifact.content_blocks[1].text)
        self.assertEqual(sum(len(ev.sources) for ev in packed_artifact.evidence_items), 23)

        # 6. 首个标题前的短小无引用总领导语并入紧随的有引用首节；独立无引用章节与超长无引用导语仍严格拒绝
        md_with_lead = (
            "本周没有新讨论，最近一轮相关聊天集中在 12 月上旬。\n\n"
            "## 最近这轮的评价\n\n"
            "群友觉得这套方案偏重但值得参考 [m1-1, m1-2]。\n\n"
            "## 更早的讨论\n\n"
            "也有人给出落地裁剪建议 [m1-3]。"
        )
        lead_artifact = finalize_answer(md_with_lead, run_id="run-md", tool_results=(record,), scope=scope)
        self.assertEqual(len(lead_artifact.content_blocks), 2)
        self.assertEqual(len(lead_artifact.evidence_items), 2)
        self.assertIn("最近一轮相关聊天集中在 12 月上旬", lead_artifact.content_blocks[0].text)
        self.assertIn("## 最近这轮的评价", lead_artifact.content_blocks[0].text)

        md_uncited_heading = "## 概览\n\n这一节完全没有引用。\n\n## 详情\n\n这里有引用 [m1-1]。"
        with self.assertRaises(AnswerFinalizationError) as uncited_heading_err:
            finalize_answer(md_uncited_heading, run_id="run-md", tool_results=(record,), scope=scope)
        self.assertEqual(uncited_heading_err.exception.code, "MISSING_EVIDENCE")

        md_long_uncited_lead = ("这里是一段没有标注来源的冗长背景说明。" * 30) + "\n\n## 详情\n\n有来源 [m1-1]。"
        with self.assertRaises(AnswerFinalizationError) as long_lead_err:
            finalize_answer(md_long_uncited_lead, run_id="run-md", tool_results=(record,), scope=scope)
        self.assertEqual(long_lead_err.exception.code, "MISSING_EVIDENCE")


if __name__ == "__main__":
    unittest.main()
