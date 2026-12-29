from __future__ import annotations

import logging
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from trivae.data.ingestion.auto_import_contracts import (
    AutoImportReport,
    FileOutcome,
    FileStillChanging,
    FileVersion,
    IncrementalIndexUpdater,
)
from trivae.data.ingestion.importer import ExportParser, SharedImporter
from trivae.data.model import CanonicalMessage, ImportBatchSummary, IngestionError, ParsedExport
from trivae.data.storage.sqlite_auto_import import SQLiteAutoImportState

logger = logging.getLogger(__name__)


class _ParsedSnapshotParser:
    def __init__(self, parser: ExportParser, result: ParsedExport | IngestionError) -> None:
        self.adapter_name = parser.adapter_name
        self.parser = parser
        self.result = result

    def parse(self, path: Path) -> ParsedExport:
        if isinstance(self.result, IngestionError):
            raise self.result
        return self.result

    def iter_normalized_messages(
        self, parsed: ParsedExport, record_index_offset: int = 0
    ) -> Iterable[tuple[int, CanonicalMessage]]:
        return self.parser.iter_normalized_messages(parsed, record_index_offset)


class IncrementalImporter:
    def __init__(
        self,
        importer: SharedImporter,
        *,
        index_updater: IncrementalIndexUpdater | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        importer.require_directory_import()
        self.importer = importer
        self.state = SQLiteAutoImportState(importer.store.connection)
        self.index_updater = index_updater
        self.sleep = sleep
        self.now_ns = now_ns

    def run(self, raw_directory: Path, *, settle_seconds: float = 5, min_age_seconds: float = 60) -> AutoImportReport:
        run_id = self.state.start_run()
        try:
            report = self._run(run_id, raw_directory.resolve(), settle_seconds, min_age_seconds)
        except Exception as exc:
            self.state.finish_run(run_id, error=f"{type(exc).__name__}: {exc}")
            raise
        self.state.finish_run(run_id, summary=report.to_dict())
        return report

    def _run(self, run_id: str, raw_directory: Path, settle_seconds: float, min_age_seconds: float) -> AutoImportReport:
        files: list[FileOutcome] = []
        batches: list[ImportBatchSummary] = []
        for path, _, batch in self.state.recover():
            if batch is not None:
                batches.append(batch)
                files.append(FileOutcome(str(path), "recovered", batch_id=batch.batch_id))

        if not raw_directory.is_dir():
            raise IngestionError(f"Raw directory does not exist or is not a directory: {raw_directory}")

        candidates: list[tuple[Path, FileVersion]] = []
        for path in sorted(raw_directory.iterdir()):
            if path.suffix != ".json" or not path.is_file():
                continue
            version = FileVersion.read(path)
            previous = self.state.file(path)
            if (
                previous is not None
                and previous["status"] == "completed"
                and previous["version"] == version.serialized()
            ):
                files.append(FileOutcome(str(path), "unchanged", batch_id=previous["batch_id"]))
                continue
            if self.now_ns() - max(version.modified_ns, version.changed_ns) < min_age_seconds * 1_000_000_000:
                reason = "File was modified too recently; retry after the quiet period"
                self.state.observe(path, version.serialized(), "deferred", reason)
                files.append(FileOutcome(str(path), "deferred", reason))
                continue
            candidates.append((path, version))

        if candidates:
            self.sleep(settle_seconds)
        for path, version in candidates:
            try:
                self._check_version(path, version)
                historical = self.state.historical_candidate(path, version) if self.state.file(path) is None else None
                with tempfile.TemporaryDirectory(prefix="trivae-import-") as temporary:
                    snapshot = Path(temporary) / path.name
                    self._snapshot(path, snapshot, version)
                    original_parser = self.importer.parser
                    cached_parser: ExportParser = original_parser
                    if historical is not None:
                        parsed_result: ParsedExport | IngestionError
                        try:
                            parsed_result = original_parser.parse(snapshot)
                        except IngestionError as exc:
                            parsed_result = exc
                        if isinstance(parsed_result, ParsedExport) and self.state.matches_historical_export(
                            parsed_result, historical
                        ):
                            self.state.finish_file(path, version.serialized(), historical, enqueue=False)
                            files.append(FileOutcome(str(path), "adopted", batch_id=historical.batch_id))
                            continue
                        cached_parser = _ParsedSnapshotParser(original_parser, parsed_result)
                    self.state.prepare(path, version)
                    self.importer.parser = cached_parser
                    try:
                        batch = self.importer.import_paths((snapshot,)).batches[0]
                    except Exception as exc:
                        reason = f"{type(exc).__name__}: {exc}"
                        self.state.observe(path, version.serialized(), "failed", reason)
                        files.append(FileOutcome(str(path), "failed", reason))
                        logger.exception("QCE import failed: file=%s", path)
                        continue
                    finally:
                        self.importer.parser = original_parser
                    self.state.finish_file(path, version.serialized(), batch)
                    batches.append(batch)
                    files.append(FileOutcome(str(path), batch.status, batch.error_message, batch.batch_id))
            except FileStillChanging as exc:
                self.state.observe(path, version.serialized(), "deferred", str(exc))
                files.append(FileOutcome(str(path), "deferred", str(exc)))
            except OSError as exc:
                reason = f"{type(exc).__name__}: {exc}"
                self.state.observe(path, version.serialized(), "failed", reason)
                files.append(FileOutcome(str(path), "failed", reason))
                logger.exception("QCE file snapshot failed: file=%s", path)

        self._update_indexes()
        return AutoImportReport(
            run_id, tuple(files), tuple(batches), self.state.pending_indexes(), self.index_updater is not None
        )

    @staticmethod
    def _check_version(path: Path, expected: FileVersion) -> None:
        if FileVersion.read(path) != expected:
            raise FileStillChanging(f"File changed during stability check: {path.name}")

    @classmethod
    def _snapshot(cls, path: Path, snapshot: Path, expected: FileVersion) -> None:
        with path.open("rb") as source, snapshot.open("wb") as target:
            if FileVersion.from_stat(os.fstat(source.fileno())) != expected:
                raise FileStillChanging(f"File changed before snapshot: {path.name}")
            shutil.copyfileobj(source, target)
            if FileVersion.from_stat(os.fstat(source.fileno())) != expected:
                raise FileStillChanging(f"File changed while copying snapshot: {path.name}")
        cls._check_version(path, expected)

    def _update_indexes(self) -> None:
        if self.index_updater is None:
            return
        for kind in ("lexical", "semantic"):
            work = self.state.pending_indexes(kind)
            if not work:
                continue
            self.state.mark_indexes(work, "running")
            try:
                self.index_updater.update(kind, work)
            except Exception as exc:
                reason = f"{type(exc).__name__}: {exc}"
                self.state.mark_indexes(work, "failed", reason)
                logger.exception("QCE index update failed: kind=%s", kind)
            else:
                self.state.mark_indexes(work, "completed")
