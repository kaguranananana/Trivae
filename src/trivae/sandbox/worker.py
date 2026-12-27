from __future__ import annotations

SANDBOX_WORKER_SOURCE = r'''
import collections
import contextlib
import datetime
import io
import json
import math
import os
import re
import sqlite3
import statistics
import sys
import traceback
import urllib.parse

_PRELOADED = (collections, datetime, json, math, re, sqlite3, statistics, urllib.parse)


class _HeadBoundedWriter:
    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._chunks: list[bytes] = []
        self._size = 0
        self.truncated = False

    def write(self, data: str) -> int:
        if not data:
            return 0
        encoded = data.encode("utf-8", errors="replace")
        if self._size < self._max_bytes:
            remaining = self._max_bytes - self._size
            if len(encoded) <= remaining:
                self._chunks.append(encoded)
                self._size += len(encoded)
            else:
                self._chunks.append(encoded[:remaining])
                self._size += remaining
                self.truncated = True
        else:
            self.truncated = True
        return len(data)

    def flush(self) -> None:
        return None

    def getvalue_bytes(self) -> bytes:
        return b"".join(self._chunks)


class _TailBoundedWriter:
    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._buf = bytearray()
        self.truncated = False

    def write(self, data: str) -> int:
        if not data:
            return 0
        encoded = data.encode("utf-8", errors="replace")
        self._buf.extend(encoded)
        if len(self._buf) > self._max_bytes:
            del self._buf[: len(self._buf) - self._max_bytes]
            self.truncated = True
        return len(data)

    def flush(self) -> None:
        return None

    def getvalue_bytes(self) -> bytes:
        return bytes(self._buf)


def _close_stale_sqlite_connections(namespace: dict[str, object]) -> None:
    seen: set[int] = set()
    for val in list(namespace.values()):
        conn = val if isinstance(val, sqlite3.Connection) else (
            val.connection if isinstance(val, sqlite3.Cursor) else None
        )
        if conn is None or id(conn) in seen:
            continue
        seen.add(id(conn))
        try:
            conn.close()
        except sqlite3.Error:
            continue


def _run_worker() -> None:
    proto_in_fd = os.dup(0)
    proto_out_fd = os.dup(1)
    devnull_r = os.open(os.devnull, os.O_RDONLY)
    devnull_w = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull_r, 0)
    os.dup2(devnull_w, 1)
    os.close(devnull_r)

    proto_in = os.fdopen(proto_in_fd, "r", encoding="utf-8", errors="replace")
    proto_out = os.fdopen(proto_out_fd, "w", encoding="utf-8")
    sys.stdin = io.StringIO("")
    namespace: dict[str, object] = {"__name__": "__main__"}

    proto_out.write('{"ready":true}\n')
    proto_out.flush()
    os.dup2(devnull_w, 2)
    os.close(devnull_w)

    for raw_line in proto_in:
        line = raw_line.strip()
        if not line:
            continue
        req = json.loads(line)
        if req.get("cmd") == "shutdown":
            break
        code = str(req.get("code", ""))
        db_path = str(req.get("db_path", "/data/messages.sqlite3"))
        max_stdout = int(req.get("max_stdout_bytes", 131072))
        max_stderr = int(req.get("max_stderr_bytes", 16384))
        if req.get("slice_changed"):
            _close_stale_sqlite_connections(namespace)
        os.environ["TRIVAE_DB_PATH"] = db_path

        out_buf = _HeadBoundedWriter(max_stdout)
        err_buf = _TailBoundedWriter(max_stderr)
        exit_code = 0
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            try:
                compiled = compile(code, "/sandbox/script.py", "exec")
                exec(compiled, namespace)
            except SystemExit as exc:
                raw_code = exc.code
                if raw_code is None:
                    exit_code = 0
                elif isinstance(raw_code, int):
                    exit_code = raw_code
                else:
                    exit_code = 1
                    err_buf.write(f"{raw_code}\n")
            except BaseException:
                exit_code = 1
                traceback.print_exc(file=err_buf)

        response = {
            "exit_code": exit_code,
            "stdout": out_buf.getvalue_bytes().decode("utf-8", errors="replace"),
            "stderr": err_buf.getvalue_bytes().decode("utf-8", errors="replace"),
            "stdout_truncated": out_buf.truncated,
            "stderr_truncated": err_buf.truncated,
        }
        proto_out.write(json.dumps(response, ensure_ascii=False) + "\n")
        proto_out.flush()


if __name__ == "__main__":
    _run_worker()
'''
