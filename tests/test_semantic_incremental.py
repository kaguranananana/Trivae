from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.test_ingestion import make_message, write_export
from tests.test_semantic_resume import _ResumeProvider
from trivae.bootstrap.application import create_application
from trivae.retrieval.semantic.builder import SemanticIndexBuilder
from trivae.retrieval.semantic.chunking import SemanticChunkConfig, SemanticChunker
from trivae.retrieval.semantic.contracts import SemanticEmbeddingError, SemanticIndexStale, SemanticQuery
from trivae.retrieval.semantic.index import SQLiteSemanticIndex
from trivae.retrieval.semantic.retrieval import SemanticRetrieval
from trivae.retrieval.structured import MessageQuery

CONFIG = SemanticChunkConfig(
    parent_gap_seconds=20, parent_max_messages=5,
    child_min_chars=1, child_max_chars=100, child_max_messages=2,
    child_overlap_messages=1, semantic_void_skip_threshold=0,
)


def import_messages(application, root: Path, messages: list[dict], name: str = 'part.json') -> None:
    raw = root / 'raw'
    raw.mkdir(exist_ok=True)
    write_export(raw, name, messages, chat_name='增量群', peer_uid='100', version='5')
    application.import_directory(raw)


def messages(start: int, count: int, *, base: int = 1_790_000_000_000, step: int = 1000) -> list[dict]:
    return [make_message(f'm{i}', i, base + i * step, f'数据库索引设计第{i}条完整说明') for i in range(start, start + count)]


def builder(application, provider=None, config=CONFIG):
    result = application._semantic_builder
    assert result is not None
    result.chunker = SemanticChunker(config)
    if provider is not None:
        result.provider = provider
    return result


def rows(index: SQLiteSemanticIndex) -> tuple:
    dimension = index.state().identity.embedding.dimension
    return tuple(tuple(row) for row in index._connection.execute(
        f'''SELECT c.chunk_id, c.parent_id, c.session_id, c.parent_start_message_id,
        c.parent_end_message_id, c.start_message_id, c.end_message_id, c.start_timestamp,
        c.end_timestamp, c.message_count, c.effective_chars, c.embedding_input, v.embedding
        FROM semantic_chunks c JOIN semantic_vectors_{dimension} v USING(vector_id) ORDER BY c.chunk_id'''
    ))


def assert_full_equivalent(application, tmp_path: Path, incremental: SemanticIndexBuilder) -> None:
    clean = SQLiteSemanticIndex(tmp_path / 'oracle.sqlite3')
    try:
        full = SemanticIndexBuilder(
            application.read_repository, clean, _ResumeProvider(),
            database_identity=incremental.database_identity, chunker=incremental.chunker,
        )
        full.rebuild()
        assert rows(incremental.store) == rows(clean)
        assert incremental.store.integrity_report(incremental.identity).status == 'valid'
        limit = clean.state().chunk_count
        if limit:
            actual = incremental.store.dense_search(incremental.identity, (0., 0., 1.), limit)
            expected = clean.dense_search(full.identity, (0., 0., 1.), limit)
            assert actual == expected
            for k in (1, min(4, limit)):
                assert incremental.store.dense_search(incremental.identity, (0., 0., 1.), k) == expected[:k]
                assert clean.dense_search(full.identity, (0., 0., 1.), k) == expected[:k]
            actual_retrieval = SemanticRetrieval(
                application.read_repository, incremental.store, incremental.provider,
                database_identity=incremental.database_identity, chunker=incremental.chunker,
            )
            expected_retrieval = SemanticRetrieval(
                application.read_repository, clean, full.provider,
                database_identity=full.database_identity, chunker=full.chunker,
            )
            query = SemanticQuery(query='数据库索引', dense_top_k=limit, limit=min(limit, 20))
            left = actual_retrieval.search(query)
            right = expected_retrieval.search(query)
            assert left.hits == right.hits
            assert left.expanded_messages == right.expanded_messages
    finally:
        clean.close()


