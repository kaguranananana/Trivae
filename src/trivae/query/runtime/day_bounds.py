"""Compare visible day-level qualifiers without inferring what a message decides."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from trivae.capabilities.contracts import BEIJING_TIMEZONE
from trivae.query.evidence.tool_records import ToolResultRecord

_DIGITS = "一二三四五六七八九"
_NUMBER = rf"(?:[0-9]{{1,2}}|[一二三]?十[{_DIGITS}]?|[{_DIGITS}])"
_BOUND = re.compile(
    rf"(?<![0-9{_DIGITS}十〇零年])(?:(?P<year>[0-9]{{4}})年)?"
    rf"(?P<month>{_NUMBER})月(?P<day>{_NUMBER})[日号](?P<op>之前|以前|起|开始)?"
)
# A start alone says nothing about whether a finite assignment is still in effect.
_RANGE = re.compile(r"至|截止|为期|持续|有效期|结束|(?:到|[-—–~～])\s*(?:[0-9一二三四五六七八九十]|下|本|明|次|月底|周)")
_MAX_CONDITIONS = 4


def _number(token: str) -> int:
    if token.isdecimal():
        return int(token)
    tens, sep, ones = token.partition("十")
    if not sep:
        return _DIGITS.index(token) + 1
    return (1 if not tens else _DIGITS.index(tens) + 1) * 10 + (_DIGITS.index(ones) + 1 if ones else 0)


@dataclass(frozen=True)
class DayCondition:
    handle: str
    expression: str
    day: date
    assumed_year: bool
    includes_query_day: bool | None

    def describe(self, today: date) -> str:
        assumption = "若指同年，" if self.assumed_year else ""
        if self.includes_query_day is None:
            relation = "早于" if today < self.day else "晚于" if today > self.day else "就是"
            return f"{self.handle} 提到“{self.expression}”，{assumption}提问日{relation}这一天。"
        if self.expression.endswith(("起", "开始")):
            relation = "已到达" if self.includes_query_day else "尚未到达"
            return f"{self.handle} 的“{self.expression}”仅标明起点，{assumption}提问日{relation}该起点。"
        return (
            f"{self.handle} 的“{self.expression}”：{assumption}提问日{today.month}月{today.day}日"
            f"{'在' if self.includes_query_day else '不在'}此时间范围内。"
        )


def day_conditions(records: Sequence[ToolResultRecord], today: date) -> list[DayCondition]:
    """Skip omitted text, forwarded dates, invalid dates and ambiguous year changes."""
    facts: list[DayCondition] = []
    for record in reversed(records):
        for handle, item in record.model_messages():
            message = item.message
            if handle not in record.full_message_handles or message.forward or item.content_truncated:
                continue
            text = message.normalized_content
            if _RANGE.search(text):
                continue
            sent = datetime.fromtimestamp(message.timestamp / 1000, BEIJING_TIMEZONE).date()
            for match in _BOUND.finditer(text):
                operator = match["op"]
                # A lead may state the date in one message and the change in the next.
                if not operator and not (item.is_hit and record.query_scope_snapshot.get("discussion_fallback")):
                    continue
                year = match["year"]
                if not year and (sent.year != today.year or "年" in text):
                    continue
                try:
                    day = date(int(year) if year else today.year, _number(match["month"]), _number(match["day"]))
                except ValueError:
                    continue
                # Beyond half a year the neighbouring year may be equally close or closer.
                if not year and abs((day - sent).days) > 182:
                    continue
                includes = None
                if operator:
                    includes = today < day if operator in {"之前", "以前"} else today >= day
                facts.append(DayCondition(handle, match[0], day, not year, includes))
                if len(facts) == _MAX_CONDITIONS:
                    return facts
    return facts
