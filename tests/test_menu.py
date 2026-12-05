from types import SimpleNamespace
from contextlib import redirect_stdout
from io import StringIO
import json
import time
import unittest
from unittest.mock import Mock, patch

from matrix_manager.audit import AuditLog
from matrix_manager.cli import database_label, main, run_menu, select_menu_target
from matrix_manager.database import database_settings
from matrix_manager.dbcommands import choose_backup_client, interactive_database, postgres_destination
from matrix_manager.docker import Docker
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
        postgres.worker.return_value = {"type": "postgres", "dbname": "synapse", "host": "pg.test", "port": 5433}
        self.screen.choose.return_value = "2"
        with patch("matrix_manager.cli.Target.resolve",
                   side_effect=lambda _docker, name, _config: {"alpha": sqlite, "beta": postgres}[name]):
            self.assertEqual(select_menu_target(self.docker, self.args, self.screen),
                             (postgres, "PostgreSQL: synapse at pg.test:5433"))
        self.assertEqual(self.screen.choose.call_args.args[2], {
            "1": "SQLite | alpha | alpha.test | main.db",
            "2": "PostgreSQL | beta | beta.test | synapse at pg.test:5433",
            "verify": "Verify saved backup",
            "other": "Other running containers",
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

    def test_unidentified_container_can_be_opened_from_the_picker(self):
        self.docker.synapse_candidates.return_value = []
        self.docker.running_containers.return_value = [("id", "custom-homeserver", "custom-image")]
        self.screen.choose.side_effect = ["other", "custom-homeserver"]
        target = Mock()
        target.worker.return_value = {"type": "sqlite", "path": "/data/active.db"}
        with patch("matrix_manager.cli.Target.resolve", return_value=target) as resolve:
            self.assertEqual(select_menu_target(self.docker, self.args, self.screen),
                             (target, "SQLite: active.db"))
        resolve.assert_called_once_with(self.docker, "custom-homeserver", None)

    def test_preview_timeout_leaves_a_selectable_entry_and_rechecks_the_target(self):
        self.docker.synapse_candidates.return_value = ["a-slow", "b-ready"]
        self.screen.choose.return_value = "1"
        target = Mock(metadata={"server_name": "example.test"})
        target.worker.return_value = {"type": "sqlite", "path": "/data/active.db"}

        def resolve(docker, name, _config):
            if docker is self.docker.with_deadline.return_value and name == "a-slow":
                raise ManagerError("Preview timed out.", kind="timeout")
            return target

        with patch("matrix_manager.cli.Target.resolve", side_effect=resolve) as confirms:
            self.assertEqual(select_menu_target(self.docker, self.args, self.screen),
                             (target, "SQLite: active.db"))
        self.assertEqual(self.screen.choose.call_args.args[2]["1"], "Check on open | a-slow")
        self.assertEqual(confirms.call_args.args, (self.docker, "a-slow", None))

    def test_reaches_archive_verification_when_docker_discovery_fails(self):
        self.docker.synapse_candidates.side_effect = ManagerError("Docker unavailable.")
        self.screen.choose.side_effect = ["verify", None]
        self.screen.ask.return_value = "~/backups/fixture.db"
        self.screen.agree.return_value = False
        with patch("matrix_manager.cli.verify_saved_backup", return_value={"checksum": "matched"}) as verify:
            run_menu(self.docker, AuditLog(), self.args, self.screen)
        verify.assert_called_once_with("~/backups/fixture.db", restore_check=False, docker=self.docker)
        self.assertIn("matched", self.screen.view.call_args.args[1])


class DockerDiscoveryTests(unittest.TestCase):
    def test_image_and_explicit_metadata_identify_synapse(self):
        rows = (
            ["1", "official", "matrixdotorg/synapse:v1", "", ""],
            ["2", "custom-compose", "registry/custom", "synapse", ""],
            ["3", "custom-marked", "registry/custom", "", "true"],
            ["4", "unrelated", "postgres:16", "database", ""],
        )
        client = Docker()
        client.run = Mock(return_value="\n".join("\t".join(map(json.dumps, row)) for row in rows).encode())
        self.assertEqual(client.synapse_candidates(), ["custom-compose", "custom-marked", "official"])

    def test_expired_preview_starts_no_subprocess(self):
        client = Docker().with_deadline(time.monotonic() - 1)
        with patch("matrix_manager.docker.subprocess.run") as run, self.assertRaises(ManagerError) as caught:
            client.run(["ps"])
        self.assertEqual(caught.exception.kind, "timeout")
        run.assert_not_called()


class GuidedDatabaseTests(unittest.TestCase):
    def test_displayed_postgres_destinations_cover_ipv6_and_local_sockets(self):
        for host, expected in (
            ("2001:db8::1", "[2001:db8::1]:5433"),
            ("/run/postgresql", "socket /run/postgresql, port 5433"),
            (None, "socket (default), port 5433"),
        ):
            with self.subTest(host=host):
                self.assertEqual(postgres_destination({"host": host, "port": 5433}), expected)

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
                      shared_network=False, metadata={"listener_url": "http://127.0.0.1:8008", "mas": False})
        target.worker.return_value = {
            "listener": "reachable", "database": {"error": {"code": 2}}, "database_connection": "not_checked",
        }
        with patch("matrix_manager.cli.Target.resolve", return_value=target), redirect_stdout(StringIO()) as output:
            self.assertEqual(main(["--json", "doctor"]), 2)
        self.assertIn('"database": {"error": {"code": 2}}', output.getvalue())

    def test_doctor_disables_account_changes_on_mas_and_read_only_endpoints(self):
        target = Mock(context="fixture", container="synapse", configs=[], shared_network=False)
        target.worker.return_value = {
            "listener": "reachable", "database": {"type": "sqlite"}, "database_connection": "not_checked",
        }
        for mas, args in ((True, []), (False, ["--server-url", "https://matrix.test"])):
            target.metadata = {"listener_url": "http://127.0.0.1:8008", "mas": mas}
            with self.subTest(mas=mas), patch("matrix_manager.cli.Target.resolve", return_value=target), patch(
                "matrix_manager.cli.host_read", return_value={"status": 200},
            ), redirect_stdout(StringIO()) as output:
                self.assertEqual(main(["--json", *args, "doctor"]), 0)
                self.assertEqual(json.loads(output.getvalue())["account_changes"], "unavailable")
