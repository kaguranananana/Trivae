from __future__ import annotations

from pathlib import Path
from typing import Iterable, Protocol

from trivae.data.ingestion.qq_export import QQExportParser
from trivae.data.model import (
    CanonicalMessage,
    ImportBatchSummary,
    ImportRunSummary,
    IngestionError,
    ParsedExport,
    RecordValidationError,
)
from trivae.data.storage.sqlite import SQLiteCanonicalStore


class ExportParser(Protocol):
    """规范化时每条输入必须产出一条消息或抛出 RecordValidationError。"""

    @property
    def adapter_name(self) -> str: ...

    def parse(self, path: Path) -> ParsedExport: ...

    def iter_normalized_messages(
        self, parsed: ParsedExport, record_index_offset: int = 0
    ) -> Iterable[tuple[int, CanonicalMessage]]: ...


class SharedImporter:
    def __init__(self, store: SQLiteCanonicalStore, parser: ExportParser | None = None) -> None:
        self.store = store
        self.parser = parser or QQExportParser()

    def import_directory(self, raw_directory: Path) -> ImportRunSummary:
        if not raw_directory.exists():
            raise IngestionError(f"Raw directory does not exist: {raw_directory}")
        if not raw_directory.is_dir():
            raise IngestionError(f"Raw path is not a directory: {raw_directory}")

        paths = [path for path in raw_directory.iterdir() if path.is_file() and path.suffix == ".json"]
        if not paths:
            raise IngestionError(f"Raw directory contains no JSON files: {raw_directory}")

        return self.import_paths(paths)

    def require_directory_import(self) -> None:
        # Directory, incremental and file-failure paths persist raw filenames. WeFlow only accepts
        # a pre-validated ParsedExport, including when the source is malformed.
        if self.parser.adapter_name != QQExportParser.adapter_name or self.store.requires_snapshot:
            raise IngestionError("目录和自动导入仅支持 QQ。微信文件请使用 import-weflow。")

    def import_paths(self, paths: Iterable[Path]) -> ImportRunSummary:
        self.require_directory_import()
        batches: list[ImportBatchSummary] = []
        for path in sorted(paths):
            try:
                parsed = self.parser.parse(path)
            except IngestionError as exc:
                batches.append(
                    self.store.record_file_failure(
                        source_file=path.name,
                        error_code=self._error_code(exc),
                        error_message=str(exc),
                    )
                )
                continue
            batches.append(self.import_parsed_export(parsed))
        return ImportRunSummary(batches=tuple(batches))

    def import_parsed_export(self, parsed: ParsedExport) -> ImportBatchSummary:
        self.store.begin()
        batch_id: str | None = None
        received_count = 0
        inserted_count = 0
        enriched_count = 0
        duplicate_count = 0
        conflict_count = 0
        error_count = 0
        try:
            self.store.upsert_source(parsed.source)
            self.store.upsert_session(parsed.source, parsed.session)
            batch_id = self.store.create_batch(
                source_file=parsed.source.file_name,
                session_id=parsed.session.session_id,
                source_id=parsed.source.source_id,
            )

            for record_index, raw_message in enumerate(parsed.messages):
                received_count += 1
                try:
                    normalized_items = self.parser.iter_normalized_messages(
                        ParsedExport(
                            source=parsed.source,
                            session=parsed.session,
                            messages=[raw_message],
                        ),
                        record_index_offset=record_index,
                    )
                    _, message = next(iter(normalized_items))
                except RecordValidationError as exc:
                    error_count += 1
                    self.store.record_error(
                        batch_id=batch_id,
                        source_id=parsed.source.source_id,
                        record_index=record_index,
                        error_code=exc.error_code,
                        error_message=str(exc),
                        raw_locator=f"{parsed.source.file_name}#messages[{record_index}]",
                    )
                    continue

                self.store.observe_message_metadata(message, chat_name=parsed.source.chat_name)
                result = self.store.write_message(message)
                if result.inserted:
                    inserted_count += 1
                elif result.enriched:
                    enriched_count += 1
                else:
                    duplicate_count += 1
                if result.conflict:
                    conflict_count += 1

            status = "completed" if error_count == 0 else "partial"
            summary = self.store.finish_batch(
                batch_id=batch_id,
                received_count=received_count,
                inserted_count=inserted_count,
                enriched_count=enriched_count,
                duplicate_count=duplicate_count,
                conflict_count=conflict_count,
                error_count=error_count,
                status=status,
                error_message=None if error_count == 0 else "One or more records could not be normalized",
            )
            self.store.commit()
            return summary
        except Exception:
            self.store.rollback()
            raise

    @staticmethod
    def _error_code(error: IngestionError) -> str:
        return error.error_code
