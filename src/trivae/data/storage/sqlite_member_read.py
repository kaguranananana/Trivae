from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from time import perf_counter
from typing import Literal

from trivae.retrieval.identity import (
    FindMembersResult,
    MemberCandidate,
    MemberMatch,
    MemberMatchField,
    MemberMatchKind,
    MemberQuery,
    MemberSession,
)
from trivae.retrieval.structured import Coverage, RetrievalError, RetrievalMetadata, ScopeFilters

_MEMBER_MATCH_COLUMNS = (
    "u.platform_user_id",
    "u.platform_uin",
    "u.display_name",
    "u.nickname",
    "u.remark",
    "m.display_name",
    "m.nickname",
    "m.group_card",
    "m.remark",
)
_FIELD_SPECS: tuple[tuple[MemberMatchField, Literal["user", "membership"], str], ...] = (
    ("platform_user_id", "user", "platform_user_id"),
    ("platform_uin", "user", "platform_uin"),
    ("display_name", "user", "user_display_name"),
    ("nickname", "user", "user_nickname"),
    ("remark", "user", "user_remark"),
    ("display_name", "membership", "membership_display_name"),
    ("nickname", "membership", "membership_nickname"),
    ("group_card", "membership", "group_card"),
    ("remark", "membership", "membership_remark"),
)


@dataclass
class _MemberAcc:
    user_id: str
    platform: str
    platform_user_id: str
    platform_uin: str | None
    display_name: str | None
    nickname: str | None
    remark: str | None
    memberships: list[MemberSession] = field(default_factory=list)
    matches: list[MemberMatch] = field(default_factory=list)


def _member_where_clause(scope: ScopeFilters) -> tuple[str, list[object]]:
    clauses: list[str] = []
    parameters: list[object] = []
    if scope.session_ids is not None:
        placeholders = ", ".join("?" for _ in scope.session_ids)
        clauses.append(f"m.session_id IN ({placeholders})")
        parameters.extend(scope.session_ids)
    if scope.start_timestamp is not None:
        clauses.append("(m.last_seen_timestamp IS NULL OR m.last_seen_timestamp >= ?)")
        parameters.append(scope.start_timestamp)
    if scope.end_timestamp is not None:
        clauses.append("(m.first_seen_timestamp IS NULL OR m.first_seen_timestamp < ?)")
        parameters.append(scope.end_timestamp)
    return (" AND ".join(clauses) if clauses else "1 = 1"), parameters


def _member_match_clause(query: str) -> tuple[str, list[object]]:
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    clauses: list[str] = []
    parameters: list[object] = []
    for col in _MEMBER_MATCH_COLUMNS:
        clauses.append(
            f"(lower(COALESCE({col}, '')) = lower(?) OR lower(COALESCE({col}, '')) LIKE lower(?) ESCAPE '\\')"
        )
        parameters.extend((query, f"%{escaped}%"))
    return " OR ".join(clauses), parameters


def _member_match(value: object, query: str) -> tuple[MemberMatchKind, str] | None:
    if not isinstance(value, str) or not value:
        return None
    norm_val, norm_query = value.casefold(), query.casefold()
    if norm_val == norm_query:
        return "exact", value
    if norm_query in norm_val:
        return "partial", value
    return None


