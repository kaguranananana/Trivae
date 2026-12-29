from __future__ import annotations

import fcntl
import math
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Iterator

from trivae.data.ingestion.auto_import import IncrementalImporter
from trivae.data.ingestion.auto_import_contracts import (
    AutoImportReport,
    ImportAlreadyRunning,
    IncrementalIndexUpdater,
)
from trivae.data.ingestion.importer import SharedImporter
from trivae.data.storage.sqlite import SQLiteCanonicalStore, is_weflow_store
from trivae.data.storage.sqlite_auto_import import SQLiteAutoImportState
from trivae.observability.contracts import ImportDiagnosticsProjection
from trivae.observability.sqlite import ImportDiagnosticsError, SQLiteImportDiagnosticsReader


@contextmanager
def import_lock(database_path: Path) -> Iterator[None]:
    database_path = database_path.resolve()
    database_path.parent.mkdir(parents=True, exist_ok=True)
    with database_path.with_name(database_path.name + ".import-once.lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ImportAlreadyRunning(f"import-once already running for {database_path}") from exc
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def run_import_once(
    database_path: Path,
    raw_directory: Path,
    *,
    settle_seconds: float = 5,
    min_age_seconds: float = 60,
    index_updater: IncrementalIndexUpdater | None = None,
) -> AutoImportReport:
    if any(not math.isfinite(value) or value < 0 for value in (settle_seconds, min_age_seconds)):
        raise ValueError("settle_seconds and min_age_seconds must be finite and non-negative")
    with import_lock(database_path):
        with SQLiteCanonicalStore(database_path.resolve()) as store:
            return IncrementalImporter(SharedImporter(store), index_updater=index_updater).run(
                raw_directory, settle_seconds=settle_seconds, min_age_seconds=min_age_seconds
            )


def read_import_status(database_path: Path) -> dict[str, object]:
    return SQLiteAutoImportState.read_status(database_path)


def read_import_diagnostics(
    database_path: Path, *, source_file: str | None, batch_id: str | None,
) -> ImportDiagnosticsProjection:
    """诊断仅使用现有只读 Reader，避免构造可写 Application 或生成伴随库。"""

    try:
        with closing(SQLiteImportDiagnosticsReader(database_path)) as reader:
            result = reader.read(source_file=source_file, batch_id=batch_id)
            if is_weflow_store(reader.connection):
                return replace(result, batches=tuple(replace(batch, session_id=None) for batch in result.batches))
            return result
    except (sqlite3.Error, OSError) as exc:
        raise ImportDiagnosticsError("无法只读打开导入数据库。") from exc
