from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal, Protocol

from trivae.data.model import ImportBatchSummary, ImportRunSummary, IngestionError

IndexKind = Literal["lexical", "semantic"]


class FileStillChanging(IngestionError):
    error_code = "SOURCE_STILL_CHANGING"


class ImportAlreadyRunning(IngestionError):
    error_code = "IMPORT_ALREADY_RUNNING"


@dataclass(frozen=True)
class FileVersion:
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int

    @classmethod
    def from_stat(cls, value: os.stat_result) -> FileVersion:
        return cls(value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)

    @classmethod
    def read(cls, path: Path) -> FileVersion:
        return cls.from_stat(path.stat())

    def serialized(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


@dataclass(frozen=True)
class IndexWork:
    batch_id: str
    index_kind: IndexKind
    source_file: str
    source_id: str | None
    session_id: str | None
    inserted_count: int
    status: str
    attempts: int
    last_error: str | None


class IncrementalIndexUpdater(Protocol):
    def update(self, index_kind: IndexKind, work: tuple[IndexWork, ...]) -> None:
        ...


@dataclass(frozen=True)
class FileOutcome:
    path: str
    status: str
    reason: str | None = None
    batch_id: str | None = None


@dataclass(frozen=True)
class AutoImportReport:
    run_id: str
    files: tuple[FileOutcome, ...]
    batches: tuple[ImportBatchSummary, ...]
    pending_indexes: tuple[IndexWork, ...]
    updater_connected: bool

    @property
    def exit_code(self) -> int:
        if any(item.status in {"failed", "partial"} for item in self.files):
            return 1
        if any(item.status == "failed" for item in self.pending_indexes):
            return 1
        if any(item.status == "deferred" for item in self.files):
            return 75
        if self.pending_indexes:
            return 2
        return 0

    @property
    def status(self) -> str:
        return {0: "completed", 1: "failed", 2: "index_pending", 75: "deferred"}[self.exit_code]

    def to_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "exit_code": self.exit_code,
            "files": [asdict(item) for item in self.files],
            "import": ImportRunSummary(self.batches).to_dict(),
            "indexes": {
                "updater": "connected" if self.updater_connected else "integration_required",
                "pending": [asdict(item) for item in self.pending_indexes],
                "retrieval_readiness": "pending" if self.pending_indexes else "not_verified",
            },
        }
