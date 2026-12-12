"""只对对象中的字符串值补转义引号，JSON 语法与转义交给标准库校验。"""

from __future__ import annotations

import json

_DECODER = json.JSONDecoder()


def _next_non_ws(text: str, index: int) -> int:
    while index < len(text) and text[index] in " \t\r\n":
        index += 1
    return index


def _after_scalar(text: str, index: int) -> str:
    """仅当后面是完整的 JSON 标量时，返回紧随其后的非空白字符。"""
    if index >= len(text) or text[index] in "[{":
        return ""
    try:
        _, end = _DECODER.raw_decode(text, index)
    except json.JSONDecodeError:
        return ""
    end = _next_non_ws(text, end)
    return text[end:end + 1]


def _ends_value(text: str, index: int, container: str, *, quoted_phrase: bool) -> bool:
    token = text[index:index + 1]
    if token == ("}" if container == "{" else "]"):
        # 字符串内可能包含示例对象，闭括号后仍有正文时不能提前结束。
        index = _next_non_ws(text, index + 1)
        if index == len(text) or text[index] in "}]":
            return True
    elif token == "," and container == "{":
        key = _next_non_ws(text, index + 1)
        return text.startswith('"', key) and _after_scalar(text, key) == ":"
    elif token == "," and container == "[" and quoted_phrase:
        # 相邻元素内部的成对引号可独立修复，不能把它们算作当前元素的结束引号。
        while text.startswith(",", index):
            item = _next_non_ws(text, index + 1)
            if not text.startswith('"', item):
                break
            _, end = _DECODER.raw_decode(text, item)
            index = _next_non_ws(text, end)
            if text.startswith("]", index):
                return True
            if not text.startswith(",", index):
                paired = True
                while index < len(text) and text[index] not in ",]":
                    _, end = _DECODER.raw_decode(text, end - 1)
                    paired = not paired
                    index = _next_non_ws(text, end)
                return paired
    if index >= len(text) or text[index] != ",":
        return False
    following = _next_non_ws(text, index + 1)
    return following < len(text) and (
        text[following] in '"{[' or _after_scalar(text, following) in (",", "]", "}")
    )


def repair_unescaped_json_quotes(raw: object) -> tuple[str, int] | None:
    """仅当插入反斜杠后能严格解码为对象时，返回修复结果与插入数。"""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text.startswith("{") or not text.endswith("}"):
        return None
    try:
        json.loads(text)
    except json.JSONDecodeError:
        pass
    else:
        return None

    containers: list[str] = []
    parts: list[str] = []
    start = index = 0
    previous = ""
    try:
        while index < len(text):
            token = text[index]
            if token in "[{":
                containers.append(token)
            elif token in "]}":
                if not containers or containers.pop() != ("{" if token == "}" else "["):
                    return None
            elif token == '"':
                if not containers:
                    return None
                container = containers[-1]
                is_key = container == "{" and previous in ("{", ",")
                _, end = _DECODER.raw_decode(text, index)
                if not is_key:
                    quoted_phrase = quoted_field = False
                    while True:
                        following = _next_non_ws(text, end)
                        if following == len(text):
                            return None
                        if not (quoted_field and text[following] == ",") and _ends_value(
                            text, following, container, quoted_phrase=quoted_phrase
                        ):
                            break
                        # 两个独立字段或数组元素间缺少逗号，不能合并为同一字符串。
                        if text[following] == '"':
                            delimiter = _after_scalar(text, following)
                            if delimiter == ":" or (following > end and delimiter in (",", "]", "}")):
                                return None
                        # 示例中的 "key": "value" 不能被拆成新的对象字段。
                        quoted_field = start > index and text[start + 1:end - 1].strip() == ":"
                        parts.append(text[start:end - 1])
                        start = end - 1
                        fragment, end = _DECODER.raw_decode(text, start)
                        # 只将边缘无空白的成对短语视为并列引用候选。
                        quoted_phrase = not quoted_phrase and bool(fragment) and fragment == fragment.strip()
                index = end - 1
            previous = token
            index = _next_non_ws(text, index + 1)
        if not parts:
            return None
        repaired = "\\".join([*parts, text[start:]])
        if not isinstance(json.loads(repaired), dict):
            return None
    except json.JSONDecodeError:
        return None
    return repaired, len(parts)
