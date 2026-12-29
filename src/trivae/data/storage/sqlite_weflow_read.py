"""Read one WeFlow group inside a single SQLite snapshot, without opening an Application."""
from __future__ import annotations

import re
from pathlib import Path

from trivae.data.storage.sqlite_lexical_read import ensure_lexical_ready, lexical_match_union
from trivae.data.storage.sqlite_read import SQLiteCanonicalReadRepository
from trivae.data.storage.sqlite_weflow import WeFlowTargetError, check_marker, check_platforms
from trivae.retrieval.structured import LexicalQuery, ScopeFilters


class SQLiteWeFlowReader(SQLiteCanonicalReadRepository):
    def __init__(self, database: Path) -> None:
        if database.is_symlink() or not database.is_file() or database.stat().st_nlink != 1:
            raise WeFlowTargetError("请选择已导入的微信专库文件。")
        resolved = database.resolve()
        check_marker(resolved)
        super().__init__(resolved)

    def search_scope(self, group_id: str | None, end_ms: int | None) -> ScopeFilters:
        db = self._connection
        check_platforms(db)
        if group_id is not None:
            row = db.execute(
                "SELECT session_id FROM chat_sessions WHERE external_chat_id=? AND platform='wechat'", (group_id,)
            ).fetchone()
            if row is None:
                raise WeFlowTargetError("未找到指定的微信群，请核对 --group-id。")
            session = str(row[0])
        else:
            groups = db.execute("SELECT session_id FROM chat_sessions LIMIT 2").fetchall()
            if len(groups) != 1:
                raise WeFlowTargetError("请用 --group-id 指定一个已导入的微信群。")
            session = str(groups[0][0])
        ensure_lexical_ready(db, get_canonical_revision=self.canonical_revision)
        return ScopeFilters(session_ids=(session,), end_timestamp=end_ms)

    def recent_matches(self, query: LexicalQuery, cap: int) -> list[tuple[str, int]]:
        # 不用全库 BM25 分数来截断候选，避免其他群或截止后的词频改变排序。
        sql, params = lexical_match_union(query, scored=False)
        rows = self._connection.execute(
            f"""SELECT m.internal_message_id, m.timestamp FROM ({sql}) AS hit
                JOIN messages m ON m.internal_message_id=hit.internal_message_id AND m.session_id=hit.session_id
                ORDER BY m.timestamp DESC, m.internal_message_id ASC LIMIT ?""",
            [*params, cap],
        )
        return [(str(row[0]), int(row[1])) for row in rows]

    def source_details(self, internal_id: str) -> tuple[str, int, str | None]:
        row = self._connection.execute(
            """SELECT s.file_name, m.canonical_source_record_index, m.sender_nickname FROM messages m
               JOIN sources s ON m.canonical_source_id=s.source_id WHERE m.internal_message_id=?""",
            (internal_id,),
        ).fetchone()
        if row is None or not (match := re.fullmatch(r"weflow-([a-f0-9]{64})\.json", row[0])):
            raise WeFlowTargetError("来源记录不完整，请核对专库。")
        return match[1][:12], int(row[1]), row[2]