def test_first_build_and_no_change_never_reload_provider(tmp_path: Path) -> None:
    provider = _ResumeProvider()
    with create_application(tmp_path / 'app.sqlite3', semantic_provider=provider) as application:
        import_messages(application, tmp_path, messages(0, 8))
        current = builder(application)
        first = current.update()
        assert first.build_mode == 'full'
        before = rows(current.store)
        idle = _ResumeProvider()
        current.provider = idle
        stats = current.update()
        assert stats.build_mode == 'unchanged'
        assert stats.embedding_count == idle.preload_count == 0
        assert idle.documents == []
        import_messages(application, tmp_path, messages(0, 8))
        assert current.update().embedding_count == 0
        assert rows(current.store) == before


@pytest.mark.parametrize('operation', ['append', 'late', 'boundary', 'content', 'delete', 'move', 'void', 'rename'])
def test_local_changes_match_full_and_keep_remote_segment(tmp_path: Path, operation: str) -> None:
    database = tmp_path / 'app.sqlite3'
    with create_application(database, semantic_provider=_ResumeProvider()) as application:
        import_messages(application, tmp_path, messages(0, 12) + messages(100, 12))
        current = builder(application)
        current.update()
        old_remote = tuple(tuple(row) for row in current.store._connection.execute(
            'SELECT * FROM semantic_chunks WHERE start_timestamp >= 1790000100000 ORDER BY vector_id'
        ))
        provider = _ResumeProvider()
        current.provider = provider
        if operation in ('append', 'late', 'boundary'):
            offset = {'append': 12000, 'late': 3500, 'boundary': 4500}[operation]
            import_messages(application, tmp_path, [make_message('new', 99, 1_790_000_000_000 + offset, '远程连接新增配置说明')], 'new.json')
        else:
            with sqlite3.connect(database) as connection:
                if operation == 'content':
                    connection.execute("UPDATE messages SET content_text='情感锚点正文已修改' WHERE source_message_id='m3'")
                elif operation == 'delete':
                    connection.execute("DELETE FROM messages WHERE source_message_id='m3'")
                elif operation == 'move':
                    connection.execute("UPDATE messages SET timestamp=1790000003500 WHERE source_message_id='m0'")
                elif operation == 'void':
                    connection.execute("UPDATE messages SET system=1 WHERE source_message_id='m3'")
                else:
                    connection.execute("UPDATE chat_sessions SET name='更新后的群名'")
        stats = current.update()
        assert stats.build_mode == 'incremental'
        assert stats.embedding_count == len(provider.documents)
        if operation != 'rename':
            remote = tuple(tuple(row) for row in current.store._connection.execute(
                'SELECT * FROM semantic_chunks WHERE start_timestamp >= 1790000100000 ORDER BY vector_id'
            ))
            assert remote == old_remote
            assert stats.embedding_count < stats.chunk_count
        assert_full_equivalent(application, tmp_path, current)


@pytest.mark.parametrize('interruption', ['embedding', 'write', 'source'])
def test_failed_update_rolls_back_and_restarts_without_full_recompute(tmp_path: Path, interruption: str) -> None:
    database = tmp_path / 'app.sqlite3'
    with create_application(database, semantic_provider=_ResumeProvider()) as application:
        import_messages(application, tmp_path, messages(0, 12) + messages(100, 12))
        current = builder(application)
        current.update()
        previous = rows(current.store)
        revision = current.store.state().canonical_revision
        import_messages(application, tmp_path, messages(12, 4), 'new.json')
        if interruption == 'embedding':
            current.provider = _ResumeProvider(fail_batch=1)
            with pytest.raises(SemanticEmbeddingError):
                current.update()
        elif interruption == 'write':
            with patch.object(current.store, 'finish', side_effect=KeyboardInterrupt):
                with pytest.raises(KeyboardInterrupt):
                    current.update()
        else:
            orig_revision = current.repository.canonical_revision
            drifted = {"active": False}

            class TriggerDriftProvider(_ResumeProvider):
                def embed_documents(self, texts):
                    drifted["active"] = True
                    return super().embed_documents(texts)

            current.provider = TriggerDriftProvider()
            with patch.object(
                current.repository,
                'canonical_revision',
                side_effect=lambda: orig_revision() + (1 if drifted["active"] else 0),
            ):
                with pytest.raises(SemanticIndexStale, match='changed during'):
                    current.update()
        assert rows(current.store) == previous
        assert current.store.state().canonical_revision == revision
        assert current.store.state().last_error
    with create_application(database, semantic_provider=_ResumeProvider()) as application:
        current = builder(application)
        stats = current.update()
        assert stats.build_mode == 'incremental'
        assert stats.reused_chunk_count > stats.embedding_count
        assert_full_equivalent(application, tmp_path, current)


