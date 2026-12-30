"""只在微信专用库创建来源清单。共享消息表和现有 QQ 库无需迁移。"""

from __future__ import annotations

import re
import sqlite3
import tempfile
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from trivae.data.ingestion.weflow_chatlab import ADAPTER, WeFlowSource
from trivae.data.model import IngestionError, SourceDescriptor
from trivae.data.storage.sqlite import SQLiteCanonicalStore, is_weflow_store
from trivae.data.storage.sqlite_lexical_read import ensure_lexical_ready
from trivae.data.storage.sqlite_pragmas import _readonly_uri, configure_sqlite_connection, read_snapshot
from trivae.retrieval.structured import LexicalIndexError


class WeFlowTargetError(IngestionError):
    error_code = "WEFLOW_TARGET_INVALID"


_INITIALIZING = ".weflow-init-"


def _check_freeze_tree(
    path: Path, *, is_working_copy: Callable[[Path, Path], bool] | None = None,
) -> None:
    """Check the resolved path before creating directories, lock files or WAL sidecars."""
    candidates = (parent / "freeze.json" for parent in path.parents)
    markers = [marker for marker in candidates if marker.is_symlink() or marker.exists()]
    if not markers:
        return
    # An EvaluationWorkspace places its own manifest below its source master.
    # Only that active clone can host ephemeral query state. Never import there.
    if (
        is_working_copy is not None and len(markers) == 2 and markers[0].parent == path.parent
        and is_working_copy(path, markers[1])
    ):
        return
    raise WeFlowTargetError("请在评测和冻结目录之外选择独立的微信库。")


def _check_files(path: Path, *, initializing: bool = False) -> None:
    for suffix in ("", "-wal", "-shm", "-journal", ".import-once.lock"):
        candidate = path.with_name(path.name + suffix)
        # During first publication the database briefly has two links. The
        # importer checks it again under the lock before opening for writes.
        allow_publication = initializing and not suffix
        if candidate.is_symlink() or (candidate.exists() and (
            not candidate.is_file() or (not allow_publication and candidate.stat().st_nlink != 1)
        )):
            raise WeFlowTargetError("目标或辅助文件非独立普通文件。")


