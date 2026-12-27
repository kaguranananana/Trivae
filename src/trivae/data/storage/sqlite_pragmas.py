from __future__ import annotations

import os
import sqlite3
import threading
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

DEFAULT_BUSY_TIMEOUT_MS = 10_000
DEFAULT_CACHE_KB = 65_536
DEFAULT_MMAP_BYTES = 1_073_741_824
DEFAULT_JOURNAL_SIZE_LIMIT_BYTES = 67_108_864
ENV_SQLITE_CACHE_KB = "TRIVAE_SQLITE_CACHE_KB"
ENV_SQLITE_MMAP_BYTES = "TRIVAE_SQLITE_MMAP_BYTES"


def _readonly_uri(database_path: Path) -> str:
    return f"{database_path.resolve().as_uri()}?mode=ro"


def _env_non_negative_cap(name: str, value: int) -> tuple[int, bool]:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return value, False
    try:
        parsed = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a non-negative integer, got {raw!r}") from exc
    if parsed < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {parsed}")
    return min(value, parsed), True


def configure_sqlite_connection(
    connection: sqlite3.Connection,
    *,
    readonly: bool = False,
    cache_kb: int = DEFAULT_CACHE_KB,
    mmap_bytes: int = DEFAULT_MMAP_BYTES,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
) -> None:
    effective_cache_kb, cache_overridden = _env_non_negative_cap(ENV_SQLITE_CACHE_KB, int(cache_kb))
    effective_mmap_bytes, _ = _env_non_negative_cap(ENV_SQLITE_MMAP_BYTES, int(mmap_bytes))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    connection.execute("PRAGMA temp_store = MEMORY")
    if effective_cache_kb > 0:
        connection.execute(f"PRAGMA cache_size = -{effective_cache_kb}")
    elif cache_overridden:
        connection.execute("PRAGMA cache_size = 0")
    if readonly:
        connection.execute("PRAGMA query_only = ON")
    else:
        connection.execute("PRAGMA synchronous = NORMAL")
        connection.execute(f"PRAGMA journal_size_limit = {DEFAULT_JOURNAL_SIZE_LIMIT_BYTES}")
    connection.execute(f"PRAGMA mmap_size = {max(0, effective_mmap_bytes)}")


@contextmanager
def read_snapshot(connection: sqlite3.Connection) -> Iterator[None]:
    if connection.in_transaction:
        yield
        return
    connection.execute("BEGIN")
    try:
        yield
    finally:
        if connection.in_transaction:
            connection.rollback()


class _ThreadConnectionHandle:
    __slots__ = ("_pool_ref", "_key", "connection")

    def __init__(
        self,
        pool: ThreadLocalReadConnectionPool,
        key: int,
        connection: sqlite3.Connection,
    ) -> None:
        self._pool_ref = weakref.ref(pool)
        self._key = key
        self.connection = connection

    def __del__(self) -> None:
        pool = self._pool_ref()
        if pool is not None:
            pool._release_entry(self._key, self.connection)
        else:
            try:
                self.connection.close()
            except sqlite3.Error:
                pass


class ThreadLocalReadConnectionPool:
    def __init__(self, factory: Callable[[], sqlite3.Connection]) -> None:
        self._factory = factory
        self._local = threading.local()
        self._lock = threading.Lock()
        self._entries: dict[int, sqlite3.Connection] = {}
        self._next_key = 0
        self._closed = False

    def get(self) -> sqlite3.Connection:
        if self._closed:
            raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
        handle: _ThreadConnectionHandle | None = getattr(self._local, "handle", None)
        if handle is not None:
            return handle.connection
        created = self._factory()
        with self._lock:
            if self._closed:
                created.close()
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            self._next_key += 1
            key = self._next_key
            self._entries[key] = created
        self._local.handle = _ThreadConnectionHandle(self, key, created)
        self._local.state = {}
        return created

    def state(self) -> dict[str, Any]:
        self.get()
        state: dict[str, Any] | None = getattr(self._local, "state", None)
        if state is None:
            state = {}
            self._local.state = state
        return state

    def _release_entry(self, key: int, connection: sqlite3.Connection) -> None:
        with self._lock:
            removed = self._entries.pop(key, None)
        if removed is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            connections = list(self._entries.values())
            self._entries.clear()
        for conn in connections:
            try:
                conn.close()
            except sqlite3.Error:
                pass
