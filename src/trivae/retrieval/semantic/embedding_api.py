"""OpenAI 兼容 HTTP Embedding API provider 与环境变量装配入口。"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit

import httpx

from trivae.retrieval.semantic.contracts import (
    EmbeddingModelIdentity,
    EmbeddingPooling,
    EmbeddingProvider,
    SemanticEmbeddingError,
)
from trivae.retrieval.semantic.embedding import (
    DEFAULT_EMBEDDING_DIMENSION,
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_EMBEDDING_NORMALIZED,
    DEFAULT_EMBEDDING_POOLING,
    DEFAULT_EMBEDDING_PROVIDER,
    DEFAULT_QUERY_INSTRUCTION,
    SentenceTransformerEmbeddingProvider,
    _format_query_text,
    _normalize_texts,
    _validate_vectors,
)

OPENAI_COMPATIBLE_EMBEDDING_PROVIDER = "openai-compatible"
DEFAULT_API_BATCH_SIZE = 32
DEFAULT_API_TIMEOUT_SECONDS = 30.0
_MAX_ERROR_CODE_CHARS = 64

ENV_EMBEDDING_PROVIDER = "TRIVAE_EMBEDDING_PROVIDER"
ENV_EMBEDDING_BASE_URL = "TRIVAE_EMBEDDING_BASE_URL"
ENV_EMBEDDING_KEY = "TRIVAE_EMBEDDING_KEY"
ENV_EMBEDDING_MODEL = "TRIVAE_EMBEDDING_MODEL"
ENV_EMBEDDING_DIMENSION = "TRIVAE_EMBEDDING_DIMENSION"
ENV_EMBEDDING_IDENTITY_PROVIDER = "TRIVAE_EMBEDDING_IDENTITY_PROVIDER"
ENV_EMBEDDING_BATCH_SIZE = "TRIVAE_EMBEDDING_BATCH_SIZE"
ENV_EMBEDDING_TIMEOUT = "TRIVAE_EMBEDDING_TIMEOUT"


class OpenAICompatibleEmbeddingProvider:
    """基于标准 OpenAI ``/embeddings`` HTTP API 的轻量 Embedding provider，免装本地 PyTorch。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = DEFAULT_EMBEDDING_MODEL,
        dimension: int = DEFAULT_EMBEDDING_DIMENSION,
        pooling: EmbeddingPooling = DEFAULT_EMBEDDING_POOLING,
        normalized: bool = DEFAULT_EMBEDDING_NORMALIZED,
        query_instruction: str = DEFAULT_QUERY_INSTRUCTION,
        identity_provider: str = OPENAI_COMPATIBLE_EMBEDDING_PROVIDER,
        batch_size: int = DEFAULT_API_BATCH_SIZE,
        timeout: float = DEFAULT_API_TIMEOUT_SECONDS,
        client: httpx.Client | None = None,
    ) -> None:
        cleaned_url = base_url.strip().rstrip("/") if isinstance(base_url, str) else ""
        parsed = urlsplit(cleaned_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("embedding base_url must be a valid http(s) URL")
        cleaned_key = api_key.strip() if isinstance(api_key, str) else ""
        if not cleaned_key:
            raise ValueError("embedding api_key must be non-empty")
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError("embedding batch_size must be positive")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("embedding timeout must be positive")

        self._endpoint = cleaned_url if cleaned_url.endswith("/embeddings") else f"{cleaned_url}/embeddings"
        self._api_key = cleaned_key
        self._batch_size = batch_size
        self._timeout = float(timeout)
        self._client = client
        self._identity = EmbeddingModelIdentity(
            provider=identity_provider,
            model=model,
            dimension=dimension,
            pooling=pooling,
            normalized=normalized,
            query_instruction=query_instruction,
        )

    @property
    def identity(self) -> EmbeddingModelIdentity:
        """返回不含密钥的追踪身份；不会触发网络请求。"""

        return self._identity

    @property
    def document_batch_size(self) -> int:
        return self._batch_size

    def preload(self) -> None:
        """远程 HTTP API 无本地模型权重需要预加载。"""

    def warmup(self) -> None:
        self.embed_query("warmup")

    def embed_documents(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        normalized_texts = _normalize_texts(texts, "documents")
        if not normalized_texts:
            return ()
        vectors: list[tuple[float, ...]] = []
        if self._client is not None:
            for start in range(0, len(normalized_texts), self._batch_size):
                batch = normalized_texts[start : start + self._batch_size]
                vectors.extend(self._request_batch(self._client, batch))
            return tuple(vectors)
        with httpx.Client(timeout=self._timeout) as client:
            for start in range(0, len(normalized_texts), self._batch_size):
                batch = normalized_texts[start : start + self._batch_size]
                vectors.extend(self._request_batch(client, batch))
        return tuple(vectors)

    def embed_query(self, text: str) -> tuple[float, ...]:
        normalized_texts = _normalize_texts((text,), "query")
        instructed = _format_query_text(self._identity.query_instruction, normalized_texts[0])
        if self._client is not None:
            return self._request_batch(self._client, (instructed,))[0]
        with httpx.Client(timeout=self._timeout) as client:
            return self._request_batch(client, (instructed,))[0]

    def _request_batch(
        self,
        client: httpx.Client,
        batch: tuple[str, ...],
    ) -> tuple[tuple[float, ...], ...]:
        payload: dict[str, object] = {
            "model": self._identity.model,
            "input": list(batch),
            "encoding_format": "float",
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        try:
            response = client.post(self._endpoint, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise SemanticEmbeddingError(
                f"embedding API request failed: {type(exc).__name__}: {exc}"
            ) from exc

        if response.status_code >= 400:
            detail = _extract_safe_http_error_detail(response)
            suffix = f" ({detail})" if detail else ""
            raise SemanticEmbeddingError(f"embedding API returned HTTP {response.status_code}{suffix}")
        try:
            body = response.json()
        except ValueError as exc:
            raise SemanticEmbeddingError(f"embedding API returned invalid JSON: {exc}") from exc

        if not isinstance(body, Mapping) or not isinstance(body.get("data"), list):
            raise SemanticEmbeddingError("embedding API response missing data list")
        data_items = body["data"]
        if len(data_items) != len(batch):
            raise SemanticEmbeddingError(
                f"embedding output count mismatch: expected {len(batch)}, got {len(data_items)}"
            )

        ordered: list[object] = [None] * len(batch)
        seen_indices: set[int] = set()
        for pos, item in enumerate(data_items):
            if not isinstance(item, Mapping) or "embedding" not in item:
                raise SemanticEmbeddingError("embedding API response item missing embedding field")
            raw_index = item.get("index", pos)
            if isinstance(raw_index, bool) or not isinstance(raw_index, int) or not (0 <= raw_index < len(batch)):
                raise SemanticEmbeddingError(f"embedding API response has invalid index: {raw_index!r}")
            if raw_index in seen_indices:
                raise SemanticEmbeddingError(f"embedding API response has duplicate index: {raw_index}")
            seen_indices.add(raw_index)
            ordered[raw_index] = item["embedding"]

        return _validate_vectors(
            ordered,
            expected_count=len(batch),
            dimension=self._identity.dimension,
            normalized=self._identity.normalized,
        )


def _extract_safe_http_error_detail(response: httpx.Response) -> str:
    """仅提取服务端错误 JSON 中的结构化 error.type/error.code，不回显任意正文以防泄露群聊内容或密钥。"""

    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, Mapping):
        return ""
    error = body.get("error")
    if not isinstance(error, Mapping):
        return ""
    parts: list[str] = []
    for field in ("type", "code"):
        raw = error.get(field)
        if isinstance(raw, str):
            cleaned = raw.strip()
            if cleaned and len(cleaned) <= _MAX_ERROR_CODE_CHARS and not any(ch.isspace() for ch in cleaned):
                parts.append(f"{field}={cleaned}")
    return ", ".join(parts)


def _parse_positive_int_env(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise SemanticEmbeddingError(f"{name} must be a positive integer") from exc
    if value <= 0:
        raise SemanticEmbeddingError(f"{name} must be a positive integer")
    return value


def _parse_positive_float_env(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise SemanticEmbeddingError(f"{name} must be a positive number") from exc
    if not math.isfinite(value) or value <= 0:
        raise SemanticEmbeddingError(f"{name} must be a positive number")
    return value


def create_embedding_provider(environ: Mapping[str, str] | None = None) -> EmbeddingProvider:
    """按环境变量装配 Embedding provider；未显式指定时保持默认本地 sentence-transformers。"""

    env = os.environ if environ is None else environ
    provider_name = env.get(ENV_EMBEDDING_PROVIDER, DEFAULT_EMBEDDING_PROVIDER).strip() or DEFAULT_EMBEDDING_PROVIDER
    if provider_name == DEFAULT_EMBEDDING_PROVIDER:
        return SentenceTransformerEmbeddingProvider()
    if provider_name != OPENAI_COMPATIBLE_EMBEDDING_PROVIDER:
        raise SemanticEmbeddingError(
            f"unsupported {ENV_EMBEDDING_PROVIDER}: {provider_name!r} "
            f"(expected {DEFAULT_EMBEDDING_PROVIDER!r} or {OPENAI_COMPATIBLE_EMBEDDING_PROVIDER!r})"
        )

    base_url = env.get(ENV_EMBEDDING_BASE_URL, "").strip()
    if not base_url:
        raise SemanticEmbeddingError(
            f"{ENV_EMBEDDING_BASE_URL} is required when {ENV_EMBEDDING_PROVIDER}={OPENAI_COMPATIBLE_EMBEDDING_PROVIDER}"
        )
    api_key = env.get(ENV_EMBEDDING_KEY, "").strip()
    if not api_key:
        raise SemanticEmbeddingError(
            f"{ENV_EMBEDDING_KEY} is required when {ENV_EMBEDDING_PROVIDER}={OPENAI_COMPATIBLE_EMBEDDING_PROVIDER}"
        )
    model = env.get(ENV_EMBEDDING_MODEL, "").strip() or DEFAULT_EMBEDDING_MODEL
    dimension = _parse_positive_int_env(env, ENV_EMBEDDING_DIMENSION, DEFAULT_EMBEDDING_DIMENSION)
    identity_provider = env.get(ENV_EMBEDDING_IDENTITY_PROVIDER, "").strip() or OPENAI_COMPATIBLE_EMBEDDING_PROVIDER
    batch_size = _parse_positive_int_env(env, ENV_EMBEDDING_BATCH_SIZE, DEFAULT_API_BATCH_SIZE)
    timeout = _parse_positive_float_env(env, ENV_EMBEDDING_TIMEOUT, DEFAULT_API_TIMEOUT_SECONDS)

    try:
        return OpenAICompatibleEmbeddingProvider(
            base_url=base_url,
            api_key=api_key,
            model=model,
            dimension=dimension,
            identity_provider=identity_provider,
            batch_size=batch_size,
            timeout=timeout,
        )
    except ValueError as exc:
        raise SemanticEmbeddingError(str(exc)) from exc
