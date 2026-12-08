from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from agents.tool_context import ToolContext

from tests.test_ingestion import make_message, write_export
from tests.test_semantic_retrieval import _DeterministicProvider
from trivae.bootstrap.application import create_application
from trivae.capabilities import ExecutionScope, HybridSearchInput
from trivae.query.runtime.contracts import RuntimeContext
from trivae.query.runtime.openai_tools import HybridSearchSDKToolAdapter, LexicalSearchSDKToolAdapter
from trivae.retrieval.structured import LexicalIndexError, LexicalQuery, MessageQuery


class ContextProgressiveStep2Tests(unittest.TestCase):
    """Step 2 契约测试：渐进式 index 视图 + [replies=N]、hybrid_search RRF 融合、PRAGMA data_version 缓存失效。"""

    def test_index_detail_shows_reply_counts_and_truncation_hints_and_shrinks_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "raw"
            raw.mkdir()
            long_post = "Codex 重连排障经验总结：" + "详细排查步骤和节点对比说明。" * 25
            messages = [
                make_message("q1", 1, 1_700_000_000_000, long_post),
                make_message("r1", 2, 1_700_000_010_000, "切到 TUN 后确实稳了很多", reply_to="q1"),
                make_message("r2", 3, 1_700_000_020_000, "我也复现了，换节点没用", reply_to="q1"),
            ]
            write_export(raw, "tech(100).json", messages, chat_name="技术群", peer_uid=None, version="5.5.64")
            with create_application(root / "messages.sqlite3", semantic_provider=_DeterministicProvider()) as app:
                app.import_directory(raw)
                app.rebuild_lexical_index()
                context = RuntimeContext(
                    scope=ExecutionScope(allowed_session_ids=("qq:100",), max_results=20),
                    capability_registry=app.capability_registry,
                    available_capabilities=("lexical_search",),
                    run_id="step2-index",
                )
                tool = LexicalSearchSDKToolAdapter(app.capability_registry).as_sdk_tool(trusted_max_results=20)

                async def run() -> tuple[dict[str, object], dict[str, object]]:
                    context.allocate_tool_call_id("c1")
                    w1 = ToolContext(context=context, tool_name="lexical_search", tool_call_id="c1", tool_arguments="{}")
                    idx_res = await tool.on_invoke_tool(w1, json.dumps({"keyword": "Codex"}))
                    context.allocate_tool_call_id("c2")
                    w2 = ToolContext(context=context, tool_name="lexical_search", tool_call_id="c2", tool_arguments="{}")
                    full_res = await tool.on_invoke_tool(w2, json.dumps({"keyword": "Codex", "detail": "full"}))
                    return idx_res, full_res

                idx_res, full_res = asyncio.run(run())
                idx_data = idx_res["data"]
                assert isinstance(idx_data, dict)
                self.assertEqual(idx_data["detail"], "index")
                transcript = str(idx_data["transcript"])
                self.assertIn("replies=2", transcript)
                self.assertIn("len=", transcript)
                self.assertIn("next_offset=", transcript)
                self.assertLess(
                    idx_res["model_projection"]["estimated_tokens"],  # type: ignore[index]
                    full_res["model_projection"]["estimated_tokens"],  # type: ignore[index]
                )

    def test_hybrid_search_fuses_lexical_and_semantic_with_rrf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "raw"
            raw.mkdir()
            base = 1_700_000_000_000
            messages = [
                make_message("both", 1, base, "budget 可视化工具实测推荐"),
                make_message("lex-only", 2, base + 1_000, "单独提到 budget 关键词但语义无关的记录"),
                make_message("sem-only", 3, base + 2_000, "消费监控和开销统计的经验分享"),
            ]
            write_export(raw, "hybrid(100).json", messages, chat_name="混合检索群", peer_uid=None, version="5.5.64")
            with create_application(root / "messages.sqlite3", semantic_provider=_DeterministicProvider()) as app:
                app.import_directory(raw)
                app.rebuild_lexical_index()
                app.rebuild_semantic_index()
                scope = ExecutionScope(allowed_session_ids=("qq:100",), max_results=20)
                env = app.invoke_tool(
                    "hybrid_search",
                    HybridSearchInput(query="budget 可视化工具", keyword="budget", limit=10),
                    scope,
                )
                self.assertIn(env.status, ("ok", "partial"))
                result = env.data
                self.assertEqual(result.strategy, "hybrid")
                self.assertEqual(result.hits[0].message.internal_message_id, "qq:100:both")
                self.assertGreaterEqual(result.lexical_hit_count, 2)
                self.assertGreaterEqual(result.semantic_hit_count, 1)

                context = RuntimeContext(
                    scope=scope,
                    capability_registry=app.capability_registry,
                    available_capabilities=("hybrid_search",),
                    run_id="step2-hybrid",
                )
                context.allocate_tool_call_id("h1")
                wrapper = ToolContext(context=context, tool_name="hybrid_search", tool_call_id="h1", tool_arguments="{}")
                sdk_tool = HybridSearchSDKToolAdapter(app.capability_registry).as_sdk_tool(trusted_max_results=20)
                payload = asyncio.run(
                    sdk_tool.on_invoke_tool(wrapper, json.dumps({"query": "budget 可视化工具", "keyword": "budget"}))
                )
                self.assertIn(payload["status"], ("ok", "partial"))
                self.assertEqual(payload["data"]["detail"], "index")
                self.assertIn("[m1-1*]", payload["data"]["transcript"])

    def test_pragma_data_version_caches_and_invalidates_on_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw1, raw2 = root / "raw1", root / "raw2"
            raw1.mkdir()
            raw2.mkdir()
            write_export(
                raw1, "c(100).json", [make_message("m1", 1, 1_700_000_000_000, "缓存验证第一条")],
                chat_name="缓存群", peer_uid=None, version="5.5.64",
            )
            with create_application(root / "messages.sqlite3", semantic_provider=_DeterministicProvider()) as app:
                app.import_directory(raw1)
                app.rebuild_lexical_index()
                repo = app.read_repository
                self.assertEqual(repo.count_messages(MessageQuery(limit=1)), 1)
                self.assertIsNotNone(repo._unfiltered_count_cache)
                # Repeat read hits cache
                self.assertEqual(repo.count_messages(MessageQuery(limit=1)), 1)
                # Populate lexical readiness cache via a valid search first.
                res = app.lexical_retrieval.search(LexicalQuery(keyword="缓存"))
                self.assertEqual(len(res.hits), 1)
                self.assertIsNotNone(repo._lexical_ready_cache[0])
                # Import a second message via writer connection -> PRAGMA data_version increments!
                write_export(
                    raw2, "c(100).json",
                    [
                        make_message("m1", 1, 1_700_000_000_000, "缓存验证第一条"),
                        make_message("m2", 2, 1_700_000_010_000, "缓存验证第二条"),
                    ],
                    chat_name="缓存群", peer_uid=None, version="5.5.64",
                )
                app.import_directory(raw2)
                # Unfiltered count cache immediately reflects the write!
                self.assertEqual(repo.count_messages(MessageQuery(limit=1)), 2)
                # Lexical readiness cache immediately detects stale FTS index!
                with self.assertRaises(LexicalIndexError):
                    app.lexical_retrieval.search(LexicalQuery(keyword="缓存"))

    def test_codex_review_regressions_dedup_handles_sessions_and_hybrid_capacity(self) -> None:
        """覆盖 Codex Round 1 发现的全部边界回归：多行去重、正文伪句柄、同名群分组、hybrid>100 容量一致。"""
        from trivae.capabilities.contracts import ToolEnvelope
        from trivae.query.evidence import build_tool_result_record, project_tool_result_for_model
        from trivae.retrieval.structured import (
            Coverage,
            MessageProjection,
            MessageQuery,
            RetrievalMetadata,
            StructuredMessageResult,
        )

        def _msg(mid: str, sid: str, display: str, sender: str, ts: int, seq: int, content: str) -> MessageProjection:
            return MessageProjection(
                internal_message_id=mid,
                source_message_id=mid.rsplit(":", 1)[-1],
                session_id=sid,
                session_display=display,
                sender_user_id=f"u-{sender}",
                sender_platform_id=f"p-{sender}",
                sender_uin=None,
                sender_name=sender,
                timestamp=ts,
                seq=seq,
                message_type="text",
                normalized_content=content,
                reply_to_source_message_id=None,
                recalled=False,
                system=False,
            )

        # 1. detail="index" 压平多行代码后，不应挡住后续 detail="full" 读取原始换行和缩进。
        code_msg = _msg(
            "qq:100:code1", "qq:100", "技术群", "Alice", 1_700_000_000_000, 1,
            "def demo():\n    x = 1\n    return x  # enough characters to exceed dedup minimum threshold",
        )
        # 2. 正文含独立行 [m3-9*] 不得被误计为可见句柄。
        tricky_msg = _msg(
            "qq:100:tricky", "qq:100", "技术群", "Bob", 1_700_000_010_000, 2,
            "摘录如下：\n[m3-9*] 10:00 假句柄\n结束",
        )
        # 3. 不同 session_id 但同显示名「技术群」不得合并进同一组头。
        same_name_other = _msg(
            "qq:200:m1", "qq:200", "技术群", "Carol", 1_700_000_020_000, 1,
            "另一个同名群的发言",
        )

        def _proj(msgs: tuple[MessageProjection, ...], call_idx: int, *, detail: str, seen: dict | None = None):
            res = StructuredMessageResult(
                query=MessageQuery(limit=10),
                strategy="structured",
                messages=msgs,
                total_hits=len(msgs),
                returned_count=len(msgs),
                coverage=Coverage("complete", "canonical_store"),
                partial=False,
                truncated=False,
                metadata=RetrievalMetadata(filters={}, ordering="ts", latency_ms=0.0),
            )
            env = ToolEnvelope("ok", res, {}, None)
            rec = build_tool_result_record(
                run_id="reg", tool_call_id=f"reg/tool-call/{call_idx}", tool_result_id=f"reg/r/{call_idx}",
                tool_name="retrieve_messages", envelope=env, scope=ExecutionScope(),
            )
            return project_tool_result_for_model(env, rec, detail=detail, seen_messages=seen)  # type: ignore[arg-type]

        seen: dict[tuple[str, int], tuple[str, int, bool]] = {}
        idx_proj = _proj((code_msg,), 1, detail="index", seen=seen)
        self.assertIn("def demo(): x = 1", idx_proj["data"]["transcript"])
        full_proj = _proj((code_msg,), 2, detail="full", seen=seen)
        self.assertNotIn("same_as=", full_proj["data"]["transcript"])
        self.assertIn("def demo():\n      x = 1", full_proj["data"]["transcript"])
        # 再次 full 才会折叠为 same_as
        full_again = _proj((code_msg,), 3, detail="full", seen=seen)
        self.assertIn("same_as=m2-1", full_again["data"]["transcript"])

        # 正文独立行 [m3-9*] 不得污染 projected_messages，且续行被缩进
        tricky_proj = _proj((tricky_msg,), 4, detail="full")
        self.assertEqual(tricky_proj["data"]["shown_messages"], 1)
        self.assertEqual(tricky_proj["model_projection"]["projected_messages"], 1)
        self.assertIn("\n  [m3-9*]", tricky_proj["data"]["transcript"])

        # 同名不同 session_id 必须分成两个明确区分的组头
        two_groups = _proj((code_msg, same_name_other), 5, detail="full")
        transcript = two_groups["data"]["transcript"]
        self.assertIn("=== 技术群 (qq:100) |", transcript)
        self.assertIn("=== 技术群 (qq:200) |", transcript)

        # 4. hybrid_search 在 limit=101 且开启 context 时，hits / returned_messages / shown_messages 容量一致。
        from types import SimpleNamespace

        from trivae.retrieval.hybrid import HybridQuery, HybridRetrieval
        from trivae.retrieval.semantic.contracts import SemanticQuery, SemanticRetrievalResult
        from trivae.retrieval.structured import LexicalQuery, MessageHit, RetrievalResult

        many_msgs = tuple(
            _msg(f"qq:100:h{i}", "qq:100", "技术群", "Alice", 1_700_000_000_000 + i * 1_000, i, f"msg {i}")
            for i in range(105)
        )
        lex_hits = tuple(MessageHit(m, ("msg",), -1.0, "fts5_bm25") for m in many_msgs[:101])
        lex_res = RetrievalResult(
            query=LexicalQuery(keyword="msg", limit=101, context_before=0, context_after=0),
            filters={}, strategy="lexical", hits=lex_hits, expanded_messages=many_msgs[:101],
            total_hits=105, returned_messages=101, coverage=Coverage("complete", "canonical_plus_lexical_index"),
            partial=True, truncated=True, metadata=RetrievalMetadata(filters={}, ordering="bm25", latency_ms=0.0),
        )
        sem_res = SemanticRetrievalResult(
            query=SemanticQuery(query="msg", limit=20, context_before=0, context_after=0),
            filters={}, strategy="semantic", hits=(), expanded_messages=(), total_hits=0, returned_messages=0,
            coverage=Coverage("complete", "canonical_plus_semantic_index"), partial=False, truncated=False,
            metadata=RetrievalMetadata(filters={}, ordering="cos", latency_ms=0.0), primary_message_ids=(),
        )
        fake_repo = SimpleNamespace(
            read_message_context_scoped=lambda **kw: (),
            read_message_replies_for_anchors=lambda *a, **kw: (),
        )
        hybrid = HybridRetrieval(
            SimpleNamespace(repository=fake_repo, search=lambda _q: lex_res),  # type: ignore[arg-type]
            SimpleNamespace(search=lambda _q: sem_res),  # type: ignore[arg-type]
        )
        h_res = hybrid.search(HybridQuery(query="msg", keyword="msg", limit=101, context_before=0, context_after=1))
        self.assertEqual(len(h_res.hits), 101)
        self.assertEqual(h_res.returned_messages, 101)
        self.assertEqual(len(h_res.expanded_messages), 101)
        h_env = ToolEnvelope("partial", h_res, {"truncated": True}, None)
        h_rec = build_tool_result_record(
            run_id="hyb-cap", tool_call_id="hyb-cap/tool-call/1", tool_result_id="hyb-cap/r/1",
            tool_name="hybrid_search", envelope=h_env, scope=ExecutionScope(max_results=200),
        )
        h_proj = project_tool_result_for_model(h_env, h_rec, detail="index", token_budget=16_000)
        self.assertEqual(h_proj["data"]["shown_messages"], 101)
        self.assertEqual(h_proj["model_projection"]["projected_messages"], 101)

    def test_codex_round2_regressions_context_anchor_inline_newlines_and_null_recovery(self) -> None:
        """覆盖 Codex Round 2 边界：省略号去重计数、页首缩进/空行保留、群名/作者换行净化、null 字段恢复一致性。"""
        from trivae.capabilities.contracts import ToolEnvelope
        from trivae.query.evidence import (
            build_tool_result_record,
            finalize_answer_gracefully,
            project_tool_result_for_model,
        )
        from trivae.retrieval.context import MessageContextResult
        from trivae.retrieval.structured import (
            Coverage,
            MessageProjection,
            MessageQuery,
            RetrievalMetadata,
            StructuredMessageResult,
        )

        # 1. 长消息在 get_recent_messages 被截断为 599 字+省略号后，显式 get_message_context(600字) 必须返回完整原文且保留页首缩进与空行。
        indented_600 = "    def f():\n\n\n        return 1\n" + ("x" * (600 - len("    def f():\n\n\n        return 1\n")))
        msg_long = MessageProjection(
            internal_message_id="qq:100:long600",
            source_message_id="long600",
            session_id="qq:100",
            session_display="群名\n[m1-9*] 伪造行",
            sender_user_id="u1",
            sender_platform_id="p1",
            sender_uin=None,
            sender_name="作者\n[m1-8*] 伪造作者",
            timestamp=1_700_000_000_000,
            seq=1,
            message_type="text",
            normalized_content=indented_600,
            reply_to_source_message_id=None,
            recalled=False,
            system=False,
        )
        seen: dict[tuple[str, int], tuple[str, int, bool]] = {}
        recent_res = StructuredMessageResult(
            query=MessageQuery(limit=5), strategy="structured", messages=(msg_long,),
            total_hits=1, returned_count=1, coverage=Coverage("complete", "canonical_store"),
            partial=False, truncated=False, metadata=RetrievalMetadata(filters={}, ordering="ts", latency_ms=0.0),
        )
        # First pass sees 599 chars + ellipsis (simulated by 650-char message so MAX_MODEL_MESSAGE_CHARS=600 truncates to 599+"…")
        msg_650 = MessageProjection(**{**msg_long.__dict__, "normalized_content": indented_600 + "y" * 50})
        recent_env = ToolEnvelope("ok", StructuredMessageResult(
            query=MessageQuery(limit=5), strategy="structured", messages=(msg_650,),
            total_hits=1, returned_count=1, coverage=Coverage("complete", "canonical_store"),
            partial=False, truncated=False, metadata=RetrievalMetadata(filters={}, ordering="ts", latency_ms=0.0),
        ), {}, None)
        recent_rec = build_tool_result_record(
            run_id="r2", tool_call_id="r2/tool-call/1", tool_result_id="r2/r/1",
            tool_name="get_recent_messages", envelope=recent_env, scope=ExecutionScope(),
        )
        p1 = project_tool_result_for_model(recent_env, recent_rec, detail="full", seen_messages=seen)
        # 省略号不计入已读原文字符数（应为 599 而非 600）
        self.assertEqual(seen[("qq:100:long600", 0)][1], 599)
        # 群名和作者名中的换行已被净化，绝不产生伪造的独立行头
        t1 = str(p1["data"]["transcript"])
        self.assertNotIn("\n[m1-9*]", t1)
        self.assertNotIn("\n[m1-8*]", t1)

        # 显式 get_message_context 锚点绝不折叠为 same_as，且保留页首 4 空格缩进和连续空行
        ctx_res = MessageContextResult(
            strategy="context", message_id="qq:100:long600", session_id="qq:100",
            messages=(msg_long,), requested_before=0, requested_after=0,
            coverage=Coverage("complete", "canonical_store"), partial=False, truncated=False,
            metadata=RetrievalMetadata(
                filters={}, ordering="ts", latency_ms=0.0,
                details={"content_page": {"message_id": "qq:100:long600", "offset": 0, "total_chars": 650}},
            ),
        )
        ctx_env = ToolEnvelope("ok", ctx_res, {}, None)
        ctx_rec = build_tool_result_record(
            run_id="r2", tool_call_id="r2/tool-call/2", tool_result_id="r2/r/2",
            tool_name="get_message_context", envelope=ctx_env, scope=ExecutionScope(),
        )
        p2 = project_tool_result_for_model(ctx_env, ctx_rec, detail="full", seen_messages=seen)
        t2 = str(p2["data"]["transcript"])
        self.assertNotIn("same_as=", t2)
        self.assertEqual(p2["data"]["anchor_source_id"], "m2-1")
        self.assertIn(":     def f():\n  \n  \n          return 1", t2)

        # 再次以 full 命中同一 650 字消息（实际展示 599 原文字），去重应命中 same_as 且保留新增 [replies=2] 提示
        recent_rec2 = build_tool_result_record(
            run_id="r2", tool_call_id="r2/tool-call/3", tool_result_id="r2/r/3",
            tool_name="get_recent_messages", envelope=recent_env, scope=ExecutionScope(),
        )
        p3 = project_tool_result_for_model(
            recent_env, recent_rec2, detail="full", seen_messages=seen, reply_counts={"qq:100:long600": 2}
        )
        self.assertIn("same_as=m2-1 [replies=2]", str(p3["data"]["transcript"]))
        # 即使前一次仅展示 599 原文字（650 字截断），再次 full 命中同消息也应去重（599 >= 599）
        seen_599: dict[tuple[str, int], tuple[str, int, bool]] = {}
        project_tool_result_for_model(recent_env, recent_rec, detail="full", seen_messages=seen_599)
        p3_599 = project_tool_result_for_model(
            recent_env, recent_rec2, detail="full", seen_messages=seen_599, reply_counts={"qq:100:long600": 2}
        )
        self.assertIn("same_as=m1-1 [replies=2]", str(p3_599["data"]["transcript"]))

        # 2. 严格解析与恢复对省略键 vs 显式 null 语义完全一致：
        # 显式 null 被严格解析拒绝，省略键在恢复路径下保留有效引用且 sufficiency 保守为 partial。
        from trivae.query.evidence import AnswerFinalizationError, parse_model_answer_candidate

        null_only = json.dumps(
            {"claims": [{"text": "空值结论", "finding": None, "sources": ["m1-1"], "limitations": []}], "limitations": []},
            ensure_ascii=False,
        )
        with self.assertRaises(AnswerFinalizationError):
            parse_model_answer_candidate(null_only)

        mixed_output = json.dumps(
            {
                "claims": [
                    {"text": "省略元数据有效结论", "sources": ["m1-1"], "limitations": []},
                    {"text": "触发恢复的无效引用结论", "sources": ["m99-99"], "limitations": []},
                ],
                "limitations": [],
            },
            ensure_ascii=False,
        )
        del recent_res
        res = finalize_answer_gracefully(
            mixed_output, run_id="r2", tool_results=(recent_rec,), scope=ExecutionScope(),
        )
        self.assertEqual(res.diagnostics.status, "degraded")
        assert res.artifact is not None
        self.assertEqual(len(res.artifact.evidence_items), 1)
        self.assertEqual(len(res.artifact.evidence_items[0].sources), 1)
        self.assertEqual(res.artifact.evidence_items[0].sufficiency, "partial")
