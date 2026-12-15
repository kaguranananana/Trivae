"""只读 Canonical 群聊快照读取与纯代码规则切段/去噪（零模型开销）。"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from trivae.data.storage.sqlite_read import ORDER_BY_SQL, PROJECTION_COLUMNS, _row_to_forward_tree
from trivae.memory.contracts import DistillConfig, MemoryEpisode
from trivae.retrieval.structured import MessageProjection

_MEDIA_PLACEHOLDER_RE = re.compile(
    r"\[(?:图片|表情|动画表情|语音|视频|文件|转发消息|聊天记录|红包|戳一戳|位置|名片|小程序|音乐|推荐)\]"
)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_PURE_FILLER_RE = re.compile(
    r"^(?:哈+|呵+|嘻+|嘿+|草+|牛+逼?|强+|绝了|离谱|确实|同意|收到|好的?|ok+|6+|1+|\+1|嗯+|哦+|啊+|额+|笑死|破防|难绷|可以|行|谢谢|感谢|早安?|晚安|签到|打卡|[?？!！.。~～…,\s]+)$",
    re.IGNORECASE,
)


def _substantive_text(text: str) -> str:
    """剥离纯媒体占位与首尾空白，判断一条消息是否包含有效文字内容。"""

    cleaned = _MEDIA_PLACEHOLDER_RE.sub("", text).strip()
    if not cleaned or _PURE_FILLER_RE.fullmatch(cleaned):
        return ""
    return cleaned


def read_session_messages(
    database: Path,
    *,
    session_id: str,
    start_timestamp: int,
    end_timestamp: int,
) -> tuple[str, tuple[MessageProjection, ...]]:
    """严格只读方式读取指定群和时间窗内的规范化消息，不修改 Canonical 库。"""

    uri = database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        session_row = connection.execute(
            "SELECT name FROM chat_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if session_row is None:
            raise ValueError(f"session not found in canonical database: {session_id}")
        session_name = str(session_row["name"])
        rows = connection.execute(
            f"SELECT {PROJECTION_COLUMNS} FROM messages AS m JOIN chat_sessions AS s USING(session_id) "
            f"WHERE m.session_id = ? AND m.timestamp >= ? AND m.timestamp < ? "
            f"AND m.recalled = 0 AND m.system = 0 "
            f"ORDER BY {ORDER_BY_SQL}",
            (session_id, start_timestamp, end_timestamp),
        ).fetchall()
        messages: list[MessageProjection] = []
        for row in rows:
            tree = _row_to_forward_tree(row)
            messages.extend((tree.root, *tree.messages))
        messages.sort(key=lambda item: (item.timestamp, item.seq or 0, item.internal_message_id))
        return session_name, tuple(messages)


def _episode_id(session_id: str, messages: list[MessageProjection]) -> str:
    seed = f"{session_id}:{messages[0].internal_message_id}:{messages[-1].internal_message_id}:{len(messages)}"
    return "ep_" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]


def _finalize_episode(
    session_id: str,
    session_name: str,
    bucket: list[MessageProjection],
    config: DistillConfig,
) -> MemoryEpisode | None:
    substantive_messages = 0
    substantive_chars = 0
    senders: set[str] = set()
    reply_links = 0
    url_count = 0
    for msg in bucket:
        text = _substantive_text(msg.normalized_content)
        if text:
            substantive_messages += 1
            substantive_chars += len(text)
            sender_key = msg.sender_user_id or msg.sender_name or msg.internal_message_id
            senders.add(sender_key)
            url_count += len(_URL_RE.findall(text))
        if msg.reply_to_source_message_id:
            reply_links += 1

    if (
        substantive_messages < config.min_messages
        or len(senders) < config.min_senders
        or substantive_chars < config.min_chars
    ):
        return None

    return MemoryEpisode(
        episode_id=_episode_id(session_id, bucket),
        session_id=session_id,
        session_name=session_name,
        start_timestamp=bucket[0].timestamp,
        end_timestamp=bucket[-1].timestamp,
        messages=tuple(bucket),
        unique_senders=len(senders),
        substantive_chars=substantive_chars,
        reply_links=reply_links,
        url_count=url_count,
    )


def segment_episodes(
    session_id: str,
    session_name: str,
    messages: tuple[MessageProjection, ...],
    *,
    config: DistillConfig | None = None,
) -> tuple[MemoryEpisode, ...]:
    """按静默时间间隔与容量上限切分讨论片段，纯规则过滤灌水并按成本上限择优保留。"""

    cfg = config or DistillConfig()
    gap_ms = cfg.gap_minutes * 60 * 1000
    candidates: list[MemoryEpisode] = []
    bucket: list[MessageProjection] = []
    bucket_chars = 0

    for msg in messages:
        if msg.session_id != session_id:
            raise ValueError(f"cross-session message in segment_episodes: expected {session_id}, got {msg.session_id}")
        if msg.system or msg.recalled:
            continue
        cleaned = _substantive_text(msg.normalized_content)
        if not cleaned:
            continue
        msg_len = len(cleaned)
        if bucket:
            time_gap = msg.timestamp - bucket[-1].timestamp
            if (
                time_gap > gap_ms
                or len(bucket) >= cfg.max_episode_messages
                or bucket_chars + msg_len > cfg.max_episode_chars
            ):
                episode = _finalize_episode(session_id, session_name, bucket, cfg)
                if episode is not None:
                    candidates.append(episode)
                bucket = []
                bucket_chars = 0
        bucket.append(msg)
        bucket_chars += msg_len

    if bucket:
        episode = _finalize_episode(session_id, session_name, bucket, cfg)
        if episode is not None:
            candidates.append(episode)

    return tuple(candidates)


def cap_episodes(episodes: tuple[MemoryEpisode, ...], *, max_episodes: int) -> tuple[MemoryEpisode, ...]:
    """触发成本保险丝：优先保留高互动、高信息密度讨论，再按时间正序排列便于后续替代旧结论。"""

    if max_episodes <= 0:
        raise ValueError("max_episodes must be positive")
    if len(episodes) <= max_episodes:
        return episodes
    ranked = sorted(episodes, key=lambda ep: ep.score, reverse=True)[:max_episodes]
    ranked.sort(key=lambda ep: (ep.start_timestamp, ep.episode_id))
    return tuple(ranked)
