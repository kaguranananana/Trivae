"""Fetch sanitized failures via SSH. Acknowledge only after triage, preserving interrupted runs."""
import argparse
import json
import os
import subprocess
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("target")
    parser.add_argument("--ack", action="store_true")
    args = parser.parse_args()
    directory = Path.home() / ".config/trivae/cloud"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    cursor = directory / "cursor.json"
    pending = directory / "pending.json"
    if args.ack:
        pending.replace(cursor)
        return
    previous = json.loads(cursor.read_text()) if cursor.exists() else {"since_ns": 0, "seen": []}
    result = subprocess.run(
        ["/usr/bin/ssh", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=10",
         args.target, "python3", "-", "/opt/trivae/data/traces", str(int(previous["since_ns"]))],
        input=Path(__file__).resolve().parents[1].joinpath("trace_failures.py").read_bytes(),
        capture_output=True, timeout=90, check=True,
    )
    batch = json.loads(result.stdout)
    seen = set(previous["seen"])
    if batch["unreadable"]:
        print(json.dumps({"unreadable": batch["unreadable"]}))
    for report in batch["reports"]:
        fresh = []
        for error in report["errors"]:
            identity = report["trace"] + "/" + str(error["sequence"])
            if identity not in seen:
                fresh.append(error)
                seen.add(identity)
        if fresh:
            print(json.dumps({**report, "errors": fresh}))
    checkpoint = {"since_ns": batch["since_ns"], "seen": sorted(seen)}
    temp = pending.with_suffix(".tmp")
    temp.write_text(json.dumps(checkpoint))
    temp.replace(pending)
    if len(seen) == len(previous["seen"]):
        pending.replace(cursor)
        print("No new failures")


if __name__ == "__main__":
    os.umask(0o077)
    main()
