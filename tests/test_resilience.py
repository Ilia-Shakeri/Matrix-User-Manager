from contextlib import closing
import errno
import io
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from matrix_manager.backups import backup
from matrix_manager.docker import decode_worker_reply, process_error
from matrix_manager.transport import ManagerError
import matrix_manager.database as worker


class ResilienceTests(unittest.TestCase):
    def test_bad_reply_and_raw_diagnostics_remain_separate_from_output(self):
        with self.assertRaises(ManagerError) as error:
            decode_worker_reply(b"invalid JSON")
        self.assertEqual(error.exception.kind, "invalid_response")
        diagnostic = process_error("PostgreSQL", 1, b"authentication failed for synthetic-secret")
        self.assertEqual(diagnostic.exit_code, 6)
        self.assertNotIn("synthetic-secret", str(diagnostic))
        self.assertEqual(process_error("PostgreSQL", 124, b"").kind, "timeout")

    def test_disk_failure_does_not_publish_a_partial_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            docker = Mock()
            target = SimpleNamespace(docker=docker, container_id="fixture", worker_request=Mock())
            docker.stream_worker.side_effect = OSError(errno.ENOSPC, "synthetic disk full")
            with self.assertRaises(ManagerError):
                backup(target, {"type": "sqlite", "path": "/test"}, directory)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_sqlite_snapshot_includes_committed_wal_and_stays_consistent(self):
        with tempfile.TemporaryDirectory() as directory, closing(
            sqlite3.connect(Path(directory) / "wal.db")
        ) as connection:
            source = Path(directory) / "wal.db"
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("CREATE TABLE users(name TEXT, admin INTEGER, password_hash TEXT)")
            connection.execute("CREATE TABLE profiles(user_id TEXT)")
            connection.execute("CREATE TABLE schema_version(version INTEGER)")
            connection.execute("CREATE TABLE sequence(value INTEGER PRIMARY KEY)")
            connection.execute("INSERT INTO sequence VALUES (1)")
            connection.commit()
            ready = threading.Event()
            stop = threading.Event()
            failures = []

            def write_snapshots():
                try:
                    with closing(sqlite3.connect(source)) as writer:
                        for value in range(2, 200):
                            if stop.is_set():
                                break
                            writer.execute("INSERT INTO sequence VALUES (?)", (value,))
                            writer.commit()
                            ready.set()
                except sqlite3.Error as error:
                    failures.append(error)
                    ready.set()

            thread = threading.Thread(target=write_snapshots)
            thread.start()
            try:
                self.assertTrue(ready.wait(5))
                output = io.BytesIO()
                with patch.object(worker.sys, "stdout", SimpleNamespace(buffer=output)):
                    worker.sqlite_backup(str(source.resolve()), 15)
            finally:
                stop.set()
                thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertEqual(failures, [])
            copy = Path(directory) / "recovered.db"
            copy.write_bytes(output.getvalue())
            restored = sqlite3.connect(copy)
            try:
                values = restored.execute("SELECT value FROM sequence ORDER BY value").fetchall()
                self.assertGreaterEqual(len(values), 2)
                self.assertEqual(values, [(value,) for value in range(1, len(values) + 1)])
                self.assertEqual(restored.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            finally:
                restored.close()
