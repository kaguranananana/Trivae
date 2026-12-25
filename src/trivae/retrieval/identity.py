from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from trivae.config.limits import MAX_MEMBER_RESULT_LIMIT
from trivae.retrieval.structured import Coverage, RetrievalMetadata, ScopeFilters

MemberMatchField = Literal[
    "platform_user_id",
    "platform_uin",
    "display_name",
    "nickname",
    "group_card",
    "remark",
]
MemberMatchKind = Literal["exact", "partial"]


@dataclass(frozen=True)
class MemberQuery:
    query: str
    scope: ScopeFilters
    limit: int

    def __post_init__(self) -> None:
        if not isinstance(self.query, str) or not self.query.strip():
            raise ValueError("member query must be a non-empty string")
        object.__setattr__(self, "query", self.query.strip())
        if not isinstance(self.limit, int) or isinstance(self.limit, bool) or self.limit <= 0:
            raise ValueError("member query limit must be positive")
        if self.limit > MAX_MEMBER_RESULT_LIMIT:
            raise ValueError(f"member query limit must not exceed {MAX_MEMBER_RESULT_LIMIT}")

    def to_dict(self) -> dict[str, object]:
        return {"query": self.query, "scope": self.scope.scope_dict(), "limit": self.limit}


@dataclass(frozen=True)
class MemberMatch:
    field: MemberMatchField
    owner: Literal["user", "membership"]
    kind: MemberMatchKind
    value: str

    def to_dict(self) -> dict[str, str]:
        label = "alias/remark" if self.field == "remark" else self.field
        return {
            "field": self.field,
            "label": label,
            "owner": self.owner,
            "kind": self.kind,
            "value": self.value,
        }


@dataclass(frozen=True)
class MemberSession:
    session_id: str
    session_display: str
    display_name: str | None
    nickname: str | None
    group_card: str | None
    remark: str | None
    first_seen_timestamp: int | None
    last_seen_timestamp: int | None

    def to_dict(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "session_display": self.session_display,
            "display_name": self.display_name,
            "nickname": self.nickname,
            "group_card": self.group_card,
            "remark": self.remark,
            "first_seen_timestamp": self.first_seen_timestamp,
            "last_seen_timestamp": self.last_seen_timestamp,
        }


@dataclass(frozen=True)
class MemberCandidate:
    user_id: str
    platform: str
    platform_user_id: str
    platform_uin: str | None
    display_name: str | None
    nickname: str | None
    remark: str | None
    memberships: tuple[MemberSession, ...]
    matches: tuple[MemberMatch, ...]

    @property
    def alias(self) -> str | None:
        return self.remark

    def to_dict(self) -> dict[str, object]:
        return {
            "user_id": self.user_id,
            "platform": self.platform,
            "platform_user_id": self.platform_user_id,
            "platform_uin": self.platform_uin,
            "display_name": self.display_name,
            "nickname": self.nickname,
            "alias": self.remark,
            "remark": self.remark,
            "memberships": [membership.to_dict() for membership in self.memberships],
            "matches": [match.to_dict() for match in self.matches],
        }


@dataclass(frozen=True)
class FindMembersResult:
    query: MemberQuery
    strategy: Literal["identity"]
    candidates: tuple[MemberCandidate, ...]
    total_candidates: int
    coverage: Coverage
    partial: bool
    truncated: bool
    metadata: RetrievalMetadata

    def to_dict(self) -> dict[str, object]:
        return {
            "strategy": self.strategy,
            "query": self.query.to_dict(),
            "candidates": [candidate.to_dict() for candidate in self.candidates],
            "total_candidates": self.total_candidates,
            "returned_candidates": len(self.candidates),
            "coverage": {"status": self.coverage.status, "basis": self.coverage.basis},
            "partial": self.partial,
            "truncated": self.truncated,
            "metadata": {
                "filters": dict(self.metadata.filters),
                "ordering": self.metadata.ordering,
                "latency_ms": self.metadata.latency_ms,
                "details": dict(self.metadata.details),
            },
        }


class MemberReadRepository(Protocol):
    def read_member_candidates(self, query: MemberQuery) -> FindMembersResult:
        ...
