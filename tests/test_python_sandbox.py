from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from trivae.bootstrap.application import create_application
from trivae.capabilities.contracts import CapabilityContractError, ExecutionScope, GetMessageContextInput, ToolEnvelope
from trivae.capabilities.python_sandbox import (
    PythonAnalysisCapability,
    PythonAnalysisInput,
    PythonAnalysisTool,
    register_sandbox_tool,
    with_sandbox_capability,
)
from trivae.capabilities.registry import CapabilityRegistry
from trivae.data.storage.sqlite import SQLiteCanonicalStore
from trivae.data.storage.sqlite_forward import FORWARDED_SCHEMA_SQL
from trivae.data.storage.sqlite_read import SQLiteCanonicalReadRepository
from trivae.interfaces.onebot_group_reply import _GROUP_FULL_CAPABILITIES
from trivae.observability import SQLiteTraceStore
from trivae.observability.collector import TraceCollector
from trivae.observability.text import format_trace_text
from trivae.query.contracts import DEFAULT_AVAILABLE_CAPABILITIES, QueryRequest
from trivae.query.evidence.finalization import finalize_answer
from trivae.query.evidence.models import StructuredSource
from trivae.query.evidence.projection import project_tool_result_for_model
from trivae.query.evidence.tool_records import build_tool_result_record
from trivae.query.evidence.types import AnswerFinalizationError
from trivae.query.evidence.zero_result import classify_empty_result
from trivae.query.runtime.prompt import SYSTEM_PROMPT, build_system_prompt
from trivae.query.runtime.sandbox_tools import PythonAnalysisSDKToolAdapter
from trivae.retrieval.structured import ScopeFilters
from trivae.sandbox.contracts import SandboxConfig, SandboxError
from trivae.sandbox.runner import DockerSandboxRunner, _decode_bounded
from trivae.sandbox.session import RunSandboxSession
from trivae.sandbox.slice_cache import SandboxSliceCache
from trivae.sandbox.slice_export import export_scoped_sqlite_slice
from trivae.web_search.client import WebSearchHit, WebSearchResult

_STUB_DOCKER_SCRIPT = f"""#!{sys.executable}
import os
import subprocess
import sys
from pathlib import Path

args = sys.argv[1:]
log_path = os.environ.get("STUB_DOCKER_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(repr(args) + "\\n")

if args and args[0] == "rm":
    sys.exit(0)

if not args or args[0] != "run":
    sys.stderr.write("docker: unsupported command\\n")
    sys.exit(125)

if os.environ.get("STUB_DOCKER_FAIL_DAEMON") == "1":
    sys.stderr.write("docker: Cannot connect to the Docker daemon.\\n")
    sys.exit(125)

slice_host = None
script_host = None
data_dir_host = None
worker_host = None
i = 1
while i < len(args):
    if args[i] == "-v" and i + 1 < len(args):
        spec = args[i + 1]
        host, container, *_ = spec.split(":")
        if container == "/data/messages.sqlite3":
            slice_host = host
        elif container == "/sandbox/script.py":
            script_host = host
        elif container == "/data":
            data_dir_host = host
        elif container == "/sandbox/worker.py":
            worker_host = host
        i += 2
        continue
    i += 1

if data_dir_host and worker_host:
    worker_src = Path(worker_host).read_text(encoding="utf-8")
    host_db = str(Path(data_dir_host) / "messages.sqlite3")
    patched = worker_src.replace(
        'code = str(req.get("code", ""))',
        'code = str(req.get("code", "")).replace("/data/messages.sqlite3", ' + repr(host_db) + ')',
    ).replace(
        'db_path = str(req.get("db_path", "/data/messages.sqlite3"))',
        'db_path = ' + repr(host_db),
    )
    os.execv(sys.executable, [sys.executable, "-I", "-u", "-c", patched])

assert slice_host and script_host, f"missing mounts in {{args!r}}"
env = dict(os.environ)
env["TRIVAE_DB_PATH"] = slice_host
code = Path(script_host).read_text(encoding="utf-8").replace("/data/messages.sqlite3", slice_host)
completed = subprocess.run([sys.executable, "-I", "-c", code], env=env)
sys.exit(completed.returncode)
"""


