from __future__ import annotations

import json
from dataclasses import fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence, TypeGuard

from trivae.capabilities.contracts import ExecutionScope
from trivae.query.evidence import scope_snapshot

MAX_EVALUATION_TEXT_CHARS = 4_000
MAX_EVALUATION_ITEMS = 200


class EvaluationContractError(ValueError):
    pass


class EvaluationSnapshotError(EvaluationContractError):
    pass


class _JSONMapping(dict[str, Any]):
    def get(self, key: str, default: Any = None) -> Any:
        return super().get(key, default)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _text(value: object, field_name: str, *, max_chars: int | None = MAX_EVALUATION_TEXT_CHARS) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EvaluationContractError(f"{field_name} must be a non-empty string")
    normalized = value.strip()
    if max_chars is not None and len(normalized) > max_chars:
        raise EvaluationContractError(f"{field_name} exceeds {max_chars} characters")
    return normalized


def _optional_text(value: object, field_name: str, *, max_chars: int | None = MAX_EVALUATION_TEXT_CHARS) -> str | None:
    return None if value is None else _text(value, field_name, max_chars=max_chars)


def _texts(values: Sequence[str], field_name: str) -> tuple[str, ...]:
    if isinstance(values, str) or not isinstance(values, (tuple, list)):
        raise EvaluationContractError(f"{field_name} must be an array of strings")
    return tuple(dict.fromkeys(_text(value, field_name) for value in values))


def _json_safe(value: object, field_name: str = "value", depth: int = 0) -> None:
    if depth > 8:
        raise EvaluationContractError(f"{field_name} exceeds JSON nesting bound")
    if value is None or isinstance(value, (str, bool, int, float)):
        if isinstance(value, str) and len(value) > MAX_EVALUATION_TEXT_CHARS:
            raise EvaluationContractError(f"{field_name} exceeds {MAX_EVALUATION_TEXT_CHARS} characters")
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            raise EvaluationContractError(f"{field_name} must contain finite numbers")
        return
    if isinstance(value, Mapping):
        if len(value) > MAX_EVALUATION_ITEMS:
            raise EvaluationContractError(f"{field_name} contains too many object fields")
        for key, nested in value.items():
            if not isinstance(key, str) or not key:
                raise EvaluationContractError(f"{field_name} contains an invalid object key")
            _json_safe(nested, f"{field_name}.{key}", depth + 1)
        return
    if isinstance(value, (tuple, list)):
        if len(value) > MAX_EVALUATION_ITEMS:
            raise EvaluationContractError(f"{field_name} contains too many array items")
        for index, nested in enumerate(value):
            _json_safe(nested, f"{field_name}[{index}]", depth + 1)
        return
    raise EvaluationContractError(f"{field_name} contains unsupported value type {type(value).__name__}")


def _mapping(value: object, field_name: str) -> _JSONMapping:
    if not isinstance(value, Mapping):
        raise EvaluationContractError(f"{field_name} must be an object")
    _json_safe(value, field_name)
    return _JSONMapping(value)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise EvaluationContractError(message)


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_positive_int(value: object, message: str) -> None:
    _require(_is_int(value) and value > 0, message)


def _require_array(value: object, message: str) -> Sequence[Any]:
    if not isinstance(value, (list, tuple)):
        raise EvaluationContractError(message)
    return value


def _set_texts(obj: object, names: Sequence[str], *, prefix: str = "") -> None:
    for name in names:
        object.__setattr__(obj, name, _text(getattr(obj, name), f"{prefix}{name}"))


def _set_optional_texts(obj: object, names: Sequence[str], *, prefix: str = "") -> None:
    for name in names:
        object.__setattr__(obj, name, _optional_text(getattr(obj, name), f"{prefix}{name}"))


def _set_mappings(obj: object, names: Sequence[str], *, prefix: str = "") -> None:
    for name in names:
        object.__setattr__(obj, name, _mapping(getattr(obj, name), f"{prefix}{name}"))


def _pick(
    payload: _JSONMapping,
    keys: Sequence[str],
    defaults: Mapping[str, Any] = {},
    *,
    tuples: Sequence[str] = (),
) -> dict[str, Any]:
    out = {k: payload.get(k, defaults[k]) if k in defaults else payload.get(k) for k in keys}
    for k in tuples:
        raw = out[k]
        out[k] = tuple(raw) if isinstance(raw, list) else raw
    return out


def _read_json_file(path: Path, label: str) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise EvaluationContractError(f"{label} cannot be read: {path}") from exc
    except json.JSONDecodeError as exc:
        raise EvaluationContractError(f"{label} is not valid JSON: {path}") from exc


def _write_json_file(path: Path, payload: Mapping[str, object], *, sort_keys: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=sort_keys, indent=2) + "\n", encoding="utf-8")


def _serialize_value(value: object) -> object:
    if isinstance(value, ExecutionScope):
        return scope_snapshot(value)
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return value.to_dict()
    if isinstance(value, Mapping):
        return {k: _serialize_value(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_serialize_value(item) for item in value]
    return value


def _serialize_dataclass(
    obj: Any, *, renames: Mapping[str, str] = {}, omit_none: Sequence[str] = ()
) -> dict[str, object]:
    return {
        renames.get(item.name, item.name): _serialize_value(val)
        for item in fields(obj)
        for val in (getattr(obj, item.name),)
        if not (val is None and item.name in omit_none)
    }


class _ContractBase:
    def to_dict(self) -> dict[str, object]:
        return _serialize_dataclass(self)


def scope_identity(scope: ExecutionScope) -> str:
    _require(isinstance(scope, ExecutionScope), "scope must be an ExecutionScope")
    return json.dumps(scope_snapshot(scope), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def scope_from_dict(value: object) -> ExecutionScope:
    payload = _mapping(value, "data_access_scope")
    sessions = payload.get("allowed_session_ids")
    _require(sessions is None or isinstance(sessions, (list, tuple)), "data_access_scope.allowed_session_ids must be an array or null")
    return ExecutionScope(
        allowed_session_ids=None if sessions is None else tuple(sessions),
        start_timestamp=payload.get("start_timestamp"),
        end_timestamp=payload.get("end_timestamp"),
        max_results=payload.get("max_results", 20),
    )
