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
    def test_semantic_status_explains_the_next_explicit_command(self) -> None:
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
