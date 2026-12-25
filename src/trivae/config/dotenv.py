from __future__ import annotations

import ast
import os
import re
import stat
from collections.abc import MutableMapping
from pathlib import Path

_ENV_FILE_NAME = ".env"
_ENV_KEY_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


class DotenvError(ValueError):
    pass


def load_environment_file(
    path: Path | None = None,
    *,
    environ: MutableMapping[str, str] | None = None,
) -> Path | None:
    target = Path.cwd() / _ENV_FILE_NAME if path is None else path
    explicit_path = path is not None
    try:
        target_mode = target.stat().st_mode
    except FileNotFoundError:
        if explicit_path:
            raise DotenvError(f"dotenv file not found: {target}")
        return None
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise DotenvError(f"cannot inspect dotenv file {target}: {detail}") from exc
    if not stat.S_ISREG(target_mode):
        raise DotenvError(f"dotenv path is not a file: {target}")

    try:
        content = target.read_text(encoding="utf-8")
    except UnicodeError as exc:
        raise DotenvError(f"dotenv file is not valid UTF-8: {target}") from exc
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise DotenvError(f"cannot read dotenv file {target}: {detail}") from exc

    assignments = _parse_dotenv(content, path=target)
    values = os.environ if environ is None else environ
    for name, value in assignments.items():
        values.setdefault(name, value)
    return target


def _parse_dotenv(content: str, *, path: Path) -> dict[str, str]:
    assignments: dict[str, str] = {}
    for line_number, raw_line in enumerate(content.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            raise DotenvError(f"invalid dotenv assignment at {path}:{line_number}")

        raw_name, raw_value = line.split("=", maxsplit=1)
        name = raw_name.strip()
        if _ENV_KEY_PATTERN.fullmatch(name) is None:
            raise DotenvError(f"invalid dotenv variable name at {path}:{line_number}")
        assignments[name] = _parse_value(raw_value.strip(), path=path, line_number=line_number)
    return assignments


def _parse_value(raw_value: str, *, path: Path, line_number: int) -> str:
    if not raw_value:
        return ""
    if raw_value[0] not in {"'", '"'}:
        return _strip_unquoted_comment(raw_value).strip()

    quote = raw_value[0]
    closing_index = _find_closing_quote(raw_value, quote)
    if closing_index is None:
        raise DotenvError(f"unterminated dotenv value at {path}:{line_number}")
    suffix = raw_value[closing_index + 1 :].strip()
    if suffix and not suffix.startswith("#"):
        raise DotenvError(f"unexpected text after dotenv value at {path}:{line_number}")

    quoted = raw_value[: closing_index + 1]
    if quote == "'":
        return quoted[1:-1]
    try:
        value = ast.literal_eval(quoted)
    except (SyntaxError, ValueError) as exc:
        raise DotenvError(f"invalid quoted dotenv value at {path}:{line_number}") from exc
    if not isinstance(value, str):
        raise DotenvError(f"invalid quoted dotenv value at {path}:{line_number}")
    return value


def _find_closing_quote(raw_value: str, quote: str) -> int | None:
    escaped = False
    for index, character in enumerate(raw_value[1:], start=1):
        if quote == '"' and escaped:
            escaped = False
            continue
        if quote == '"' and character == "\\":
            escaped = True
            continue
        if character == quote:
            return index
    return None


def _strip_unquoted_comment(raw_value: str) -> str:
    for index, character in enumerate(raw_value):
        if character == "#" and (index == 0 or raw_value[index - 1].isspace()):
            return raw_value[:index]
    return raw_value
