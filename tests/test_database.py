import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from matrix_manager.backups import backup, pgpass, verify_postgres, verify_sqlite
from matrix_manager.reports import compile_report, run_report
from matrix_manager.runtime import ManagerError, database_settings, sqlite_report, wait_for_sqlite_profile_index


class ReportTests(unittest.TestCase):
    def test_select_whitelists_columns_and_binds_quoted_values(self):
        result = compile_report("SELECT name, admin FROM users WHERE name LIKE 'A''B%' AND admin = 1 ORDER BY creation_ts DESC LIMIT 8;")
        self.assertEqual(result["columns"], ["name", "admin"])
        self.assertEqual(result["statement"], "SELECT name, admin FROM users WHERE name LIKE ? AND admin = ? ORDER BY creation_ts DESC, name ASC LIMIT ?")
        self.assertEqual(result["parameters"], ["A'B%", 1, 9])

    def test_rejects_non_reports_and_access_to_secrets(self):
        for query in (
            "DELETE FROM users", "SELECT password_hash FROM users", "SELECT * FROM sqlite_schema",
            "SELECT name FROM users; SELECT name FROM users", "SELECT name FROM users LIMIT 501",
            "SELECT name FROM users WHERE admin = '1'", "SELECT name FROM users WHERE name = 'x' OR admin = 1",
            "SELECT name FROM users WHERE name = 'x' -- note", "SELECT admin, admin FROM users",
        ):
            with self.subTest(query=query), self.assertRaises(ManagerError):
                compile_report(query)

    def test_postgres_requires_distinct_role(self):
        target = SimpleNamespace(worker=Mock())
        with self.assertRaises(ManagerError):
            run_report(target, "SELECT name FROM users", {"type": "postgres", "user": "owner"}, user="owner")
        target.worker.assert_not_called()

    def test_sqlite_read_uses_existing_database(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "db #1.sqlite3"
            connection = sqlite3.connect(path)
            connection.execute("CREATE TABLE users(name TEXT, admin INTEGER)")
            connection.executemany("INSERT INTO users VALUES (?, ?)", [("first", 1), ("second", 0)])
            connection.commit()
            connection.close()
            query = compile_report("SELECT name FROM users WHERE admin = 1")
            self.assertEqual(sqlite_report(str(path), query), [("first",)])
            missing = path.with_name("missing.db")
            with self.assertRaises(sqlite3.Error):
                sqlite_report(str(missing), query)
            self.assertFalse(missing.exists())


class BackupTests(unittest.TestCase):
    def test_pgpass_preserves_special_characters(self):
        result = pgpass({"host": "::1", "port": 5555, "dbname": "test"}, "reader", r"a:b\c")
        self.assertEqual(result, b"\\:\\:1:5555:test:reader:a\\:b\\\\c\n")

    def test_postgres_settings_use_explicit_names_and_defaults(self):
        result = database_settings({"database": {"name": "psycopg2", "args": {
            "database": "matrix", "user": "test", "host": "pg", "password": "do-not-export",
        }}})
        self.assertEqual(result["dbname"], "matrix")
        self.assertEqual(result["host"], "pg")
        self.assertEqual(result["port"], 5432)
        self.assertNotIn("password", result)

    def test_sqlite_backup_publishes_only_verified_files(self):
        docker = Mock()
        target = SimpleNamespace(docker=docker, container_id="fixture", worker_request=Mock())
        settings = {"type": "sqlite", "path": "/test"}

        def partial(_id, _request, stream, _timeout):
            stream.write(b"not a database")

        docker.stream_worker.side_effect = partial
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ManagerError):
                backup(target, settings, directory)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_verify_requires_expected_sqlite_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "not-synapse.db"
            sqlite3.connect(path).close()
            with self.assertRaises(ManagerError):
                verify_sqlite(path)

    def test_postgres_verifier_reads_the_archive_from_byte_zero(self):
        def verify(_command, *, stdin, output, timeout):
            self.assertEqual(os.read(stdin.fileno(), 5), b"PGDMP")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "backup.dump"
            path.write_bytes(b"PGDMPfixture")
            target = SimpleNamespace(docker=SimpleNamespace(run=verify))
            verify_postgres(target, path, 5, "pg-client")


class ReactivationReadinessTests(unittest.TestCase):
    def test_missing_database_does_not_count_as_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "missing.sqlite3")
            with self.assertRaisesRegex(ManagerError, "Cannot verify"):
                wait_for_sqlite_profile_index({"database": {"name": "sqlite3", "args": {"database": path}}})

    def test_requires_full_unique_index_before_reactivation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "database.sqlite3"
            config = {"database": {"name": "sqlite3", "args": {"database": str(path)}}}
            connection = sqlite3.connect(path)
            try:
                connection.execute("CREATE TABLE profiles(user_id TEXT, full_user_id TEXT)")
                connection.execute("CREATE INDEX profile_lookup ON profiles(full_user_id)")
                with self.assertRaises(ManagerError):
                    wait_for_sqlite_profile_index(config, timeout=0)
                connection.execute("CREATE UNIQUE INDEX profile_unique ON profiles(full_user_id)")
                wait_for_sqlite_profile_index(config, timeout=0)
            finally:
                connection.close()
