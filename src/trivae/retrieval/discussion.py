from __future__ import annotations

import re
from dataclasses import dataclass

_VERSION = re.compile(r"(?<![\d.])[vV]?(\d{1,3}(?:\.\d{1,3}){1,2})(?![\d.]|[%％])", re.ASCII)
_LEFT = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9_]+)[ \t-]*$")
_RIGHT = re.compile(r"[ \t-]*([A-Za-z][A-Za-z0-9_]+)")
_URL = re.compile(r"https?://\S+", re.I)


@dataclass(frozen=True)
class DiscussionSearch:
    extra_keywords: tuple[str, ...]
    compact_neighbors: bool
    # A request-local hint only. Don't copy question text into query snapshots.
    subject: str | None = None

    def __post_init__(self) -> None:
        if len(self.extra_keywords) > 3 or any(not word.strip() or len(word) > 64 for word in self.extra_keywords):
            raise ValueError("discussion search accepts at most three short literal alternatives")

    def to_dict(self) -> dict[str, object]:
        return {"extra_keywords": self.extra_keywords, "compact_neighbors": self.compact_neighbors}


def discussion_subject(question: str) -> str | None:
    """Only a single quoted name or standalone identifier can anchor a partial lookup."""
    text = _URL.sub(" ", question)
    quotes = re.compile(r'“([^”]+)”|「([^」]+)」|"([^"]+)"')
    names = {"".join(parts).strip().casefold() for parts in quotes.findall(text)}
    unquoted = quotes.sub(" ", text)
    names.update(m.casefold() for m in re.findall(r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9_.-]*", unquoted))
    if len(names) != 1:
        return None
    name = names.pop()
    return name if 2 <= len(name) <= 64 else None


def _joined(text: str) -> str:
    return re.sub(r"[ \t-]+", "", text).casefold()


def _product_name(before: str, keyword: str, numbers: tuple[str, str]) -> str:
    prefix = before.rstrip(" -")
    for number in (*reversed(numbers), ""):
        name = keyword.strip().casefold().removesuffix(number.casefold()).rstrip(" -")
        if not name or not prefix.casefold().endswith(name):
            continue
        previous = prefix[:-len(name)]
        if name.isascii() and previous and previous[-1].isascii() and previous[-1].isalnum():
            continue
        return prefix[-len(name):]
    return match[1] if (match := _LEFT.search(before)) else ""


def _separate_phrases(question: str, keyword: str) -> tuple[str, ...]:
    """Recover an explicitly quoted topic and a literal from a separate question."""
    terms = keyword.split()
    if len(terms) < 2:
        return ()
    clauses = re.split(r"[。？！?!；;]", question)
    if len(clauses) < 2:
        return ()
    for anchor, others in ((terms[0], terms[1:]), (terms[-1], terms[:-1])):
        rest = " ".join(others)
        if not (2 <= len(anchor) <= 64 and 2 <= len(rest) <= 64 and any(c.isalpha() for c in rest)):
            continue
        names = (f"“{anchor}”", f"「{anchor}」", f'"{anchor}"')
        phrase = _joined(rest)
        named = [c for c in clauses if any(name in c for name in names)]
        if not named or any(phrase in _joined(c) for c in named):
            continue
        if any(phrase in _joined(c) for c in clauses):
            return rest, anchor
    return ()


def discussion_keywords(question: str, keyword: str, *, allow_split: bool = True) -> tuple[str, ...]:
    question = _URL.sub(" ", question)
    key = _joined(keyword)
    if not key:
        return ()
    if allow_split and (phrases := _separate_phrases(question, keyword)):
        return phrases
    extra: dict[str, str] = {}
    for version in _VERSION.finditer(question):
        before, after = question[:version.start()], question[version.end():]
        right = match[1] if (match := _RIGHT.match(after)) else ""
        numbers = (version[1], version[0])
        left = _product_name(before, keyword, numbers)

        anchors = {_joined(left), _joined(right)}
        anchors.update(
            _joined(prefix + number + suffix)
            for prefix in ("", left) for number in numbers for suffix in ("", right)
        )
        if key not in anchors:
            continue
        for term in (*numbers, left, right):
            if not term or _joined(term) == key or len(term) > 64:
                continue
            if term not in numbers and term.islower() and term not in key and question.isascii():
                if not (after.startswith(term) or before.endswith(term)):
                    continue
            extra.setdefault(term.casefold(), term)
            if len(extra) == 3:
                return tuple(extra.values())
    return tuple(extra.values())