def private_database(path: Path) -> Path:
    """在 import_lock 创建文件之前拒绝默认目录、链接和非专用目标。"""

    if path.is_symlink() or path.suffix != ".sqlite3":
        raise WeFlowTargetError("请指定独立的 .sqlite3 文件，不能用符号链接。")
    try:
        path = path.resolve()
        reserved = Path("data").resolve()
    except RuntimeError as exc:
        raise WeFlowTargetError("无法解析目录，请检查符号链接。") from exc
    if path.is_relative_to(reserved):
        raise WeFlowTargetError("不能写入默认数据目录，请为微信单独建目录。")
    _check_freeze_tree(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_files(path, initializing=True)
    if path.exists():
        check_marker(path)
    else:
        permitted = path.name + ".import-once.lock"
        for item in path.parent.iterdir():
            if item.name == permitted or (
                item.name.startswith(_INITIALIZING) and not item.is_symlink() and item.is_dir()
            ):
                continue  # 并发初始化或未清理的临时目录，交给同一把锁判定。
            raise WeFlowTargetError("首次使用请选择新目录或空目录。")
    return path


def check_marker(path: Path) -> None:
    # 即使 mode=ro 也可能为普通 WAL 库创建 -shm/-wal。仅检查初始化时已落盘的
    # 表标记，不用 immutable 读取任何可能仍留在 WAL 中的账号或消息。
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            if not is_weflow_store(db):
                raise WeFlowTargetError("目标不是由 import-weflow 创建的专用库。")
    except sqlite3.Error as exc:
        raise WeFlowTargetError("无法读取微信专库，请检查数据库文件。") from exc


def check_platforms(db: sqlite3.Connection) -> None:
    if not is_weflow_store(db):
        raise WeFlowTargetError("目标不是由 import-weflow 创建的专用库。")
    if db.execute(
        """SELECT 1 FROM sources s LEFT JOIN weflow_sources w USING(source_id)
           WHERE s.platform != 'wechat' OR s.adapter != ? OR w.source_id IS NULL
           UNION ALL SELECT 1 FROM chat_sessions
           WHERE platform != 'wechat' OR chat_type != 'group' OR session_id != 'wechat:' || external_chat_id
           UNION ALL SELECT 1 FROM messages m LEFT JOIN sources s ON m.canonical_source_id=s.source_id
           LEFT JOIN chat_sessions c USING(session_id)
           WHERE m.platform != 'wechat' OR c.session_id IS NULL OR s.external_chat_id IS NOT c.external_chat_id
           LIMIT 1""", (ADAPTER,)
    ).fetchone():
        raise WeFlowTargetError("目标含其他来源，拒绝混用。")


def existing_database(
    database: Path, *, is_working_copy: Callable[[Path, Path], bool] | None = None,
) -> Path:
    if database.is_symlink() or not database.is_file():
        raise WeFlowTargetError("请选择已导入的微信专库文件。")
    resolved = database.resolve()
    _check_freeze_tree(resolved, is_working_copy=is_working_copy)
    _check_files(resolved)
    check_marker(resolved)
    return resolved


def check_weflow_index(db: sqlite3.Connection) -> None:
    def revision() -> int:
        row = db.execute("SELECT value FROM trivae_derived_meta WHERE key='canonical_revision'").fetchone()
        if row is None:
            raise LexicalIndexError("missing canonical revision")
        return int(row[0])

    ensure_lexical_ready(db, get_canonical_revision=revision)


def _query_state_path(database: Path, db: sqlite3.Connection) -> Path:
    # The first committed batch is stable across merges and replays. Replacing a
    # database at the same path must not reuse the previous user's chat history.
    first = db.execute("SELECT batch_id FROM import_batches WHERE inserted_count>0 ORDER BY rowid LIMIT 1").fetchone()
    if first is None or not re.fullmatch("[0-9a-f]{32}", str(first[0])):
        raise WeFlowTargetError("微信专库中没有可用的导入批次。")
    directory = database.parent / f"weflow-history-{first[0]}"
    if directory.is_symlink() or (directory / "traces").is_symlink():
        raise WeFlowTargetError("微信问答记录目录不能是符号链接。")
    if (directory / "freeze.json").exists() or (directory / "freeze.json").is_symlink():
        raise WeFlowTargetError("不能在冻结目录中创建微信问答记录。")
    directory.mkdir(mode=0o700, exist_ok=True)
    for entry in directory.iterdir():
        if entry.is_symlink() or (entry.is_file() and entry.stat().st_nlink != 1):
            raise WeFlowTargetError("微信问答记录不能与其他文件共用链接。")
    return directory / "chat.sqlite3"


class SQLiteWeFlowQueryStore(SQLiteCanonicalStore):
    """Open an existing import read-only, without schema changes or WAL configuration."""

    _weflow_only = True

    def __init__(
        self, database: Path, *, is_working_copy: Callable[[Path, Path], bool] | None = None,
    ) -> None:
        self.database_path = existing_database(database, is_working_copy=is_working_copy)
        try:
            self.connection = sqlite3.connect(_readonly_uri(self.database_path), uri=True, check_same_thread=False)
            try:
                configure_sqlite_connection(self.connection, readonly=True)
                with read_snapshot(self.connection):
                    check_platforms(self.connection)
                    if not self.connection.execute("SELECT 1 FROM messages LIMIT 1").fetchone():
                        raise WeFlowTargetError("微信专库没有有效消息，请先核对导入结果。")
                    check_weflow_index(self.connection)
                    self.state_path = _query_state_path(self.database_path, self.connection)
            except (sqlite3.Error, OSError, IngestionError, ValueError, LexicalIndexError):
                self.connection.close()
                raise
        except LexicalIndexError as exc:
            raise WeFlowTargetError("微信全文索引未就绪，请用 import-weflow 重放原文件补建索引。") from exc
        except (sqlite3.Error, OSError) as exc:
            raise WeFlowTargetError("无法打开微信问答，请检查专库与问答记录目录。") from exc


def _validate_existing(database: Path, source: WeFlowSource, account: str | None, merge: bool) -> None:
    # 临时库发布到最终路径后会短暂有两个硬链接，持锁后才能判断。
    if database.is_symlink() or database.stat().st_nlink != 1:
        raise WeFlowTargetError("专库存在其他链接。若建库时异常退出，请换新空目录重试。")
    # CanonicalStore 初始化会切换 WAL 并执行迁移，不能先打开再判断平台。
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        check_platforms(db)
        if db.execute(
            "SELECT 1 FROM weflow_sources WHERE owner_id IS NOT ? OR account IS NOT ? LIMIT 1",
            (source.owner_id, account),
        ).fetchone():
            raise WeFlowTargetError("来源账号绑定不一致，请核对 --account 和 ownerId，或另建专用库。")
        if db.execute("SELECT 1 FROM weflow_sources WHERE source_id=?", (source.source_id,)).fetchone():
            return  # 按内容摘要重放同一文件，不要求重新确认合并。
        if db.execute("SELECT 1 FROM weflow_sources WHERE snapshot_only=1 OR ? LIMIT 1",
                      (source.snapshot_only,)).fetchone():
            raise WeFlowTargetError("有消息缺少 ID，单快照库只能重放同一文件。请换新库。")
        if not merge and db.execute(
            "SELECT 1 FROM sources WHERE external_chat_id=? LIMIT 1", (source.external_chat_id,)
        ).fetchone():
            raise WeFlowTargetError("请先核对同群两份导出的消息 ID 稳定性。确认后用 --merge 显式合并。")


def _initialize(database: Path) -> None:
    """建库失败或中断不会留下无法识别的最终文件，发布时不覆盖并发创建的库。"""

    with tempfile.TemporaryDirectory(dir=database.parent, prefix=_INITIALIZING) as folder:
        temporary = Path(folder) / "new.sqlite3"
        temporary.touch(mode=0o600)
        with SQLiteCanonicalStore(temporary) as store:
            store.connection.execute("""
                CREATE TABLE weflow_sources (
                    source_id TEXT PRIMARY KEY REFERENCES sources(source_id),
                    account TEXT, owner_id TEXT, original_name TEXT NOT NULL,
                    generator TEXT, exported_at INTEGER NOT NULL, snapshot_only INTEGER NOT NULL
                );
            """)
            store.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        database.hardlink_to(temporary)


class SQLiteWeFlowStore(SQLiteCanonicalStore):
    """来源清单与消息共用 SharedImporter 的文件事务。调用者持有 import_lock。"""

    _weflow_only = True

    def __init__(self, database: Path, source: WeFlowSource, account: str | None, merge: bool) -> None:
        self.account = account
        self._approved_source = source
        _check_freeze_tree(database.resolve())
        if not database.exists():
            _initialize(database)
        _validate_existing(database, source, account, merge)
        super().__init__(database)

    def upsert_source(self, source: SourceDescriptor) -> None:
        if not isinstance(source, WeFlowSource) or source != self._approved_source:
            raise WeFlowTargetError("专库写入仅接受本次已校验的来源。")
        super().upsert_source(source)
        self.connection.execute(
            """INSERT INTO weflow_sources
               (source_id, account, owner_id, original_name, generator, exported_at, snapshot_only)
               VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(source_id) DO NOTHING""",
            (source.source_id, self.account, source.owner_id, source.original_name,
             source.generator, source.exported_at, source.snapshot_only),
        )
