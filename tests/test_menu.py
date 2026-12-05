from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from matrix_manager.cli import database_label, select_menu_target
from matrix_manager.database import database_settings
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
            "1": "alpha | alpha.test | SQLite: main.db",
            "2": "beta | beta.test | PostgreSQL: synapse",
        })

    def test_multiple_databases_get_an_explicit_menu_status(self):
        with self.assertRaises(ManagerError) as error:
            database_settings({"databases": {"main": {}, "state": {}}})
        target = Mock()
        target.worker.side_effect = error.exception
        self.assertIn("Multiple databases", database_label(target, None))
