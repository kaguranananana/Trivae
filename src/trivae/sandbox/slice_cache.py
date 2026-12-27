from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

from trivae.retrieval.structured import ScopeFilters
from trivae.sandbox.contracts import normalize_sandbox_text_contains
from trivae.sandbox.slice_export import ScopedSliceExport, export_scoped_sqlite_slice

SliceCacheKey = tuple[
    Path,
    tuple[str, ...] | None,
    int | None,
    int | None,
    int,
    bool,
    tuple[str, ...] | None,
]


class SandboxSliceCache:
    def __init__(self) -> None:
        self._dir: Path | None = None
        self._entries: dict[SliceCacheKey, ScopedSliceExport] = {}
        self._lock = asyncio.Lock()
        self._counter = 0
        self._closed = False

    def _ensure_dir(self) -> Path:
        if self._closed:
            raise RuntimeError("sandbox slice cache is closed")
        if self._dir is None:
            directory = Path(tempfile.mkdtemp(prefix="trivae-sbx-run-"))
            os.chmod(directory, 0o711)
            self._dir = directory
        return self._dir

    @staticmethod
    def _make_key(
        database_path: Path,
        scope: ScopeFilters,
        max_messages: int,
        *,
        extract_urls: bool,
        text_contains: Sequence[str] | None = None,
    ) -> SliceCacheKey:
        sessions = None if scope.session_ids is None else tuple(sorted(scope.session_ids))
        normalized = normalize_sandbox_text_contains(text_contains)
        terms = None if normalized is None else tuple(sorted(normalized))
        return (
            database_path.resolve(),
            sessions,
            scope.start_timestamp,
            scope.end_timestamp,
            max_messages,
            extract_urls,
            terms,
        )

    async def get_or_export(
        self,
        database_path: Path,
        scope: ScopeFilters,
        *,
        max_messages: int,
        text_contains: Sequence[str] | None = None,
        url_extractor: Callable[[str], Sequence[str]] | None = None,
    ) -> tuple[ScopedSliceExport, bool]:
        normalized = normalize_sandbox_text_contains(text_contains)
        key = self._make_key(
            database_path,
            scope,
            max_messages,
            extract_urls=url_extractor is not None,
            text_contains=normalized,
        )
        async with self._lock:
            if self._closed:
                raise RuntimeError("sandbox slice cache is closed")
            cached = self._entries.get(key)
            if cached is not None and cached.slice_path.is_file():
                return cached, True
            root = self._ensure_dir()
            self._counter += 1
            slice_path = root / f"slice-{self._counter}.sqlite3"
            exported = await asyncio.to_thread(
                export_scoped_sqlite_slice,
                database_path,
                slice_path,
                scope,
                max_messages=max_messages,
                text_contains=normalized,
                url_extractor=url_extractor,
            )
            if self._closed:
                try:
                    if slice_path.exists():
                        slice_path.unlink()
                    if root.exists():
                        shutil.rmtree(root)
                except OSError as exc:
                    logging.getLogger(__name__).warning("failed to remove closed sandbox slice artifact %s: %s", slice_path, exc)
                raise RuntimeError("sandbox slice cache is closed")
            self._entries[key] = exported
            return exported, False

    def close(self) -> None:
        self._closed = True
        self._entries.clear()
        directory = self._dir
        self._dir = None
        if directory is None or not directory.exists():
            return
        try:
            shutil.rmtree(directory)
        except OSError as exc:
            logging.getLogger(__name__).warning("failed to remove sandbox slice cache dir %s: %s", directory, exc)
