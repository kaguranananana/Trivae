from collections.abc import Iterable, Mapping


def aggregate_usage(
    responses: Iterable[Mapping[str, int | float] | None],
) -> dict[str, int | float] | None:
    items = list(responses)
    fields = {name for item in items if item is not None for name in item}
    if not fields:
        return None
    result: dict[str, int | float] = {}
    for name in fields:
        values = [item[name] for item in items if item is not None and name in item]
        key = name if len(values) == len(items) else f"known_{name}"
        result[key] = sum(values)
    missing = sum(item is None for item in items)
    if missing:
        result["responses_without_usage"] = missing
    return result
