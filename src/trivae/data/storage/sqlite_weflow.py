"""只在微信专用库创建来源清单。共享消息表和现有 QQ 库无需迁移。"""

from __future__ import annotations

import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from trivae.data.ingestion.weflow_chatlab import ADAPTER, WeFlowSource
from trivae.data.model import IngestionError, SourceDescriptor
from trivae.data.storage.sqlite import SQLiteCanonicalStore, is_weflow_store


class WeFlowTargetError(IngestionError):
    error_code = "WEFLOW_TARGET_INVALID"


_INITIALIZING = ".weflow-init-"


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
    # 整个评测目录都不属于个人导入工作区。冻结副本连同专库标记一起被复制。
    if (path.parent / "freeze.json").exists():
        raise WeFlowTargetError("请在评测和冻结目录之外选择独立的微信库。")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm", "-journal", ".import-once.lock"):
        candidate = path.with_name(path.name + suffix)
        if candidate.is_symlink() or (candidate.exists() and (
            not candidate.is_file() or (suffix and candidate.stat().st_nlink != 1)
        )):
            raise WeFlowTargetError("目标或辅助文件非独立普通文件。")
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
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if not is_weflow_store(db):
            raise WeFlowTargetError("目标不是由 import-weflow 创建的专用库。")


def check_platforms(db: sqlite3.Connection) -> None:
    if not is_weflow_store(db):
        raise WeFlowTargetError("目标不是由 import-weflow 创建的专用库。")
    if db.execute(
        """SELECT 1 FROM sources s LEFT JOIN weflow_sources w USING(source_id)
           WHERE s.platform != 'wechat' OR s.adapter != ? OR w.source_id IS NULL
           UNION ALL SELECT 1 FROM chat_sessions WHERE platform != 'wechat' OR chat_type != 'group'
           UNION ALL SELECT 1 FROM messages WHERE platform != 'wechat' LIMIT 1""", (ADAPTER,)
    ).fetchone():
        raise WeFlowTargetError("目标含其他来源，拒绝混用。")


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
