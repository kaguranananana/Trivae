"""Read only finished (or stalled) text traces. Never export prompts, arguments or user IDs."""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path


def failures(log: str) -> list[dict[str, object]]:
    calls: dict[str, dict[str, object]] = {}
    for event in log.split("\n[event ")[1:]:
        header, _, body = event.partition("\npayload:\n")
        fields = dict(line.split(": ", 1) for line in header.splitlines()[1:] if ": " in line)
        op = fields.get("operation")
        if op != "tool.call.failed" and not (op == "runtime.tool.completed" and fields["phase"] == "failed"):
            continue
        payload, _ = json.JSONDecoder().raw_decode(body)
        key = fields["operation_id"].split(":runtime-tool:")[-1]
        code = payload.get("tool_error_code") or payload.get("error_code")
        if not code and "\nfailure:\n{" in body:
            failure, _ = json.JSONDecoder().raw_decode(body.split("\nfailure:\n", 1)[1])
            code = failure["error_code"]
        tool = payload["tool_name"]
        if not re.fullmatch(r"[a-z_]{1,64}", tool) or not re.fullmatch(r"[A-Z0-9_]{1,96}", code):
            raise ValueError("Unexpected tool name or error code")
        calls.setdefault(key, {"sequence": int(header.split("]")[0]), "tool": tool, "code": code})
    return list(calls.values())


def scan(directory: Path, since_ns: int) -> dict[str, object]:
    if not directory.is_dir():
        raise FileNotFoundError(directory)
    now = time.time_ns()
    reports = []
    unreadable = []
    next_since = now - 900 * 10**9
    # Overlap the stall window so a process killed before the terminal append is still observed.
    for path in directory.glob("trace-*.log"):
        if not re.fullmatch(r"trace-[a-f0-9]{32}", path.stem) or path.is_symlink():
            continue
        modified = since_ns
        try:
            modified = path.stat().st_mtime_ns
            if modified < since_ns or modified > now:
                continue
            log = path.read_text(encoding="utf-8")
            terminal = re.search(r"\n\[terminal\]\nterminal_at: [^\n]+\nterminal_outcome: ([a-z_]+)\n$", log)
            if terminal is None and now - modified < 900 * 10**9:
                continue
            if errors := failures(log):
                reports.append({"trace": path.stem, "outcome": terminal[1] if terminal else "unfinished", "errors": errors})
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            unreadable.append(path.stem)
            next_since = min(next_since, modified)
    return {"since_ns": next_since, "reports": reports, "unreadable": unreadable}


if __name__ == "__main__":
    print(json.dumps(scan(Path(sys.argv[1]), int(sys.argv[2]))))
