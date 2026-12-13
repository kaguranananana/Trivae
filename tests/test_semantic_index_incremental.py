"""真实 sqlite-vec 存储事务、精确输入凭据和旧格式迁移回归。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from trivae.retrieval.semantic.contracts import (
    EmbeddingModelIdentity,
    SemanticChunk,
    SemanticIndexIdentity,
    SemanticIndexStale,
    SemanticIndexStorageError,
)
from trivae.retrieval.semantic.index import SQLiteSemanticIndex

IDENTITY = SemanticIndexIdentity(
    database_identity="store-transaction-fixture",
    embedding=EmbeddingModelIdentity(
        provider="fixture", model="three-dimensional", dimension=3,
        pooling="mean", normalized=True, query_instruction="fixture query",
    ),
    chunker_version="fixture-v1",
    chunker_config={"embedding_max_chars": 6000},
)


def chunk(name: str, timestamp: int, text: str) -> SemanticChunk:
    """范围元数据与输入独立构造，验证相同 ID 不能证明输入相同。"""

    return SemanticChunk(
        chunk_id=name, parent_id=f"parent-{name}", session_id="session",
        parent_start_message_id=name, parent_end_message_id=name,
        start_message_id=name, end_message_id=name,
        start_timestamp=timestamp, end_timestamp=timestamp,
        message_count=1, effective_chars=len(text), embedding_input=text,
    )


def seed(index: SQLiteSemanticIndex) -> tuple[SemanticChunk, SemanticChunk]:
    """两个远隔块形成完整旧快照，后续只修改第一块。"""

    first, last = chunk("first", 1000, "旧正文"), chunk("last", 10000, "保留正文")
    index.start_rebuild(IDENTITY, 2, canonical_revision=7)
    index.insert_chunks(((first, (1.0, 0.0, 0.0)), (last, (0.0, 1.0, 0.0))))
    index.update_progress(2)
    index.finish("completed")
    return first, last


def stored_rows(index: SQLiteSemanticIndex) -> tuple[tuple[object, ...], ...]:
    """读取真实 metadata、内部 ID 和原始 float32，用于断言回滚及未受影响行。"""

    return tuple(tuple(row) for row in index._connection.execute(
        """
        SELECT c.*, v.embedding FROM semantic_chunks AS c
        JOIN semantic_vectors_3 AS v USING(vector_id) ORDER BY c.vector_id
        """
    ))


@pytest.mark.parametrize("interruption", [RuntimeError, KeyboardInterrupt, SystemExit])
def test_incremental_failure_rolls_back_vectors_state_and_ids(tmp_path: Path, interruption: type[BaseException]) -> None:
    """写入多批后失败或强停，重开仍保留旧 revision、coverage 和所有原始字节。"""

    path = tmp_path / "index.sqlite3"
    index = SQLiteSemanticIndex(path)
    first, _ = seed(index)
    before = stored_rows(index)
    state = index.state()
    assert state is not None
    with pytest.raises(interruption, match="interrupt fixture"):
        with index.incremental_transaction(
            IDENTITY, 2, base_revision=7, canonical_revision=8, forwarded_message_count=0,
        ):
            assert index.prepare_incremental_ranges((("session", 1000, 1000),)) == 1
            index.insert_chunks(((replace(first, embedding_input="新正文"), (0.0, 0.0, 1.0)),))
            index.update_progress(2)
            index.finish("completed")
            # 即使调用方已经 finish，也必须等外层事务成功结束后才发布。
            raise interruption("interrupt fixture")
    index.close()
    reopened = SQLiteSemanticIndex(path)
    try:
        assert stored_rows(reopened) == before
        after = reopened.state()
        assert after is not None
        assert replace(after, updated_at=state.updated_at, last_error=state.last_error) == state
        assert after.last_error == f"{interruption.__name__}: interrupt fixture"
        assert reopened.supports_incremental()
        assert reopened.integrity_report(IDENTITY).status == "valid"
        # 失败重开后的下一次事务必须能重新建池并正常发布，不留下临时表污染。
        with reopened.incremental_transaction(
            IDENTITY, 2, base_revision=7, canonical_revision=8, forwarded_message_count=0,
        ):
            reopened.update_progress(2)
            reopened.finish("completed")
    finally:
        reopened.close()


def test_incremental_reuses_exact_input_and_preserves_unaffected_row(tmp_path: Path) -> None:
    """旧输入可跨 chunk 身份复用；同 ID 的新正文必须重新 embedding。"""

    index = SQLiteSemanticIndex(tmp_path / "index.sqlite3")
    try:
        first, _ = seed(index)
        unaffected = stored_rows(index)[1]
        renamed = replace(first, chunk_id="renamed", parent_id="new-parent")
        edited = replace(first, embedding_input="同边界但正文改变")
        with index.incremental_transaction(
            IDENTITY, 3, base_revision=7, canonical_revision=8, forwarded_message_count=0,
        ):
            # 重叠范围不会重复计数；两端均为 inclusive。
            assert index.prepare_incremental_ranges((("session", 1000, 1000), ("session", 0, 1000))) == 1
            assert index.reusable_vectors((renamed, edited)) == {"renamed": (1.0, 0.0, 0.0)}
            index.insert_chunks(((renamed, (1.0, 0.0, 0.0)),))
            index.insert_chunks(((edited, (0.0, 0.0, 1.0)),))
            index.update_progress(3)
            index.finish("completed")
        assert unaffected in stored_rows(index)
        assert index.state().canonical_revision == 8
        assert index.integrity_report(IDENTITY).status == "valid"
    finally:
        index.close()


@pytest.mark.parametrize("count", [9, 20])
def test_dense_ties_respect_scope_and_chunk_order_before_limit(tmp_path: Path, count: int) -> None:
    index = SQLiteSemanticIndex(tmp_path / "ties.sqlite3")
    try:
        chunks = [chunk(f"c-{i:02}", i, "同分") for i in reversed(range(count))]
        chunks.append(replace(chunk("a", 3, "别群"), session_id="other"))
        index.start_rebuild(IDENTITY, len(chunks))
        index.insert_chunks(tuple((c, (1., 0., 0.)) for c in chunks))
        index.update_progress(len(chunks))
        index.finish("completed")
        result = index.dense_search(
            IDENTITY, (1., 0., 0.), 2, session_ids=("session",), start_timestamp=2, end_timestamp=count - 1,
        )
        assert [(r.chunk_id, r.distance) for r in result] == [("c-02", 0.), ("c-03", 0.)]
    finally:
        index.close()


@pytest.mark.parametrize("valid_count", [40, 49])
def test_legacy_zero_vector_cannot_displace_finite_top_k(tmp_path: Path, valid_count: int) -> None:
    index = SQLiteSemanticIndex(tmp_path / "legacy.sqlite3")
    identity = replace(IDENTITY, embedding=replace(IDENTITY.embedding, normalized=False))
    try:
        index.start_rebuild(identity, valid_count + 1)
        index.insert_chunks(tuple(
            (chunk(f"c{i:02}", i, "legacy"), (2., 0., 0.)) for i in range(valid_count + 1)
        ))
        index.update_progress(valid_count + 1)
        index.finish("completed")
        with index._connection as db:
            db.execute("UPDATE semantic_vectors_3 SET embedding='[0,0,0]' WHERE vector_id=?", (valid_count + 1,))
        result = index.dense_search(identity, (1., 0., 0.), 40, session_ids=("session",))
        assert [hit.chunk_id for hit in result] == [f"c{i:02}" for i in range(40)]
        with pytest.raises(SemanticIndexStorageError, match="cosine"):
            index.dense_search(identity, (1., 0., 0.), valid_count + 1)
        with pytest.raises(SemanticIndexStorageError, match="cosine"):
            index.dense_search(identity, (0., 0., 0.), 1)
        with pytest.raises(SemanticIndexStorageError, match="cosine"):
            index.integrity_report(identity, sample_size=valid_count + 1)
    finally:
        index.close()


def test_stale_builder_cannot_publish_a_plan_for_an_old_base(tmp_path: Path) -> None:
    """两个连接从相同基线规划，较晚获得锁的 builder 必须拒绝旧计划。"""

    path = tmp_path / "index.sqlite3"
    first = SQLiteSemanticIndex(path)
    seed(first)
    second = SQLiteSemanticIndex(path)
    try:
        with first.incremental_transaction(
            IDENTITY, 2, base_revision=7, canonical_revision=8, forwarded_message_count=0,
        ):
            first.update_progress(2)
            first.finish("completed")
        before = second.state()
        with pytest.raises(SemanticIndexStale, match="base identity or revision"):
            with second.incremental_transaction(
                IDENTITY, 2, base_revision=7, canonical_revision=8, forwarded_message_count=0,
            ):
                pytest.fail("a stale plan must never enter its write body")
        assert second.state() == before
    finally:
        first.close()
        second.close()


def test_incomplete_transaction_cannot_commit(tmp_path: Path) -> None:
    """缺少完成 coverage 的调用错误显式暴露，并回滚范围删除。"""

    index = SQLiteSemanticIndex(tmp_path / "index.sqlite3")
    try:
        seed(index)
        before = stored_rows(index)
        with pytest.raises(SemanticIndexStorageError, match="did not complete"):
            with index.incremental_transaction(
                IDENTITY, 2, base_revision=7, canonical_revision=8, forwarded_message_count=0,
            ):
                index.prepare_incremental_ranges((("session", None, None),))
        assert stored_rows(index) == before
        assert index.state().canonical_revision == 7
    finally:
        index.close()


@pytest.mark.parametrize("empty", [False, True])
def test_legacy_format_requires_one_explicit_rebuild(tmp_path: Path, empty: bool) -> None:
    """打开旧 schema 只补 nullable 列，新旧空索引也由格式标记明确区分。"""

    path = tmp_path / "index.sqlite3"
    index = SQLiteSemanticIndex(path)
    if empty:
        index.start_rebuild(IDENTITY, 0)
        index.finish("completed")
    else:
        seed(index)
    assert index.supports_incremental()
    with index._connection:
        # 直接还原旧物理 schema，确保 reopen 的真实迁移不会填充虚假输入。
        index._connection.execute("ALTER TABLE semantic_chunks DROP COLUMN embedding_input")
        index._connection.execute("ALTER TABLE semantic_index_state DROP COLUMN embedding_input_format")
    index.close()
    reopened = SQLiteSemanticIndex(path)
    try:
        assert not reopened.supports_incremental()
        if not empty:
            assert all(row[0] is None for row in reopened._connection.execute(
                "SELECT embedding_input FROM semantic_chunks"
            ))
        reopened.start_rebuild(IDENTITY, 0, canonical_revision=8)
        reopened.finish("completed")
        assert reopened.supports_incremental()
    finally:
        reopened.close()


@pytest.mark.parametrize("mutation", [
    "UPDATE semantic_index_state SET status = 'partial'",
    "UPDATE semantic_index_state SET status = 'failed'",
    "UPDATE semantic_index_state SET indexed_message_count = 1",
    "UPDATE semantic_index_state SET forwarded_message_count = 1",
    "UPDATE semantic_chunks SET embedding_input = NULL WHERE chunk_id = 'first'",
])
def test_incomplete_or_unverifiable_baseline_does_not_support_incremental(tmp_path: Path, mutation: str) -> None:
    """旧版覆盖不全、未完成状态或缺失凭据都只能显式续建/重建。"""

    index = SQLiteSemanticIndex(tmp_path / "index.sqlite3")
    try:
        seed(index)
        with index._connection:
            index._connection.execute(mutation)
        assert not index.supports_incremental()
    finally:
        index.close()


def test_live_reader_keeps_committed_snapshot_during_incremental_publish(tmp_path: Path) -> None:
    """定时写索引期间，已打开的 Web 读连接必须可读旧快照，提交后才看到新版本。"""
    path = tmp_path / 'concurrent.sqlite3'
    writer = SQLiteSemanticIndex(path)
    reader = None
    try:
        first, _ = seed(writer)
        reader = SQLiteSemanticIndex(path)
        before = stored_rows(reader)
        # 小页缓存使真实写事务发生 spill，稳定复现线上读端 database is locked。
        writer._connection.execute('PRAGMA cache_size = 10')
        reader._connection.execute('PRAGMA busy_timeout = 1')
        with writer.incremental_transaction(
            IDENTITY, 302, base_revision=7, canonical_revision=8, forwarded_message_count=0,
        ):
            writer.insert_chunks(tuple(
                (replace(first, chunk_id=f'new-{i}', embedding_input='新增内容' * 300), (0.0, 0.0, 1.0))
                for i in range(300)
            ))
            writer.update_progress(302)
            writer.finish('completed')
            # 即使 writer 已 finish，正式发布前也只允许读到上次成功的完整版本。
            assert reader.state().canonical_revision == 7
            assert stored_rows(reader) == before
        assert reader.state().canonical_revision == 8
        assert len(stored_rows(reader)) == 302
        assert reader.integrity_report(IDENTITY).status == 'valid'
    finally:
        if reader:
            reader.close()
        writer.close()


def test_wal_upgrade_preserves_an_already_open_legacy_reader(tmp_path: Path) -> None:
    """已有 Web 连接仍在 DELETE 模式时，新调度连接启用 WAL 后可继续读同一文件。"""
    path = tmp_path / 'legacy.sqlite3'
    legacy = SQLiteSemanticIndex(path)
    writer = None
    try:
        first, _ = seed(legacy)
        legacy._connection.execute('PRAGMA journal_mode = DELETE')
        writer = SQLiteSemanticIndex(path)
        legacy._connection.execute('PRAGMA busy_timeout = 1')
        writer._connection.execute('PRAGMA cache_size = 10')
        with writer.incremental_transaction(
            IDENTITY, 302, base_revision=7, canonical_revision=8, forwarded_message_count=0,
        ):
            writer.insert_chunks(tuple(
                (replace(first, chunk_id=f'added-{i}', embedding_input='迁移后正文' * 300), (0.0, 0.0, 1.0))
                for i in range(300)
            ))
            writer.update_progress(302)
            writer.finish('completed')
            assert legacy.state().canonical_revision == 7
        assert legacy.state().canonical_revision == 8
    finally:
        if writer:
            writer.close()
        legacy.close()


def test_vector_pair_check_avoids_per_chunk_lookups_and_rejects_disjoint_ids(tmp_path: Path) -> None:
    """校验成本不能包含逐行 vec0 点查。两表等长但缺失和孤立同时存在也要拒绝。"""

    index = SQLiteSemanticIndex(tmp_path / "paired.sqlite3")
    try:
        index.start_rebuild(IDENTITY, 128, canonical_revision=7)
        index.insert_chunks(tuple((chunk(str(n), n, "样本"), (1.0, 0.0, 0.0)) for n in range(128)))
        index.update_progress(128)
        index.finish("completed")

        connection = index._connection
        statements: list[str] = []
        connection.set_trace_callback(statements.append)
        try:
            assert index._vector_row_counts(3) == (128, 128, 0, 0)
        finally:
            connection.set_trace_callback(None)
        # 包括 sqlite-vec 内部执行的 SQL，允许固定开销和按块扫描。
        assert len(statements) < 32, len(statements)

        with connection:
            # 仅移动两个编号，保持两侧行数与状态表一致，排除数量不符导致的拒绝。
            connection.execute("UPDATE semantic_chunks SET vector_id = vector_id + 128 WHERE vector_id IN (1, 2)")
        assert index._vector_row_counts(3) == (128, 128, 2, 2)
        report = index.integrity_report(IDENTITY)
        assert report.status == "invalid"
        assert (report.missing_vector_count, report.orphan_vector_count) == (2, 2)
        with pytest.raises(SemanticIndexStorageError, match="metadata/vector mismatch"):
            with index.incremental_transaction(
                IDENTITY, 128, base_revision=7, canonical_revision=8, forwarded_message_count=0,
            ):
                pytest.fail("unpaired vector identities must block incremental publication")
    finally:
        index.close()
