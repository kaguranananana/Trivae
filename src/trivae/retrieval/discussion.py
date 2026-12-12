"""将提问里明确相邻的名称和版本作为独立的字面搜索入口。"""

from __future__ import annotations

import re
from dataclasses import dataclass

# 只分解有名称作锚点的版本表达式。小数、时刻、日期、网址不单独触发补搜。
_VERSION = re.compile(r"(?<![\d.])[vV]?(\d{1,3}(?:\.\d{1,3}){1,2})(?![\d.]|[%％])", re.ASCII)
_LEFT = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9_]+)[ \t-]*$")
_RIGHT = re.compile(r"[ \t-]*([A-Za-z][A-Za-z0-9_]+)")
_URL = re.compile(r"https?://\S+", re.I)


@dataclass(frozen=True)
class DiscussionSearch:
    extra_keywords: tuple[str, ...]
    compact_neighbors: bool

    def __post_init__(self) -> None:
        if len(self.extra_keywords) > 3 or any(not word.strip() or len(word) > 64 for word in self.extra_keywords):
            raise ValueError("discussion search accepts at most three short literal alternatives")

    def to_dict(self) -> dict[str, object]:
        return {"extra_keywords": self.extra_keywords, "compact_neighbors": self.compact_neighbors}


def _joined(text: str) -> str:
    return re.sub(r"[ \t-]+", "", text).casefold()


def _product_name(before: str, keyword: str, numbers: tuple[str, str]) -> str:
    """中文、多词或带标点的名称只采用模型明确指定且紧邻版本的原文。"""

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


def discussion_keywords(question: str, keyword: str) -> tuple[str, ...]:
    """只补搜指向同一名称或版本的词，保留模型另加的限定条件。"""

    question = _URL.sub(" ", question)
    key = _joined(keyword)
    if not key:
        return ()
    extra: dict[str, str] = {}
    for version in _VERSION.finditer(question):
        before, after = question[:version.start()], question[version.end():]
        right = match[1] if (match := _RIGHT.match(after)) else ""
        numbers = (version[1], version[0])
        left = _product_name(before, keyword, numbers)

        # 只忽略名称与版本间的空格、短横线和大小写，不能丢掉额外的 AND 搜索词。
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
            # 避免把英文问句中的相邻普通单词作为额外的产品名。
            if term not in numbers and term.islower() and term not in key and question.isascii():
                if not (after.startswith(term) or before.endswith(term)):
                    continue
            extra.setdefault(term.casefold(), term)
            if len(extra) == 3:
                return tuple(extra.values())
    return tuple(extra.values())
