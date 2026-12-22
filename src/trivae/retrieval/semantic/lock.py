"""跨进程/跨线程向量索引写互斥锁（CLI、systemd 定时任务与 Web 后台共用）。"""

from __future__ import annotations

import fcntl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from trivae.retrieval.semantic.contracts import SemanticIndexStorageError

_HELD_SEMANTIC_LOCKS = threading.local()


def _lock_path(database_path: Path) -> Path:
    return database_path.with_suffix(database_path.suffix + ".lock")


def probe_semantic_lock_busy(database_path: Path) -> bool:
    """只读探测向量索引写锁是否被其他线程或进程持有，不新建锁文件。"""

    lock_path = _lock_path(database_path)
    if not lock_path.is_file():
        return False
    try:
        with lock_path.open("r+") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(stream, fcntl.LOCK_UN)
            return False
    except OSError:
        return False


@contextmanager
def semantic_write_lock(database_path: Path | None) -> Iterator[None]:
    """跨进程/跨线程向量索引写互斥锁；同线程 update->rebuild 重入安全。"""

    if database_path is None:
        yield
        return
    resolved = _lock_path(database_path).resolve()
    held: set[Path] = getattr(_HELD_SEMANTIC_LOCKS, "paths", None) or set()
    _HELD_SEMANTIC_LOCKS.paths = held
    if resolved in held:
        yield
        return
    resolved.parent.mkdir(parents=True, exist_ok=True)
    with resolved.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SemanticIndexStorageError("另一项向量索引任务正在运行") from exc
        held.add(resolved)
        try:
            yield
        finally:
            held.discard(resolved)
            fcntl.flock(stream, fcntl.LOCK_UN)
