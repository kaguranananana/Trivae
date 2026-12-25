from __future__ import annotations

import re

FTS_TOKENIZER_STRATEGY_ID = "unicode61+cjk-bigram-v2+han-unigram-v1"

_HAN_RUN_PATTERN = re.compile("[\u3400-\u9fff\uf900-\ufaff]+")


def normalize_lexical_index_text(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        characters = match.group(0)
        if len(characters) < 2:
            return f" {characters} "
        bigrams = " ".join(
            f"{characters[index]}{characters[index + 1]}" for index in range(len(characters) - 1)
        )
        return f" {bigrams} "

    if not isinstance(text, str):
        raise TypeError("lexical index text must be a string")
    normalized = _HAN_RUN_PATTERN.sub(_replace, text)
    return re.sub(" {2,}", " ", normalized).strip()


def normalize_lexical_query_term(term: str) -> str:
    return normalize_lexical_index_text(term)


def normalize_lexical_unigram_text(text: str) -> str:
    return " ".join(character for run in _HAN_RUN_PATTERN.findall(text) for character in run)


def is_single_han_term(term: str) -> bool:
    return len(term) == 1 and _HAN_RUN_PATTERN.fullmatch(term) is not None
