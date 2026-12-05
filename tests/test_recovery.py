import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from matrix_manager.recovery import verify_saved_backup
from matrix_manager.transport import ManagerError


class SavedBackupTests(unittest.TestCase):
    def test_verifies_existing_archive_and_refuses_corrupted_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "fixture.dump"
            payload = b"PGDMP" + b"x" * 100
            archive.write_bytes(payload)
            archive.with_suffix(".dump.json").write_text(json.dumps({
                "database": "postgres", "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
            }), encoding="utf-8")
            docker = Mock()
            result = verify_saved_backup(archive, docker=docker)
            self.assertEqual(result["checksum"], "matched")
            self.assertEqual(result["restore_check"], "not_run")
            archive.write_bytes(payload[:-1] + b"y")
            with self.assertRaisesRegex(ManagerError, "SHA-256"):
                verify_saved_backup(archive, restore_check=True, docker=docker)
            docker.run.assert_not_called()

    def test_rejects_invalid_manifest_data(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "backup.dump"
            archive.with_suffix(".dump.json").write_text('{"database": []}', encoding="utf-8")
            with self.assertRaisesRegex(ManagerError, "supported archive type"):
                verify_saved_backup(archive)