def _seed_canonical_db(db_path: Path) -> None:
    with SQLiteCanonicalStore(db_path):
        pass
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO sources(source_id, adapter, format_version, file_name, platform, external_chat_id, chat_name, created_at) "
            "VALUES ('src:1', 'test', '1', 'test.json', 'qq', '100', 'AI技术群', '2026-12-24T00:00:00Z')"
        )
        conn.executemany(
            "INSERT INTO chat_sessions(session_id, platform, external_chat_id, name, chat_type) VALUES (?, 'qq', ?, ?, 'group')",
            [
                ("qq:100", "100", "AI技术群"),
                ("qq:200", "200", "私密群"),
            ],
        )
        conn.executemany(
            "INSERT INTO users(user_id, platform, platform_user_id, platform_uin, display_name) VALUES (?, 'qq', ?, ?, ?)",
            [
                ("qq:user:1", "u1", "10001", "Alice"),
                ("qq:user:2", "u2", "10002", "Bob"),
                ("qq:user:9", "u9", "10009", "Eve"),
            ],
        )
        rows = [
            (
                "qq:100:m1", "qq:100", "qq", "s1", 1, 1_766_500_000_000, "text",
                "刚试了 https://github.com/foo/bar?tab=readme 挺好用",
                "qq:user:1", "u1", "10001", "Alice", None, 0, 0, "src:1", 1,
            ),
            (
                "qq:100:m2", "qq:100", "qq", "s2", 2, 1_766_500_060_000, "text",
                "我也提了 PR https://github.com/foo/bar/issues/42 还有 https://github.com/baz/qux",
                "qq:user:2", "u2", "10002", "Bob", "s1", 0, 0, "src:1", 2,
            ),
            (
                "qq:100:m3", "qq:100", "qq", "s3", 3, 1_766_500_120_000, "text",
                "未来边界消息 https://github.com/future/secret",
                "qq:user:1", "u1", "10001", "Alice", None, 0, 0, "src:1", 3,
            ),
            (
                "qq:200:secret", "qq:200", "qq", "s9", 1, 1_766_500_030_000, "text",
                "其他群机密 https://github.com/private/leak",
                "qq:user:9", "u9", "10009", "Eve", None, 0, 0, "src:1", 4,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO messages(
                internal_message_id, session_id, platform, source_message_id, seq, timestamp,
                message_type, content_text, sender_user_id, sender_platform_id, sender_uin,
                sender_name, reply_to_source_message_id, recalled, system,
                canonical_source_id, canonical_source_record_index,
                content_json, raw_payload_json, canonical_projection_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', '{}', '{}')
            """,
            rows,
        )
        conn.execute(FORWARDED_SCHEMA_SQL)
        conn.executemany(
            """
            INSERT INTO forwarded_messages(
                internal_message_id, session_id, source_message_id, sender_user_id, sender_platform_id,
                sender_uin, sender_name, timestamp, seq, message_type, content_text,
                reply_to_source_message_id, recalled, system, root_message_id, parent_message_id,
                path, original_timestamp, source_file, source_record_index, unexpanded_forward_paths_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]')
            """,
            [
                (
                    "qq:100:m1#fwd/0", "qq:100", "f1", "qq:user:2", "u2", "10002", "Bob",
                    1_766_500_010_000, 1, "text", "转发推荐 https://github.com/foo/bar",
                    None, 0, 0, "qq:100:m1", "qq:100:m1", "0", 1_766_499_000_000, "test.json", 1,
                ),
                (
                    "qq:200:secret#fwd/0", "qq:200", "f9", "qq:user:9", "u9", "10009", "Eve",
                    1_766_500_030_000, 1, "text", "跨群转发 https://github.com/private/leak",
                    None, 0, 0, "qq:200:secret", "qq:200:secret", "0", 1_766_499_000_000, "test.json", 4,
                ),
            ],
        )
        conn.commit()


def _write_stub_docker(directory: Path) -> Path:
    stub = directory / "docker-stub"
    stub.write_text(_STUB_DOCKER_SCRIPT, encoding="utf-8")
    os.chmod(stub, 0o755)
    return stub


class PythonSandboxTests(unittest.TestCase):
    def test_sandbox_config_validation_and_env_parsing(self) -> None:
        default_cfg = SandboxConfig.from_env({})
        self.assertFalse(default_cfg.enabled)
        self.assertIsNone(default_cfg.runtime)
        self.assertEqual(default_cfg.runtime_label, "docker")

        gvisor_cfg = SandboxConfig.from_env(
            {
                "TRIVAE_SANDBOX_ENABLED": "true",
                "TRIVAE_SANDBOX_RUNTIME": "runsc",
                "TRIVAE_SANDBOX_MEMORY_MB": "512",
                "TRIVAE_SANDBOX_CPUS": "1.0",
                "TRIVAE_SANDBOX_TIMEOUT_SECONDS": "15",
                "TRIVAE_SANDBOX_PIDS_LIMIT": "64",
                "TRIVAE_SANDBOX_MAX_SLICE_MESSAGES": "30000",
            }
        )
        self.assertTrue(gvisor_cfg.enabled)
        self.assertEqual(gvisor_cfg.runtime, "runsc")
        self.assertEqual(gvisor_cfg.runtime_label, "docker:runsc")
        self.assertEqual(gvisor_cfg.memory_mb, 512)
        self.assertEqual(gvisor_cfg.max_slice_messages, 30000)

        for bad_kwargs in (
            {"runtime": "--privileged"},
            {"image": "-evil"},
            {"timeout_seconds": 0},
            {"memory_mb": 16},
            {"cpus": 0},
            {"pids_limit": 2},
            {"max_slice_messages": 100_001},
        ):
            with self.assertRaises(SandboxError):
                SandboxConfig(**bad_kwargs)  # type: ignore[arg-type]

        with self.assertRaises(SandboxError):
            SandboxConfig.from_env({"TRIVAE_SANDBOX_ENABLED": "maybe"})

    def test_scoped_slice_enforces_group_time_truncation_and_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "trivae.sqlite3"
            _seed_canonical_db(db_path)

            slice_path = root / "slice.sqlite3"
            exported = export_scoped_sqlite_slice(
                db_path,
                slice_path,
                ScopeFilters(
                    session_ids=("qq:100",),
                    start_timestamp=1_766_500_000_000,
                    end_timestamp=1_766_500_120_000,
                ),
                max_messages=10,
            )
            self.assertEqual(exported.exported_messages, 2)
            self.assertEqual(exported.total_matching_messages, 2)
            self.assertEqual(exported.exported_forwarded_messages, 1)
            self.assertEqual(exported.total_matching_forwarded_messages, 1)
            self.assertFalse(exported.slice_truncated)
            self.assertEqual(stat.S_IMODE(slice_path.stat().st_mode), 0o444)
            self.assertFalse(slice_path.with_name(slice_path.name + "-wal").exists())

            with closing(sqlite3.connect(f"file:{slice_path}?mode=ro", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                sessions = [r["session_id"] for r in conn.execute("SELECT session_id FROM chat_sessions")]
                msgs = [dict(r) for r in conn.execute("SELECT internal_message_id, session_name, timestamp_beijing FROM messages ORDER BY timestamp ASC")]
                fwds = [r["internal_message_id"] for r in conn.execute("SELECT internal_message_id FROM forwarded_messages")]
                self.assertEqual(sessions, ["qq:100"])
                self.assertEqual([m["internal_message_id"] for m in msgs], ["qq:100:m1", "qq:100:m2"])
                self.assertEqual(msgs[0]["session_name"], "AI技术群")
                self.assertRegex(msgs[0]["timestamp_beijing"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
                self.assertEqual(fwds, ["qq:100:m1#fwd/0"])

            capped_path = root / "capped.sqlite3"
            capped = export_scoped_sqlite_slice(
                db_path,
                capped_path,
                ScopeFilters(session_ids=("qq:100",)),
                max_messages=2,
            )
            self.assertEqual(capped.exported_messages, 2)
            self.assertEqual(capped.total_matching_messages, 3)
            self.assertTrue(capped.slice_truncated)
            with closing(sqlite3.connect(f"file:{capped_path}?mode=ro", uri=True)) as conn:
                ids = [r[0] for r in conn.execute("SELECT internal_message_id FROM messages ORDER BY rowid ASC")]
                self.assertEqual(ids, ["qq:100:m2", "qq:100:m3"])

    def test_docker_command_includes_hardening_and_gvisor_runtime(self) -> None:
        cfg = SandboxConfig(
            enabled=True,
            image="python:3.12-slim",
            runtime="runsc",
            memory_mb=256,
            cpus=0.5,
            pids_limit=32,
        )
        runner = DockerSandboxRunner(cfg)
        cmd = runner.build_command(
            container_name="trivae-sbx-test",
            slice_path=Path("/tmp/a/messages.sqlite3"),
            script_path=Path("/tmp/b/script.py"),
            config=cfg,
        )
        self.assertEqual(cmd[:5], ["docker", "run", "--rm", "--name", "trivae-sbx-test"])
        self.assertIn("--runtime", cmd)
        self.assertEqual(cmd[cmd.index("--runtime") + 1], "runsc")
        self.assertEqual(cmd[cmd.index("--network") + 1], "none")
        self.assertIn("--read-only", cmd)
        self.assertEqual(cmd[cmd.index("--tmpfs") + 1], "/tmp:rw,noexec,nosuid,size=64m")
        self.assertEqual(cmd[cmd.index("--cap-drop") + 1], "ALL")
        self.assertEqual(cmd[cmd.index("--security-opt") + 1], "no-new-privileges:true")
        self.assertEqual(cmd[cmd.index("--user") + 1], "65534:65534")
        self.assertEqual(cmd[cmd.index("--memory") + 1], "256m")
        self.assertEqual(cmd[cmd.index("--memory-swap") + 1], "256m")
        self.assertEqual(cmd[cmd.index("--pids-limit") + 1], "32")
        self.assertIn("/tmp/a/messages.sqlite3:/data/messages.sqlite3:ro", cmd)
        self.assertIn("/tmp/b/script.py:/sandbox/script.py:ro", cmd)
        self.assertEqual(cmd[-3:], ["python3", "-I", "/sandbox/script.py"])

    def test_end_to_end_github_aggregation_grounding_and_scope_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "trivae.sqlite3"
            _seed_canonical_db(db_path)
            stub_docker = _write_stub_docker(root)
            repo = SQLiteCanonicalReadRepository(db_path)

            cfg = SandboxConfig(enabled=True, docker_bin=str(stub_docker), runtime="runsc", timeout_seconds=5.0)
            capability = PythonAnalysisCapability(db_path, repo, DockerSandboxRunner(cfg))
            tool = PythonAnalysisTool(capability)

            scope = ExecutionScope(
                allowed_session_ids=("qq:100",),
                start_timestamp=1_766_500_000_000,
                end_timestamp=1_766_500_120_000,
            )

            out_of_scope = tool.invoke(
                PythonAnalysisInput(code="print('hi')", session_ids=("qq:200",)),
                scope,
            )
            self.assertEqual(out_of_scope.status, "error")
            self.assertIsNotNone(out_of_scope.error)
            assert out_of_scope.error is not None
            self.assertEqual(out_of_scope.error.code, "SCOPE_VIOLATION")

            script = """
import collections, json, os, re, sqlite3
conn = sqlite3.connect(f"file:{os.environ['TRIVAE_DB_PATH']}?mode=ro", uri=True)
pattern = re.compile(r"https://github\\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)")
counts = collections.Counter()
samples = {}
for table in ("messages", "forwarded_messages"):
    for mid, text in conn.execute(f"SELECT internal_message_id, content_text FROM {table}"):
        for repo_name in set(pattern.findall(text or "")):
            counts[repo_name] += 1
            samples.setdefault(repo_name, []).append(mid)
print(json.dumps({"top": counts.most_common(), "samples": samples}, ensure_ascii=False))
"""
            envelope = tool.invoke(PythonAnalysisInput(code=script), scope)
            self.assertEqual(envelope.status, "ok")
            self.assertIsNotNone(envelope.data)
            payload = envelope.to_dict()["data"]
            assert isinstance(payload, dict)
            entry = payload["analysis"][0]
            parsed = json.loads(entry["stdout"])
            self.assertEqual(parsed["top"], [["foo/bar", 3], ["baz/qux", 1]])
            self.assertNotIn("private/leak", dict(parsed["top"]))
            self.assertNotIn("future/secret", dict(parsed["top"]))

            record = build_tool_result_record(
                run_id="run-1",
                tool_call_id="run-1/1",
                tool_result_id="res-1",
                tool_name="run_python_analysis",
                envelope=envelope,
                scope=scope,
            )
            projected = project_tool_result_for_model(envelope, record, token_budget=2000)
            proj_data = projected["data"]
            assert isinstance(proj_data, dict)
            self.assertEqual(proj_data["analysis"][0]["source_id"], "s1-1")
            self.assertIsNone(classify_empty_result((record,)))

            long_env = tool.invoke(PythonAnalysisInput(code="print('X' * 4000)"), scope)
            long_rec = build_tool_result_record(
                run_id="run-1",
                tool_call_id="run-1/2",
                tool_result_id="res-2",
                tool_name="run_python_analysis",
                envelope=long_env,
                scope=scope,
            )
            tight = project_tool_result_for_model(long_env, long_rec, token_budget=500)
            self.assertTrue(tight["model_projection"]["truncated"])  # type: ignore[index]
            tight_data = tight["data"]
            assert isinstance(tight_data, dict)
            self.assertIn("预算截断", tight_data["analysis"][0]["stdout"])

            artifact = finalize_answer(
                "本周 `foo/bar` 被提及 3 次，`baz/qux` 被提及 1 次 [s1-1]。",
                run_id="run-1",
                tool_results=(record,),
                scope=scope,
            )
            self.assertEqual(len(artifact.citation_bindings), 1)
            src_ref = artifact.evidence_items[0].sources[0].reference
            self.assertIsInstance(src_ref, StructuredSource)
            assert isinstance(src_ref, StructuredSource)
            self.assertEqual(src_ref.locator, "analysis[0]")

            with self.assertRaises(AnswerFinalizationError):
                finalize_answer(
                    "编造引用 [s1-9]。",
                    run_id="run-1",
                    tool_results=(record,),
                    scope=scope,
                )

            sdk_registry = CapabilityRegistry()
            sdk_registry.register(tool)
            sdk_tool = PythonAnalysisSDKToolAdapter(sdk_registry).as_sdk_tool()
            self.assertEqual(sdk_tool.name, "run_python_analysis")
            self.assertIn("code", sdk_tool.params_json_schema["properties"])

    def test_script_error_daemon_error_and_timeout_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "trivae.sqlite3"
            _seed_canonical_db(db_path)
            stub_docker = _write_stub_docker(root)
            log_path = root / "docker.log"
            repo = SQLiteCanonicalReadRepository(db_path)
            scope = ExecutionScope(allowed_session_ids=("qq:100",))

            cfg = SandboxConfig(enabled=True, docker_bin=str(stub_docker), timeout_seconds=1.5)
            tool = PythonAnalysisTool(PythonAnalysisCapability(db_path, repo, DockerSandboxRunner(cfg)))

            with patch.dict(os.environ, {"STUB_DOCKER_LOG": str(log_path)}, clear=False):
                bad_script = tool.invoke(PythonAnalysisInput(code="raise ValueError('boom')"), scope)
                self.assertEqual(bad_script.status, "error")
                assert bad_script.error is not None
                self.assertEqual(bad_script.error.code, "SANDBOX_SCRIPT_ERROR")
                self.assertIn("boom", bad_script.error.message)

                timed_out = tool.invoke(PythonAnalysisInput(code="import time; time.sleep(5)"), scope)
                self.assertEqual(timed_out.status, "error")
                assert timed_out.error is not None
                self.assertEqual(timed_out.error.code, "SANDBOX_TIMEOUT")
                logged = log_path.read_text(encoding="utf-8")
                self.assertIn("'rm', '-f', 'trivae-sbx-", logged)

                with patch.dict(os.environ, {"STUB_DOCKER_FAIL_DAEMON": "1"}, clear=False):
                    daemon_err = tool.invoke(PythonAnalysisInput(code="print(1)"), scope)
                    self.assertEqual(daemon_err.status, "error")
                    assert daemon_err.error is not None
                    self.assertEqual(daemon_err.error.code, "SANDBOX_UNAVAILABLE")

            missing_cfg = SandboxConfig(enabled=True, docker_bin="/nonexistent/docker-missing")
            missing_tool = PythonAnalysisTool(PythonAnalysisCapability(db_path, repo, DockerSandboxRunner(missing_cfg)))
            missing = missing_tool.invoke(PythonAnalysisInput(code="print(1)"), scope)
            self.assertEqual(missing.status, "error")
            assert missing.error is not None
            self.assertEqual(missing.error.code, "SANDBOX_UNAVAILABLE")

            huge_cfg = SandboxConfig(enabled=True, docker_bin=str(stub_docker), timeout_seconds=5.0)
            huge_tool = PythonAnalysisTool(PythonAnalysisCapability(db_path, repo, DockerSandboxRunner(huge_cfg)))
            huge = huge_tool.invoke(PythonAnalysisInput(code="print('A' * 100000)"), scope)
            self.assertEqual(huge.status, "partial")
            self.assertTrue(huge.meta["truncated"])

    def test_gating_respects_env_flag_qq_whitelist_and_prompt_stability(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "trivae.sqlite3"
            _seed_canonical_db(db_path)
            repo = SQLiteCanonicalReadRepository(db_path)
            registry = CapabilityRegistry()
            register_sandbox_tool(registry, db_path, repo)

            scope = ExecutionScope(allowed_session_ids=("qq:100",))
            eval_req = QueryRequest(query="统计链接", scope=scope, available_capabilities=DEFAULT_AVAILABLE_CAPABILITIES)
            web_req = QueryRequest(
                query="统计链接",
                scope=scope,
                available_capabilities=DEFAULT_AVAILABLE_CAPABILITIES,
                sandbox_enabled=True,
            )
            qq_req = QueryRequest(
                query="统计链接",
                scope=scope,
                available_capabilities=_GROUP_FULL_CAPABILITIES,
                sandbox_enabled=True,
            )

            with patch.dict(os.environ, {"TRIVAE_SANDBOX_ENABLED": "false"}, clear=False):
                self.assertNotIn("run_python_analysis", with_sandbox_capability(web_req, registry).available_capabilities)
                self.assertEqual(build_system_prompt(DEFAULT_AVAILABLE_CAPABILITIES), SYSTEM_PROMPT)

            with patch.dict(os.environ, {"TRIVAE_SANDBOX_ENABLED": "true"}, clear=False):
                self.assertNotIn("run_python_analysis", with_sandbox_capability(eval_req, registry).available_capabilities)
                enabled_req = with_sandbox_capability(web_req, registry)
                self.assertIn("run_python_analysis", enabled_req.available_capabilities)
                self.assertNotIn("run_python_analysis", with_sandbox_capability(qq_req, registry).available_capabilities)
                prompt = build_system_prompt(enabled_req.available_capabilities)
                self.assertIn("run_python_analysis", prompt)
                self.assertIn("/data/messages.sqlite3", prompt)

            app = create_application(db_path)
            try:
                self.assertIsNotNone(app.capability_registry.get("run_python_analysis"))
                ctx_env = app.capability_registry.invoke(
                    "get_message_context",
                    GetMessageContextInput(message_id="qq:100:m1", context_before=0, context_after=0),
                    scope,
                )
                self.assertEqual(ctx_env.status, "ok")
            finally:
                app.close()

    def test_cancellation_triggers_container_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "trivae.sqlite3"
            _seed_canonical_db(db_path)
            stub_docker = _write_stub_docker(root)
            log_path = root / "cancel.log"
            slice_path = root / "slice.sqlite3"
            export_scoped_sqlite_slice(db_path, slice_path, ScopeFilters(session_ids=("qq:100",)), max_messages=10)
            cfg = SandboxConfig(enabled=True, docker_bin=str(stub_docker), timeout_seconds=10.0)
            runner = DockerSandboxRunner(cfg)

            async def _run_and_cancel() -> None:
                task = asyncio.create_task(runner.execute(code="import time; time.sleep(5)", slice_path=slice_path))
                await asyncio.sleep(0.15)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

            with patch.dict(os.environ, {"STUB_DOCKER_LOG": str(log_path)}, clear=False):
                asyncio.run(_run_and_cancel())
            self.assertIn("'rm', '-f', 'trivae-sbx-", log_path.read_text(encoding="utf-8"))

    def test_review_regressions_single_sided_bounds_web_url_intersection_stderr_budget_and_slice_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "trivae.sqlite3"
            _seed_canonical_db(db_path)
            stub_docker = _write_stub_docker(root)
            repo = SQLiteCanonicalReadRepository(db_path)

            cfg = SandboxConfig(
                enabled=True,
                docker_bin=str(stub_docker),
                timeout_seconds=5.0,
                max_slice_messages=35_000,
            )
            capability = PythonAnalysisCapability(db_path, repo, DockerSandboxRunner(cfg))
            tool = PythonAnalysisTool(capability)
            scope = ExecutionScope(
                allowed_session_ids=("qq:100",),
                start_timestamp=1_766_500_000_000,
                end_timestamp=1_766_500_120_000,
            )

            for bad_input in (
                PythonAnalysisInput(code="print(1)", start_timestamp=1_766_500_200_000),
                PythonAnalysisInput(code="print(1)", end_timestamp=1_766_499_999_999),
            ):
                resp = tool.invoke(bad_input, scope)
                self.assertEqual(resp.status, "error")
                assert resp.error is not None
                self.assertEqual(resp.error.code, "SCOPE_VIOLATION")

            url_env = tool.invoke(
                PythonAnalysisInput(
                    code=(
                        "import sys; sys.stderr.write('W' * 1800); "
                        "print('real https://github.com/foo/bar and fake https://evil.example/fabricated')"
                    )
                ),
                scope,
            )
            self.assertEqual(url_env.status, "ok")
            sbx_record = build_tool_result_record(
                run_id="run-2",
                tool_call_id="run-2/1",
                tool_result_id="res-1",
                tool_name="run_python_analysis",
                envelope=url_env,
                scope=scope,
            )
            tight = project_tool_result_for_model(url_env, sbx_record, token_budget=500)
            self.assertTrue(tight["model_projection"]["truncated"])  # type: ignore[index]
            tight_data = tight["data"]
            assert isinstance(tight_data, dict)
            self.assertNotIn("stderr", tight_data["analysis"][0])

            web_result = WebSearchResult(
                query="foo/bar",
                hits=(
                    WebSearchHit(
                        position=1,
                        title="Foo",
                        url="https://docs.example.com/foo",
                        snippet="docs",
                        site_name="docs.example.com",
                    ),
                ),
                provider="tinyfish",
            )
            web_record = build_tool_result_record(
                run_id="run-2",
                tool_call_id="run-2/2",
                tool_result_id="res-2",
                tool_name="web_search",
                envelope=ToolEnvelope(status="ok", data=web_result, meta={"truncated": False}, error=None),
                scope=scope,
            )
            valid_combined = finalize_answer(
                "群里提到了 https://github.com/foo/bar [s1-1]，官网文档见 https://docs.example.com/foo [w2-1]。",
                run_id="run-2",
                tool_results=(sbx_record, web_record),
                scope=scope,
            )
            self.assertEqual(len(valid_combined.citation_bindings), 1)

            with self.assertRaises(AnswerFinalizationError) as ctx:
                finalize_answer(
                    "沙箱伪造外链 https://evil.example/fabricated [s1-1]，官网见 https://docs.example.com/foo [w2-1]。",
                    run_id="run-2",
                    tool_results=(sbx_record, web_record),
                    scope=scope,
                )
            self.assertEqual(ctx.exception.code, "UNVERIFIED_WEB_URL")

            seen_max: list[int] = []
            orig_export = export_scoped_sqlite_slice

            def _spy_export(*args: object, **kwargs: object) -> object:
                seen_max.append(int(kwargs["max_messages"]))  # type: ignore[arg-type]
                return orig_export(*args, **kwargs)  # type: ignore[arg-type]

            with patch("trivae.capabilities.python_sandbox.export_scoped_sqlite_slice", side_effect=_spy_export):
                tool.invoke(PythonAnalysisInput(code="print('ok')"), scope)
            self.assertEqual(seen_max, [35_000])

    def test_slice_reply_indexes_and_exported_time_span(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "trivae.sqlite3"
            _seed_canonical_db(db_path)
            slice_path = root / "slice.sqlite3"
            exported = export_scoped_sqlite_slice(
                db_path, slice_path, ScopeFilters(session_ids=("qq:100",)), max_messages=10
            )
            self.assertIsNotNone(exported.exported_start_beijing)
            self.assertIsNotNone(exported.exported_end_beijing)
            self.assertGreaterEqual(exported.export_duration_ms, 0.0)
            with closing(sqlite3.connect(f"file:{slice_path}?mode=ro", uri=True)) as conn:
                plan_reply = " ".join(
                    str(row[-1])
                    for row in conn.execute(
                        "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM messages WHERE session_id = 'qq:100' AND reply_to_source_message_id = 's1'"
                    )
                )
                plan_source = " ".join(
                    str(row[-1])
                    for row in conn.execute(
                        "EXPLAIN QUERY PLAN SELECT * FROM messages WHERE session_id = 'qq:100' AND source_message_id = 's1'"
                    )
                )
                plan_join = " ".join(
                    str(row[-1])
                    for row in conn.execute(
                        "EXPLAIN QUERY PLAN SELECT p.source_message_id, COUNT(*) "
                        "FROM messages p JOIN messages r "
                        "ON r.reply_to_source_message_id = p.source_message_id AND r.session_id = p.session_id "
                        "WHERE p.timestamp >= 0 AND p.recalled = 0 GROUP BY p.source_message_id"
                    )
                )
            self.assertIn("idx_slice_messages_reply", plan_reply)
            self.assertIn("idx_slice_messages_source", plan_source)
            self.assertTrue(
                "idx_slice_messages_source" in plan_join or "idx_slice_messages_reply" in plan_join,
                f"expected reply/source index in self-join plan: {plan_join}",
            )

    def test_slice_cache_reuses_identical_scope_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "trivae.sqlite3"
            _seed_canonical_db(db_path)
            stub_docker = _write_stub_docker(root)
            repo = SQLiteCanonicalReadRepository(db_path)
            cfg = SandboxConfig(enabled=True, docker_bin=str(stub_docker), timeout_seconds=5.0)
            tool = PythonAnalysisTool(PythonAnalysisCapability(db_path, repo, DockerSandboxRunner(cfg)))
            scope = ExecutionScope(allowed_session_ids=("qq:100",))
            cache = SandboxSliceCache()
            export_calls = 0
            orig_export = export_scoped_sqlite_slice

            def _counting_export(*args: object, **kwargs: object) -> object:
                nonlocal export_calls
                export_calls += 1
                return orig_export(*args, **kwargs)  # type: ignore[arg-type]

            with patch("trivae.sandbox.slice_cache.export_scoped_sqlite_slice", side_effect=_counting_export):
                first = asyncio.run(tool.invoke_async(PythonAnalysisInput(code="print('first')"), scope, slice_cache=cache))
                second = asyncio.run(tool.invoke_async(PythonAnalysisInput(code="print('second')"), scope, slice_cache=cache))
                third = asyncio.run(
                    tool.invoke_async(PythonAnalysisInput(code="print('third')", max_messages=5), scope, slice_cache=cache)
                )
            self.assertEqual(export_calls, 2)
            self.assertEqual(first.status, "ok")
            self.assertFalse(first.meta["slice_cache_hit"])
            self.assertTrue(second.meta["slice_cache_hit"])
            self.assertFalse(third.meta["slice_cache_hit"])
            cache_dir = cache._dir
            self.assertIsNotNone(cache_dir)
            assert cache_dir is not None
            self.assertTrue(cache_dir.exists())
            cache.close()
            self.assertFalse(cache_dir.exists())

    def test_schema_bound_syncs_with_config_and_canonical_urls_and_oom_and_trace_events(self) -> None:
        from scripts.trace_failures import failures as parse_trace_failures

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "trivae.sqlite3"
            _seed_canonical_db(db_path)
            stub_docker = _write_stub_docker(root)
            repo = SQLiteCanonicalReadRepository(db_path)
            cfg = SandboxConfig(
                enabled=True,
                docker_bin=str(stub_docker),
                timeout_seconds=5.0,
                max_slice_messages=12_345,
                max_concurrent=1,
            )
            registry = CapabilityRegistry()
            register_sandbox_tool(registry, db_path, repo, runner=DockerSandboxRunner(cfg))

            sdk_tool = PythonAnalysisSDKToolAdapter(registry).as_sdk_tool()
            max_msg_schema = sdk_tool.params_json_schema["properties"]["max_messages"]
            int_branches = [b for b in max_msg_schema.get("anyOf", []) if isinstance(b, dict) and b.get("type") == "integer"]
            self.assertEqual(len(int_branches), 1)
            self.assertEqual(int_branches[0]["maximum"], 12_345)
            self.assertEqual(max_msg_schema["maximum"], 12_345)

            for bad_conc in (0, 17, True):
                with self.assertRaises(SandboxError) as cm:
                    SandboxConfig(enabled=True, max_concurrent=bad_conc)  # type: ignore[arg-type]
                self.assertEqual(cm.exception.error_code, "SANDBOX_CONFIG_ERROR")
            self.assertEqual(SandboxConfig.from_env({"TRIVAE_SANDBOX_MAX_CONCURRENT": "4"}).max_concurrent, 4)

            tool = registry.get("run_python_analysis")
            assert isinstance(tool, PythonAnalysisTool)
            scope = ExecutionScope(allowed_session_ids=("qq:100",))

            trace_store = SQLiteTraceStore(root / "traces.sqlite3")
            collector = TraceCollector(trace_store, trace_id="trace-" + "a" * 32, request_id="req-1")
            ok_env = asyncio.run(
                tool.invoke_async(
                    PythonAnalysisInput(code="print('canonical https://GITHUB.COM:443/foo/bar?tab=readme')"),
                    scope,
                    trace_context=collector.operation_context("req-1/tool-call/1"),
                )
            )
            self.assertEqual(ok_env.status, "ok")
            assert ok_env.data is not None
            self.assertEqual(ok_env.data.slice_limit, 12_345)
            self.assertIn("https://GITHUB.COM:443/foo/bar?tab=readme", ok_env.data.verified_urls)

            oom_env = asyncio.run(
                tool.invoke_async(
                    PythonAnalysisInput(code="import sys; sys.exit(137)"),
                    scope,
                    trace_context=collector.operation_context("req-1/tool-call/2"),
                )
            )
            self.assertEqual(oom_env.status, "error")
            assert oom_env.error is not None
            self.assertEqual(oom_env.error.code, "SANDBOX_OOM")
            self.assertIn("256MB", oom_env.error.message)

            stored = trace_store.read_trace(collector.trace_id)
            ops = [(ev.operation, ev.phase, ev.outcome) for ev in stored.events]
            self.assertIn(("tool.call.started", "started", None), ops)
            self.assertIn(("tool.call.completed", "completed", "ok"), ops)
            self.assertIn(("tool.call.failed", "failed", "error"), ops)
            rendered = format_trace_text(stored, view="raw")
            detected = parse_trace_failures(rendered)
            self.assertEqual(len(detected), 1)
            self.assertEqual(detected[0]["tool"], "run_python_analysis")
            self.assertEqual(detected[0]["code"], "SANDBOX_OOM")
            trace_store.close()

            # Concurrency gate (max_concurrent=1) serializes overlapping runs cleanly.
            runner = DockerSandboxRunner(cfg)
            slice_path = root / "slice.sqlite3"
            export_scoped_sqlite_slice(db_path, slice_path, ScopeFilters(session_ids=("qq:100",)), max_messages=10)
            active = 0
            peak = 0
            orig_locked = runner._execute_locked

            async def _spy_locked(*args: object, **kwargs: object) -> object:
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                try:
                    await asyncio.sleep(0.05)
                    return await orig_locked(*args, **kwargs)  # type: ignore[arg-type]
                finally:
                    active -= 1

            with patch.object(runner, "_execute_locked", side_effect=_spy_locked):
                async def _two() -> None:
                    await asyncio.gather(
                        runner.execute(code="print(1)", slice_path=slice_path),
                        runner.execute(code="print(2)", slice_path=slice_path),
                    )
                asyncio.run(_two())
            self.assertEqual(peak, 1)

            # Line-boundary truncation preserves clean complete lines (stdout head, stderr tail).
            truncated_text, was_trunc = _decode_bounded(b"line1\nline2\nline3_long_tail", raw_truncated=False, max_chars=16)
            self.assertTrue(was_trunc)
            self.assertEqual(truncated_text, "line1\nline2")

            noisy_err = tool.invoke(
                PythonAnalysisInput(
                    code="import sys\nfor i in range(120): sys.stderr.write(f'warn line {i}: ' + 'x'*20 + '\\n')\nraise ValueError('FINAL_ROOT_CAUSE_MARKER')"
                ),
                scope,
            )
            self.assertEqual(noisy_err.status, "error")
            assert noisy_err.error is not None
            self.assertEqual(noisy_err.error.code, "SANDBOX_SCRIPT_ERROR")
            self.assertIn("FINAL_ROOT_CAUSE_MARKER", noisy_err.error.message)

            # Unexpected exception emits paired tool.call.failed before re-raising.
            err_store = SQLiteTraceStore(root / "err_traces.sqlite3")
            err_collector = TraceCollector(err_store, trace_id="trace-" + "b" * 32, request_id="req-2")
            with patch.object(tool.capability, "execute_async", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    asyncio.run(
                        tool.invoke_async(
                            PythonAnalysisInput(code="print(1)"),
                            scope,
                            trace_context=err_collector.operation_context("req-2/tool-call/1"),
                        )
                    )
            err_trace = err_store.read_trace(err_collector.trace_id)
            self.assertEqual(
                [(ev.operation, ev.outcome) for ev in err_trace.events],
                [("tool.call.started", None), ("tool.call.failed", "error")],
            )
            err_store.close()

    def test_large_url_batch_passes_record_and_web_validation_without_32_clip_or_100_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "trivae.sqlite3"
            _seed_canonical_db(db_path)
            many_urls = [f"https://example.org/repo/{i}" for i in range(120)]
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "INSERT INTO messages(internal_message_id, session_id, platform, source_message_id, seq, timestamp, "
                    "message_type, content_text, sender_user_id, sender_platform_id, sender_uin, sender_name, "
                    "reply_to_source_message_id, recalled, system, canonical_source_id, canonical_source_record_index, "
                    "content_json, raw_payload_json, canonical_projection_json) "
                    "VALUES (?, 'qq:100', 'qq', 's_many', 99, 1766500090000, 'text', ?, 'qq:user:1', 'u1', '10001', 'Alice', "
                    "NULL, 0, 0, 'src:1', 99, '{}', '{}', '{}')",
                    ("qq:100:m_many", " ".join(many_urls)),
                )
                conn.commit()
            stub_docker = _write_stub_docker(root)
            repo = SQLiteCanonicalReadRepository(db_path)
            cfg = SandboxConfig(enabled=True, docker_bin=str(stub_docker), timeout_seconds=5.0)
            tool = PythonAnalysisTool(PythonAnalysisCapability(db_path, repo, DockerSandboxRunner(cfg)))
            scope = ExecutionScope(allowed_session_ids=("qq:100",))
            env = tool.invoke(
                PythonAnalysisInput(
                    code=(
                        "import sqlite3; con = sqlite3.connect('/data/messages.sqlite3'); "
                        "print(con.execute(\"select content_text from messages where source_message_id='s_many'\").fetchone()[0])"
                    )
                ),
                scope,
            )
            self.assertEqual(env.status, "ok")
            assert env.data is not None
            self.assertEqual(len(env.data.verified_urls), 100)
            self.assertIn("https://example.org/repo/50", env.data.verified_urls)
            sbx_rec = build_tool_result_record(
                run_id="run-many",
                tool_call_id="run-many/1",
                tool_result_id="res-1",
                tool_name="run_python_analysis",
                envelope=env,
                scope=scope,
            )
            web_rec = build_tool_result_record(
                run_id="run-many",
                tool_call_id="run-many/2",
                tool_result_id="res-2",
                tool_name="web_search",
                envelope=ToolEnvelope(
                    status="ok",
                    data=WebSearchResult(
                        query="repo",
                        hits=(WebSearchHit(position=1, title="Ref", url="https://docs.example.org/x", snippet="ok", site_name="docs"),),
                        provider="tinyfish",
                    ),
                    meta={"truncated": False},
                    error=None,
                ),
                scope=scope,
            )
            finalized = finalize_answer(
                "第 50 个仓库 https://example.org/repo/50 [s1-1]，文档见 https://docs.example.org/x [w2-1]。",
                run_id="run-many",
                tool_results=(sbx_rec, web_rec),
                scope=scope,
            )
            self.assertEqual(len(finalized.citation_bindings), 1)

    def test_warm_pool_session_persistence_isolation_fault_recovery_and_config(self) -> None:
        for bad_pool in (-1, 9, True):
            with self.assertRaises(SandboxError) as cm:
                SandboxConfig(enabled=True, warm_pool_size=bad_pool)  # type: ignore[arg-type]
            self.assertEqual(cm.exception.error_code, "SANDBOX_CONFIG_ERROR")
        for bad_idle in (0, -5, 3601, True):
            with self.assertRaises(SandboxError) as cm:
                SandboxConfig(enabled=True, warm_idle_seconds=bad_idle)  # type: ignore[arg-type]
            self.assertEqual(cm.exception.error_code, "SANDBOX_CONFIG_ERROR")
        parsed = SandboxConfig.from_env(
            {"TRIVAE_SANDBOX_WARM_POOL_SIZE": "2", "TRIVAE_SANDBOX_WARM_IDLE_SECONDS": "120"}
        )
        self.assertEqual(parsed.warm_pool_size, 2)
        self.assertEqual(parsed.warm_idle_seconds, 120.0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "trivae.sqlite3"
            _seed_canonical_db(db_path)
            stub_docker = _write_stub_docker(root)
            log_path = root / "pool.log"
            repo = SQLiteCanonicalReadRepository(db_path)
            cfg = SandboxConfig(
                enabled=True,
                docker_bin=str(stub_docker),
                timeout_seconds=1.5,
                warm_pool_size=1,
            )
            runner = DockerSandboxRunner(cfg)
            tool = PythonAnalysisTool(PythonAnalysisCapability(db_path, repo, runner))
            scope = ExecutionScope(allowed_session_ids=("qq:100",))

            async def _exercise() -> None:
                runner.start_warmup()
                pool = runner._pool_for_current_loop()
                await asyncio.gather(*list(pool._refill_tasks))

                # Run 1: acquires warm slot, persists variables across rounds, survives script error, recovers after timeout.
                run1_session = RunSandboxSession()
                run1_cache = SandboxSliceCache()
                r1 = await tool.invoke_async(
                    PythonAnalysisInput(code="import sqlite3\nshared_val = sqlite3.connect('/data/messages.sqlite3').execute('select count(*) from messages').fetchone()[0]\nprint('r1', shared_val)"),
                    scope,
                    slice_cache=run1_cache,
                    sandbox_session=run1_session,
                )
                self.assertEqual(r1.status, "ok")
                self.assertEqual(r1.meta["execution_mode"], "warm_pool")
                self.assertFalse(r1.meta["session_reused"])

                r2 = await tool.invoke_async(
                    PythonAnalysisInput(code="print('r2', shared_val * 10)"),
                    scope,
                    slice_cache=run1_cache,
                    sandbox_session=run1_session,
                )
                self.assertEqual(r2.status, "ok")
                self.assertEqual(r2.meta["execution_mode"], "session_reuse")
                self.assertTrue(r2.meta["session_reused"])
                assert r2.data is not None
                self.assertIn("r2 30", r2.data.stdout)

                # Script error does not destroy session or wipe prior variables.
                r_err = await tool.invoke_async(
                    PythonAnalysisInput(code="raise ValueError('bad_step')"),
                    scope,
                    slice_cache=run1_cache,
                    sandbox_session=run1_session,
                )
                self.assertEqual(r_err.status, "error")
                assert r_err.error is not None
                self.assertEqual(r_err.error.code, "SANDBOX_SCRIPT_ERROR")

                r3 = await tool.invoke_async(
                    PythonAnalysisInput(code="print('still', shared_val)"),
                    scope,
                    slice_cache=run1_cache,
                    sandbox_session=run1_session,
                )
                self.assertEqual(r3.status, "ok")
                self.assertEqual(r3.meta["execution_mode"], "session_reuse")
                assert r3.data is not None
                self.assertIn("still 3", r3.data.stdout)

                # Timeout destroys tainted slot; next call recovers cleanly on a fresh slot (old vars gone).
                r_to = await tool.invoke_async(
                    PythonAnalysisInput(code="import time; time.sleep(5)"),
                    scope,
                    slice_cache=run1_cache,
                    sandbox_session=run1_session,
                )
                self.assertEqual(r_to.status, "error")
                assert r_to.error is not None
                self.assertEqual(r_to.error.code, "SANDBOX_TIMEOUT")

                r4 = await tool.invoke_async(
                    PythonAnalysisInput(code="print('has_old', 'shared_val' in globals())"),
                    scope,
                    slice_cache=run1_cache,
                    sandbox_session=run1_session,
                )
                self.assertEqual(r4.status, "ok")
                self.assertIn(r4.meta["execution_mode"], ("warm_pool", "cold_start"))
                assert r4.data is not None
                self.assertIn("has_old False", r4.data.stdout)

                await run1_session.aclose()
                run1_cache.close()

                # Run 2: completely isolated virgin container (no cross-run leakage).
                await asyncio.sleep(0.35)
                run2_session = RunSandboxSession()
                run2_cache = SandboxSliceCache()
                r_iso = await tool.invoke_async(
                    PythonAnalysisInput(code="print('leaked', 'shared_val' in globals())"),
                    scope,
                    slice_cache=run2_cache,
                    sandbox_session=run2_session,
                )
                self.assertEqual(r_iso.status, "ok")
                assert r_iso.data is not None
                self.assertIn("leaked False", r_iso.data.stdout)
                await run2_session.aclose()
                run2_cache.close()
                await runner.aclose()

            with patch.dict(os.environ, {"STUB_DOCKER_LOG": str(log_path)}, clear=False):
                asyncio.run(_exercise())
            log_text = log_path.read_text(encoding="utf-8")
            self.assertIn("'rm', '-f', 'trivae-sbx-pool-", log_text)

    def test_sandbox_2_0_review_regressions_frame_expansion_cross_loop_close_and_slice_swap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "trivae.sqlite3"
            _seed_canonical_db(db_path)
            stub_docker = _write_stub_docker(root)
            log_path = root / "review2.log"
            repo = SQLiteCanonicalReadRepository(db_path)
            cfg = SandboxConfig(
                enabled=True,
                docker_bin=str(stub_docker),
                timeout_seconds=3.0,
                warm_pool_size=1,
            )
            runner = DockerSandboxRunner(cfg)
            tool = PythonAnalysisTool(PythonAnalysisCapability(db_path, repo, runner))
            scope = ExecutionScope(allowed_session_ids=("qq:100",))

            async def _loop1() -> None:
                sess = RunSandboxSession()
                cache = SandboxSliceCache()
                # 1. Control-char 6x JSON expansion does not exceed frame limit or break session.
                ctrl = await tool.invoke_async(
                    PythonAnalysisInput(code="print('\\x1b' * 100000)"),
                    scope,
                    slice_cache=cache,
                    sandbox_session=sess,
                )
                self.assertEqual(ctrl.status, "partial")

                # 2. Heavy OS fd 2 write does not deadlock.
                fd2 = await tool.invoke_async(
                    PythonAnalysisInput(code="import os\nos.write(2, b'E' * 100000)\nprint('fd2_ok')"),
                    scope,
                    slice_cache=cache,
                    sandbox_session=sess,
                )
                self.assertEqual(fd2.status, "ok")
                assert fd2.data is not None
                self.assertIn("fd2_ok", fd2.data.stdout)

                # 3. Switching slice closes stale sqlite3.Connection while keeping regular Python vars.
                open_res = await tool.invoke_async(
                    PythonAnalysisInput(
                        code="import sqlite3\nconn = sqlite3.connect('/data/messages.sqlite3')\nkept = 42\nprint(conn.execute('select count(*) from messages').fetchone()[0])",
                        max_messages=10,
                    ),
                    scope,
                    slice_cache=cache,
                    sandbox_session=sess,
                )
                self.assertEqual(open_res.status, "ok")
                assert open_res.data is not None
                self.assertEqual(open_res.data.stdout.strip(), "3")

                stale_err = await tool.invoke_async(
                    PythonAnalysisInput(
                        code="print(conn.execute('select count(*) from messages').fetchone()[0])",
                        max_messages=1,
                    ),
                    scope,
                    slice_cache=cache,
                    sandbox_session=sess,
                )
                self.assertEqual(stale_err.status, "error")
                assert stale_err.error is not None
                self.assertEqual(stale_err.error.code, "SANDBOX_SCRIPT_ERROR")
                self.assertIn("closed database", stale_err.error.message.lower())

                fresh_res = await tool.invoke_async(
                    PythonAnalysisInput(
                        code="import sqlite3\nprint(kept, sqlite3.connect('/data/messages.sqlite3').execute('select count(*) from messages').fetchone()[0])",
                        max_messages=1,
                    ),
                    scope,
                    slice_cache=cache,
                    sandbox_session=sess,
                )
                self.assertEqual(fresh_res.status, "partial")
                assert fresh_res.data is not None
                self.assertEqual(fresh_res.data.stdout.strip(), "42 1")

                await sess.aclose()
                cache.close()
                pool = runner._pool_for_current_loop()
                if pool._refill_tasks:
                    await asyncio.gather(*list(pool._refill_tasks))

            with patch.dict(os.environ, {"STUB_DOCKER_LOG": str(log_path)}, clear=False):
                asyncio.run(_loop1())
                # Loop 1 is now closed; closing runner in Loop 2 must still destroy the warm container.
                self.assertGreaterEqual(len(runner._all_pools), 1)
                asyncio.run(runner.aclose())
            self.assertEqual(len(runner._all_pools), 0)
            lines = log_path.read_text(encoding="utf-8").splitlines()
            run_count = sum(1 for ln in lines if ln.startswith("['run',"))
            rm_count = sum(1 for ln in lines if ln.startswith("['rm', '-f',"))
            self.assertGreaterEqual(run_count, 2)
            self.assertEqual(rm_count, run_count)

    def test_text_contains_predicate_pushdown_and_cache_isolation(self) -> None:
        for bad in ([], ["   "], ["ok", "a\x00b"], ["x"] * 17, ["a" * 129], "http://"):
            with self.assertRaises(CapabilityContractError):
                PythonAnalysisInput(code="print(1)", text_contains=bad)  # type: ignore[arg-type]

        normalized = PythonAnalysisInput(code="print(1)", text_contains=(" HTTPS:// ", "http://", "https://"))
        self.assertEqual(normalized.text_contains, ("https://", "http://"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "trivae.sqlite3"
            _seed_canonical_db(db_path)
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "INSERT INTO messages(internal_message_id, session_id, platform, source_message_id, seq, timestamp, "
                    "message_type, content_text, sender_user_id, sender_platform_id, sender_uin, sender_name, "
                    "reply_to_source_message_id, recalled, system, canonical_source_id, canonical_source_record_index, "
                    "content_json, raw_payload_json, canonical_projection_json) "
                    "VALUES (?, 'qq:100', 'qq', 's_pct', 50, 1766500050000, 'text', ?, 'qq:user:1', 'u1', '10001', 'Alice', "
                    "NULL, 0, 0, 'src:1', 50, '{}', '{}', '{}')",
                    ("qq:100:m_pct", "100% pure chat without links 推荐 ＡＩ 工具 Über"),
                )
                conn.execute(
                    "INSERT INTO forwarded_messages(internal_message_id, session_id, source_message_id, sender_user_id, "
                    "sender_platform_id, sender_uin, sender_name, timestamp, seq, message_type, content_text, "
                    "reply_to_source_message_id, recalled, system, root_message_id, parent_message_id, path, "
                    "original_timestamp, source_file, source_record_index, unexpanded_forward_paths_json) "
                    "VALUES ('qq:100:m1#fwd/1', 'qq:100', 'f2', 'qq:user:1', 'u1', '10001', 'Alice', "
                    "1766500051000, 2, 'text', '纯水聊转发不含链接', NULL, 0, 0, 'qq:100:m1', 'qq:100:m1', '1', "
                    "1766500040000, 'test.json', 2, '[]')"
                )
                conn.commit()

            # Direct public entrypoints enforce single authoritative validation (reject bare str / empty list).
            for bad_direct in ("https://", [], ["  "]):
                with self.assertRaises(ValueError):
                    export_scoped_sqlite_slice(
                        db_path, root / "bad.sqlite3", ScopeFilters(session_ids=("qq:100",)), max_messages=10, text_contains=bad_direct  # type: ignore[arg-type]
                    )
                bad_cache = SandboxSliceCache()
                with self.assertRaises(ValueError):
                    asyncio.run(
                        bad_cache.get_or_export(
                            db_path, ScopeFilters(session_ids=("qq:100",)), max_messages=10, text_contains=bad_direct  # type: ignore[arg-type]
                        )
                    )
                bad_cache.close()

            # Literal '%' must not act as SQL LIKE wildcard; forwarded non-matching rows excluded.
            pct_slice = root / "pct.sqlite3"
            pct_exp = export_scoped_sqlite_slice(
                db_path, pct_slice, ScopeFilters(session_ids=("qq:100",)), max_messages=10, text_contains=("%",)
            )
            self.assertEqual(pct_exp.exported_messages, 1)
            self.assertEqual(pct_exp.total_matching_messages, 1)
            self.assertEqual(pct_exp.exported_forwarded_messages, 0)
            self.assertEqual(pct_exp.total_matching_forwarded_messages, 0)
            self.assertFalse(pct_exp.slice_truncated)

            # Non-ASCII cased characters (full-width ＡＩ / accented Über) match case-insensitively.
            uni_slice = root / "uni.sqlite3"
            uni_exp = export_scoped_sqlite_slice(
                db_path, uni_slice, ScopeFilters(session_ids=("qq:100",)), max_messages=10, text_contains=("ＡＩ", "über")
            )
            self.assertEqual(uni_exp.exported_messages, 1)

            # Under max_messages=3, unfiltered qq:100 truncates whereas URL-filtered slice avoids truncation & leaks 0 qq:200 rows.
            unfilt_exp = export_scoped_sqlite_slice(
                db_path, root / "unfilt.sqlite3", ScopeFilters(session_ids=("qq:100",)), max_messages=3
            )
            self.assertTrue(unfilt_exp.slice_truncated)

            url_slice = root / "url.sqlite3"
            url_exp = export_scoped_sqlite_slice(
                db_path,
                url_slice,
                ScopeFilters(session_ids=("qq:100",)),
                max_messages=3,
                text_contains=("HTTP://", "https://"),
            )
            self.assertEqual(url_exp.exported_messages, 3)
            self.assertEqual(url_exp.total_matching_messages, 3)
            self.assertEqual(url_exp.exported_forwarded_messages, 1)
            self.assertEqual(url_exp.total_matching_forwarded_messages, 1)
            self.assertFalse(url_exp.slice_truncated)
            with closing(sqlite3.connect(f"file:{url_slice}?mode=ro", uri=True)) as conn:
                rows = conn.execute("SELECT session_id, content_text FROM messages").fetchall()
                fwd_texts = [row[0] for row in conn.execute("SELECT content_text FROM forwarded_messages").fetchall()]
            self.assertEqual({r[0] for r in rows}, {"qq:100"})
            self.assertTrue(all("http://" in r[1].lower() or "https://" in r[1].lower() for r in rows))
            self.assertEqual(len(fwd_texts), 1)
            self.assertIn("https://", fwd_texts[0].lower())

            # Cache isolates unfiltered vs filtered, and shares key across case/order variants.
            stub_docker = _write_stub_docker(root)
            repo = SQLiteCanonicalReadRepository(db_path)
            cfg = SandboxConfig(enabled=True, docker_bin=str(stub_docker), timeout_seconds=5.0)
            registry = CapabilityRegistry()
            register_sandbox_tool(registry, db_path, repo, runner=DockerSandboxRunner(cfg))
            sdk_tool = PythonAnalysisSDKToolAdapter(registry).as_sdk_tool()
            self.assertIn("text_contains", sdk_tool.params_json_schema["properties"])

            tool = registry.get("run_python_analysis")
            assert isinstance(tool, PythonAnalysisTool)
            scope = ExecutionScope(allowed_session_ids=("qq:100",))
            cache = SandboxSliceCache()
            r_unfiltered = asyncio.run(tool.invoke_async(PythonAnalysisInput(code="print('u')"), scope, slice_cache=cache))
            r_filt1 = asyncio.run(
                tool.invoke_async(
                    PythonAnalysisInput(code="print('f1')", text_contains=("https://", "http://")),
                    scope,
                    slice_cache=cache,
                )
            )
            r_filt2 = asyncio.run(
                tool.invoke_async(
                    PythonAnalysisInput(code="print('f2')", text_contains=("HTTP://", "HTTPS://")),
                    scope,
                    slice_cache=cache,
                )
            )
            cache.close()
            self.assertFalse(r_unfiltered.meta["slice_cache_hit"])
            self.assertFalse(r_filt1.meta["slice_cache_hit"])
            self.assertTrue(r_filt2.meta["slice_cache_hit"])
            assert r_filt1.data is not None
            self.assertEqual(r_filt1.data.structured_summary()["text_contains"], ["https://", "http://"])
            self.assertEqual(r_filt1.data.query_snapshot()["text_contains"], ["https://", "http://"])
            self.assertEqual(r_filt1.data.to_dict()["analysis"][0]["text_contains"], ["https://", "http://"])


if __name__ == "__main__":
    unittest.main()
