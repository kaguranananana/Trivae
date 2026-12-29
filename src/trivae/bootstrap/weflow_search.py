"""Bounded local evidence search. Questions use partial lexical overlap, not generated answers."""
from __future__ import annotations

import math
import re
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path

from trivae.data.storage.sqlite_lexical_text import is_single_han_term, normalize_lexical_query_term
from trivae.data.storage.sqlite_weflow import WeFlowTargetError
from trivae.data.storage.sqlite_weflow_read import SQLiteWeFlowReader
from trivae.retrieval.structured import LexicalQuery, MessageProjection, ScopeFilters

_MAX_TERMS = 48
_TERM_CAP = 512


@dataclass(frozen=True)
class Passage:
    message: MessageProjection
    snapshot: str
    index: int
    account_name: str | None


@dataclass(frozen=True)
class SearchHit:
    anchor: Passage
    parent: Passage | None
    neighbors: tuple[Passage, ...]


@dataclass(frozen=True)
class SearchPage:
    hits: tuple[SearchHit, ...]
    truncated: bool
    terms_with_hits: int


def _terms(text: str, *, literal: bool) -> tuple[str, ...]:
    if not text.strip() or len(text) > 256 or "\0" in text or not re.search(r"[^\W_]", text):
        raise WeFlowTargetError("请输入包含文字或数字的检索词，最长 256 字符。")
    if literal:
        return (text.strip(),)
    # 与 FTS 索引共用汉字双字切分。单字只用于没有多字词的查询。
    words = tuple(dict.fromkeys(re.findall(r"[^\W_]+", normalize_lexical_query_term(text).casefold())))
    terms = tuple(w for w in words if not is_single_han_term(w)) or words
    if len(terms) > _MAX_TERMS:
        raise WeFlowTargetError("检索词过多，请缩短问题，或改用 --keyword。")
    return terms


def _rank_matches(
    reader: SQLiteWeFlowReader, scope: ScopeFilters, text: str, *, literal: bool, limit: int
) -> tuple[list[str], bool, int]:
    terms = _terms(text, literal=literal)
    scores: dict[str, float] = defaultdict(float)
    times: dict[str, int] = {}
    capped = False
    matched = 0
    for word in terms:
        query = LexicalQuery(keyword=word, session_ids=scope.session_ids, end_timestamp=scope.end_timestamp)
        rows = reader.recent_matches(query, _TERM_CAP + 1)
        if not rows:
            continue
        matched += 1
        capped |= len(rows) > _TERM_CAP
        weight = math.log1p(_TERM_CAP / len(rows))
        for key, timestamp in rows[:_TERM_CAP]:
            scores[key] += weight
            times[key] = timestamp
    ranked = sorted(scores, key=lambda key: (-scores[key], -times[key], key))
    return ranked[:limit], capped or len(ranked) > limit, matched


def search_weflow(
    database: Path, text: str, *, literal: bool, group_id: str | None = None, end_ms: int | None = None,
    limit: int = 10, context: int = 0,
) -> SearchPage:
    if not 1 <= limit <= 50 or not 0 <= context <= 3:
        raise WeFlowTargetError("--limit 须在 1 到 50 之间，--context 须在 0 到 3 之间。")
    with closing(SQLiteWeFlowReader(database)) as reader, reader.read_snapshot():
        scope = reader.search_scope(group_id, end_ms)
        keys, truncated, matched = _rank_matches(reader, scope, text, literal=literal, limit=limit)
        (session_id,) = scope.session_ids or ()

        def project(msg: MessageProjection) -> Passage:
            snapshot, index, account_name = reader.source_details(msg.internal_message_id)
            # chat_sessions.name is the latest observation, which may be newer than the cutoff.
            return Passage(replace(msg, session_display=""), snapshot, index, account_name)

        results = []
        for key in keys:
            messages = reader.read_message_context_scoped(session_id, key, context, context, scope)
            anchor = next(m for m in messages if m.internal_message_id == key)
            parents = reader.read_message_reply_targets_for_anchors((anchor,), scope, limit=1)
            parent = project(parents[0]) if parents else None
            neighbors = tuple(project(m) for m in messages if m != anchor and m not in parents)
            results.append(SearchHit(project(anchor), parent, neighbors))
        return SearchPage(tuple(results), truncated, matched)
