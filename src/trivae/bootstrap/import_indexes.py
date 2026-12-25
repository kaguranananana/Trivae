from __future__ import annotations

import logging
import os
from contextlib import closing
from pathlib import Path

from trivae.config.dotenv import load_environment_file
from trivae.data.ingestion.auto_import_contracts import IndexKind, IndexWork
from trivae.data.storage.sqlite_lexical import SQLiteLexicalIndex
from trivae.data.storage.sqlite_read import SQLiteCanonicalReadRepository
from trivae.retrieval.semantic.builder import SemanticIndexBuilder
from trivae.retrieval.semantic.contracts import EmbeddingProvider
from trivae.retrieval.semantic.embedding_api import create_embedding_provider
from trivae.retrieval.semantic.index import SQLiteSemanticIndex

logger = logging.getLogger(__name__)


class LocalImportIndexUpdater:
    def __init__(self, database_path: Path, *, semantic_provider: EmbeddingProvider | None = None) -> None:
        self.database_path = database_path.resolve()
        self.semantic_path = self.database_path.with_name(f"{self.database_path.stem}.semantic.sqlite3")
        self.semantic_provider = semantic_provider

    def update(self, index_kind: IndexKind, work: tuple[IndexWork, ...]) -> None:
        logger.info("Import index work started: kind=%s batches=%d", index_kind, len(work))
        if index_kind == "lexical":
            with closing(SQLiteLexicalIndex(self.database_path)) as lexical:
                stats = lexical.rebuild()
            logger.info("Import lexical index completed: %s", stats)
            return

        if self.semantic_provider is not None:
            provider = self.semantic_provider
        else:
            merged_env = dict(os.environ)
            load_environment_file(None, environ=merged_env)
            provider = create_embedding_provider(merged_env)
        with (
            closing(SQLiteCanonicalReadRepository(self.database_path)) as repository,
            closing(SQLiteSemanticIndex(self.semantic_path)) as semantic,
        ):
            builder = SemanticIndexBuilder(
                repository, semantic, provider, database_identity=self.database_path.name
            )
            stats_semantic = builder.update()
            logger.info("Import semantic index completed: %s", stats_semantic.to_dict())


def create_import_index_updater(database_path: Path) -> LocalImportIndexUpdater:
    return LocalImportIndexUpdater(database_path)
