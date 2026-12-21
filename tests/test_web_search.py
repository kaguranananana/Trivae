"""联网搜索/抓取、链接缓存、双源引用校验与前台日报 API 行为测试。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from trivae.bootstrap.application import create_application
from trivae.capabilities.contracts import ExecutionScope, ToolEnvelope
from trivae.capabilities.registry import CapabilityRegistry
from trivae.capabilities.web_search import (
    WebFetchCapability,
    WebFetchInput,
    WebFetchTool,
    WebSearchCapability,
    WebSearchInput,
    WebSearchTool,
    register_web_tools,
    with_web_capabilities,
)
from trivae.data.storage.sqlite_digest import SQLiteDigestState
from trivae.interfaces.web.projection import project_source_summary
from trivae.interfaces.web.server import create_web_app
from trivae.query.contracts import QueryRequest
from trivae.query.evidence import (
    AnswerFinalizationError,
    answer_source_summaries,
    build_tool_result_record,
    finalize_answer,
    finalize_answer_gracefully,
    project_tool_result_for_model,
)
from trivae.query.runtime.prompt import SYSTEM_PROMPT, build_system_prompt
from trivae.web_search.cache import LinkDigestCache, normalize_web_url
from trivae.web_search.client import (
    WebFetchResult,
    WebSearchClient,
    WebSearchError,
    WebSearchHit,
    WebSearchResult,
    validate_public_http_url,
)


def _mock_transport_handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if url.startswith("https://api.search.tinyfish.ai/"):
        if request.headers.get("X-API-Key") != "test-key":
            return httpx.Response(401, json={"error": "unauthorized"})
        return httpx.Response(
            200,
            json={
                "query": "antigravity tun",
                "results": [
                    {
                        "position": 1,
                        "title": "Antigravity Proxy Guide",
                        "url": "https://docs.example.com/proxy?utm_source=test",
                        "site_name": "docs.example.com",
                        "snippet": "Language server requires TUN or HTTPS_PROXY on older versions.",
                    },
                    {
                        "position": 2,
                        "title": "Local Blocked",
                        "url": "http://127.0.0.1:8000/secret",
                        "snippet": "should be skipped",
                    },
                ],
            },
        )
    if url.startswith("https://api.fxtwitter.com/"):
        if "404tweet" in url:
            return httpx.Response(404, json={"code": 404})
        return httpx.Response(
            200,
            json={
                "tweet": {
                    "url": "https://x.com/dev/status/123456",
                    "text": "TUN mode intercepts traffic at the OS virtual NIC layer.",
                    "created_at": "2026-12-15T09:00:00Z",
                    "author": {"name": "Dev", "screen_name": "dev"},
                    "quote": {
                        "text": "Older versions ignored macOS system proxy.",
                        "author": {"screen_name": "tester"},
                    },
                }
            },
        )
    if url.startswith("https://api.fetch.tinyfish.ai/"):
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": "https://docs.example.com/proxy",
                        "final_url": "https://docs.example.com/proxy",
                        "title": "Antigravity Proxy Guide",
                        "text": "Full article text. See https://github.com/example/proxy-fix for workaround.",
                    }
                ]
            },
        )
    return httpx.Response(404)


class WebSearchClientAndCacheTests(unittest.TestCase):
    def test_validate_public_http_url_blocks_private_and_credentials(self) -> None:
        self.assertEqual(validate_public_http_url("https://example.com/a"), "https://example.com/a")
        for bad in (
            "file:///etc/passwd",
            "ftp://example.com/a",
            "http://localhost:8000/x",
            "http://127.0.0.1/x",
            "http://10.0.0.1/x",
            "http://192.168.1.5/x",
            "https://user:pass@example.com/x",
            "https://example.com/has space",
        ):
            with self.assertRaises(WebSearchError, msg=bad):
                validate_public_http_url(bad)

    def test_link_cache_lazy_and_deduplicates_tracking_params(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "trivae.web_cache.sqlite3"
            cache = LinkDigestCache(cache_path, default_ttl_seconds=600)
            self.assertIsNone(cache.get("https://example.com/a"))
            self.assertFalse(cache_path.exists())

            norm1 = normalize_web_url("https://x.com/dev/status/123?s=20&t=abc#top")
            norm2 = normalize_web_url("https://X.COM/dev/status/123/")
            self.assertEqual(norm1, norm2)

            cache.put(
                url="https://example.com/a?utm_source=qq&k=1",
                final_url="https://example.com/a?k=1",
                title="Guide",
                site_name="example.com",
                text="hello world",
                now_ms=1000,
            )
            hit = cache.get("https://example.com/a?k=1&fbclid=xyz", now_ms=2000)
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual(hit.text, "hello world")
            self.assertIsNone(cache.get("https://example.com/a?k=1", now_ms=1000 + 601_000))

    def test_tinyfish_search_fxtwitter_fastpath_and_cache_reuse(self) -> None:
        calls: list[str] = []

        def handler(req: httpx.Request) -> httpx.Response:
            calls.append(str(req.url))
            return _mock_transport_handler(req)

        client = WebSearchClient(api_key="test-key", transport=httpx.MockTransport(handler))
        with tempfile.TemporaryDirectory() as tmp:
            cache = LinkDigestCache(Path(tmp) / "cache.sqlite3")
            search_tool = WebSearchTool(WebSearchCapability(client))
            fetch_tool = WebFetchTool(WebFetchCapability(client, cache))
            scope = ExecutionScope()

            search_env = asyncio.run(search_tool.invoke_async(WebSearchInput(query="antigravity tun", limit=5), scope))
            self.assertEqual(search_env.status, "ok")
            assert isinstance(search_env.data, WebSearchResult)
            # 127.0.0.1 result must be filtered out
            self.assertEqual(len(search_env.data.hits), 1)
            self.assertEqual(search_env.data.hits[0].site_name, "docs.example.com")

            # X status URL uses fxtwitter fast path
            x_env = asyncio.run(fetch_tool.invoke_async(WebFetchInput(url="https://x.com/dev/status/123456?s=20"), scope))
            self.assertEqual(x_env.status, "ok")
            assert isinstance(x_env.data, WebFetchResult)
            self.assertEqual(x_env.data.source_kind, "fxtwitter")
            self.assertIn("引用 @tester", x_env.data.text)
            self.assertFalse(x_env.data.from_cache)

            # Second fetch of same X URL (different tracking params) hits local cache without HTTP
            call_count_before = len(calls)
            x_env2 = asyncio.run(fetch_tool.invoke_async(WebFetchInput(url="https://x.com/dev/status/123456?t=999"), scope))
            self.assertEqual(len(calls), call_count_before)
            assert isinstance(x_env2.data, WebFetchResult)
            self.assertTrue(x_env2.data.from_cache)

            # Fallback from fxtwitter 404 to TinyFish Fetch
            fb_env = asyncio.run(fetch_tool.invoke_async(WebFetchInput(url="https://x.com/404tweet/status/999"), scope))
            self.assertEqual(fb_env.status, "ok")
            assert isinstance(fb_env.data, WebFetchResult)
            self.assertEqual(fb_env.data.source_kind, "tinyfish")
            self.assertIn("https://github.com/example/proxy-fix", fb_env.data.query_snapshot()["page_urls"])


class WebEvidenceAndPromptTests(unittest.TestCase):
    def _web_search_record(self, scope: ExecutionScope) -> object:
        result = WebSearchResult(
            query="antigravity tun",
            hits=(
                WebSearchHit(
                    position=1,
                    title="Antigravity Proxy Guide",
                    url="https://docs.example.com/proxy",
                    snippet="TUN routes system traffic.",
                    site_name="docs.example.com",
                ),
            ),
        )
        envelope = ToolEnvelope(status="ok", data=result, meta={"truncated": False}, error=None)
        record = build_tool_result_record(
            run_id="run-1",
            tool_call_id="run-1/1",
            tool_result_id="run-1/1/result",
            tool_name="web_search",
            envelope=envelope,
            scope=scope,
        )
        projected = project_tool_result_for_model(envelope, record, token_budget=2000)
        self.assertEqual(projected["data"]["web_results"][0]["source_id"], "w1-1")
        return record

    def test_web_citation_compilation_allows_natural_analysis_section_and_blocks_fake_urls(self) -> None:
        scope = ExecutionScope()
        record = self._web_search_record(scope)

        # Grounded fact section with [w1-1] + uncited recommendation section passes strict finalization!
        good_answer = (
            "### 原因说明\n"
            "官方文档指出旧版需要通过 TUN 路由系统流量，详情见 https://docs.example.com/proxy [w1-1]。\n\n"
            "### 综合建议\n"
            "如果你只是个人开发使用，建议先按月测试再决定是否长期开启。"
        )
        artifact = finalize_answer(good_answer, run_id="run-1", tool_results=(record,), scope=scope)
        self.assertIn("[[cite:1]]", artifact.answer_text)
        self.assertNotIn("w1-1", artifact.answer_text)
        summaries = answer_source_summaries(artifact)
        self.assertEqual(len(summaries), 1)
        projected_src = project_source_summary(summaries[0])
        self.assertEqual(projected_src["kind"], "web")
        self.assertEqual(projected_src["url"], "https://docs.example.com/proxy")

        # Hallucinated URL is rejected in strict mode and stripped in graceful recovery!
        hallucinated_url_answer = (
            "### 原因说明\n"
            "官方说明见 https://docs.example.com/proxy [w1-1]，另见 https://fake.example.org/nonexistent 。"
        )
        with self.assertRaises(AnswerFinalizationError) as ctx:
            finalize_answer(hallucinated_url_answer, run_id="run-1", tool_results=(record,), scope=scope)
        self.assertEqual(ctx.exception.code, "UNVERIFIED_WEB_URL")

        recovered = finalize_answer_gracefully(hallucinated_url_answer, run_id="run-1", tool_results=(record,), scope=scope)
        self.assertEqual(recovered.diagnostics.status, "degraded")
        assert recovered.artifact is not None
        self.assertNotIn("fake.example.org", recovered.artifact.answer_text)
        self.assertIn("https://docs.example.com/proxy[[cite:1]]", recovered.artifact.answer_text)

        # Tightly adjacent URL + [w1-1] without whitespace also validates cleanly
        tight_answer = "### 原因说明\n详情见 https://docs.example.com/proxy[w1-1]。"
        tight_artifact = finalize_answer(tight_answer, run_id="run-1", tool_results=(record,), scope=scope)
        self.assertIn("https://docs.example.com/proxy[[cite:1]]", tight_artifact.answer_text)

        # Fabricated handle still fails strict finalization
        fake_handle_answer = "### 结论\n瞎编来源 [w1-99]。"
        with self.assertRaises(AnswerFinalizationError) as ctx2:
            finalize_answer(fake_handle_answer, run_id="run-1", tool_results=(record,), scope=scope)
        self.assertEqual(ctx2.exception.code, "UNRESOLVED_SOURCE_HANDLE")

    def test_review_regressions_calibration_utf8_budget_url_validation_and_empty_web(self) -> None:
        from trivae.query.calibration_evidence import _index_tool_results
        from trivae.web_search.client import _format_fxtwitter_tweet

        scope = ExecutionScope()
        record = self._web_search_record(scope)

        # 1. Calibration evidence index preserves [wN-K] prefix and claims candidate allows uncited advice in web mode
        evidence_idx = _index_tool_results((record,))
        self.assertEqual(evidence_idx.structured_entries[0][0], "w1-1")
        claims_json = json.dumps(
            {
                "claims": [
                    {"text": "官方文档见 https://docs.example.com/proxy [w1-1]。"},
                    {"text": "综合建议：个人使用先按月试用。"},
                ]
            },
            ensure_ascii=False,
        )
        calibrated = finalize_answer(claims_json, run_id="run-1", tool_results=(record,), scope=scope)
        self.assertIn("https://docs.example.com/proxy[[cite:1]]", calibrated.answer_text)
        self.assertIn("个人使用先按月试用", calibrated.answer_text)

        # 2. Malformed IPv6 / invalid port raises WebSearchError (never raw ValueError)
        for bad_url in ("http://[::1/", "http://example.com:PORT/api", "http://example.com:99999/"):
            with self.assertRaises(WebSearchError) as err_ctx:
                validate_public_http_url(bad_url)
            self.assertEqual(err_ctx.exception.error_code, "INVALID_WEB_URL")

        # 3. FxTwitter malicious tweet.url falls back to validated original_url
        _, safe_final, _ = _format_fxtwitter_tweet(
            {"tweet": {"text": "hello", "url": "javascript:alert(1)", "author": {"screen_name": "demo"}}},
            "https://x.com/demo/status/123",
        )
        self.assertEqual(safe_final, "https://x.com/demo/status/123")

        # 4. UTF-8 byte-accurate web_page budget truncation retains thousands of Chinese chars (not 200)
        chinese_fetch = WebFetchResult(
            url="https://docs.example.com/cn",
            final_url="https://docs.example.com/cn",
            title="中文技术文档",
            site_name="docs.example.com",
            text="这是一段中文技术文档正文。" * 800,  # ~9600 chars (~28.8KB UTF-8)
            fetched_at="2026-12-21T12:00:00+00:00",
        )
        fetch_env = ToolEnvelope(status="ok", data=chinese_fetch, meta={"truncated": False}, error=None)
        fetch_rec = build_tool_result_record(
            run_id="run-1", tool_call_id="run-1/2", tool_result_id="run-1/2/result",
            tool_name="web_fetch", envelope=fetch_env, scope=scope,
        )
        projected = project_tool_result_for_model(fetch_env, fetch_rec, token_budget=6000)
        projected_text = projected["data"]["web_page"][0]["text"]
        self.assertGreater(len(projected_text), 4000)
        self.assertLessEqual(len(json.dumps(projected, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 18000)

        # 5. Pure empty web_search returns valid no_result AND still rejects fabricated URLs
        empty_env = ToolEnvelope(
            status="ok",
            data=WebSearchResult(query="nonexistent", hits=()),
            meta={"truncated": False},
            error=None,
        )
        empty_rec = build_tool_result_record(
            run_id="run-1", tool_call_id="run-1/3", tool_result_id="run-1/3/result",
            tool_name="web_search", envelope=empty_env, scope=scope,
        )
        empty_ok = finalize_answer("未检索到相关公开资料。", run_id="run-1", tool_results=(empty_rec,), scope=scope)
        self.assertIn("未检索到", empty_ok.answer_text)
        with self.assertRaises(AnswerFinalizationError) as empty_err:
            finalize_answer("未搜到，但可参考 https://fake.example.org/invented 。", run_id="run-1", tool_results=(empty_rec,), scope=scope)
        self.assertEqual(empty_err.exception.code, "UNVERIFIED_WEB_URL")

    def test_codex_review_regressions_url_identity_overlong_upstream_error_and_catchup(self) -> None:
        from datetime import datetime

        from trivae.bootstrap.digest import run_daily_digest
        from trivae.digest.contracts import TIMEZONE
        from trivae.digest.mail import MailSettings
        from trivae.interfaces.digest_cli import resolve_scheduled_delivery_day

        # 1. Cache keeps resource-selecting ?ref= distinct while still dropping utm_source
        self.assertNotEqual(
            normalize_web_url("https://github.com/org/repo?ref=v1"),
            normalize_web_url("https://github.com/org/repo?ref=v2"),
        )
        self.assertEqual(
            normalize_web_url("https://docs.example.com/proxy?utm_source=x"),
            normalize_web_url("https://docs.example.com/proxy"),
        )

        # 2. Evidence URL verification does NOT allow extra ?ref=other or #frag, accepts canonical host case/default port,
        #    and exposes snippet URLs to frontend projection.
        scope = ExecutionScope()
        snippet_hit = WebSearchHit(
            position=1,
            title="Proxy Guide",
            url="https://docs.example.com/proxy",
            snippet="See mirror https://mirror.example.com/guide for details.",
            site_name="docs.example.com",
        )
        env = ToolEnvelope(status="ok", data=WebSearchResult(query="proxy", hits=(snippet_hit,)), meta={"truncated": False}, error=None)
        rec = build_tool_result_record(
            run_id="run-1", tool_call_id="run-1/1", tool_result_id="run-1/1/result",
            tool_name="web_search", envelope=env, scope=scope,
        )
        with self.assertRaises(AnswerFinalizationError) as ref_err:
            finalize_answer("见 https://docs.example.com/proxy?ref=other [w1-1]。", run_id="run-1", tool_results=(rec,), scope=scope)
        self.assertEqual(ref_err.exception.code, "UNVERIFIED_WEB_URL")

        with self.assertRaises(AnswerFinalizationError) as frag_err:
            finalize_answer("见 https://docs.example.com/proxy#other [w1-1]。", run_id="run-1", tool_results=(rec,), scope=scope)
        self.assertEqual(frag_err.exception.code, "UNVERIFIED_WEB_URL")

        canon_ok = finalize_answer(
            "官方 https://DOCS.EXAMPLE.COM:443/proxy 与镜像 https://mirror.example.com/guide [w1-1]。",
            run_id="run-1", tool_results=(rec,), scope=scope,
        )
        projected_src = project_source_summary(answer_source_summaries(canon_ok)[0])
        self.assertIn("https://mirror.example.com/guide", projected_src["urls"])

        # 3. Overlong (>2000 char) hallucinated URL fails strict validation AND is stripped in recovery
        long_fake = "https://fake.example.org/" + ("a" * 2010)
        long_answer = f"官方见 https://docs.example.com/proxy [w1-1]，伪造 {long_fake} 。"
        with self.assertRaises(AnswerFinalizationError) as long_err:
            finalize_answer(long_answer, run_id="run-1", tool_results=(rec,), scope=scope)
        self.assertEqual(long_err.exception.code, "UNVERIFIED_WEB_URL")
        recovered_long = finalize_answer_gracefully(long_answer, run_id="run-1", tool_results=(rec,), scope=scope)
        self.assertEqual(recovered_long.diagnostics.status, "degraded")
        assert recovered_long.artifact is not None
        self.assertNotIn("fake.example.org", recovered_long.artifact.answer_text)
        self.assertIn("https://docs.example.com/proxy[[cite:1]]", recovered_long.artifact.answer_text)

        # 4. TinyFish HTTP 200 error / missing-results payloads raise WebSearchError (never verified empty no_result)
        for body, expected_code in (
            ({"error": "upstream failed"}, "WEB_SEARCH_UPSTREAM_ERROR"),
            ({"results": [], "error": ""}, "WEB_SEARCH_UPSTREAM_ERROR"),
            ({"results": [], "errors": []}, "WEB_SEARCH_UPSTREAM_ERROR"),
            ({"data": []}, "WEB_SEARCH_INVALID_RESPONSE"),
            ({"organic": []}, "WEB_SEARCH_INVALID_RESPONSE"),
            ({"status": "degraded"}, "WEB_SEARCH_INVALID_RESPONSE"),
            ({"results": "bad"}, "WEB_SEARCH_INVALID_RESPONSE"),
        ):
            bad_client = WebSearchClient(
                api_key="test-key",
                transport=httpx.MockTransport(lambda _req, b=body: httpx.Response(200, json=b)),
            )
            with self.assertRaises(WebSearchError) as up_err:
                asyncio.run(bad_client.search("test"))
            self.assertEqual(up_err.exception.error_code, expected_code)
        empty_client = WebSearchClient(
            api_key="test-key",
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={"query": "x", "results": []})),
        )
        self.assertEqual(asyncio.run(empty_client.search("x")).hits, ())

        # 5. Cross-day persistent catch-up (morning < 22:00) targets yesterday, leaving tonight's 22:00 slot intact
        morning = datetime(2026, 12, 21, 9, 0, tzinfo=TIMEZONE)
        evening = datetime(2026, 12, 21, 22, 0, tzinfo=TIMEZONE)
        self.assertEqual(str(resolve_scheduled_delivery_day(morning, scheduled_hour=22)), "2026-12-20")
        self.assertEqual(str(resolve_scheduled_delivery_day(evening, scheduled_hour=22)), "2026-12-21")
        with self.assertRaises(ValueError):
            resolve_scheduled_delivery_day(evening, delivery_day=evening.date(), scheduled_hour=22)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "trivae.sqlite3"
            state_path = tmp_path / "trivae.digest.sqlite3"
            out_dir = tmp_path / "digests"
            mail = MailSettings("smtp.example.com", 465, "u@example.com", "pw", "u@example.com", ("to@example.com",))
            sent_days: list[str] = []

            async def _fake_gen(_db: Path, directory: Path, **kwargs: object) -> dict[str, object]:
                directory.mkdir(parents=True, exist_ok=True)
                report = {
                    "delivery_day": "",
                    "window_start": "2026-12-20T00:00:00+08:00",
                    "window_end": "2026-12-21T00:00:00+08:00",
                    "group_count": 0,
                    "root_message_count": 0,
                    "items": [],
                    "sources": {},
                    "revision": len(sent_days) + 1,
                }
                (directory / "report.json").write_text(json.dumps(report), encoding="utf-8")
                return report

            def _fake_deliver(state: SQLiteDigestState, run_id: str, _settings: MailSettings) -> dict[str, object]:
                run = state.get(run_id)
                sent_days.append(str(run["day"]))
                state.update(run_id, "sent", revision=1, sent_at=evening.isoformat())
                return {"status": "sent", "run_id": run_id, "day": run["day"]}

            with (
                patch("trivae.bootstrap.digest.generate_report", side_effect=_fake_gen),
                patch("trivae.bootstrap.digest.deliver_report", side_effect=_fake_deliver),
            ):
                r1 = asyncio.run(
                    run_daily_digest(
                        db_path, state_path, out_dir, mail,
                        now=morning,
                        delivery_day=resolve_scheduled_delivery_day(morning, scheduled_hour=22),
                    )
                )
                r2 = asyncio.run(
                    run_daily_digest(
                        db_path, state_path, out_dir, mail,
                        now=evening,
                        delivery_day=resolve_scheduled_delivery_day(evening, scheduled_hour=22),
                    )
                )
            self.assertEqual(r1["status"], "sent")
            self.assertEqual(r2["status"], "sent")
            self.assertEqual(sent_days, ["2026-12-20", "2026-12-21"])

    def test_prompt_unchanged_without_web_and_capability_toggle(self) -> None:
        self.assertEqual(build_system_prompt(("lexical_search", "hybrid_search")), SYSTEM_PROMPT)
        web_prompt = build_system_prompt(("lexical_search", "web_search", "web_fetch"))
        self.assertTrue(web_prompt.startswith(SYSTEM_PROMPT))
        self.assertIn("[wN-K]", web_prompt)

        with tempfile.TemporaryDirectory() as tmp:
            registry = CapabilityRegistry()
            client = WebSearchClient(api_key="test-key")
            register_web_tools(registry, Path(tmp) / "trivae.sqlite3", client=client)
            req_off = QueryRequest(query="hi", scope=ExecutionScope(), web_search_enabled=False)
            self.assertNotIn("web_search", with_web_capabilities(req_off, registry).available_capabilities)
            req_on = QueryRequest(query="hi", scope=ExecutionScope(), web_search_enabled=True)
            enabled_caps = with_web_capabilities(req_on, registry).available_capabilities
            self.assertIn("web_search", enabled_caps)
            self.assertIn("web_fetch", enabled_caps)


class WebDigestApiTests(unittest.TestCase):
    def test_digest_routes_empty_readonly_and_enriched_detail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "trivae.sqlite3"
            with patch.dict("os.environ", {"TINYFISH_API_KEY": "test-key"}, clear=False):
                with create_application(db_path) as app:
                    client = TestClient(create_web_app(app))

                    readiness = client.get("/api/readiness").json()
                    self.assertTrue(readiness["web_search"]["available"])

                    empty = client.get("/api/digests")
                    self.assertEqual(empty.status_code, 200)
                    self.assertEqual(empty.json(), {"items": []})
                    self.assertFalse((Path(tmp) / "trivae.digest.sqlite3").exists())

                    # Seed one real digest run + report.json
                    run_id = "20261221-220000-abc12345"
                    run_dir = Path(tmp) / "digests" / run_id
                    run_dir.mkdir(parents=True)
                    report = {
                        "delivery_day": "2026-12-21",
                        "window_start": "2026-12-20T22:00:00+08:00",
                        "window_end": "2026-12-21T22:00:00+08:00",
                        "group_count": 1,
                        "root_message_count": 42,
                        "items": [
                            {
                                "category": "tools",
                                "title": "开源代理工具排查经验",
                                "summary": "实测有效，解决旧版代理超时问题。",
                                "why_it_matters": "避免卡在登录与语音流超时。",
                                "action": "升级客户端或配置按进程代理。",
                                "sources": [
                                    {"id": "m1", "quote": "推荐看 https://github.com/example/tool 实测好用"}
                                ],
                            }
                        ],
                        "sources": {
                            "m1": {
                                "session_id": "qq:10001",
                                "group": "Agent开发群",
                                "sender": "alice",
                                "time": "2026-12-21T14:20:00+08:00",
                                "context_only": False,
                            }
                        },
                    }
                    (run_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
                    state = SQLiteDigestState(Path(tmp) / "trivae.digest.sqlite3")
                    state.create(run_id, "2026-12-21", 1, 2, run_dir, "2026-12-21T22:00:00+08:00")
                    state.update(run_id, "sent", revision=10, sent_at="2026-12-21T22:01:00+08:00")
                    state.close()

                    listed = client.get("/api/digests").json()["items"]
                    self.assertEqual(len(listed), 1)
                    self.assertEqual(listed[0]["day"], "2026-12-21")
                    self.assertEqual(listed[0]["status"], "sent")
                    self.assertEqual(listed[0]["item_count"], 1)

                    detail = client.get(f"/api/digests/{run_id}").json()
                    self.assertEqual(detail["items"][0]["urls"], ["https://github.com/example/tool"])
                    self.assertEqual(detail["items"][0]["speakers"], ["alice"])
                    self.assertEqual(detail["items"][0]["sources"][0]["speaker"], "alice")
                    self.assertEqual(detail["items"][0]["session_ids"], ["qq:10001"])

                    # Traversal rejected
                    self.assertEqual(client.get("/api/digests/..%2Fsecret").status_code, 404)


if __name__ == "__main__":
    unittest.main()
