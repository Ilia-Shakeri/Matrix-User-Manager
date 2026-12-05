from types import SimpleNamespace
from contextlib import redirect_stdout
from io import StringIO
import unittest
from unittest.mock import Mock, patch

from matrix_manager.audit import AuditLog
from matrix_manager.cli import database_label, main, run_menu, select_menu_target
from matrix_manager.database import database_settings
from matrix_manager.dbcommands import choose_backup_client, interactive_database
from matrix_manager.transport import ManagerError


class MenuTargetTests(unittest.TestCase):
    def setUp(self):
        self.args = SimpleNamespace(container=None, config=None, sqlite_path=None)
        self.docker = Mock()
        self.screen = Mock()

    def test_selects_the_only_container_and_detects_its_database(self):
        self.docker.synapse_candidates.return_value = ["synapse"]
        target = Mock()
        target.worker.return_value = {"type": "sqlite", "path": "/data/homeserver.db"}
        with patch("matrix_manager.cli.Target.resolve", return_value=target) as resolve:
            self.assertEqual(select_menu_target(self.docker, self.args, self.screen),
                             (target, "SQLite: homeserver.db"))
        resolve.assert_called_once_with(self.docker, "synapse", None)
        self.screen.choose.assert_not_called()

    def test_picks_one_of_multiple_containers_by_name_and_database(self):
        self.docker.synapse_candidates.return_value = ["alpha", "beta"]
        sqlite = Mock(metadata={"server_name": "alpha.test"})
        sqlite.worker.return_value = {"type": "sqlite", "path": "/data/main.db"}
        postgres = Mock(metadata={"server_name": "beta.test"})
        postgres.worker.return_value = {"type": "postgres", "dbname": "synapse"}
        self.screen.choose.return_value = "2"
        with patch("matrix_manager.cli.Target.resolve", side_effect=[sqlite, postgres]):
            self.assertEqual(select_menu_target(self.docker, self.args, self.screen),
                             (postgres, "PostgreSQL: synapse"))
        self.assertEqual(self.screen.choose.call_args.args[2], {
            "1": "SQLite | alpha | alpha.test | main.db",
            "2": "PostgreSQL | beta | beta.test | synapse",
        })

    def test_multiple_databases_get_an_explicit_menu_status(self):
        with self.assertRaises(ManagerError) as error:
            database_settings({"databases": {"main": {}, "state": {}}})
        target = Mock()
        target.worker.side_effect = error.exception
        self.assertIn("Multiple databases", database_label(target, None))

    def test_switch_does_not_reuse_credentials_or_configuration_from_the_first_server(self):
        args = SimpleNamespace(container="first", config=["/first.yaml"], sqlite_path="/first.db",
                               server_url="https://first.test", token_file="/first-token")
        first = Mock(label="first.test")
        second = Mock(label="second.test")
        with patch("matrix_manager.cli.select_menu_target", side_effect=[
            (first, "SQLite"), (second, "PostgreSQL"),
        ]) as select, patch("matrix_manager.cli.interactive", side_effect=[True, None]) as menu:
            run_menu(self.docker, AuditLog(), args, self.screen)
        self.assertEqual(menu.call_args.args[0], second)
        switched_args = menu.call_args.args[2]
        self.assertEqual(vars(switched_args), dict.fromkeys(vars(args)))
        self.assertEqual(select.call_args.kwargs, {"switching": True})
        self.assertEqual(args.token_file, "/first-token")
        self.assertEqual(self.screen.target, "second.test")


class GuidedDatabaseTests(unittest.TestCase):
    def test_local_postgres_uses_the_selected_container_or_explains_missing_tools(self):
        target = Mock(container_id="synapse-fixture")
        ask, screen = Mock(), Mock()
        self.assertEqual(choose_backup_client(target, {"host": "/var/run/postgresql"}, ask, screen),
                         "synapse-fixture")
        ask.assert_not_called()
        screen.choose.assert_not_called()
        self.assertEqual(target.docker.run.call_args.args[0][1], "synapse-fixture")
        target.docker.run.side_effect = ManagerError("Missing binary.")
        with self.assertRaisesRegex(ManagerError, "in the selected Synapse container"):
            choose_backup_client(target, {"host": "127.0.0.1"}, ask, screen)

    def test_report_keeps_its_preselected_filter_and_passwordless_auth_across_pages(self):
        db = {"type": "postgres", "host": "postgres-fixture", "user": "synapse", "sslmode": "verify-full"}
        target = Mock(label="fixture")
        target.worker.side_effect = [
            db,
            {"columns": ["name"], "rows": [["alice"]], "next_offset": 20},
            {"columns": ["name"], "rows": [["bob"]], "next_offset": None},
        ]
        screen = Mock()
        screen.choose.side_effect = ["admins", "configured"]
        screen.view.return_value = True
        ask = Mock(return_value="report-role")
        approve = Mock()
        with patch("matrix_manager.dbcommands.secret") as secret:
            self.assertIsNone(interactive_database(target, AuditLog(), "report", None, ask, approve, screen))
        secret.assert_not_called()
        ask.assert_called_once_with("PostgreSQL read role")
        approve.assert_not_called()
        first, second = target.worker.call_args_list[1:]
        self.assertIn("admin = ?", first.kwargs["report"]["statement"])
        self.assertEqual(first.kwargs["report"]["offset"], 0)
        self.assertEqual(second.kwargs["report"]["offset"], 20)
        self.assertIsNone(second.kwargs["password"])
        self.assertEqual(screen.view.call_args_list[0].kwargs["button"], "Next page")
        self.assertEqual(screen.view.call_args_list[1].kwargs["button"], "Back")


class DoctorTests(unittest.TestCase):
    def test_doctor_prints_checks_and_returns_failure_for_a_broken_database(self):
        target = Mock(context="fixture", container="synapse", configs=["/data/homeserver.yaml"],
                      shared_network=False, metadata={"listener_url": "http://127.0.0.1:8008"})
        target.worker.return_value = {
            "listener": "reachable", "database": {"error": {"code": 2}}, "database_connection": "not_checked",
        }
        with patch("matrix_manager.cli.Target.resolve", return_value=target), redirect_stdout(StringIO()) as output:
            self.assertEqual(main(["--json", "doctor"]), 2)
        self.assertIn('"database": {"error": {"code": 2}}', output.getvalue())
