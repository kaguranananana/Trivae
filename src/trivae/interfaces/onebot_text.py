from __future__ import annotations

import re
from typing import Any

from trivae.query.evidence.inline_citations import strip_injected_inline_citations
from trivae.query.evidence.types import _URL_PATTERN

MAX_FORWARD_CHARS = 12000
MAX_FORWARD_NODE_CHARS = 900
MAX_FORWARD_ANSWER_NODES = 20
MAX_SHORT_GROUP_TEXT_CHARS = 120
DEFAULT_BOT_NICKNAME = "Trivae"
TRUNCATED_SUFFIX = "\n\n（内容较长已截断）"

_HEADING_LINE_RE = re.compile(r"^\s*#{1,6}\s+(.+?)\s*#*\s*$")
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_HR_LINE_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_BLOCKQUOTE_RE = re.compile(r"^\s*(?:>\s?)+")
_BULLET_LINE_RE = re.compile(r"^(\s*)[-*+]\s+")
_MD_BOLD_STAR_RE = re.compile(r"\*\*([^\n*](?:[^\n]*?[^\n*])?)\*\*")
_MD_BOLD_UNDER_RE = re.compile(r"(?<!\w)__([^\n_](?:[^\n]*?[^\n_])?)__(?!\w)")
_MD_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*(?!\s)([^\n*]+?)(?<!\s)\*(?!\*)")
_MD_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_ADJACENT_CORNER_QUOTE_RE = re.compile(r"」\s*「")
_ADJACENT_DOUBLE_CORNER_QUOTE_RE = re.compile(r"』\s*『")


def _replace_markdown_links(line: str) -> str:
    if "](" not in line:
        return line
    out: list[str] = []
    pos = 0
    length = len(line)
    while pos < length:
        bracket_start = line.find("[", pos)
        if bracket_start == -1:
            out.append(line[pos:])
            break
        bracket_end = line.find("](", bracket_start + 1)
        if bracket_end == -1:
            out.append(line[pos:])
            break
        label = line[bracket_start + 1 : bracket_end]
        if "\n" in label or "[" in label or "]" in label:
            out.append(line[pos : bracket_start + 1])
            pos = bracket_start + 1
            continue
        url_start = bracket_end + 2
        if not line[url_start:].startswith(("http://", "https://")):
            out.append(line[pos : bracket_end + 2])
            pos = bracket_end + 2
            continue
        depth = 1
        cursor = url_start
        while cursor < length and depth > 0:
            ch = line[cursor]
            if ch.isspace():
                break
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            cursor += 1
        if depth != 0 or cursor == url_start:
            out.append(line[pos : bracket_end + 2])
            pos = bracket_end + 2
            continue
        url = line[url_start:cursor]
        out.append(line[pos:bracket_start])
        clean_label = label.strip()
        out.append(url if not clean_label or clean_label == url else f"{clean_label}（{url}）")
        pos = cursor + 1
    return "".join(out)


def _trim_url_trailing_delimiters(raw: str) -> tuple[str, str]:
    url = raw.rstrip("*`」』")
    while url.endswith(")") and url.count(")") > url.count("("):
        url = url[:-1]
    return url, raw[len(url) :]


def _clean_qq_inline_text(line: str) -> str:
    stashed: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        token = f"\x00STASH{len(stashed)}\x00"
        stashed.append(match.group(1))
        return token

    def _stash_url(match: re.Match[str]) -> str:
        url, trailing = _trim_url_trailing_delimiters(match.group(0))
        token = f"\x00STASH{len(stashed)}\x00"
        stashed.append(url)
        return token + trailing

    text = _MD_INLINE_CODE_RE.sub(_stash_code, line)
    text = _replace_markdown_links(text)
    text = _URL_PATTERN.sub(_stash_url, text)
    text = _MD_BOLD_STAR_RE.sub(r"\1", text)
    text = _MD_BOLD_UNDER_RE.sub(r"\1", text)
    text = _MD_ITALIC_STAR_RE.sub(r"\1", text)
    text = _ADJACENT_CORNER_QUOTE_RE.sub("、", text)
    text = _ADJACENT_DOUBLE_CORNER_QUOTE_RE.sub("、", text)
    text = text.replace("「", "“").replace("」", "”").replace("『", "“").replace("』", "”")
    for idx, original in enumerate(stashed):
        text = text.replace(f"\x00STASH{idx}\x00", original)
    return text


def _update_fence_state(raw_line: str, active_fence: tuple[str, int] | None) -> tuple[bool, tuple[str, int] | None]:
    stripped = raw_line.strip()
    if active_fence is not None:
        fence_char, fence_len = active_fence
        if len(stripped) >= fence_len and set(stripped) == {fence_char}:
            return True, None
        return False, active_fence
    match = _FENCE_OPEN_RE.match(raw_line)
    if match is None:
        return False, None
    marker, info = match.group(1), match.group(2)
    if marker[0] == "`" and "`" in info:
        return False, None
    return True, (marker[0], len(marker))


