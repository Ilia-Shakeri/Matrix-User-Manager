from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

from matrix_manager.audit import AuditLog
from matrix_manager.runtime import ManagerError
from matrix_manager.terminal import show


class AuditTests(unittest.TestCase):
    def test_receipts_record_status_without_error_text_or_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "operations.jsonl"
            log = AuditLog(path)
            with log.track("create", "fixture", actor="@admin:test", user="@demo:test"):
                pass
            with self.assertRaises(ManagerError):
                with log.track("reset-password", "fixture"):
                    raise ManagerError("value that must not be logged")
            content = path.read_text()
            rows = [json.loads(line) for line in content.splitlines()]
            self.assertEqual([row["status"] for row in rows], ["started", "succeeded", "started", "unknown"])
            self.assertEqual(rows[0]["id"], rows[1]["id"])
            self.assertNotEqual(rows[0]["id"], rows[2]["id"])
            self.assertNotIn("value that must not be logged", content)
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                path.chmod(0o644)
                with self.assertRaises(ManagerError):
                    with log.track("create", "fixture"):
                        self.fail("An operation started with an unsafe log")

    def test_terminal_escapes_control_characters_but_preserves_data(self):
        value = {"display_name": "کاربر\u009b\u202e"}
        output = io.StringIO()
        with redirect_stdout(output):
            show(value)
        self.assertIn("کاربر", output.getvalue())
        self.assertNotIn("\u009b", output.getvalue())
        self.assertEqual(json.loads(output.getvalue()), value)
