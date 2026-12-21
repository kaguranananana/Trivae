"""TinyFish Search/Fetch 与 fxtwitter 单推文快通道客户端。"""

from __future__ import annotations

import ipaddress
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

ENV_TINYFISH_API_KEY = "TINYFISH_API_KEY"
TINYFISH_SEARCH_URL = "https://api.search.tinyfish.ai/"
TINYFISH_FETCH_URL = "https://api.fetch.tinyfish.ai/"
FXTWITTER_API_BASE = "https://api.fxtwitter.com"

DEFAULT_SEARCH_TIMEOUT_SECONDS = 18.0
DEFAULT_FETCH_TIMEOUT_SECONDS = 25.0
DEFAULT_FXTWITTER_TIMEOUT_SECONDS = 10.0
MAX_STORED_FETCH_CHARS = 24000
MAX_SNIPPET_CHARS = 400
MAX_EXCERPT_CHARS = 500
TINYFISH_FETCH_TTL_SECONDS = 3600

_X_STATUS_RE = re.compile(
    r"^https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,30})/status/(\d+)(?:[/?#].*)?$",
    re.IGNORECASE,
)
_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "metadata.google.internal"})


class WebSearchError(RuntimeError):
    """联网搜索或正文抓取异常，携带稳定错误码。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = code


def tinyfish_api_key() -> str | None:
    """读取环境变量中的 TinyFish API Key；未配置时返回 None。"""

    raw = os.environ.get(ENV_TINYFISH_API_KEY, "").strip()
    return raw or None


def validate_public_http_url(raw_url: str) -> str:
    """校验公开 http(s) URL，拒绝凭据、非法端口、本地回环及私网字面 IP，防 SSRF。"""

    if not isinstance(raw_url, str) or not raw_url.strip():
        raise WebSearchError("INVALID_WEB_URL", "URL must be a non-empty http(s) string")
    url = raw_url.strip()
    if len(url) > 2000 or any(ch.isspace() for ch in url):
        raise WebSearchError("INVALID_WEB_URL", "URL contains whitespace or exceeds length limit")
    try:
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError as exc:
        raise WebSearchError("INVALID_WEB_URL", "URL syntax or port is invalid") from exc
    if parsed.scheme.lower() not in {"http", "https"}:
        raise WebSearchError("INVALID_WEB_URL", "Only http and https URLs are allowed")
    if parsed.username is not None or parsed.password is not None:
        raise WebSearchError("INVALID_WEB_URL", "URLs with embedded credentials are not allowed")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or host in _BLOCKED_HOSTNAMES or host.endswith((".local", ".internal", ".localhost")):
        raise WebSearchError("BLOCKED_WEB_URL", "Private or local hostnames are not allowed")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and not ip.is_global:
        raise WebSearchError("BLOCKED_WEB_URL", "Non-public IP addresses are not allowed")
    return url


def _site_name_of(url: str, fallback: str = "") -> str:
    cleaned = fallback.strip()
    if cleaned:
        return cleaned
    host = (urlsplit(url).hostname or "").lower()
    return host.removeprefix("www.")


def _iso_utc(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class WebSearchHit:
    """单条联网搜索结果。"""

    position: int
    title: str
    url: str
    snippet: str
    site_name: str

    def to_dict(self) -> dict[str, object]:
        from trivae.query.evidence.types import extract_urls

        urls = list(dict.fromkeys([self.url, *extract_urls(self.snippet)]))[:32]
        return {
            "position": self.position,
            "title": self.title,
            "url": self.url,
            "urls": urls,
            "site_name": self.site_name,
            "snippet": self.snippet,
        }


@dataclass(frozen=True)
class WebSearchResult:
    """联网搜索结构化返回。"""

    query: str
    hits: tuple[WebSearchHit, ...]
    provider: str = "tinyfish"

    def query_snapshot(self) -> dict[str, object]:
        return {"query": self.query, "provider": self.provider, "returned_count": len(self.hits)}

    def to_dict(self) -> dict[str, object]:
        return {
            "query": self.query,
            "provider": self.provider,
            "web_results": [hit.to_dict() for hit in self.hits],
        }


@dataclass(frozen=True)
class WebFetchResult:
    """单页抓取（或命中本地缓存）的结构化正文结果。"""

    url: str
    final_url: str
    title: str
    site_name: str
    text: str
    fetched_at: str
    from_cache: bool = False
    truncated: bool = False
    source_kind: str = "tinyfish"

    def query_snapshot(self) -> dict[str, object]:
        from trivae.query.evidence.types import extract_urls

        body_urls = extract_urls(self.text)
        all_urls = tuple(dict.fromkeys([u for u in (self.url, self.final_url, *body_urls) if u]))[:64]
        return {
            "url": self.url,
            "final_url": self.final_url,
            "source_kind": self.source_kind,
            "from_cache": self.from_cache,
            "truncated": self.truncated,
            "page_urls": list(all_urls),
        }

    def structured_summary(self) -> dict[str, object]:
        """用于 Evidence/SourceSidePanel 的有界摘要，不含超大全文。"""

        from trivae.query.evidence.types import extract_urls

        excerpt = self.text[:MAX_EXCERPT_CHARS]
        if len(self.text) > MAX_EXCERPT_CHARS:
            excerpt = excerpt.rstrip() + "…"
        page_urls = list(dict.fromkeys([u for u in (self.url, self.final_url, *extract_urls(self.text)) if u]))[:32]
        return {
            "title": self.title or self.site_name or self.final_url,
            "url": self.final_url or self.url,
            "site_name": self.site_name,
            "excerpt": excerpt,
            "fetched_at": self.fetched_at,
            "from_cache": self.from_cache,
            "source_kind": self.source_kind,
            "urls": page_urls,
        }

    def to_dict(self) -> dict[str, object]:
        return {
            "url": self.url,
            "final_url": self.final_url,
            "source_kind": self.source_kind,
            "from_cache": self.from_cache,
            "truncated": self.truncated,
            "web_page": [
                {
                    "title": self.title,
                    "url": self.final_url or self.url,
                    "site_name": self.site_name,
                    "fetched_at": self.fetched_at,
                    "from_cache": self.from_cache,
                    "text": self.text,
                }
            ],
        }


def _format_fxtwitter_tweet(payload: dict[str, Any], original_url: str) -> tuple[str, str, str]:
    tweet = payload.get("tweet")
    if not isinstance(tweet, dict):
        raise WebSearchError("WEB_FETCH_EMPTY", "fxtwitter returned no tweet payload")
    raw_author = tweet.get("author")
    author: dict[str, Any] = raw_author if isinstance(raw_author, dict) else {}
    author_name = str(author.get("name") or "").strip()
    screen_name = str(author.get("screen_name") or "").strip()
    created_at = str(tweet.get("created_at") or "").strip()
    text = str(tweet.get("text") or "").strip()
    article = tweet.get("article")
    if isinstance(article, dict):
        article_title = str(article.get("title") or "").strip()
        article_preview = str(article.get("preview_text") or "").strip()
        blocks = article.get("content", {}).get("blocks") if isinstance(article.get("content"), dict) else None
        if isinstance(blocks, list):
            joined = "\n".join(str(b.get("text") or "").strip() for b in blocks if isinstance(b, dict) and b.get("text"))
            if joined:
                text = f"{article_title}\n\n{joined}" if article_title else joined
        elif article_preview and not text:
            text = f"{article_title}\n\n{article_preview}" if article_title else article_preview
    parts: list[str] = []
    header = f"@{screen_name} ({author_name})" if screen_name and author_name else (f"@{screen_name}" if screen_name else author_name)
    if header:
        parts.append(f"作者：{header}")
    if created_at:
        parts.append(f"发布时间：{created_at}")
    if text:
        parts.append(text)
    quote_obj = tweet.get("quote")
    if isinstance(quote_obj, dict) and quote_obj.get("text"):
        raw_q_author = quote_obj.get("author")
        q_author: dict[str, Any] = raw_q_author if isinstance(raw_q_author, dict) else {}
        q_handle = str(q_author.get("screen_name") or "").strip()
        q_prefix = f"引用 @{q_handle}：" if q_handle else "引用推文："
        parts.append(f"\n{q_prefix}{str(quote_obj['text']).strip()}")
    combined = "\n".join(parts).strip()
    if not combined:
        raise WebSearchError("WEB_FETCH_EMPTY", "fxtwitter tweet contains no readable text")
    title = f"X 推文 · @{screen_name}" if screen_name else "X 推文"
    raw_final = str(tweet.get("url") or "").strip()
    try:
        final_url = validate_public_http_url(raw_final) if raw_final else original_url
    except WebSearchError:
        final_url = original_url
    return title, final_url, combined[:MAX_STORED_FETCH_CHARS]


class WebSearchClient:
    """面向外部网页检索与抓取的异步客户端（TinyFish + fxtwitter 快通道）。"""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._explicit_api_key = api_key
        self._transport = transport

    def _require_key(self) -> str:
        key = self._explicit_api_key if self._explicit_api_key is not None else tinyfish_api_key()
        if not key:
            raise WebSearchError("WEB_SEARCH_NOT_CONFIGURED", "未配置 TINYFISH_API_KEY，无法执行联网搜索")
        return key

    def is_configured(self) -> bool:
        key = self._explicit_api_key if self._explicit_api_key is not None else tinyfish_api_key()
        return bool(key)

    async def search(self, query: str, *, limit: int = 5) -> WebSearchResult:
        """调用 TinyFish Search API 返回公开网页线索列表。"""

        key = self._require_key()
        url = f"{TINYFISH_SEARCH_URL}?query={quote(query)}"
        try:
            async with httpx.AsyncClient(
                timeout=DEFAULT_SEARCH_TIMEOUT_SECONDS,
                transport=self._transport,
                follow_redirects=True,
            ) as client:
                response = await client.get(url, headers={"X-API-Key": key})
        except httpx.TimeoutException as exc:
            raise WebSearchError("WEB_SEARCH_TIMEOUT", "联网搜索请求超时，请稍后再试") from exc
        except httpx.HTTPError as exc:
            raise WebSearchError("WEB_SEARCH_NETWORK_ERROR", f"联网搜索网络异常：{type(exc).__name__}") from exc

        if response.status_code in (401, 403):
            raise WebSearchError("WEB_SEARCH_AUTH_ERROR", "TinyFish API Key 无效或无权限")
        if response.status_code == 429:
            raise WebSearchError("WEB_SEARCH_RATE_LIMITED", "TinyFish 搜索频率超限，请稍后再试")
        if response.status_code >= 400:
            raise WebSearchError("WEB_SEARCH_UPSTREAM_ERROR", f"TinyFish 搜索返回 HTTP {response.status_code}")

        try:
            payload = response.json()
        except ValueError as exc:
            raise WebSearchError("WEB_SEARCH_INVALID_RESPONSE", "TinyFish 搜索返回了无效 JSON") from exc

        if not isinstance(payload, dict):
            raise WebSearchError("WEB_SEARCH_INVALID_RESPONSE", "TinyFish 搜索响应格式异常")
        if "error" in payload or "errors" in payload:
            err_detail = payload.get("error") if "error" in payload else payload.get("errors")
            raise WebSearchError("WEB_SEARCH_UPSTREAM_ERROR", f"TinyFish 搜索返回错误：{err_detail}")
        raw_items = payload.get("results")
        if not isinstance(raw_items, list):
            raise WebSearchError("WEB_SEARCH_INVALID_RESPONSE", "TinyFish 搜索响应缺少有效 results 列表")
        hits: list[WebSearchHit] = []
        for idx, item in enumerate(raw_items, start=1):
            if len(hits) >= limit:
                break
            if not isinstance(item, dict):
                continue
            item_url = str(item.get("url") or item.get("link") or "").strip()
            if not item_url:
                continue
            try:
                safe_url = validate_public_http_url(item_url)
            except WebSearchError:
                continue
            title = str(item.get("title") or item.get("name") or safe_url).strip()[:200]
            snippet = str(item.get("snippet") or item.get("description") or item.get("content") or "").strip()
            snippet = snippet[:MAX_SNIPPET_CHARS]
            site_name = _site_name_of(safe_url, str(item.get("site_name") or ""))
            hits.append(
                WebSearchHit(
                    position=int(item.get("position") or idx),
                    title=title,
                    url=safe_url,
                    snippet=snippet,
                    site_name=site_name,
                )
            )
        return WebSearchResult(query=query, hits=tuple(hits), provider="tinyfish")

    async def _try_fetch_fxtwitter(self, url: str) -> WebFetchResult | None:
        match = _X_STATUS_RE.match(url)
        if match is None:
            return None
        user, status_id = match.group(1), match.group(2)
        api_url = f"{FXTWITTER_API_BASE}/{user}/status/{status_id}"
        try:
            async with httpx.AsyncClient(
                timeout=DEFAULT_FXTWITTER_TIMEOUT_SECONDS,
                transport=self._transport,
                follow_redirects=True,
            ) as client:
                response = await client.get(api_url, headers={"User-Agent": "Trivae/1.0"})
            if response.status_code != 200:
                return None
            payload = response.json()
            if not isinstance(payload, dict):
                return None
            title, final_url, text = _format_fxtwitter_tweet(payload, url)
        except (httpx.HTTPError, ValueError, WebSearchError):
            return None
        now_ms = int(time.time() * 1000)
        return WebFetchResult(
            url=url,
            final_url=final_url,
            title=title,
            site_name="x.com",
            text=text,
            fetched_at=_iso_utc(now_ms),
            from_cache=False,
            truncated=len(text) >= MAX_STORED_FETCH_CHARS,
            source_kind="fxtwitter",
        )

    async def fetch(self, url: str, *, max_chars: int = 12000) -> WebFetchResult:
        """抓取单个公开网页或 X 推文正文（X 推文优先走 fxtwitter 快通道，失败回落 TinyFish Fetch）。"""

        safe_url = validate_public_http_url(url)
        fx = await self._try_fetch_fxtwitter(safe_url)
        if fx is not None:
            if len(fx.text) > max_chars:
                return WebFetchResult(
                    url=fx.url,
                    final_url=fx.final_url,
                    title=fx.title,
                    site_name=fx.site_name,
                    text=fx.text[:max_chars],
                    fetched_at=fx.fetched_at,
                    from_cache=False,
                    truncated=True,
                    source_kind=fx.source_kind,
                )
            return fx

        key = self._require_key()
        try:
            async with httpx.AsyncClient(
                timeout=DEFAULT_FETCH_TIMEOUT_SECONDS,
                transport=self._transport,
                follow_redirects=True,
            ) as client:
                response = await client.post(
                    TINYFISH_FETCH_URL,
                    headers={"X-API-Key": key, "Content-Type": "application/json"},
                    json={"urls": [safe_url], "ttl": TINYFISH_FETCH_TTL_SECONDS},
                )
        except httpx.TimeoutException as exc:
            raise WebSearchError("WEB_FETCH_TIMEOUT", "网页抓取超时，请稍后再试") from exc
        except httpx.HTTPError as exc:
            raise WebSearchError("WEB_FETCH_NETWORK_ERROR", f"网页抓取网络异常：{type(exc).__name__}") from exc

        if response.status_code in (401, 403):
            raise WebSearchError("WEB_FETCH_AUTH_ERROR", "TinyFish API Key 无效或无权限")
        if response.status_code == 429:
            raise WebSearchError("WEB_FETCH_RATE_LIMITED", "TinyFish 抓包频率超限，请稍后再试")
        if response.status_code >= 400:
            raise WebSearchError("WEB_FETCH_UPSTREAM_ERROR", f"TinyFish 抓取返回 HTTP {response.status_code}")

        try:
            payload = response.json()
        except ValueError as exc:
            raise WebSearchError("WEB_FETCH_INVALID_RESPONSE", "TinyFish 抓取返回了无效 JSON") from exc

        results = payload.get("results")
        if not isinstance(results, list) or not results or not isinstance(results[0], dict):
            raise WebSearchError("WEB_FETCH_EMPTY", "未能抓取到该网页的正文内容")
        item = results[0]
        raw_text = str(item.get("text") or item.get("content") or item.get("description") or "").strip()
        if not raw_text:
            raise WebSearchError("WEB_FETCH_EMPTY", "网页未返回可读正文（可能需要登录或触发反爬）")
        final_url_raw = str(item.get("final_url") or item.get("url") or safe_url).strip() or safe_url
        try:
            final_url = validate_public_http_url(final_url_raw)
        except WebSearchError:
            final_url = safe_url
        title = str(item.get("title") or "").strip()[:240]
        site_name = _site_name_of(final_url)
        stored_text = raw_text[:MAX_STORED_FETCH_CHARS]
        truncated = len(raw_text) > max_chars
        now_ms = int(time.time() * 1000)
        return WebFetchResult(
            url=safe_url,
            final_url=final_url,
            title=title or site_name,
            site_name=site_name,
            text=stored_text[:max_chars],
            fetched_at=_iso_utc(now_ms),
            from_cache=False,
            truncated=truncated,
            source_kind="tinyfish",
        )