def test_incremental_update_commits_pinned_snapshot_under_concurrent_writes(tmp_path: Path) -> None:
    database = tmp_path / 'app.sqlite3'
    with create_application(database, semantic_provider=_ResumeProvider()) as application:
        import_messages(application, tmp_path, messages(0, 12) + messages(100, 12))
        current = builder(application)
        current.update()
        import_messages(application, tmp_path, messages(12, 4), 'batch1.json')
        pinned_revision = application.read_repository.canonical_revision()
        pinned_count = application.read_repository.count_messages(MessageQuery(limit=1))
        concurrent_done = {"done": False}

        class ConcurrentWriterProvider(_ResumeProvider):
            def embed_documents(self, texts):
                if not concurrent_done["done"]:
                    concurrent_done["done"] = True
                    import_messages(application, tmp_path, messages(16, 2), 'live.json')
                    with sqlite3.connect(database) as connection:
                        connection.execute("UPDATE messages SET content_text='并发修改正文' WHERE source_message_id='m3'")
                return super().embed_documents(texts)

        current.provider = ConcurrentWriterProvider()
        stats = current.update()
        assert concurrent_done["done"] is True
        assert stats.build_mode == 'incremental'
        assert stats.canonical_message_count == pinned_count
        state_after_first = current.store.state()
        assert state_after_first is not None
        assert state_after_first.status == 'completed'
        assert state_after_first.last_error is None
        assert state_after_first.canonical_revision == pinned_revision
        assert all('并发修改正文' not in text for text in current.provider.documents)

        current.provider = _ResumeProvider()
        follow = current.update()
        assert follow.build_mode == 'incremental'
        assert follow.canonical_message_count == pinned_count + 2
        assert_full_equivalent(application, tmp_path, current)


@pytest.mark.parametrize("extra_args", [[], ["--scheduled"]])
def test_cli_semantic_update_validates_pinned_snapshot_under_concurrent_writes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra_args: list[str]
) -> None:
    from trivae.interfaces.cli import main as cli_main

    database = tmp_path / 'app.sqlite3'
    with create_application(database, semantic_provider=_ResumeProvider()) as application:
        import_messages(application, tmp_path, messages(0, 12) + messages(100, 12))
        application.update_semantic_index()
        import_messages(application, tmp_path, messages(12, 4), 'batch1.json')
        pinned_revision = application.read_repository.canonical_revision()
        pinned_count = application.read_repository.count_messages(MessageQuery(limit=1))

    fired = {"done": False}

    class CliConcurrentProvider(_ResumeProvider):
        def embed_documents(self, texts):
            if not fired["done"]:
                fired["done"] = True
                with create_application(database, semantic_provider=_ResumeProvider()) as live_writer:
                    import_messages(live_writer, tmp_path, messages(16, 2), 'live.json')
            return super().embed_documents(texts)

    with patch('trivae.interfaces.cli.semantic.create_embedding_provider', return_value=CliConcurrentProvider()):
        exit_code = cli_main(['semantic', 'update', '--database', str(database), *extra_args])

    assert exit_code == 0
    assert fired["done"] is True
    payload = json.loads(capsys.readouterr().out)
    assert payload["update"]["build_mode"] == "incremental"
    assert payload["update"]["canonical_message_count"] == pinned_count
    assert payload["integrity"]["status"] == "valid"
    assert payload["status"]["indexed_canonical_revision"] == pinned_revision
    assert payload["status"]["canonical_revision"] > pinned_revision
    assert payload["status"]["canonical_message_count"] == pinned_count + 2


def test_model_and_chunker_changes_require_full_rebuild(tmp_path: Path) -> None:
    with create_application(tmp_path / 'app.sqlite3', semantic_provider=_ResumeProvider()) as application:
        import_messages(application, tmp_path, messages(0, 8))
        current = builder(application)
        current.update()
        current.chunker = SemanticChunker(replace(CONFIG, child_max_messages=3))
        assert current.update().build_mode == 'full'
        provider = _ResumeProvider()
        provider.identity = replace(provider.identity, model='new-model')
        current.provider = provider
        stats = current.update()
        assert stats.build_mode == 'full'
        assert stats.embedding_count == stats.chunk_count


