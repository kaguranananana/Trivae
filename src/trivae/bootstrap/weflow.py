"""单文件微信导入。全程不创建 Application、模型客户端或向量索引。"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from trivae.bootstrap.ingestion import import_lock
from trivae.data.ingestion.importer import SharedImporter
from trivae.data.ingestion.weflow_chatlab import WeFlowChatLabParser, WeFlowExport
from trivae.data.model import RecordValidationError, SourceIdentityError
from trivae.data.storage.sqlite import SQLiteCanonicalStore
from trivae.data.storage.sqlite_lexical import SQLiteLexicalIndex
from trivae.data.storage.sqlite_lexical_read import ensure_lexical_ready
from trivae.data.storage.sqlite_weflow import SQLiteWeFlowStore, private_database
from trivae.retrieval.structured import LexicalIndexError, RetrievalError


def _summary(parsed: WeFlowExport) -> dict[str, object]:
    source = parsed.source
    return {
        "snapshot": source.file_name.removeprefix("weflow-")[:12],
        "format_version": source.format_version,
        "received_count": len(parsed.messages),
        "missing_id_count": source.missing_ids,
        "identity_mode": "snapshot_only" if source.snapshot_only else "platform_id",
        "account_required": source.owner_id is None,
    }


def _inspect(
    parser: WeFlowChatLabParser, parsed: WeFlowExport, *, compare: bool,
) -> tuple[dict[str, object], dict[str, tuple[object, ...]]]:
    errors = replies = targets = 0
    bad_rows: list[int] = []
    records: dict[str, tuple[object, ...]] = {}
    for i, row in enumerate(parsed.messages):
        try:
            _, message = next(parser.iter_normalized_messages(replace(parsed, messages=[row]), i))
        except RecordValidationError:
            errors += 1
            if len(bad_rows) < 10:
                bad_rows.append(i)
            continue
        replies += int(message.message_type == "reply")
        targets += int(message.message_type == "reply" and bool(row.get("replyToMessageId")))
        if compare and message.source_message_id:
            facts = message.canonical_projection()
            del facts["source_message_id"]
            records[message.source_message_id] = tuple(facts.items())
    return {
        **_summary(parsed), "status": "checked", "error_count": errors, "error_indices": bad_rows,
        "reply_count": replies, "reply_target_id_count": targets,
    }, records


def check_weflow(path: Path, compare: Path | None = None) -> dict[str, object]:
    """复用写入时的稳定字段做本地对照，不输出标识或消息，不自动授权合并。"""

    parser = WeFlowChatLabParser()
    parsed = parser.parse(path)
    report, left = _inspect(parser, parsed, compare=compare is not None)
    if compare is None:
        return report

    other = parser.parse(compare)
    if (parsed.session.session_id != other.session.session_id or parsed.source.owner_id != other.source.owner_id):
        raise SourceIdentityError("两份导出的群或 ownerId 不一致。")
    if parsed.source.source_id == other.source.source_id:
        raise SourceIdentityError("两份文件完全相同，请用不同时间范围的重叠导出检查。")
    if parsed.source.snapshot_only or other.source.snapshot_only:
        raise SourceIdentityError("存在缺少消息 ID 的记录，请分别使用 --check 预检。")
    second, right = _inspect(parser, other, compare=True)
    shared = left.keys() & right.keys()
    equal = sum(left[k] == right[k] for k in shared)
    # 按次数匹配，不将同人同秒同文的连发压成一条。换 ID 也可能是不同消息，仅提示复核。
    unmatched = (Counter(left.values()) & Counter(right.values())).total() - equal
    report.update(
        comparison=second, shared_id_count=len(shared), conflict_count=len(shared) - equal,
        possible_id_change_count=unmatched,
        needs_review=bool(not shared or unmatched or second["error_count"] or report["error_count"] or equal != len(shared)),
    )
    return report


def _index(store: SQLiteCanonicalStore, inserted: int) -> str:
    if not inserted:
        # 无新增也可能是上次提交后中断，按读端的完整性规则判断能否直接复用。
        def revision() -> int:
            return int(store.connection.execute(
                "SELECT value FROM trivae_derived_meta WHERE key='canonical_revision'"
            ).fetchone()[0])

        try:
            ensure_lexical_ready(store.connection, get_canonical_revision=revision)
            return "reused"
        except LexicalIndexError:
            pass
    with closing(SQLiteLexicalIndex(store.database_path)) as index:
        index.rebuild()
    return "rebuilt" if inserted else "repaired"


def import_weflow(
    path: Path, database: Path, *, account: str | None, merge: bool, progress: Callable[[str], None],
) -> dict[str, object]:
    parser = WeFlowChatLabParser()
    parsed = parser.parse(path)
    if account is not None and (not account or account.strip() != account or not account.isprintable()):
        raise SourceIdentityError("请用有效的本地账号别名指定 --account。")
    if not parsed.source.owner_id and not account:
        raise SourceIdentityError("缺少 ownerId，请用 --account 绑定固定的本地账号别名。")

    database = private_database(database)
    with import_lock(database), SQLiteWeFlowStore(database, parsed.source, account, merge) as store:
        progress("正在写入微信专用库")
        batch = SharedImporter(store, parser=parser).import_parsed_export(parsed)
        result: dict[str, object] = {
            **_summary(parsed), "status": batch.status, "batch_id": batch.batch_id,
            "inserted_count": batch.inserted_count, "duplicate_count": batch.duplicate_count,
            "conflict_count": batch.conflict_count, "error_count": batch.error_count,
        }
        if batch.error_count:
            result["error_indices"] = [row[0] for row in store.connection.execute(
                "SELECT source_record_index FROM import_errors WHERE batch_id=? ORDER BY error_id LIMIT 10",
                (batch.batch_id,),
            )]
        progress("批次已提交，正在检查或建立全文索引")
        try:
            result["index_action"] = _index(store, batch.inserted_count)
            result["index_status"] = "ready"
        except (sqlite3.Error, RetrievalError, OSError):
            result["index_status"] = "failed"
            result["error_code"] = "LEXICAL_INDEX_FAILED"
            result["error"] = "批次已提交。检查磁盘、数据库占用与 FTS5 支持后重跑原文件补建索引。"
        return result
