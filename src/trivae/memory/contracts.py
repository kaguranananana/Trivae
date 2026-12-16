"""长期记忆领域值契约与保鲜/预算默认配置。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from trivae.retrieval.structured import MessageProjection

BEIJING_TZ = ZoneInfo("Asia/Shanghai")

MemoryKind = Literal["dynamic", "practice", "discussion", "glossary", "rule"]
MemoryStatus = Literal["draft", "active", "superseded", "expired", "archived"]
MemoryAction = Literal["create", "update", "supersede", "skip"]

MEMORY_KINDS: tuple[MemoryKind, ...] = ("dynamic", "practice", "discussion", "glossary", "rule")
MEMORY_STATUSES: tuple[MemoryStatus, ...] = ("draft", "active", "superseded", "expired", "archived")

DEFAULT_DYNAMIC_TTL_DAYS = 21
DEFAULT_PRACTICE_TTL_DAYS = 60

# 按天激进保鲜期：快消动态 21 天、实战/共识 60 天、群黑话与规矩不按天数过期。
DEFAULT_TTL_DAYS: dict[MemoryKind, int | None] = {
    "dynamic": DEFAULT_DYNAMIC_TTL_DAYS,
    "practice": DEFAULT_PRACTICE_TTL_DAYS,
    "discussion": DEFAULT_PRACTICE_TTL_DAYS,
    "glossary": None,
    "rule": None,
}


@dataclass(frozen=True)
class DiscussionSide:
    """争议讨论中的一方观点与理由。"""

    label: str
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {"label": self.label, "reasons": list(self.reasons)}


@dataclass(frozen=True)
class DiscussionSummary:
    """群聊争论的多方立场与共识（无共识时 consensus 为空字符串）。"""

    sides: tuple[DiscussionSide, ...]
    consensus: str

    def to_dict(self) -> dict[str, object]:
        return {
            "sides": [side.to_dict() for side in self.sides],
            "consensus": self.consensus,
        }


@dataclass(frozen=True)
class MemoryEntry:
    """单条可追溯、带保鲜期与群隔离边界的长期记忆卡片。"""

    entry_id: str
    session_id: str
    kind: MemoryKind
    title: str
    conclusion: str
    points: tuple[str, ...]
    discussion: DiscussionSummary | None
    as_of: str
    may_expire: bool
    ttl_days: int | None
    status: MemoryStatus
    superseded_by: str | None
    source_message_ids: tuple[str, ...]
    created_at: str
    updated_at: str

    def is_stale(self, *, today: date | None = None) -> bool:
        """基于 as_of + ttl_days 判断卡片是否已超过保鲜期。"""

        if self.ttl_days is None:
            return False
        anchor = date.fromisoformat(self.as_of)
        current = today or datetime.now(BEIJING_TZ).date()
        return (current - anchor).days > self.ttl_days

    def to_dict(self, *, today: date | None = None) -> dict[str, object]:
        return {
            "entry_id": self.entry_id,
            "session_id": self.session_id,
            "kind": self.kind,
            "title": self.title,
            "conclusion": self.conclusion,
            "points": list(self.points),
            "discussion": None if self.discussion is None else self.discussion.to_dict(),
            "as_of": self.as_of,
            "may_expire": self.may_expire,
            "ttl_days": self.ttl_days,
            "stale": self.is_stale(today=today),
            "status": self.status,
            "superseded_by": self.superseded_by,
            "source_message_ids": list(self.source_message_ids),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class MemoryRevision:
    """记忆卡片的变更审计与回滚快照。"""

    revision_id: int
    entry_id: str
    session_id: str
    action: str
    summary: str
    before_json: str | None
    after_json: str | None
    created_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "revision_id": self.revision_id,
            "entry_id": self.entry_id,
            "session_id": self.session_id,
            "action": self.action,
            "summary": self.summary,
            "created_at": self.created_at,
        }


MessageCursor = tuple[int, int, str]


@dataclass(frozen=True)
class SessionWatermark:
    """单个群聊的增量蒸馏水位线，单调推进、绝不回退。"""

    session_id: str
    last_timestamp: int
    last_seq: int
    last_message_id: str
    updated_at: str

    @property
    def cursor(self) -> MessageCursor:
        return (self.last_timestamp, self.last_seq, self.last_message_id)

    def to_dict(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "last_timestamp": self.last_timestamp,
            "last_seq": self.last_seq,
            "last_message_id": self.last_message_id,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class MemoryEpisode:
    """经纯代码规则切分与去噪后的单个群聊讨论片段。"""

    episode_id: str
    session_id: str
    session_name: str
    start_timestamp: int
    end_timestamp: int
    messages: tuple[MessageProjection, ...]
    unique_senders: int
    substantive_chars: int
    reply_links: int
    url_count: int
    end_cursor: MessageCursor | None = None
    root_cursors: tuple[MessageCursor, ...] = ()
    parent_episode_id: str | None = None

    @property
    def unit_id(self) -> str:
        return self.parent_episode_id or self.episode_id

    @property
    def score(self) -> float:
        """供按信息密度排优时优先保留高互动、高信息密度讨论。"""

        return (
            len(self.messages) * 1.0
            + self.unique_senders * 3.0
            + self.reply_links * 2.5
            + min(self.url_count, 5) * 2.0
            + min(self.substantive_chars, 4000) / 400.0
        )


@dataclass(frozen=True)
class EpisodeBatch:
    """同群多段讨论按字数预算合并后的单次模型调用批次（保持时间序以保证水位线单调）。"""

    batch_id: str
    session_id: str
    session_name: str
    episodes: tuple[MemoryEpisode, ...]
    start_timestamp: int
    end_timestamp: int
    substantive_chars: int
    score: float
    end_cursor: MessageCursor | None = None
    root_cursors: tuple[MessageCursor, ...] = ()
    unit_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class MemoryOperation:
    """通过代码安检门后的确定性写库操作。"""

    action: Literal["create", "update", "supersede"]
    session_id: str
    kind: MemoryKind
    title: str
    conclusion: str
    points: tuple[str, ...]
    discussion: DiscussionSummary | None
    as_of: str
    may_expire: bool
    ttl_days: int | None
    source_message_ids: tuple[str, ...]
    change_summary: str
    target_entry_id: str | None = None


@dataclass(frozen=True)
class DistillConfig:
    """切段过滤、按字数合批与成本硬上限配置。"""

    gap_minutes: int = 15
    min_messages: int = 5
    min_senders: int = 2
    min_chars: int = 120
    max_episode_messages: int = 80
    max_episode_chars: int = 14000
    max_episodes_per_run: int = 10
    max_batch_chars: int = 18000
    max_episodes_per_batch: int = 12
    max_ops_per_batch: int = 12
    initial_status: Literal["active", "draft"] = "active"
    dynamic_ttl_days: int = DEFAULT_DYNAMIC_TTL_DAYS
    practice_ttl_days: int = DEFAULT_PRACTICE_TTL_DAYS

    def ttl_for(self, kind: MemoryKind) -> int | None:
        if kind == "dynamic":
            return self.dynamic_ttl_days
        if kind in ("practice", "discussion"):
            return self.practice_ttl_days
        return DEFAULT_TTL_DAYS[kind]


@dataclass(frozen=True)
class DistillRunSummary:
    """单次离线蒸馏运行的统计与成本回执。"""

    run_id: str
    session_id: str
    start_timestamp: int
    end_timestamp: int
    scanned_messages: int
    candidate_episodes: int
    processed_episodes: int
    created: int
    updated: int
    superseded: int
    skipped: int
    rejected: int
    rejected_reasons: tuple[str, ...]
    input_tokens: int
    output_tokens: int
    processed_batches: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "session_id": self.session_id,
            "start_timestamp": self.start_timestamp,
            "end_timestamp": self.end_timestamp,
            "scanned_messages": self.scanned_messages,
            "candidate_episodes": self.candidate_episodes,
            "processed_episodes": self.processed_episodes,
            "processed_batches": self.processed_batches,
            "created": self.created,
            "updated": self.updated,
            "superseded": self.superseded,
            "skipped": self.skipped,
            "rejected": self.rejected,
            "rejected_reasons": list(self.rejected_reasons),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
        }


@dataclass(frozen=True)
class SearchMemoryResult:
    """面向 Runtime 与 Evidence 投影的长期记忆检索结果。"""

    query: str
    session_ids: tuple[str, ...] | None
    memories: tuple[MemoryEntry, ...]
    memory_available: bool

    def query_snapshot(self) -> dict[str, object]:
        return {
            "query": self.query,
            "session_ids": None if self.session_ids is None else list(self.session_ids),
            "memory_available": self.memory_available,
            "returned_count": len(self.memories),
        }

    def to_dict(self) -> dict[str, object]:
        return {
            "query": self.query,
            "memory_available": self.memory_available,
            "memories": [entry.to_dict() for entry in self.memories],
        }


def beijing_day(timestamp_ms: int) -> str:
    """将毫秒时间戳转换为北京时间 YYYY-MM-DD。"""

    return datetime.fromtimestamp(timestamp_ms / 1000, BEIJING_TZ).date().isoformat()


def beijing_now_iso() -> str:
    """返回当前北京时间 ISO8601 字符串。"""

    return datetime.now(BEIJING_TZ).isoformat(timespec="seconds")