def test_forward_inner_mutation_same_outer_count_updates_exact_inputs(tmp_path: Path) -> None:
    database = tmp_path / 'app.sqlite3'
    with create_application(database, semantic_provider=_ResumeProvider()) as application:
        root = make_message('forward', 99, 1_790_000_050_000, '[聊天记录]', message_type='forward')
        children = [make_message(f'child{i}', i, i * 1000, f'内部数据库讨论{i}') for i in range(6)]
        root['content']['elements'] = [{'type': 'forward', 'data': {'messages': children}}]
        import_messages(application, tmp_path, messages(0, 12) + [root] + messages(100, 12))
        current = builder(application)
        current.update()
        provider = _ResumeProvider()
        current.provider = provider
        children[2]['content']['text'] = '远程连接内部消息发生变化'
        children.append(make_message('added', 7, 7000, '新增情感锚点转发证据'))
        with sqlite3.connect(database) as connection:
            connection.execute("UPDATE messages SET content_json=? WHERE source_message_id='forward'", (json.dumps(root['content'], ensure_ascii=False),))
        stats = current.update()
        assert stats.embedding_count > 0
        assert stats.reused_chunk_count > stats.embedding_count
        assert all('第100条' not in text for text in provider.documents)
        assert_full_equivalent(application, tmp_path, current)


def test_changed_snapshot_after_failed_full_build_cannot_publish_incomplete_base(tmp_path: Path) -> None:
    with create_application(tmp_path / 'app.sqlite3', semantic_provider=_ResumeProvider(fail_batch=2)) as application:
        import_messages(application, tmp_path, messages(0, 12) + messages(100, 12))
        current = builder(application)
        with pytest.raises(SemanticEmbeddingError):
            current.update()
        import_messages(application, tmp_path, messages(12, 1), 'new.json')
        current.provider = _ResumeProvider()
        stats = current.update()
        assert stats.build_mode == 'full'
        assert stats.embedding_count == stats.chunk_count
        assert_full_equivalent(application, tmp_path, current)


def test_effectively_unchanged_inputs_and_void_segment_do_not_load_model(tmp_path: Path) -> None:
    database = tmp_path / 'app.sqlite3'
    with create_application(database, semantic_provider=_ResumeProvider()) as application:
        import_messages(application, tmp_path, messages(0, 12))
        current = builder(application)
        current.update()
        with sqlite3.connect(database) as connection:
            connection.execute("UPDATE messages SET raw_payload_json='{}' WHERE source_message_id='m3'")
        provider = _ResumeProvider()
        current.provider = provider
        stats = current.update()
        assert stats.embedding_count == provider.preload_count == 0
        assert stats.reused_chunk_count == stats.chunk_count
        import_messages(application, tmp_path, [make_message('void', 999, 1_790_000_999_000, '嗯')], 'void.json')
        stats = current.update()
        assert stats.embedding_count == provider.preload_count == 0
        assert_full_equivalent(application, tmp_path, current)


@pytest.mark.parametrize('change', ['delete_bridge', 'delete_many', 'insert_bridge', 'move_session'])
def test_gap_boundaries_include_old_and_new_components(tmp_path: Path, change: str) -> None:
    database = tmp_path / 'app.sqlite3'
    with create_application(database, semantic_provider=_ResumeProvider()) as application:
        import_messages(application, tmp_path, messages(0, 15, step=15000) + messages(16, 8, step=15000))
        current = builder(application)
        current.update()
        with sqlite3.connect(database) as connection:
            if change == 'delete_bridge':
                connection.execute("DELETE FROM messages WHERE source_message_id='m7'")
            elif change == 'delete_many':
                connection.execute("DELETE FROM messages WHERE source_message_id IN ('m5','m6','m7','m8','m9')")
            elif change == 'move_session':
                connection.execute("INSERT INTO chat_sessions(session_id, platform, external_chat_id, name, chat_type) VALUES('qq:200','qq','200','另一群','group')")
                connection.execute("UPDATE messages SET session_id='qq:200' WHERE source_message_id='m7'")
        if change == 'insert_bridge':
            import_messages(application, tmp_path, [make_message('bridge', 99, 1_790_000_225_000, '远程连接桥接消息')], 'bridge.json')
        current.provider = _ResumeProvider()
        assert current.update().build_mode == 'incremental'
        assert_full_equivalent(application, tmp_path, current)


