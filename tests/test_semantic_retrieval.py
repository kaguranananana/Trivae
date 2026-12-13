from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from tests.test_ingestion import make_message, write_export
from trivae.bootstrap.application import create_application
from trivae.capabilities import ExecutionScope, SemanticSearchInput
from trivae.observability.collector import TraceCollector
from trivae.observability.projection import project_trace
from trivae.query.evidence import build_tool_result_record
from trivae.retrieval.semantic.chunking import SemanticChunker
from trivae.retrieval.semantic.contracts import (
    EmbeddingModelIdentity,
    SemanticEmbeddingError,
    SemanticIndexIdentity,
    SemanticIndexStatusReport,
    SemanticMessage,
    SemanticQueryError,
    SemanticRetrievalResult,
)
from trivae.retrieval.semantic.embedding import SentenceTransformerEmbeddingProvider
from trivae.retrieval.semantic.embedding_api import (
    OpenAICompatibleEmbeddingProvider,
    create_embedding_provider,
)


class _DeterministicProvider:
    """用固定三维向量验证索引链路，不把 fixture 误称为模型质量评测。"""

    identity = EmbeddingModelIdentity(
        provider="test-provider",
        model="semantic-fixture",
        dimension=3,
        pooling="last_token",
        normalized=True,
        query_instruction="fixture retrieval instruction",
    )
    document_batch_size = 8

    def __init__(self) -> None:
        self.document_batches: list[tuple[str, ...]] = []
        self.query_texts: list[str] = []

    def preload(self) -> None:
        """确定性 fixture 没有模型资源，但遵守显式加载计时 contract。"""

    def embed_documents(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
        """让包含 budget 的 child 与 query 对齐，其余 child 使用正交向量。"""

        self.document_batches.append(tuple(texts))
        return tuple((1.0, 0.0, 0.0) if "budget" in text else (0.0, 1.0, 0.0) for text in texts)

    def embed_query(self, text: str) -> tuple[float, ...]:
        """固定 query 向量，只用于验证 score/range/citation 主链路。"""

        self.query_texts.append(text)
        return (1.0, 0.0, 0.0)


def _semantic_message(message_id: str, timestamp: int, content: str, *, sender: str = "Alice") -> SemanticMessage:
    """构造不依赖 SQLite 的 chunker projection。"""

    return SemanticMessage(
        internal_message_id=message_id,
        session_id="session-1",
        session_display="Semantic Fixture",
        sender_name=sender,
        sender_user_id="u-1",
        timestamp=timestamp,
        message_type="text",
        normalized_content=content,
        system=False,
        recalled=False,
    )


def _write_semantic_fixture(root: Path) -> Path:
    """写入两个有时间间隔的 parent，确保测试覆盖 range metadata。"""

    raw = root / "raw"
    raw.mkdir()
    base = 1_768_435_200_000
    write_export(
        raw,
        "semantic(100).json",
        [
            make_message("m1", 1, base, "budget plan " + "detail " * 30),
            make_message(
                "m2",
                2,
                base + 2 * 60 * 60 * 1000,
                "meeting notes " + "detail " * 30,
                sender_uid="u_other",
            ),
        ],
        chat_name="Semantic Fixture",
        peer_uid=None,
        version="5.5.64",
    )
    return raw


class SemanticRetrievalTests(unittest.TestCase):
    """验证 semantic vertical slice 的 deterministic contract 和失败边界。"""

    def test_chunker_preserves_void_range_but_excludes_void_text(self) -> None:
        """semantic void 仍参与 canonical range，embedding input 只保留有效正文。"""

        chunker = SemanticChunker()
        result = chunker.chunk(
            (
                _semantic_message("m1", 1_000, "好"),
                _semantic_message("m2", 1_500, "[图片:x.png]", sender="Alice"),
                _semantic_message("m3", 2_000, "预算计划 " + "细节 " * 30),
            )
        )
        self.assertEqual(len(result.chunks), 1)
        chunk = result.chunks[0]
        self.assertEqual(chunk.message_count, 3)
        self.assertIn("预算计划", chunk.embedding_input)
        self.assertNotIn("好", chunk.embedding_input)
        self.assertNotIn("图片:x.png", chunk.embedding_input)
        self.assertIn("[来源]", chunk.embedding_input)
        self.assertIn("[时间范围]", chunk.embedding_input)
        self.assertIn("[参与者]", chunk.embedding_input)

    def test_sentence_transformer_provider_applies_query_instruction_and_validates_shape(self) -> None:
        """provider 只给 query 加 instruction，并对 dimension/normalization 做显式校验。"""

        calls: list[tuple[tuple[str, ...], dict[str, object]]] = []

        class Model:
            def encode(self, texts: list[str], **kwargs: object) -> list[list[float]]:
                calls.append((tuple(texts), kwargs))
                # 模拟 Qwen bfloat16 Normalize 的微小范数误差，provider 应修正而不是放宽校验。
                return [[1.0024, 0.0, 0.0] for _ in texts]

        provider = SentenceTransformerEmbeddingProvider(
            model="fixture/model",
            dimension=3,
            model_loader=lambda _: Model(),
        )
        provider.embed_documents(("document",))
        provider.embed_query("question")
        self.assertEqual(calls[0][0], ("document",))
        self.assertTrue(calls[1][0][0].startswith("Instruct: "))
        self.assertIn("Query: question", calls[1][0][0])
        self.assertTrue(calls[1][1]["normalize_embeddings"])
        normalized = provider.embed_query("question")
        self.assertAlmostEqual(sum(value * value for value in normalized) ** 0.5, 1.0, places=6)

    def test_sentence_transformer_provider_bounds_real_mps_cache_growth(self) -> None:
        """连续 document batches 按固定间隔释放空闲 MPS cache，CPU provider 不走该路径。"""

        releases: list[str] = []

        class Model:
            device = SimpleNamespace(type="mps")

            def encode(self, texts: list[str], **kwargs: object) -> list[list[float]]:
                return [[1.0, 0.0, 0.0] for _ in texts]

        provider = SentenceTransformerEmbeddingProvider(
            model="fixture/model",
            dimension=3,
            mps_cache_release_interval=2,
            model_loader=lambda _: Model(),
        )
        fake_torch = SimpleNamespace(
            mps=SimpleNamespace(empty_cache=lambda: releases.append("released"))
        )
        with patch(
            "trivae.retrieval.semantic.embedding.importlib.import_module",
            return_value=fake_torch,
        ):
            provider.embed_documents(("first batch",))
            self.assertEqual(releases, [])
            provider.embed_documents(("second batch",))
            self.assertEqual(releases, ["released"])
            provider.embed_query("query")
            self.assertEqual(releases, ["released", "released"])

    def test_sentence_transformer_provider_load_failure_preserves_original_exception_text(self) -> None:
        """model loader 抛出的底层异常文本必须完整进入 SemanticEmbeddingError message。"""

        def failing_loader(_: str) -> object:
            raise ValueError("hub download failed: connection reset by peer")

        provider = SentenceTransformerEmbeddingProvider(
            model="fixture/model",
            dimension=3,
            model_loader=failing_loader,
        )
        with self.assertRaises(SemanticEmbeddingError) as caught:
            provider.embed_query("question")
        self.assertIn("ValueError", str(caught.exception))
        self.assertIn("hub download failed: connection reset by peer", str(caught.exception))

    def test_sentence_transformer_provider_encode_failure_preserves_original_exception_text(self) -> None:
        """encode 阶段抛出的底层异常文本必须完整进入 SemanticEmbeddingError message。"""

        class Model:
            def encode(self, texts: list[str], **kwargs: object) -> list[list[float]]:
                raise RuntimeError("CUDA error: device-side assert triggered")

        provider = SentenceTransformerEmbeddingProvider(
            model="fixture/model",
            dimension=3,
            model_loader=lambda _: Model(),
        )
        with self.assertRaises(SemanticEmbeddingError) as caught:
            provider.embed_documents(("document",))
        self.assertIn("RuntimeError", str(caught.exception))
        self.assertIn("CUDA error: device-side assert triggered", str(caught.exception))

    def test_index_identity_rejects_secret_fields_without_hashing(self) -> None:
        """identity 使用可读 JSON，secret 字段在构造时直接失败。"""

        with self.assertRaises(SemanticQueryError):
            SemanticIndexIdentity(
                database_identity="fixture.sqlite3",
                embedding=EmbeddingModelIdentity("provider", "model", 3, "last_token", True, "instruction"),
                chunker_version="v1",
                chunker_config={"api_key": "must-not-enter-identity"},
            )
        with self.assertRaises(SemanticQueryError):
            SemanticIndexIdentity(
                database_identity="fixture.sqlite3",
                embedding=EmbeddingModelIdentity("provider", "model", 3, "last_token", True, "instruction"),
                chunker_version="v1",
                chunker_config={"secret": "must-not-enter-identity"},
            )

    def test_application_builds_independent_semantic_index_and_recovers_canonical_messages(self) -> None:
        """builder、vec0、semantic tool 和 current-run evidence 共享同一 canonical range。"""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw = _write_semantic_fixture(root)
            database_path = root / "app.sqlite3"
            provider = _DeterministicProvider()
            with create_application(database_path, semantic_provider=provider) as application:
                application.import_directory(raw)
                stats = application.rebuild_semantic_index()
                repeated_stats = application.rebuild_semantic_index()
                integrity = application.validate_semantic_index()
                envelope = application.invoke_tool(
                    "semantic_search",
                    SemanticSearchInput(
                        query="how was the budget planned",
                        session_ids=("qq:100",),
                        limit=1,
                        context_before=0,
                        context_after=0,
                    ),
                    ExecutionScope(allowed_session_ids=("qq:100",), max_results=1),
                )

                self.assertEqual(stats.status, "completed")
                self.assertEqual(repeated_stats.status, "completed")
                self.assertEqual(stats.eligible_message_count, 2)
                self.assertEqual(stats.semantic_void_message_count, 0)
                self.assertEqual(stats.parent_count, 2)
                self.assertEqual(stats.chunk_count, 2)
                self.assertEqual(stats.embedding_count, 2)
                self.assertEqual(stats.embedding_batch_size, 8)
                # 两个时间分隔的 Parent 共享一个 batch，避免真实模型逐 Parent 低利用率调用。
                self.assertEqual(stats.embedding_batch_count, 1)
                self.assertEqual([len(batch) for batch in provider.document_batches[:1]], [2])
                self.assertGreater(stats.index_size_bytes, 0)
                self.assertEqual(integrity.status, "valid")
                self.assertEqual(integrity.metadata_chunk_count, 2)
                self.assertEqual(integrity.vector_count, 2)
                self.assertEqual(integrity.missing_vector_count, 0)
                self.assertEqual(integrity.orphan_vector_count, 0)
                self.assertEqual(integrity.sampled_range_count, 2)
                self.assertEqual(integrity.recovered_range_count, 2)
                self.assertEqual(envelope.status, "ok")
                self.assertIsInstance(envelope.data, SemanticRetrievalResult)
                assert isinstance(envelope.data, SemanticRetrievalResult)
                self.assertEqual(envelope.data.hits[0].start_message_id, "qq:100:m1")
                self.assertEqual([message.internal_message_id for message in envelope.data.expanded_messages], ["qq:100:m1"])
                self.assertIn("index_identity", envelope.data.metadata.details)

                record = build_tool_result_record(
                    run_id="run-fixture",
                    tool_call_id="run-fixture/tool-call/1",
                    tool_result_id="run-fixture/tool-call/1/result",
                    tool_name="semantic_search",
                    envelope=envelope,
                    scope=ExecutionScope(allowed_session_ids=("qq:100",), max_results=1),
                )
                self.assertEqual([item.message.internal_message_id for item in record.message_items], ["qq:100:m1"])
                self.assertNotIn("chunk_id", record.to_model_provenance())

            # 重开进程边界后继续验证同一 derived index，而不是依赖内存状态。
            with create_application(database_path, semantic_provider=_DeterministicProvider()) as reopened:
                self.assertEqual(reopened.semantic_index_status().status, "completed")
                self.assertEqual(reopened.validate_semantic_index().status, "valid")

    def test_builder_coalesces_chunks_across_parent_boundaries(self) -> None:
        """大量小 Parent 必须填满 provider batch，同时保持最终 canonical watermark。"""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw = root / "raw"
            raw.mkdir()
            base = 1_768_435_200_000
            # 两小时 gap 强制形成十个 Parent；每个 Parent 只产生一个 child。
            write_export(
                raw,
                "semantic-batches(100).json",
                [
                    make_message(
                        f"batch-{index}",
                        index,
                        base + index * 2 * 60 * 60 * 1000,
                        f"batch marker {index} " + "detail " * 30,
                    )
                    for index in range(10)
                ],
                chat_name="Semantic Batch Fixture",
                peer_uid=None,
                version="5.5.64",
            )
            provider = _DeterministicProvider()
            with create_application(root / "app.sqlite3", semantic_provider=provider) as application:
                application.import_directory(raw)
                stats = application.rebuild_semantic_index()

            self.assertEqual(stats.status, "completed")
            self.assertEqual(stats.indexed_message_count, 10)
            self.assertEqual(stats.parent_count, 10)
            self.assertEqual(stats.chunk_count, 10)
            self.assertEqual(stats.embedding_batch_count, 2)
            self.assertEqual([len(batch) for batch in provider.document_batches], [8, 2])

    def test_builder_isolates_long_embedding_input_from_short_batch(self) -> None:
        """真实长文本不得把七个短文本一起 padding 到 MPS 高峰。"""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw = root / "raw"
            raw.mkdir()
            base = 1_768_435_200_000
            contents = (
                "long input " * 400,
                *(f"short marker {index} " + "detail " * 30 for index in range(7)),
            )
            write_export(
                raw,
                "semantic-long-batch(100).json",
                [
                    make_message(
                        f"long-batch-{index}",
                        index,
                        base + index * 2 * 60 * 60 * 1000,
                        content,
                    )
                    for index, content in enumerate(contents)
                ],
                chat_name="Semantic Long Batch Fixture",
                peer_uid=None,
                version="5.5.64",
            )
            provider = _DeterministicProvider()
            with create_application(root / "app.sqlite3", semantic_provider=provider) as application:
                application.import_directory(raw)
                stats = application.rebuild_semantic_index()

            self.assertEqual(stats.status, "completed")
            self.assertEqual(stats.chunk_count, 8)
            self.assertEqual(stats.embedding_batch_count, 2)
            self.assertEqual([len(batch) for batch in provider.document_batches], [1, 7])
            self.assertGreater(len(provider.document_batches[0][0]), 2048)
            self.assertLess(max(map(len, provider.document_batches[1])), 2048)

    def test_interrupted_rebuild_records_failed_terminal_state(self) -> None:
        """可捕获的 Ctrl+C 不能让已退出进程永久遗留 building 状态。"""

        class InterruptedProvider(_DeterministicProvider):
            def embed_documents(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
                raise KeyboardInterrupt

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw = _write_semantic_fixture(root)
            with create_application(root / "app.sqlite3", semantic_provider=InterruptedProvider()) as application:
                application.import_directory(raw)
                with self.assertRaises(KeyboardInterrupt):
                    application.rebuild_semantic_index()
                status = application.semantic_index_status()

            self.assertEqual(status.status, "failed")
            self.assertEqual(status.last_error, "KeyboardInterrupt")

    def test_void_only_parents_advance_progress_without_embedding(self) -> None:
        """零 child Parent 不调用模型，但仍计入完整 canonical watermark。"""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw = root / "raw"
            raw.mkdir()
            base = 1_768_435_200_000
            contents = ("好", *(f"valid marker {index} " + "detail " * 30 for index in range(8)), "[图片:x.png]")
            write_export(
                raw,
                "semantic-void-progress(100).json",
                [
                    make_message(
                        f"void-progress-{index}",
                        index,
                        base + index * 2 * 60 * 60 * 1000,
                        content,
                    )
                    for index, content in enumerate(contents)
                ],
                chat_name="Semantic Void Progress Fixture",
                peer_uid=None,
                version="5.5.64",
            )
            provider = _DeterministicProvider()
            with create_application(root / "app.sqlite3", semantic_provider=provider) as application:
                application.import_directory(raw)
                stats = application.rebuild_semantic_index()

            self.assertEqual(stats.status, "completed")
            self.assertEqual(stats.indexed_message_count, 10)
            self.assertEqual(stats.semantic_void_message_count, 2)
            self.assertEqual(stats.chunk_count, 8)
            self.assertEqual(stats.embedding_batch_count, 1)
            self.assertEqual([len(batch) for batch in provider.document_batches], [8])

    def test_application_status_distinguishes_missing_completed_and_stale_index(self) -> None:
        """运维 facade 必须把未建、可用和 canonical 漂移分别投影出来。"""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw = _write_semantic_fixture(root)
            with create_application(root / "app.sqlite3", semantic_provider=_DeterministicProvider()) as application:
                application.import_directory(raw)
                missing = application.semantic_index_status()
                self.assertEqual(missing.status, "missing")
                self.assertEqual(missing.canonical_message_count, 2)

                application.rebuild_semantic_index()
                completed = application.semantic_index_status()
                self.assertEqual(completed.status, "completed")
                self.assertEqual(completed.indexed_message_count, 2)
                self.assertEqual(completed.chunk_count, 2)

                write_export(
                    raw,
                    "semantic-status-followup(100).json",
                    [make_message("m3", 3, 1_768_435_200_000 + 4 * 60 * 60 * 1000, "follow-up")],
                    chat_name="Semantic Fixture",
                    peer_uid=None,
                    version="5.5.64",
                )
                application.import_directory(raw)
                stale = application.semantic_index_status()
                self.assertEqual(stale.status, "stale")
                self.assertEqual(stale.canonical_message_count, 3)
                self.assertEqual(stale.indexed_message_count, 2)
                self.assertEqual(stale.to_dict()["persisted_identity"], completed.to_dict()["persisted_identity"])

    def test_semantic_index_not_ready_and_stale_are_explicit_tool_errors(self) -> None:
        """未构建和 canonical 漂移都不能静默回到 lexical。"""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw = _write_semantic_fixture(root)
            provider = _DeterministicProvider()
            with create_application(root / "app.sqlite3", semantic_provider=provider) as application:
                application.import_directory(raw)
                request = SemanticSearchInput(query="budget", session_ids=("qq:100",), limit=1)
                scope = ExecutionScope(allowed_session_ids=("qq:100",), max_results=1)
                not_ready = application.invoke_tool("semantic_search", request, scope)
                self.assertEqual(not_ready.error.code, "SEMANTIC_INDEX_NOT_READY")

                # hybrid_search 在向量索引尚未建立时保留 FTS5 词法命中，并显式标为 partial + unavailable。
                from trivae.capabilities.contracts import HybridSearchInput
                from trivae.retrieval.hybrid import HybridRetrievalResult

                application.rebuild_lexical_index()
                hybrid_not_ready = application.invoke_tool(
                    "hybrid_search",
                    HybridSearchInput(query="budget", keyword="budget", session_ids=("qq:100",), limit=5),
                    ExecutionScope(allowed_session_ids=("qq:100",), max_results=5),
                )
                self.assertEqual(hybrid_not_ready.status, "partial")
                self.assertIsNone(hybrid_not_ready.error)
                assert isinstance(hybrid_not_ready.data, HybridRetrievalResult)
                self.assertEqual(hybrid_not_ready.data.semantic_hit_count, 0)
                self.assertGreaterEqual(hybrid_not_ready.data.lexical_hit_count, 1)
                self.assertIn("semantic_index_unavailable", hybrid_not_ready.data.coverage.known_gaps)
                self.assertTrue(hybrid_not_ready.data.metadata.details["semantic_degraded"])
                self.assertEqual(hybrid_not_ready.data.metadata.details["semantic_error_code"], "SEMANTIC_INDEX_NOT_READY")

                assert application._semantic_index is not None
                assert application._semantic_builder is not None
                application._semantic_index.start_rebuild(
                    application._semantic_builder.identity,
                    canonical_message_count=2,
                )
                building = application.invoke_tool("semantic_search", request, scope)
                self.assertEqual(building.error.code, "SEMANTIC_INDEX_NOT_READY")
                self.assertEqual(provider.query_texts, [])
                # 构建进行中即使主库已有新消息写入，状态报告仍须保持 building 而非被覆盖成 stale。
                building_status = SemanticIndexStatusReport.from_state(
                    application._semantic_builder.identity,
                    application._semantic_index.state(),
                    canonical_message_count=3,
                    canonical_revision=999,
                )
                self.assertEqual(building_status.status, "building")

                application.rebuild_semantic_index()
                application.rebuild_lexical_index()
                write_export(
                    raw,
                    "semantic-followup(100).json",
                    [make_message("m3", 3, 1_768_435_200_000 + 3 * 60 * 60 * 1000, "budget hot tail live detail")],
                    chat_name="Semantic Fixture",
                    peer_uid=None,
                    version="5.5.64",
                )
                application.import_directory(raw)
                application.rebuild_lexical_index()

                # 追加新消息形成的热尾滞后允许继续召回历史向量，但必须显式标为 partial + lagging_tail。
                lagging = application.invoke_tool("semantic_search", request, scope)
                self.assertEqual(lagging.status, "partial")
                self.assertIsNone(lagging.error)
                assert isinstance(lagging.data, SemanticRetrievalResult)
                self.assertEqual(lagging.data.coverage.status, "partial")
                self.assertIn("semantic_index_lagging_tail", lagging.data.coverage.known_gaps)
                self.assertTrue(lagging.data.metadata.details["semantic_index_lagging"])
                self.assertEqual(lagging.data.metadata.details["semantic_lag_message_count"], 1)

                # hybrid_search 同时融合历史向量与实时 FTS5，新消息 m3 也能立即命中。
                from trivae.capabilities.contracts import HybridSearchInput
                from trivae.retrieval.hybrid import HybridRetrievalResult

                collector = TraceCollector(application._trace_store, trace_id="hybrid-timing", request_id="hybrid")
                hybrid = application.capability_registry.invoke(
                    "hybrid_search",
                    HybridSearchInput(query="budget", keyword="hot tail", session_ids=("qq:100",), limit=5, context_after=1),
                    ExecutionScope(allowed_session_ids=("qq:100",), max_results=5),
                    trace_context=collector.operation_context("query").child("tool:hybrid"),
                )
                self.assertEqual(hybrid.status, "partial")
                self.assertIsNone(hybrid.error)
                assert isinstance(hybrid.data, HybridRetrievalResult)
                self.assertIn("semantic_index_lagging_tail", hybrid.data.coverage.known_gaps)
                self.assertTrue(hybrid.data.metadata.details["semantic_index_lagging"])
                self.assertIn("qq:100:m3", hybrid.data.primary_message_ids)

                trace = project_trace(application._trace_store.read_trace("hybrid-timing"))
                payload = next(e.payload for e in trace.timeline if e.operation == "retrieval.search.completed")
                timings = payload["stage_timings_ms"]
                assert timings == hybrid.data.metadata.stage_timings_ms
                assert {"parallel", "fusion", "context", "coverage"} <= timings.keys()
                assert {"count", "rank_and_read", "context", "forward_gaps", "total"} == timings["lexical"].keys()
                assert {
                    "freshness", "embedding", "dense_search", "recovery", "ranking", "context", "forward_gaps", "total"
                } == timings["semantic"].keys()
                for branch in ("lexical", "semantic"):
                    durations = timings[branch]
                    assert all(ms >= 0 for ms in durations.values())
                    assert durations["total"] <= timings["parallel"] <= hybrid.data.metadata.latency_ms

                # 增量更新后恢复完全同步；但原地篡改或删行回退依然必须显式报 SEMANTIC_INDEX_STALE。
                application.update_semantic_index()
                synced = application.invoke_tool("semantic_search", request, scope)
                self.assertEqual(synced.status, "ok")
                assert isinstance(synced.data, SemanticRetrievalResult)
                self.assertFalse(synced.data.metadata.details["semantic_index_lagging"])

                application.store.connection.execute(
                    "UPDATE messages SET content_text = 'mutated budget text' WHERE internal_message_id = 'qq:100:m1'"
                )
                application.store.connection.commit()
                mutated = application.invoke_tool("semantic_search", request, scope)
                self.assertEqual(mutated.error.code, "SEMANTIC_INDEX_STALE")

                # 修改旧消息后再追加新消息（净增 1 条），也不能掩盖旧消息变更。
                pre_mutate_rev = application.semantic_index_status().indexed_canonical_revision
                assert pre_mutate_rev is not None
                write_export(
                    raw,
                    "semantic-after-mutate(100).json",
                    [make_message("m4", 4, 1_768_435_200_000 + 4 * 60 * 60 * 1000, "append after mutate " + "x " * 20)],
                    chat_name="Semantic Fixture",
                    peer_uid=None,
                    version="5.5.64",
                )
                application.import_directory(raw)
                self.assertIsNone(
                    application.read_repository.append_only_session_min_timestamps(
                        pre_mutate_rev,
                        application.read_repository.canonical_revision(),
                    )
                )
                mutated_then_append = application.invoke_tool("semantic_search", request, scope)
                self.assertEqual(mutated_then_append.error.code, "SEMANTIC_INDEX_STALE")

                # 重新同步后，向已索引区间 [m1, m4] 中间补录迟到消息必须判 stale，避免范围恢复报错。
                application.rebuild_semantic_index()
                write_export(
                    raw,
                    "semantic-late-backfill(100).json",
                    [make_message("m_mid", 2, 1_768_435_200_000 + 30 * 60 * 1000, "late backfill inside range")],
                    chat_name="Semantic Fixture",
                    peer_uid=None,
                    version="5.5.64",
                )
                application.import_directory(raw)
                late_backfill = application.invoke_tool("semantic_search", request, scope)
                self.assertEqual(late_backfill.error.code, "SEMANTIC_INDEX_STALE")

                application.rebuild_semantic_index()
                for tbl in ("message_sources", "message_variants", "messages"):
                    application.store.connection.execute(
                        f"DELETE FROM {tbl} WHERE internal_message_id = 'qq:100:m4'"
                    )
                application.store.connection.commit()
                shrank = application.invoke_tool("semantic_search", request, scope)
                self.assertEqual(shrank.error.code, "SEMANTIC_INDEX_STALE")

                # 回归：已索引区间之后到达的热尾消息被撤回/更新时，不污染已索引 chunk，仍允许 lagging_tail。
                application.rebuild_semantic_index()
                application.rebuild_lexical_index()
                write_export(
                    raw,
                    "semantic-hot-tail-recall(100).json",
                    [make_message("m5", 5, 1_768_435_200_000 + 5 * 60 * 60 * 1000, "hot tail recallable budget msg")],
                    chat_name="Semantic Fixture",
                    peer_uid=None,
                    version="5.5.64",
                )
                application.import_directory(raw)
                application.store.connection.execute(
                    "UPDATE messages SET recalled = 1 WHERE internal_message_id = 'qq:100:m5'"
                )
                application.store.connection.commit()
                application.rebuild_lexical_index()
                recalled_tail = application.invoke_tool("semantic_search", request, scope)
                self.assertEqual(recalled_tail.status, "partial")
                self.assertIsNone(recalled_tail.error)
                assert isinstance(recalled_tail.data, SemanticRetrievalResult)
                self.assertIn("semantic_index_lagging_tail", recalled_tail.data.coverage.known_gaps)

                # 回归：当已索引区间被修改导致 SEMANTIC_INDEX_STALE 时，semantic_search 保持显式报错，
                # 但 hybrid_search 必须保留 FTS5 词法结果并显式标记 partial + semantic_degraded。
                application.store.connection.execute(
                    "UPDATE messages SET content_text = 'mutated indexed budget note' WHERE internal_message_id = 'qq:100:m1'"
                )
                application.store.connection.commit()
                application.rebuild_lexical_index()
                still_stale = application.invoke_tool("semantic_search", request, scope)
                self.assertEqual(still_stale.error.code, "SEMANTIC_INDEX_STALE")

                degraded_hybrid = application.invoke_tool(
                    "hybrid_search",
                    HybridSearchInput(query="budget", keyword="mutated", session_ids=("qq:100",), limit=5),
                    ExecutionScope(allowed_session_ids=("qq:100",), max_results=5),
                )
                self.assertEqual(degraded_hybrid.status, "partial")
                self.assertIsNone(degraded_hybrid.error)
                assert isinstance(degraded_hybrid.data, HybridRetrievalResult)
                degraded_timings = degraded_hybrid.data.metadata.stage_timings_ms
                assert degraded_timings["semantic"].keys() == {"total"}
                assert 0 <= degraded_timings["semantic"]["total"] <= degraded_timings["parallel"]
                assert "context" not in degraded_timings
                self.assertEqual(degraded_hybrid.data.semantic_hit_count, 0)
                self.assertGreaterEqual(degraded_hybrid.data.lexical_hit_count, 1)
                self.assertIn("qq:100:m1", degraded_hybrid.data.primary_message_ids)
                self.assertEqual(degraded_hybrid.data.coverage.basis, "canonical_plus_lexical_index")
                self.assertIn("semantic_index_stale", degraded_hybrid.data.coverage.known_gaps)
                self.assertTrue(degraded_hybrid.data.metadata.details["semantic_degraded"])
                self.assertEqual(degraded_hybrid.data.metadata.details["semantic_error_code"], "SEMANTIC_INDEX_STALE")

    def test_semantic_filters_top_k_and_partial_coverage_are_explicit(self) -> None:
        """验证 session/time/sender/type filter、bounded pool 和 partial 状态都可观察。"""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw = _write_semantic_fixture(root)
            base = 1_768_435_200_000
            with create_application(root / "app.sqlite3", semantic_provider=_DeterministicProvider()) as application:
                application.import_directory(raw)
                application.rebuild_semantic_index()
                request = SemanticSearchInput(
                    query="meeting",
                    session_ids=("qq:100",),
                    start_timestamp=base + 60 * 60 * 1000,
                    end_timestamp=base + 3 * 60 * 60 * 1000,
                    sender_user_ids=("qq:uid:u_other",),
                    message_types=("text",),
                    limit=1,
                    dense_top_k=1,
                    context_before=0,
                    context_after=0,
                )
                scope = ExecutionScope(allowed_session_ids=("qq:100",), max_results=1)
                complete = application.invoke_tool("semantic_search", request, scope)
                self.assertEqual(complete.status, "ok")
                assert isinstance(complete.data, SemanticRetrievalResult)
                self.assertEqual(complete.data.hits[0].start_message_id, "qq:100:m2")
                self.assertEqual(complete.data.coverage.status, "complete")
                self.assertEqual(complete.data.metadata.details["dense_candidate_pool"], 4)

                assert application._semantic_index is not None
                application._semantic_index.finish("partial", "fixture partial coverage")
                partial = application.invoke_tool("semantic_search", request, scope)
                self.assertEqual(partial.status, "partial")
                assert isinstance(partial.data, SemanticRetrievalResult)
                self.assertTrue(partial.data.partial)
                self.assertEqual(partial.data.coverage.status, "partial")

    def test_semantic_trace_exposes_strategy_and_retrieval_operation(self) -> None:
        """Trace 保留 semantic strategy/index details，错误 owner 仍在 retrieval stage。"""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw = _write_semantic_fixture(root)
            with create_application(root / "app.sqlite3", semantic_provider=_DeterministicProvider()) as application:
                application.import_directory(raw)
                application.rebuild_semantic_index()
                collector = TraceCollector(application._trace_store, trace_id="trace-semantic", request_id="request-semantic")
                envelope = application.capability_registry.invoke(
                    "semantic_search",
                    SemanticSearchInput(query="budget", session_ids=("qq:100",), limit=1),
                    ExecutionScope(allowed_session_ids=("qq:100",), max_results=1),
                    trace_context=collector.operation_context("query").child("tool:semantic-1"),
                )
                self.assertEqual(envelope.status, "ok")
                projection = project_trace(application._trace_store.read_trace("trace-semantic"))
                retrieval = [item for item in projection.timeline if item.stage == "retrieval"]
                self.assertEqual(retrieval[1].payload["strategy"], "semantic")
                self.assertIn("index_identity", retrieval[1].payload["context_expansion"]["details"])

    def test_semantic_search_recovers_distant_direct_reply_without_changing_hit(self) -> None:
        """语义命中原分享后，明确的远距离回复也应在原上下文容量内送达且不改变 ANN 命中顺序。"""
        from trivae.capabilities import GetMessageContextInput
        from trivae.query.evidence import build_tool_result_record, project_tool_result_for_model

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw = root / "raw"
            raw.mkdir()
            base = 1_700_000_000_000
            messages = [make_message("anchor", 0, base, "budget 可视化技术项目 " + "实现说明 " * 30)]
            messages.extend(make_message(f"noise-{i}", i, base + i * 1000, "无关讨论") for i in range(1, 144))
            messages.append(make_message("reply", 144, base + 144_000, "实际用过，效果不错", reply_to="anchor"))
            messages.append(make_message("future", 145, base + 145_000, "范围外回复", reply_to="anchor"))
            write_export(
                raw, "semantic-reply(100).json", messages, chat_name="语义回复", peer_uid=None, version="5.5.64"
            )
            with create_application(root / "messages.sqlite3", semantic_provider=_DeterministicProvider()) as application:
                application.import_directory(raw)
                application.rebuild_semantic_index()
                scope = ExecutionScope(allowed_session_ids=("qq:100",), end_timestamp=base + 145_000)
                envelope = application.invoke_tool(
                    "semantic_search",
                    SemanticSearchInput(
                        query="这种项目实际用起来如何", limit=1, dense_top_k=1, context_before=1, context_after=1
                    ),
                    scope,
                )
                result = envelope.data
                explicit = application.invoke_tool(
                    "get_message_context",
                    GetMessageContextInput(
                        message_id="qq:100:anchor", context_before=0, context_after=0, include_replies=True
                    ),
                    scope,
                )
                self.assertIn("qq:100:reply", {m.internal_message_id for m in explicit.data.messages})
                identities = {m.internal_message_id for m in result.expanded_messages}
                self.assertIn("qq:100:anchor", identities)
                self.assertIn("qq:100:reply", identities)
                self.assertNotIn("qq:100:future", identities)
                self.assertNotIn("qq:100:reply", result.primary_message_ids)
                self.assertEqual(len(result.hits), 1)
                self.assertLessEqual(len(result.expanded_messages), 32)
                without_context = application.invoke_tool(
                    "semantic_search",
                    SemanticSearchInput(
                        query="这种项目实际用起来如何", limit=1, dense_top_k=1, context_before=0, context_after=0
                    ),
                    scope,
                ).data
                bounded = application.invoke_tool(
                    "semantic_search",
                    SemanticSearchInput(
                        query="这种项目实际用起来如何", limit=1, dense_top_k=1, context_before=1, context_after=1
                    ),
                    ExecutionScope(allowed_session_ids=("qq:100",), end_timestamp=base + 145_000, max_results=1),
                ).data
                self.assertEqual([m.internal_message_id for m in bounded.expanded_messages], ["qq:100:anchor"])
                self.assertTrue(bounded.truncated)
                self.assertEqual(result.hits, without_context.hits)
                self.assertNotIn("qq:100:reply", {m.internal_message_id for m in without_context.expanded_messages})
                record = build_tool_result_record(
                    run_id="semantic-reply",
                    tool_call_id="run/tool-call/1",
                    tool_result_id="result",
                    tool_name="semantic_search",
                    envelope=envelope,
                    scope=scope,
                )
                payload = project_tool_result_for_model(envelope, record)
                transcript = payload["data"]["transcript"]
                self.assertIn("budget", transcript)
                self.assertIn("实际用过", transcript)
                self.assertIn("->m1-1", transcript)

    def test_openai_compatible_provider_batches_orders_normalizes_and_instructs_query(self) -> None:
        """OpenAI 兼容 HTTP provider 应按 batch 请求、按 index 还原顺序并仅给 query 加 instruction。"""

        seen_requests: list[tuple[str, str | None, dict[str, object]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_requests.append((str(request.url), request.headers.get("authorization"), body))
            inputs = body["input"]
            if len(inputs) == 2:
                # 故意逆序返回 index，验证按 index 稳定重排与 float64 归一化。
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {"index": 1, "embedding": [0.0, 2.0, 0.0]},
                            {"index": 0, "embedding": [3.0, 4.0, 0.0]},
                        ]
                    },
                )
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.0, 0.0, 5.0]}]})

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            provider = OpenAICompatibleEmbeddingProvider(
                base_url="https://api.example.test/v1/",
                api_key="sk-secret-test-token",
                model="Qwen/Qwen3-Embedding-0.6B",
                dimension=3,
                batch_size=2,
                client=client,
            )
            docs = provider.embed_documents(("first", "second", "third"))
            query = provider.embed_query("find me")

        self.assertEqual(len(seen_requests), 3)
        self.assertEqual(seen_requests[0][0], "https://api.example.test/v1/embeddings")
        self.assertEqual(seen_requests[0][1], "Bearer sk-secret-test-token")
        self.assertEqual(seen_requests[0][2]["input"], ["first", "second"])
        self.assertEqual(seen_requests[1][2]["input"], ["third"])
        self.assertTrue(str(seen_requests[2][2]["input"][0]).startswith("Instruct: "))
        self.assertIn("Query: find me", str(seen_requests[2][2]["input"][0]))
        self.assertAlmostEqual(docs[0][0], 0.6, places=6)
        self.assertAlmostEqual(docs[0][1], 0.8, places=6)
        self.assertAlmostEqual(docs[1][1], 1.0, places=6)
        self.assertAlmostEqual(docs[2][2], 1.0, places=6)
        self.assertAlmostEqual(query[2], 1.0, places=6)
        self.assertNotIn("sk-secret-test-token", json.dumps(provider.identity.to_dict()))

    def test_openai_compatible_provider_redacts_http_error_body_and_rejects_bad_indices(self) -> None:
        """HTTP 报错只保留状态码与白名单错误码，不得泄露 api_key 或回显群聊文本，且拒绝非法 index。"""

        def error_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                422,
                json={
                    "error": {
                        "type": "invalid_request_error",
                        "code": "batch_too_large",
                        "message": "rejected input: secret group chat content and sk-must-not-leak",
                    }
                },
            )

        with httpx.Client(transport=httpx.MockTransport(error_handler)) as client:
            provider = OpenAICompatibleEmbeddingProvider(
                base_url="https://api.example.test/v1",
                api_key="sk-must-not-leak",
                dimension=3,
                client=client,
            )
            with self.assertRaises(SemanticEmbeddingError) as caught:
                provider.embed_query("secret group chat content")
        message = str(caught.exception)
        self.assertIn("HTTP 422", message)
        self.assertIn("type=invalid_request_error", message)
        self.assertIn("code=batch_too_large", message)
        self.assertNotIn("sk-must-not-leak", message)
        self.assertNotIn("secret group chat content", message)

        def bad_index_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": 0, "embedding": [1.0, 0.0, 0.0]},
                        {"index": 0, "embedding": [0.0, 1.0, 0.0]},
                    ]
                },
            )

        with httpx.Client(transport=httpx.MockTransport(bad_index_handler)) as client:
            provider = OpenAICompatibleEmbeddingProvider(
                base_url="https://api.example.test/v1",
                api_key="sk-test",
                dimension=3,
                client=client,
            )
            with self.assertRaises(SemanticEmbeddingError):
                provider.embed_documents(("a", "b"))

    def test_import_index_updater_loads_dotenv_for_remote_embedding_provider(self) -> None:
        """LocalImportIndexUpdater 在有语义待办时应读取 .env，与 CLI/Web 选出一致的 Embedding provider。"""

        import os

        from trivae.bootstrap.import_indexes import create_import_index_updater
        from trivae.data.ingestion.auto_import_contracts import IndexWork

        captured_providers: list[object] = []

        class _FakeBuilder:
            def __init__(self, _repo: object, _sem: object, provider: object, **_kwargs: object) -> None:
                captured_providers.append(provider)

            def update(self) -> SimpleNamespace:
                return SimpleNamespace(to_dict=lambda: {"status": "completed"})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "db.sqlite3"
            (root / ".env").write_text(
                "TRIVAE_EMBEDDING_PROVIDER=openai-compatible\n"
                "TRIVAE_EMBEDDING_BASE_URL=https://api.siliconflow.cn/v1\n"
                "TRIVAE_EMBEDDING_KEY=sk-import-once-test\n",
                encoding="utf-8",
            )
            prev_cwd = Path.cwd()
            try:
                os.chdir(root)
                with (
                    patch.dict(os.environ, {}, clear=False),
                    patch("trivae.bootstrap.import_indexes.SemanticIndexBuilder", _FakeBuilder),
                    patch("trivae.bootstrap.import_indexes.SQLiteCanonicalReadRepository"),
                    patch("trivae.bootstrap.import_indexes.SQLiteSemanticIndex"),
                ):
                    os.environ.pop("TRIVAE_EMBEDDING_PROVIDER", None)
                    os.environ.pop("TRIVAE_EMBEDDING_BASE_URL", None)
                    os.environ.pop("TRIVAE_EMBEDDING_KEY", None)
                    updater = create_import_index_updater(db_path)
                    updater.update(
                        "semantic",
                        (
                            IndexWork(
                                batch_id="b-1",
                                index_kind="semantic",
                                source_file="f.json",
                                source_id=None,
                                session_id=None,
                                inserted_count=1,
                                status="pending",
                                attempts=0,
                                last_error=None,
                            ),
                        ),
                    )
            finally:
                os.chdir(prev_cwd)

        self.assertEqual(len(captured_providers), 1)
        self.assertIsInstance(captured_providers[0], OpenAICompatibleEmbeddingProvider)

    def test_create_embedding_provider_selects_and_validates_env_config(self) -> None:
        """环境变量工厂默认返回本地 provider，显式开启 API 时强制校验必填项。"""

        default_provider = create_embedding_provider({})
        self.assertIsInstance(default_provider, SentenceTransformerEmbeddingProvider)

        api_provider = create_embedding_provider(
            {
                "TRIVAE_EMBEDDING_PROVIDER": "openai-compatible",
                "TRIVAE_EMBEDDING_BASE_URL": "https://api.siliconflow.cn/v1",
                "TRIVAE_EMBEDDING_KEY": "sk-test",
                "TRIVAE_EMBEDDING_IDENTITY_PROVIDER": "sentence-transformers",
                "TRIVAE_EMBEDDING_BATCH_SIZE": "16",
            }
        )
        self.assertIsInstance(api_provider, OpenAICompatibleEmbeddingProvider)
        self.assertEqual(api_provider.identity.provider, "sentence-transformers")
        self.assertEqual(api_provider.identity.model, "Qwen/Qwen3-Embedding-0.6B")
        self.assertEqual(api_provider.document_batch_size, 16)

        for bad_env in (
            {"TRIVAE_EMBEDDING_PROVIDER": "unknown"},
            {"TRIVAE_EMBEDDING_PROVIDER": "openai-compatible", "TRIVAE_EMBEDDING_KEY": "sk-test"},
            {"TRIVAE_EMBEDDING_PROVIDER": "openai-compatible", "TRIVAE_EMBEDDING_BASE_URL": "https://api.example.test/v1"},
            {
                "TRIVAE_EMBEDDING_PROVIDER": "openai-compatible",
                "TRIVAE_EMBEDDING_BASE_URL": "https://api.example.test/v1",
                "TRIVAE_EMBEDDING_KEY": "sk-test",
                "TRIVAE_EMBEDDING_BATCH_SIZE": "0",
            },
        ):
            with self.assertRaises(SemanticEmbeddingError):
                create_embedding_provider(bad_env)


if __name__ == "__main__":
    unittest.main()
