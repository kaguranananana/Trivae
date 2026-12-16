"""只读 Canonical 群聊快照读取与纯代码规则切段/去噪（零模型开销）。"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from trivae.data.storage.sqlite_read import ORDER_BY_SQL, PROJECTION_COLUMNS, _row_to_forward_tree
from trivae.digest.contracts import local_time
from trivae.memory.contracts import DistillConfig, EpisodeBatch, MemoryEpisode, MessageCursor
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


def read_session_messages_window(
    database: Path,
    *,
    session_id: str,
    start_timestamp: int,
    end_timestamp: int,
    after_cursor: MessageCursor | None = None,
) -> tuple[str, tuple[MessageProjection, ...], MessageCursor | None, dict[str, MessageCursor]]:
    """严格只读方式读取指定群在水位线或时间窗内的消息，并追踪顶层消息水位游标。"""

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
        if after_cursor is not None:
            wm_ts, wm_seq, wm_id = after_cursor
            rows = connection.execute(
                f"SELECT {PROJECTION_COLUMNS} FROM messages AS m JOIN chat_sessions AS s USING(session_id) "
                f"WHERE m.session_id = ? AND m.timestamp >= ? AND m.timestamp < ? "
                f"AND (m.timestamp > ? OR (m.timestamp = ? AND COALESCE(m.seq, 0) > ?) "
                f"OR (m.timestamp = ? AND COALESCE(m.seq, 0) = ? AND m.internal_message_id > ?)) "
                f"AND m.recalled = 0 AND m.system = 0 "
                f"ORDER BY {ORDER_BY_SQL}",
                (session_id, wm_ts, end_timestamp, wm_ts, wm_ts, wm_seq, wm_ts, wm_seq, wm_id),
            ).fetchall()
        else:
            rows = connection.execute(
                f"SELECT {PROJECTION_COLUMNS} FROM messages AS m JOIN chat_sessions AS s USING(session_id) "
                f"WHERE m.session_id = ? AND m.timestamp >= ? AND m.timestamp < ? "
                f"AND m.recalled = 0 AND m.system = 0 "
                f"ORDER BY {ORDER_BY_SQL}",
                (session_id, start_timestamp, end_timestamp),
            ).fetchall()
        messages: list[MessageProjection] = []
        root_cursors: dict[str, MessageCursor] = {}
        last_root_cursor: MessageCursor | None = None
        for row in rows:
            tree = _row_to_forward_tree(row)
            root_cursor: MessageCursor = (
                tree.root.timestamp,
                tree.root.seq or 0,
                tree.root.internal_message_id,
            )
            if last_root_cursor is None or root_cursor > last_root_cursor:
                last_root_cursor = root_cursor
            for item in (tree.root, *tree.messages):
                root_cursors[item.internal_message_id] = root_cursor
                messages.append(item)
        messages.sort(key=lambda item: (item.timestamp, item.seq or 0, item.internal_message_id))
        return session_name, tuple(messages), last_root_cursor, root_cursors


def read_session_messages(
    database: Path,
    *,
    session_id: str,
    start_timestamp: int,
    end_timestamp: int,
) -> tuple[str, tuple[MessageProjection, ...]]:
    """严格只读方式读取指定群和时间窗内的规范化消息，不修改 Canonical 库。"""

    session_name, messages, _, _ = read_session_messages_window(
        database,
        session_id=session_id,
        start_timestamp=start_timestamp,
        end_timestamp=end_timestamp,
    )
    return session_name, messages


def _episode_id(session_id: str, messages: list[MessageProjection]) -> str:
    seed = f"{session_id}:{messages[0].internal_message_id}:{messages[-1].internal_message_id}:{len(messages)}"
    return "ep_" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]


def _finalize_episode(
    session_id: str,
    session_name: str,
    bucket: list[MessageProjection],
    config: DistillConfig,
    root_cursors: dict[str, MessageCursor] | None = None,
    *,
    enforce_thresholds: bool = True,
    parent_episode_id: str | None = None,
) -> MemoryEpisode | None:
    substantive_messages = 0
    substantive_chars = 0
    senders: set[str] = set()
    reply_links = 0
    url_count = 0
    episode_cursors: set[MessageCursor] = set()
    for msg in bucket:
        cursor = (
            root_cursors.get(msg.internal_message_id)
            if root_cursors is not None
            else (msg.timestamp, msg.seq or 0, msg.internal_message_id)
        )
        if cursor is not None:
            episode_cursors.add(cursor)
        text = _substantive_text(msg.normalized_content)
        if text:
            substantive_messages += 1
            substantive_chars += len(text)
            sender_key = msg.sender_user_id or msg.sender_name or msg.internal_message_id
            senders.add(sender_key)
            url_count += len(_URL_RE.findall(text))
        if msg.reply_to_source_message_id:
            reply_links += 1

    if enforce_thresholds and (
        substantive_messages < config.min_messages
        or len(senders) < config.min_senders
        or substantive_chars < config.min_chars
    ):
        return None

    sorted_cursors = tuple(sorted(episode_cursors))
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
        end_cursor=sorted_cursors[-1] if sorted_cursors else None,
        root_cursors=sorted_cursors,
        parent_episode_id=parent_episode_id,
    )


def segment_episodes(
    session_id: str,
    session_name: str,
    messages: tuple[MessageProjection, ...],
    *,
    config: DistillConfig | None = None,
    root_cursors: dict[str, MessageCursor] | None = None,
) -> tuple[MemoryEpisode, ...]:
    """按静默时间间隔与容量上限切分讨论片段，纯规则过滤灌水并保留时间序。"""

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
                episode = _finalize_episode(session_id, session_name, bucket, cfg, root_cursors)
                if episode is not None:
                    candidates.append(episode)
                bucket = []
                bucket_chars = 0
        bucket.append(msg)
        bucket_chars += msg_len

    if bucket:
        episode = _finalize_episode(session_id, session_name, bucket, cfg, root_cursors)
        if episode is not None:
            candidates.append(episode)

    return tuple(candidates)


def render_episode_section(
    episode: MemoryEpisode,
    *,
    section_index: int,
    start_msg_index: int,
    max_line_text_chars: int = 1200,
) -> tuple[str, dict[str, MessageProjection], int]:
    """单一渲染真源：匿名化单段讨论并生成短编号，供合批精确预算与 Prompt 共同复用。"""

    speaker_map: dict[str, str] = {}
    handles: dict[str, MessageProjection] = {}
    lines = [
        f"=== 讨论段 {section_index}（{local_time(episode.start_timestamp)}–{local_time(episode.end_timestamp)}，{len(episode.messages)} 条）==="
    ]
    msg_index = start_msg_index
    for msg in episode.messages:
        msg_index += 1
        handle = f"m{msg_index}"
        handles[handle] = msg
        sender_key = msg.sender_user_id or msg.sender_name or msg.internal_message_id
        if sender_key not in speaker_map:
            speaker_map[sender_key] = f"群友{len(speaker_map) + 1}"
        header = f"[{handle} {local_time(msg.timestamp)} {speaker_map[sender_key]}"
        if msg.source_message_id:
            header += f" msg={msg.source_message_id}"
        if msg.reply_to_source_message_id:
            header += f" reply={msg.reply_to_source_message_id}"
        text = msg.normalized_content.strip()
        if len(text) > max_line_text_chars:
            text = text[:max_line_text_chars] + "…(截断)"
        lines.append(f"{header}] {text}")
    return "\n".join(lines), handles, msg_index


def format_batch_transcript(
    episodes: tuple[MemoryEpisode, ...],
    *,
    max_batch_chars: int | None = None,
) -> tuple[str, dict[str, MessageProjection]]:
    """按单一真源渲染批次全部讨论段；必要时收紧极端单条正文确保严守 max_batch_chars 上限。"""

    sections: list[str] = []
    handle_to_message: dict[str, MessageProjection] = {}
    msg_index = 0
    for ep_idx, episode in enumerate(episodes, start=1):
        section, handles, msg_index = render_episode_section(
            episode, section_index=ep_idx, start_msg_index=msg_index
        )
        sections.append(section)
        handle_to_message.update(handles)
    rendered = "\n\n".join(sections)
    if max_batch_chars is not None and len(rendered) > max_batch_chars:
        # 极端情况下单条消息自身超过预算，按上限安全截断行尾保证契约成立。
        rendered = rendered[:max_batch_chars]
    return rendered, handle_to_message


def _split_oversized_episode(
    episode: MemoryEpisode,
    *,
    max_batch_chars: int,
    root_cursors: dict[str, MessageCursor] | None = None,
) -> tuple[MemoryEpisode, ...]:
    """单段实际渲染长度超过 max_batch_chars 时按消息边界切分，保留全部消息与游标归属。"""

    full_text, _, _ = render_episode_section(episode, section_index=1, start_msg_index=0)
    if len(full_text) <= max_batch_chars or len(episode.messages) <= 1:
        return (episode,)
    cursor_map = root_cursors
    if cursor_map is None and len(episode.root_cursors) == 1:
        cursor_map = {m.internal_message_id: episode.root_cursors[0] for m in episode.messages}
    cfg = DistillConfig()
    parts: list[MemoryEpisode] = []
    chunk: list[MessageProjection] = []
    for msg in episode.messages:
        candidate = [*chunk, msg]
        probe = _finalize_episode(
            episode.session_id, episode.session_name, candidate, cfg, cursor_map, enforce_thresholds=False
        )
        assert probe is not None
        probe_text, _, _ = render_episode_section(probe, section_index=1, start_msg_index=0)
        if chunk and len(probe_text) > max_batch_chars:
            done = _finalize_episode(
                episode.session_id,
                episode.session_name,
                chunk,
                cfg,
                cursor_map,
                enforce_thresholds=False,
                parent_episode_id=episode.episode_id,
            )
            if done is not None:
                parts.append(done)
            chunk = [msg]
        else:
            chunk = candidate
    if chunk:
        done = _finalize_episode(
            episode.session_id,
            episode.session_name,
            chunk,
            cfg,
            cursor_map,
            enforce_thresholds=False,
            parent_episode_id=episode.episode_id,
        )
        if done is not None:
            parts.append(done)
    return tuple(parts)


def pack_episode_batches(
    episodes: tuple[MemoryEpisode, ...],
    *,
    max_batch_chars: int = 18000,
    max_episodes_per_batch: int = 12,
    root_cursors: dict[str, MessageCursor] | None = None,
) -> tuple[EpisodeBatch, ...]:
    """复用真实渲染函数精确按 max_batch_chars 合批，单段超限时按消息边界拆分，保持时间序。"""

    if not episodes:
        return ()
    if max_batch_chars <= 0:
        raise ValueError("max_batch_chars must be positive")
    if max_episodes_per_batch <= 0:
        raise ValueError("max_episodes_per_batch must be positive")
    session_id = episodes[0].session_id
    session_name = episodes[0].session_name
    for ep in episodes:
        if ep.session_id != session_id:
            raise ValueError(f"cross-session episode in pack_episode_batches: expected {session_id}, got {ep.session_id}")

    normalized: list[MemoryEpisode] = []
    for ep in episodes:
        normalized.extend(_split_oversized_episode(ep, max_batch_chars=max_batch_chars, root_cursors=root_cursors))

    batches: list[EpisodeBatch] = []
    current: list[MemoryEpisode] = []

    def _flush() -> None:
        nonlocal current
        if not current:
            return
        ep_tuple = tuple(current)
        seed = f"{session_id}:{ep_tuple[0].episode_id}:{ep_tuple[-1].episode_id}:{len(ep_tuple)}"
        batch_cursors: set[MessageCursor] = set()
        for ep in ep_tuple:
            batch_cursors.update(ep.root_cursors)
            if not ep.root_cursors and ep.end_cursor is not None:
                batch_cursors.add(ep.end_cursor)
        sorted_cursors = tuple(sorted(batch_cursors))
        batches.append(
            EpisodeBatch(
                batch_id="batch_" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12],
                session_id=session_id,
                session_name=session_name,
                episodes=ep_tuple,
                start_timestamp=min(ep.start_timestamp for ep in ep_tuple),
                end_timestamp=max(ep.end_timestamp for ep in ep_tuple),
                substantive_chars=sum(ep.substantive_chars for ep in ep_tuple),
                score=sum(ep.score for ep in ep_tuple),
                end_cursor=sorted_cursors[-1] if sorted_cursors else None,
                root_cursors=sorted_cursors,
                unit_ids=tuple(dict.fromkeys(ep.unit_id for ep in ep_tuple)),
            )
        )
        current = []

    for ep in normalized:
        candidate = (*current, ep)
        rendered, _ = format_batch_transcript(candidate)
        if current and (len(rendered) > max_batch_chars or len(candidate) > max_episodes_per_batch):
            _flush()
        current.append(ep)
    _flush()
    return tuple(batches)


def cap_episodes(episodes: tuple[MemoryEpisode, ...], *, max_episodes: int) -> tuple[MemoryEpisode, ...]:
    """触发成本保险丝：优先保留高互动、高信息密度讨论，再按时间正序排列便于后续替代旧结论。"""

    if max_episodes <= 0:
        raise ValueError("max_episodes must be positive")
    if len(episodes) <= max_episodes:
        return episodes
    ranked = sorted(episodes, key=lambda ep: ep.score, reverse=True)[:max_episodes]
    ranked.sort(key=lambda ep: (ep.start_timestamp, ep.episode_id))
    return tuple(ranked)
