from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from tests.test_ingestion import make_message, write_export
from trivae.bootstrap.application import create_application
from trivae.interfaces import cli


class CliTests(unittest.TestCase):
    """验证 CLI parser 子命令、semantic 状态引导和 Application read facade。"""

    def test_cli_parser_subcommands(self) -> None:
        """CLI parser 应识别保留的子命令并保持默认数据库与参数契约。"""

        parser = cli.build_parser()
        web = parser.parse_args(["web"])
        self.assertEqual((web.command, web.database, web.host, web.port, web.no_open), ("web", Path("data/trivae.sqlite3"), "127.0.0.1", 8710, False))

        self.assertEqual(parser.parse_args(["import", "--raw-dir", "raw"]).command, "import")
        self.assertEqual(parser.parse_args(["trace", "show", "trace-1"]).trace_command, "show")
        self.assertEqual(parser.parse_args(["eval", "regression"]).evaluation_command, "regression")

        snapshot = parser.parse_args(["eval", "snapshot", "--database", "canonical.sqlite3"])
        self.assertEqual((snapshot.evaluation_command, snapshot.database, snapshot.output), ("snapshot", Path("canonical.sqlite3"), None))

        smoke = parser.parse_args(["semantic", "smoke", "--query", "框架为什么难维护", "--session-id", "qq:100", "--limit", "3", "--rebuild"])
        self.assertEqual((smoke.semantic_command, smoke.session_id, smoke.limit, smoke.rebuild), ("smoke", ["qq:100"], 3, True))
        sem_update = parser.parse_args(["semantic", "update", "--database", "custom.sqlite3"])
        self.assertEqual((sem_update.command, sem_update.semantic_command, sem_update.database), ("semantic", "update", Path("custom.sqlite3")))

        exported = parser.parse_args(["trace", "export", "trace-1", "--database", "custom.sqlite3", "--output", "trace.log", "--view", "raw", "--context", "full"])
        self.assertEqual(
            (exported.command, exported.trace_command, exported.trace_id, exported.database, exported.output, exported.view, exported.context),
            ("trace", "export", "trace-1", Path("custom.sqlite3"), Path("trace.log"), "raw", "full"),
        )
        export_defaults = parser.parse_args(["trace", "export", "trace-1"])
        self.assertEqual((export_defaults.view, export_defaults.context), ("transcript", "delta"))

    def test_semantic_status_explains_the_next_explicit_command(self) -> None:
        """缺失 index 的普通 CLI 输出必须同时说明状态和下一条可复制命令。"""

        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "app.sqlite3"
            output = StringIO()
            with redirect_stdout(output):
                exit_code = cli.main(
                    ["semantic", "status", "--database", str(database)]
                )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["status"], "missing")
        guidance = payload["operational_guidance"]
        self.assertEqual(
            guidance["next_action"],
            "explicitly rebuild the semantic derived index",
        )
        self.assertIn("semantic rebuild", guidance["next_command"])
        self.assertIn(str(database), guidance["next_command"])

    def test_application_lists_sessions_through_the_read_facade(self) -> None:
        """session 列表来自 Application，且按稳定名称顺序返回真实 Canonical 数据。"""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw_directory = root / "raw"
            raw_directory.mkdir()
            write_export(
                raw_directory,
                "beta(200).json",
                [make_message("b1", 1, 1_700_000_000_000, "beta")],
                chat_name="Beta 群",
                peer_uid=None,
                version="5.5.64",
            )
            write_export(
                raw_directory,
                "alpha(100).json",
                [make_message("a1", 1, 1_700_000_000_001, "alpha")],
                chat_name="Alpha 群",
                peer_uid=None,
                version="5.5.64",
            )

            with create_application(root / "chat.sqlite3") as application:
                application.import_directory(raw_directory)
                sessions = application.list_sessions()

            self.assertEqual([session.name for session in sessions], ["Alpha 群", "Beta 群"])
            self.assertEqual([session.session_id for session in sessions], ["qq:100", "qq:200"])


if __name__ == "__main__":
    unittest.main()
