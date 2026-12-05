import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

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

    def test_expands_home_in_archive_and_manifest_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            archive = home / "backup.dump"
            payload = b"PGDMP" + b"sample"
            archive.write_bytes(payload)
            (home / "manifest.json").write_text(json.dumps({
                "database": "postgres", "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
            }), encoding="utf-8")

            def expand(path):
                value = Path(path)
                return str(home.joinpath(*value.parts[1:])) if value.parts[0] == "~" else path

            with patch("os.path.expanduser", side_effect=expand):
                result = verify_saved_backup("~/backup.dump", manifest_path="~/manifest.json")
            self.assertEqual(result["backup"], str(archive))
            self.assertEqual(result["checksum"], "matched")
