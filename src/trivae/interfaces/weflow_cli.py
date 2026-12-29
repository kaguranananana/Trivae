"""微信离线导入与预检，默认只输出计数和安全的错误提示。"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from trivae.bootstrap.weflow import check_weflow, import_weflow
from trivae.bootstrap.weflow_search import Passage, search_weflow
from trivae.data.ingestion.auto_import_contracts import ImportAlreadyRunning
from trivae.data.model import IngestionError, SourceFormatError, SourceIdentityError
from trivae.data.storage.sqlite_weflow import WeFlowTargetError
from trivae.retrieval.structured import LexicalIndexError, RetrievalError

_BEIJING = timezone(timedelta(hours=8))


def configure_weflow_parser(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "import-weflow", help="离线导入 WeFlow 微信群 ChatLab JSON",
        description="单次读取一份至多 32 MiB 的微信群 ChatLab 0.0.2 JSON。仅建本地全文索引。",
    )
    parser.add_argument("--file", type=Path, required=True, help="已授权的单群导出文件")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="只做格式和记录检查，不打开数据库")
    mode.add_argument("--database", type=Path, help="专用 .sqlite3 文件，首次需指定新目录或空目录")
    parser.add_argument("--compare", type=Path, help="配合 --check 对比同群第二份重叠导出")
    parser.add_argument("--account", help="固定本地账号别名，缺少 ownerId 时必填")
    parser.add_argument("--merge", action="store_true", help="确认同群不同快照的消息 ID 稳定后允许合并")

    search = subparsers.add_parser("search-weflow", help="离线查找微信专库原文、回复和上下文")
    search.add_argument("--database", type=Path, required=True, help="已由 import-weflow 建立的专库")
    match = search.add_mutually_exclusive_group(required=True)
    match.add_argument("--keyword", help="全文检索，空格分隔的词须全部命中")
    match.add_argument("--query", help="按中文双字和单词的重合度查找相关消息")
    search.add_argument("--group-id", help="导出文件的 meta.groupId，多群库必填")
    search.add_argument("--as-of", help="含截止秒。例 2026-05-31 或 2026-05-31T12:00:00+08:00")
    search.add_argument("--limit", type=int, default=10, help="命中条数 1–50，默认 10")
    search.add_argument("--context", type=int, default=0, help="每条命中前后各带 0–3 条同群消息")
    search.add_argument("--show-text", action="store_true", help="在本机输出正文、发言时的群昵称和账号名")


def _progress(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def run_weflow_command(args: argparse.Namespace) -> int:
    def fail(code: str, message: str, exit_code: int = 1) -> int:
        print(json.dumps({"status": "error", "error_code": code, "error": message}, ensure_ascii=False))
        return exit_code

    try:
        if args.check:
            if args.merge or args.account is not None:
                return fail("INVALID_ARGUMENTS", "--check 不需要 --merge 或 --account。", 2)
            result = check_weflow(args.file, args.compare)
        else:
            if args.compare is not None:
                return fail("INVALID_ARGUMENTS", "--compare 仅可用于 --check。", 2)
            _progress("正在检查 ChatLab JSON")
            result = import_weflow(
                args.file, args.database, account=args.account, merge=args.merge, progress=_progress,
            )
    except ImportAlreadyRunning as exc:
        return fail(exc.error_code, "同一数据库已有导入任务，请稍后重试。", 75)
    except (SourceFormatError, SourceIdentityError, WeFlowTargetError) as exc:
        return fail(exc.error_code, str(exc))
    except (IngestionError, sqlite3.Error, OSError, ValueError) as exc:
        # I/O、SQLite 与共享 Store 的异常可能包含路径、群 ID 或原始内容。
        return fail(type(exc).__name__, "导入失败，请检查文件、专用库权限、可用空间和数据库占用。")
    except KeyboardInterrupt:
        return fail("INTERRUPTED", "操作已中断。未提交的写入将回滚，可重跑原文件核对和补建索引。", 130)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(bool(
        result["error_count"] or result.get("conflict_count") or result.get("needs_review")
        or result.get("index_status") == "failed"
    ))


def _exclusive_end(value: str | None) -> int | None:
    """Calendar dates include the entire Beijing day. Timestamp cutoffs include the specified second."""
    if value is None:
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            dt = datetime.fromisoformat(value).replace(tzinfo=_BEIJING) + timedelta(days=1)
            return int(dt.timestamp()) * 1000
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:[0-5]\d)", value):
            return (int(datetime.fromisoformat(value).timestamp()) + 1) * 1000
    except (ValueError, OverflowError, OSError):
        pass
    raise WeFlowTargetError("--as-of 请用北京时间日期 YYYY-MM-DD 或带时区、精确到秒的 ISO 时间。")


def run_weflow_search(args: argparse.Namespace) -> int:
    def project(passage: Passage) -> dict[str, object]:
        message = passage.message
        payload: dict[str, object] = {
            "time": datetime.fromtimestamp(message.timestamp / 1000, _BEIJING).isoformat(),
            "type": message.message_type,
            "snapshot": passage.snapshot,
            "record_index": passage.index,
        }
        if args.show_text:
            payload.update(sender=message.sender_name, account_name=passage.account_name, text=message.normalized_content)
        return payload

    try:
        page = search_weflow(
            args.database, args.keyword if args.keyword is not None else args.query,
            literal=args.keyword is not None, group_id=args.group_id, end_ms=_exclusive_end(args.as_of),
            limit=args.limit, context=args.context,
        )
        results = []
        for hit in page.hits:
            item = project(hit.anchor)
            if hit.anchor.message.reply_to_source_message_id is not None:
                item["reply_to"] = project(hit.parent) if hit.parent else None
            if args.context:
                item["context"] = [project(n) for n in hit.neighbors]
            results.append(item)
        response: dict[str, object] = {
            "status": "ok", "mode": "keyword" if args.keyword is not None else "query",
            "returned": len(results), "truncated": page.truncated,
            "terms_with_hits": page.terms_with_hits, "matches": results,
        }
    except WeFlowTargetError as exc:
        response = {"status": "error", "error": str(exc)}
    except LexicalIndexError:
        response = {"status": "error", "error": "全文索引缺失或过期，请重放原导出文件补建。"}
    except (RetrievalError, OSError, sqlite3.Error, ValueError, RuntimeError):
        response = {"status": "error", "error": "无法读取微信专库，请检查文件、索引和查询条件。"}
    print(json.dumps(response, ensure_ascii=False, indent=2))
    return 0 if response["status"] == "ok" else 1
