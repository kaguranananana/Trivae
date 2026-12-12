import json
import time

from scripts.trace_failures import scan


def test_trace_failures_deduplicate_filter_and_delay_active_runs(tmp_path):
    trace = tmp_path / ("trace-" + "a" * 32 + ".log")
    terminal = "\n[terminal]\nterminal_at: now\nterminal_outcome: completed\n"
    log = ""
    for number, op, key, phase in [
        (1, "tool.call.failed", "private-group/tool-call/1", "failed"),
        (2, "runtime.tool.completed", "run:runtime-tool:private-group/tool-call/1", "failed"),
        (3, "runtime.tool.completed", "run:runtime-tool:private-group/tool-call/2", "failed"),
        (4, "runtime.tool.completed", "run:runtime-tool:private-group/tool-call/3", "completed"),
    ]:
        payload = {"tool_name": "get_message_context", "private": "chat"}
        if phase == "failed":
            payload["tool_error_code" if number > 1 else "error_code"] = "MESSAGE_NOT_FOUND"
        log += (f"\n[event {number}] now\noperation: {op}\nphase: {phase}\noperation_id: {key}\n"
                f"payload:\n{json.dumps(payload)}\nfailure:\n-\n")
    trace.write_text(log)
    assert not scan(tmp_path, 0)["reports"]
    trace.write_text(log + terminal)
    reports = scan(tmp_path, 0)["reports"]
    assert reports == [{"trace": trace.stem, "outcome": "completed", "errors": [
        {"sequence": n, "code": "MESSAGE_NOT_FOUND", "tool": "get_message_context"} for n in (1, 3)
    ]}]
    assert not scan(tmp_path, time.time_ns())["reports"]


def test_stalled_exception_is_reported_before_next_checkpoint(tmp_path, monkeypatch):
    trace = tmp_path / ("trace-" + "b" * 32 + ".log")
    trace.write_text(
        'header\n[event 7] now\noperation: tool.call.failed\nphase: failed\noperation_id: call1\n'
        'payload:\n{"tool_name":"lexical_search","exception_type":"RuntimeError"}\n'
        'failure:\n{"error_code":"EXECUTION_ERROR"}\n'
    )
    written = trace.stat().st_mtime_ns
    monkeypatch.setattr(time, "time_ns", lambda: written + 899 * 10**9)
    active = scan(tmp_path, 0)
    assert active["reports"] == []
    monkeypatch.setattr(time, "time_ns", lambda: written + 1800 * 10**9)
    assert scan(tmp_path, active["since_ns"])["reports"] == [
        {"trace": trace.stem, "outcome": "unfinished",
         "errors": [{"sequence": 7, "tool": "lexical_search", "code": "EXECUTION_ERROR"}]}
    ]


def test_corrupt_file_does_not_hide_other_failures(tmp_path, monkeypatch):
    good = tmp_path / ("trace-" + "c" * 32 + ".log")
    broken = tmp_path / ("trace-" + "d" * 32 + ".log")
    header = "header\n[event 1] now\noperation: tool.call.failed\nphase: failed\noperation_id: x\npayload:\n"
    good.write_text(header + '{"tool_name":"execute_sql","error_code":"SQL_EXECUTION_TIMEOUT"}\n')
    broken.write_text(header + '{"tool_name":"sensitive')
    now = time.time_ns()
    monkeypatch.setattr(time, "time_ns", lambda: now + 1000 * 10**9)
    result = scan(tmp_path, 0)
    assert result["unreadable"] == [broken.stem]
    assert [r["trace"] for r in result["reports"]] == [good.stem]
    assert "sensitive" not in str(result)