@pytest.mark.parametrize("scheduled", [False, True])
def test_abrupt_process_exit_rolls_back_vec_and_metadata(tmp_path: Path, scheduled: bool) -> None:
    import subprocess
    import sys

    database = tmp_path / 'app.sqlite3'
    with create_application(database, semantic_provider=_ResumeProvider()) as application:
        import_messages(application, tmp_path, messages(0, 12) + messages(100, 12))
        current = builder(application)
        if scheduled:
            application.scheduled_semantic_update()
        else:
            current.update()
        previous = rows(current.store)
        revision = current.store.state().canonical_revision
        import_messages(application, tmp_path, messages(12, 4), 'new.json')
    process = subprocess.run([sys.executable, '-c', '''
import os
import sys
from pathlib import Path
from tests.test_semantic_incremental import builder
from tests.test_semantic_resume import _ResumeProvider
from trivae.bootstrap.application import create_application
with create_application(Path(sys.argv[1]), semantic_provider=_ResumeProvider()) as application:
    current = builder(application)
    original = current.store.insert_chunks
    def stop_after_write(chunks):
        original(chunks)
        os._exit(73)
    current.store.insert_chunks = stop_after_write
    if sys.argv[2] == "True":
        application.scheduled_semantic_update()
    else:
        current.update()
''', str(database), str(scheduled)], capture_output=True, text=True)
    assert process.returncode == 73, process.stderr
    with create_application(database, semantic_provider=_ResumeProvider()) as application:
        current = builder(application)
        assert rows(current.store) == previous
        assert current.store.state().canonical_revision == revision
        if scheduled:
            stats, report = application.scheduled_semantic_update()
            assert report["scope"] == "full" and report["reason"] == "baseline"
        else:
            stats = current.update()
        assert stats.build_mode == 'incremental'
        assert stats.reused_chunk_count > stats.embedding_count
        assert_full_equivalent(application, tmp_path, current)


def test_legacy_interrupted_build_migrates_instead_of_comparing_missing_inputs(tmp_path: Path) -> None:
    with create_application(tmp_path / 'app.sqlite3', semantic_provider=_ResumeProvider(fail_batch=2)) as application:
        import_messages(application, tmp_path, messages(0, 12))
        current = builder(application)
        with pytest.raises(SemanticEmbeddingError):
            current.update()
        with current.store._connection:
            current.store._connection.execute('UPDATE semantic_chunks SET embedding_input=NULL')
            current.store._connection.execute('UPDATE semantic_index_state SET embedding_input_format=0')
        current.provider = _ResumeProvider()
        stats = current.update()
        assert stats.build_mode == 'full'
        assert stats.embedding_count == stats.chunk_count
        assert_full_equivalent(application, tmp_path, current)


@pytest.mark.parametrize('ordering', ['characters', 'same_timestamp', 'missing_seq'])
def test_character_limits_and_tied_ordering_preserve_full_semantics(tmp_path: Path, ordering: str) -> None:
    config = replace(CONFIG, parent_max_messages=100, parent_max_chars=100) if ordering == 'characters' else CONFIG
    with create_application(tmp_path / 'app.sqlite3', semantic_provider=_ResumeProvider()) as application:
        original = messages(0, 14) + messages(100, 8)
        if ordering != 'characters':
            for item in original[:14]:
                item['timestamp'] = 1_790_000_000_000
                if ordering == 'missing_seq':
                    item.pop('seq', None)
        import_messages(application, tmp_path, original)
        current = builder(application, config=config)
        current.update()
        incoming = make_message(
            'late', None if ordering == 'missing_seq' else 4,
            1_790_000_003_500 if ordering == 'characters' else 1_790_000_000_000,
            '远程连接新增长文本' * 8,
        )
        import_messages(application, tmp_path, [incoming], 'late.json')
        current.provider = _ResumeProvider()
        stats = current.update()
        assert stats.build_mode == 'incremental'
        assert stats.reused_chunk_count > 0
        assert_full_equivalent(application, tmp_path, current)
