import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from matrix_manager.backups import backup, dump_postgres, pgpass, verify_postgres, verify_sqlite
from matrix_manager.reports import compile_report, run_report
from matrix_manager.database import (active_sqlite_path, database_settings, require_postgres_transport,
                                     sqlite_report, wait_for_sqlite_profile_index)
from matrix_manager.transport import ManagerError


class ReportTests(unittest.TestCase):
    def test_null_filters_and_paging_remain_parameterized(self):
        report = compile_report("SELECT name FROM users WHERE user_type IS NULL ORDER BY name LIMIT 5", offset=15)
        self.assertIn("user_type IS NULL", report["statement"])
        self.assertTrue(report["statement"].endswith("LIMIT ? OFFSET ?"))
        self.assertEqual(report["parameters"], [6, 15])
        self.assertEqual(report["offset"], 15)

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
            connection.execute("CREATE TABLE users(name TEXT, admin INTEGER, password_hash TEXT)")
            connection.execute("CREATE TABLE profiles(user_id TEXT)")
            connection.execute("CREATE TABLE schema_version(version INTEGER)")
            connection.executemany("INSERT INTO users(name, admin) VALUES (?, ?)", [("first", 1), ("second", 0)])
            connection.commit()
            connection.close()
            query = compile_report("SELECT name FROM users WHERE admin = 1")
            self.assertEqual(sqlite_report(str(path), query), [("first",)])
            missing = path.with_name("missing.db")
            with self.assertRaises(sqlite3.Error):
                sqlite_report(str(missing), query)
            self.assertFalse(missing.exists())


class BackupTests(unittest.TestCase):
    def test_local_socket_backup_stays_in_the_synapse_container(self):
        target = SimpleNamespace(container_id="synapse", worker=Mock())
        settings = {"host": None, "port": 5432, "dbname": "test", "user": "backup"}
        with self.assertRaisesRegex(ManagerError, "selected Synapse container"):
            dump_postgres(target, settings, None, 5, client_container="other")
        target.worker.assert_not_called()

    def test_changed_postgres_identity_stops_before_dump(self):
        target = SimpleNamespace(container_id="synapse", worker=Mock(
            return_value=["8", "test", "10", "192.0.2.10", 5432, 160000, False],
        ))
        settings = {"host": "pg.example.test", "port": 5432, "dbname": "test",
                    "user": "backup", "sslmode": "verify-full"}
        with patch("matrix_manager.backups.pg_command", return_value=b'["9","test","10","192.0.2.10",5432,160000,false]') as command:
            with self.assertRaisesRegex(ManagerError, "different database"):
                dump_postgres(target, settings, None, 5, client_container="pg-client")
        self.assertEqual(command.call_count, 1)
        self.assertEqual(command.call_args.args[1][0], "psql")

    def test_remote_postgres_requires_verified_tls_or_explicit_opt_in(self):
        with self.assertRaises(ManagerError):
            require_postgres_transport({"host": "pg.example.test"})
        require_postgres_transport({"host": "pg.example.test", "sslmode": "verify-full"})
        require_postgres_transport({"host": "pg.internal"}, allow_insecure=True)

    def test_sqlite_override_cannot_point_to_another_file(self):
        with tempfile.TemporaryDirectory() as directory:
            active = (Path(directory) / "active.db").resolve()
            other = active.with_name("other.db")
            active.touch()
            other.touch()
            with self.assertRaisesRegex(ManagerError, "active Synapse database"):
                active_sqlite_path(str(active), str(other))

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
