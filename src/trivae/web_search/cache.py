"""独立派生的本地链接摘要缓存（SQLite），避免同 URL 重复触发外部 Fetch 消耗。"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

DEFAULT_LINK_CACHE_TTL_SECONDS = 24 * 3600
_TRACKING_QUERY_KEYS = frozenset({
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
    "spm",
    "vd_source",
})
_X_TRACKING_KEYS = frozenset({"s", "t"})
_X_HOSTS = frozenset({"x.com", "twitter.com", "mobile.twitter.com", "www.x.com", "www.twitter.com"})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS link_digests (
    normalized_url TEXT PRIMARY KEY,
    final_url TEXT NOT NULL,
    title TEXT NOT NULL,
    site_name TEXT NOT NULL,
    text TEXT NOT NULL,
    fetched_at_ms INTEGER NOT NULL,
    expires_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_link_digests_expires ON link_digests(expires_at_ms);
"""


def default_web_cache_path(database_path: Path) -> Path:
    """派生与 Canonical Store 同目录的独立链接缓存库路径。"""

    return database_path.with_name(f"{database_path.stem}.web_cache.sqlite3")


def normalize_web_url(raw_url: str) -> str:
    """规范化 URL 用于缓存键去重：去 fragment、小写域名、清理常见追踪参数。"""

    parsed = urlsplit(raw_url.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    port = parsed.port
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc = host if port is None or default_port else f"{host}:{port}"
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    drop_keys = _TRACKING_QUERY_KEYS | (_X_TRACKING_KEYS if host in _X_HOSTS else frozenset())
    kept_query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False) if k.lower() not in drop_keys]
    kept_query.sort()
    return urlunsplit((scheme, netloc, path, urlencode(kept_query), ""))


@dataclass(frozen=True)
class CachedWebPage:
    """缓存命中的网页全文与元信息。"""

    normalized_url: str
    final_url: str
    title: str
    site_name: str
    text: str
    fetched_at_ms: int


class LinkDigestCache:
    """惰性建表的轻量链接缓存；未写入前绝不创建空数据库文件。"""

    def __init__(self, cache_path: Path, *, default_ttl_seconds: int = DEFAULT_LINK_CACHE_TTL_SECONDS) -> None:
        self.cache_path = cache_path.resolve()
        self.default_ttl_seconds = default_ttl_seconds

    def get(self, url: str, *, now_ms: int | None = None) -> CachedWebPage | None:
        """只读查缓存，未建库或已过期返回 None。"""

        if not self.cache_path.is_file():
            return None
        key = normalize_web_url(url)
        current_ms = int(time.time() * 1000) if now_ms is None else now_ms
        try:
            with closing(sqlite3.connect(self.cache_path.as_uri() + "?mode=ro", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT normalized_url, final_url, title, site_name, text, fetched_at_ms, expires_at_ms "
                    "FROM link_digests WHERE normalized_url = ?",
                    (key,),
                ).fetchone()
        except sqlite3.Error:
            return None
        if row is None or int(row["expires_at_ms"]) <= current_ms:
            return None
        return CachedWebPage(
            normalized_url=str(row["normalized_url"]),
            final_url=str(row["final_url"]),
            title=str(row["title"]),
            site_name=str(row["site_name"]),
            text=str(row["text"]),
            fetched_at_ms=int(row["fetched_at_ms"]),
        )

    def put(
        self,
        *,
        url: str,
        final_url: str,
        title: str,
        site_name: str,
        text: str,
        ttl_seconds: int | None = None,
        now_ms: int | None = None,
    ) -> CachedWebPage:
        """写入或刷新缓存条目，顺手清理已过期记录。"""

        key = normalize_web_url(url)
        current_ms = int(time.time() * 1000) if now_ms is None else now_ms
        ttl = self.default_ttl_seconds if ttl_seconds is None else max(60, ttl_seconds)
        expires_ms = current_ms + ttl * 1000
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.cache_path, timeout=5.0)) as conn:
            conn.executescript(_SCHEMA_SQL)
            conn.execute(
                "INSERT INTO link_digests(normalized_url, final_url, title, site_name, text, fetched_at_ms, expires_at_ms) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(normalized_url) DO UPDATE SET "
                "final_url = excluded.final_url, title = excluded.title, site_name = excluded.site_name, "
                "text = excluded.text, fetched_at_ms = excluded.fetched_at_ms, expires_at_ms = excluded.expires_at_ms",
                (key, final_url, title, site_name, text, current_ms, expires_ms),
            )
            conn.execute("DELETE FROM link_digests WHERE expires_at_ms <= ?", (current_ms,))
            conn.commit()
        return CachedWebPage(
            normalized_url=key,
            final_url=final_url,
            title=title,
            site_name=site_name,
            text=text,
            fetched_at_ms=current_ms,
        )
