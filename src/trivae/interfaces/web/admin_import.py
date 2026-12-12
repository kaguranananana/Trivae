"""受后台鉴权保护的单文件导入。只处理本次上传，不扫描本机目录。"""

import hashlib
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool

from trivae.bootstrap.ingestion import import_lock
from trivae.data.ingestion.auto_import_contracts import ImportAlreadyRunning
from trivae.data.ingestion.importer import SharedImporter
from trivae.data.ingestion.qq_export import QQExportParser
from trivae.data.model import IngestionError, SourceIdentityError
from trivae.data.storage.sqlite import SQLiteCanonicalStore
from trivae.data.storage.sqlite_lexical import SQLiteLexicalIndex
from trivae.retrieval.structured import LexicalIndexError

MAX_BYTES = 32 * 1024 * 1024


def _index(database: Path) -> int:
    with closing(SQLiteLexicalIndex(database)) as index:
        return index.rebuild().indexed_messages


def rebuild_lexical(database: Path) -> dict[str, int]:
    try:
        with import_lock(database):
            return {"indexed": _index(database)}
    except ImportAlreadyRunning as exc:
        raise HTTPException(409, "已有导入任务，请稍后再试。") from exc
    except (sqlite3.Error, LexicalIndexError) as exc:
        raise HTTPException(503, "全文索引构建失败，请检查数据库占用和 SQLite FTS5 支持。") from exc


def _ingest(database: Path, path: Path) -> dict[str, object]:
    try:
        with import_lock(database):
            try:
                parsed = QQExportParser().parse(path)
            except SourceIdentityError as exc:
                raise HTTPException(422, "无法识别群号，请保留 QCE 导出的原文件名。") from exc
            except (IngestionError, RecursionError, ValueError) as exc:
                raise HTTPException(422, "无法解析文件，请使用 QCE 导出的 UTF-8 群聊 JSON。") from exc
            if parsed.session.chat_type != "group" or not parsed.messages:
                raise HTTPException(422, "请选择包含消息的 QQ 群聊 JSON。")
            with SQLiteCanonicalStore(database) as store:
                batch = SharedImporter(store).import_parsed_export(parsed)
            # 文件事务已提交。索引失败时保留真实入库计数，允许单独补建。
            result: dict[str, object] = {
                "session_id": batch.session_id,
                "name": parsed.session.name,
                "inserted": batch.inserted_count,
                "duplicates": batch.duplicate_count,
                "conflicts": batch.conflict_count,
                "errors": batch.error_count,
                "enriched": batch.enriched_count,
                "received": batch.received_count,
                "indexed": None,
            }
            if batch.received_count > batch.error_count:
                try:
                    result["indexed"] = _index(database)
                except (sqlite3.Error, LexicalIndexError) as exc:
                    result["index_error"] = f"已入库，全文索引构建失败（{type(exc).__name__}）。请重试建索引。"
            return result
    except ImportAlreadyRunning as exc:
        raise HTTPException(409, "已有导入任务，请稍后再试。") from exc
    except (OverflowError, UnicodeError) as exc:
        raise HTTPException(422, "消息包含超出范围的数值或无效字符。") from exc
    except sqlite3.Error as exc:
        raise HTTPException(503, "写入失败，请检查数据库占用与可用空间。") from exc


async def upload_qce(request: Request, database: Path) -> dict[str, object]:
    # 自定义头和 JSON 媒体类型防止跨站表单在回环免密模式下发起写入。
    if request.headers.get("content-type", "").partition(";")[0].lower() != "application/json":
        raise HTTPException(415, "只支持 JSON 文件。")
    filename = unquote(request.headers.get("x-trivae-filename", ""))
    if (not filename.endswith(".json") or len(filename.encode()) > 210
            or any(c in "/\\" or not c.isprintable() for c in filename)):
        raise HTTPException(400, "请使用不含路径的 .json 文件名，长度不超过 210 字节。")
    with tempfile.TemporaryDirectory(prefix="trivae-upload-") as folder:
        tmp = Path(folder) / "upload"
        size = 0
        digest = hashlib.sha256()
        with tmp.open("wb") as stream:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_BYTES:
                    raise HTTPException(413, "单文件不能超过 32 MiB，请按日期分段导出。")
                digest.update(chunk)
                stream.write(chunk)
        # 同名增量文件保留独立来源。原始后缀仍供 V5 解析群号。
        path = tmp.with_name(f"web-{digest.hexdigest()[:24]}-{filename}")
        tmp.rename(path)
        return await run_in_threadpool(_ingest, database, path)