def _member_candidates_from_rows(rows: list[sqlite3.Row], query: str) -> tuple[MemberCandidate, ...]:
    candidates: dict[str, _MemberAcc] = {}
    for row in rows:
        user_id = str(row["user_id"])
        acc = candidates.get(user_id)
        if acc is None:
            acc = _MemberAcc(
                user_id=user_id,
                platform=str(row["platform"]),
                platform_user_id=str(row["platform_user_id"]),
                platform_uin=row["platform_uin"] if isinstance(row["platform_uin"], str) else None,
                display_name=row["user_display_name"] if isinstance(row["user_display_name"], str) else None,
                nickname=row["user_nickname"] if isinstance(row["user_nickname"], str) else None,
                remark=row["user_remark"] if isinstance(row["user_remark"], str) else None,
            )
            candidates[user_id] = acc
        acc.memberships.append(
            MemberSession(
                session_id=str(row["session_id"]),
                session_display=str(row["session_display"] or ""),
                display_name=row["membership_display_name"],
                nickname=row["membership_nickname"],
                group_card=row["group_card"],
                remark=row["membership_remark"],
                first_seen_timestamp=None if row["first_seen_timestamp"] is None else int(row["first_seen_timestamp"]),
                last_seen_timestamp=None if row["last_seen_timestamp"] is None else int(row["last_seen_timestamp"]),
            )
        )
        for field_name, owner, column in _FIELD_SPECS:
            matched = _member_match(row[column], query)
            if matched is None:
                continue
            match = MemberMatch(field=field_name, owner=owner, kind=matched[0], value=matched[1])
            if match not in acc.matches:
                acc.matches.append(match)
    return tuple(
        MemberCandidate(
            user_id=acc.user_id, platform=acc.platform, platform_user_id=acc.platform_user_id,
            platform_uin=acc.platform_uin, display_name=acc.display_name, nickname=acc.nickname,
            remark=acc.remark, memberships=tuple(acc.memberships), matches=tuple(acc.matches),
        )
        for acc in candidates.values()
    )


def read_member_candidates(connection: sqlite3.Connection, query: MemberQuery) -> FindMembersResult:
    started = perf_counter()
    where_sql, parameters = _member_where_clause(query.scope)
    match_sql, match_parameters = _member_match_clause(query.query)
    total_row = connection.execute(
        f"""
        SELECT COUNT(DISTINCT u.user_id) AS total
        FROM users AS u
        INNER JOIN memberships AS m ON m.user_id = u.user_id
        WHERE {where_sql} AND ({match_sql})
        """,
        [*parameters, *match_parameters],
    ).fetchone()
    if total_row is None:
        raise RetrievalError("Member lookup count returned no scalar row")
    total_candidates = int(total_row["total"])

    rows = connection.execute(
        f"""
        WITH matched_users AS (
            SELECT u.user_id
            FROM users AS u
            INNER JOIN memberships AS m ON m.user_id = u.user_id
            WHERE {where_sql} AND ({match_sql})
            GROUP BY u.user_id
            ORDER BY u.user_id ASC
            LIMIT ?
        )
        SELECT
            u.user_id, u.platform, u.platform_user_id, u.platform_uin,
            u.display_name AS user_display_name, u.nickname AS user_nickname, u.remark AS user_remark,
            m.session_id, s.name AS session_display,
            m.display_name AS membership_display_name, m.nickname AS membership_nickname,
            m.group_card, m.remark AS membership_remark,
            m.first_seen_timestamp, m.last_seen_timestamp
        FROM matched_users AS selected
        INNER JOIN users AS u ON u.user_id = selected.user_id
        INNER JOIN memberships AS m ON m.user_id = u.user_id
        INNER JOIN chat_sessions AS s ON s.session_id = m.session_id
        WHERE {where_sql}
        ORDER BY u.user_id ASC, m.session_id ASC
        """,
        [*parameters, *match_parameters, query.limit, *parameters],
    ).fetchall()

    candidates = _member_candidates_from_rows(rows, query.query)
    return FindMembersResult(
        query=query,
        strategy="identity",
        candidates=candidates,
        total_candidates=total_candidates,
        coverage=Coverage(status="complete", basis="canonical_users_and_memberships"),
        partial=False,
        truncated=total_candidates > len(candidates),
        metadata=RetrievalMetadata(
            filters=query.to_dict(),
            ordering="user_id ASC, session_id ASC",
            latency_ms=(perf_counter() - started) * 1000,
            details={
                "returned_candidates": len(candidates),
                "total_candidates": total_candidates,
                "ambiguous": len(candidates) > 1,
            },
        ),
    )