def format_qq_plain_text(text: str) -> str:
    cleaned = strip_injected_inline_citations(text).replace("\r\n", "\n")
    out_lines: list[str] = []
    active_fence: tuple[str, int] | None = None
    for raw_line in cleaned.split("\n"):
        is_fence, active_fence = _update_fence_state(raw_line, active_fence)
        if is_fence:
            continue
        if active_fence is not None:
            out_lines.append(raw_line)
            continue
        if _HR_LINE_RE.match(raw_line):
            continue
        heading_match = _HEADING_LINE_RE.match(raw_line)
        if heading_match is not None:
            title = _clean_qq_inline_text(heading_match.group(1)).strip()
            if title:
                out_lines.append(f"【{title}】")
            continue
        line = _BLOCKQUOTE_RE.sub("", raw_line)
        line = _BULLET_LINE_RE.sub(r"\1• ", line)
        out_lines.append(_clean_qq_inline_text(line).rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out_lines)).strip()


def _split_markdown_sections(text: str) -> list[str]:
    sections: list[str] = []
    current: list[str] = []
    active_fence: tuple[str, int] | None = None
    for raw_line in text.split("\n"):
        is_fence, active_fence = _update_fence_state(raw_line, active_fence)
        if is_fence:
            current.append(raw_line)
            continue
        if active_fence is None and _HEADING_LINE_RE.match(raw_line) and any(line.strip() for line in current):
            sections.append("\n".join(current).strip())
            current = [raw_line]
            continue
        current.append(raw_line)
    tail = "\n".join(current).strip()
    if tail:
        sections.append(tail)
    return sections


def _pack_units(units: list[str], *, separator: str, limit: int) -> list[str]:
    chunks: list[str] = []
    current = ""
    for unit in units:
        if len(unit) > limit:
            if current:
                chunks.append(current)
                current = ""
            if separator == "\n\n" and "\n" in unit:
                chunks.extend(_pack_units(unit.split("\n"), separator="\n", limit=limit))
            else:
                chunks.extend(unit[i : i + limit] for i in range(0, len(unit), limit))
            continue
        candidate = f"{current}{separator}{unit}" if current else unit
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = unit
    if current:
        chunks.append(current)
    return chunks


def split_forward_answer_chunks(
    answer: str,
    *,
    max_node_chars: int = MAX_FORWARD_NODE_CHARS,
    max_nodes: int = MAX_FORWARD_ANSWER_NODES,
) -> list[str]:
    cleaned = strip_injected_inline_citations(answer).replace("\r\n", "\n").strip()
    if not cleaned:
        return ["这次没有查到足够信息，可以补充一下关键词或时间范围再问我。"]
    if len(cleaned) > MAX_FORWARD_CHARS:
        cutoff = max(1, MAX_FORWARD_CHARS - len(TRUNCATED_SUFFIX))
        cleaned = cleaned[:cutoff].rstrip() + TRUNCATED_SUFFIX

    sections = [formatted for part in _split_markdown_sections(cleaned) if (formatted := format_qq_plain_text(part))]
    if not sections:
        return ["这次没有查到足够信息，可以补充一下关键词或时间范围再问我。"]
    chunks: list[str] = []
    for section in sections:
        if len(section) <= max_node_chars:
            chunks.append(section)
        else:
            paragraphs = [p.strip() for p in re.split(r"\n{2,}", section) if p.strip()]
            chunks.extend(_pack_units(paragraphs, separator="\n\n", limit=max_node_chars))

    if len(chunks) <= max_nodes:
        return chunks
    kept = chunks[: max_nodes - 1]
    overflow_tail = chunks[max_nodes - 1]
    cutoff = max(1, max_node_chars - len(TRUNCATED_SUFFIX))
    tail_text = overflow_tail[:cutoff].rstrip()
    if not tail_text.endswith(TRUNCATED_SUFFIX.strip()):
        tail_text += TRUNCATED_SUFFIX
    kept.append(tail_text)
    return kept


def is_short_plain_reply(formatted_text: str) -> bool:
    return bool(formatted_text) and "\n" not in formatted_text and len(formatted_text) <= MAX_SHORT_GROUP_TEXT_CHARS


def build_forward_nodes(
    *,
    answer: str,
    bot_user_id: str,
    bot_nickname: str = DEFAULT_BOT_NICKNAME,
) -> list[dict[str, Any]]:
    return [
        {
            "type": "node",
            "data": {
                "user_id": bot_user_id,
                "nickname": bot_nickname,
                "content": [{"type": "text", "data": {"text": chunk}}],
            },
        }
        for chunk in split_forward_answer_chunks(answer)
    ]
