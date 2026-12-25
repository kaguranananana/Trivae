from __future__ import annotations

import json

_DECODER = json.JSONDecoder()


def _next_non_ws(text: str, index: int) -> int:
    while index < len(text) and text[index] in " \t\r\n":
        index += 1
    return index


def _after_scalar(text: str, index: int) -> str:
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
        index = _next_non_ws(text, index + 1)
        if index == len(text) or text[index] in "}]":
            return True
    elif token == "," and container == "{":
        key = _next_non_ws(text, index + 1)
        return text.startswith('"', key) and _after_scalar(text, key) == ":"
    elif token == "," and container == "[" and quoted_phrase:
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
                        if text[following] == '"':
                            delimiter = _after_scalar(text, following)
                            if delimiter == ":" or (following > end and delimiter in (",", "]", "}")):
                                return None
                        quoted_field = start > index and text[start + 1:end - 1].strip() == ":"
                        parts.append(text[start:end - 1])
                        start = end - 1
                        fragment, end = _DECODER.raw_decode(text, start)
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
