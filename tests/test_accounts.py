from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from matrix_manager.accounts import Accounts, APIError
from matrix_manager.cli import parser
from matrix_manager.docker import config_paths
from matrix_manager.configuration import config_summary
from matrix_manager.runtime import dispatch
from matrix_manager.transport import ManagerError, validate_url
from matrix_manager.terminal import private_text


def target(**metadata):
    return SimpleNamespace(
        metadata={"server_name": "example.test", "listener_url": "http://127.0.0.1:8008",
                  "mas": False, "local_passwords": True, **metadata},
        worker=lambda action, **kwargs: "shared-test-value",
    )


class AccountsTests(unittest.TestCase):
    def setUp(self):
        self.accounts = Accounts(target(), "test-token")

    def test_existing_and_new_user_validation(self):
        self.assertEqual(self.accounts.user_id("a/b"), "@a/b:example.test")
        for value in ("alice:other.test", "@", "a b", "a\x00b", "a" * 250):
            with self.subTest(value=value), self.assertRaises(ManagerError):
                self.accounts.user_id(value)
        with self.assertRaises(ManagerError):
            self.accounts.user_id("A", create=True)

    def test_lists_preserve_cursor_and_filter_server_results(self):
        with patch.object(self.accounts, "call", return_value={
            "users": [{"name": "a", "deactivated": False}, {"name": "b", "deactivated": True}],
            "total": 12, "next_token": "6",
        }) as call:
            page = self.accounts.list_page(size=3, cursor=3, search="a&b", state="deactivated")
        self.assertEqual(page, {"users": [{"name": "b", "deactivated": True}], "server_total": 12, "next_token": "6"})
        self.assertEqual(call.call_args.kwargs["query"]["from"], 3)
        self.assertEqual(call.call_args.kwargs["query"]["name"], "a&b")

    def test_failed_password_change_stays_failed(self):
        with patch.object(self.accounts, "call", side_effect=[
            {"name": "@demo:example.test"}, APIError(500, "M_UNKNOWN", "POST"),
        ]) as call, self.assertRaises(ManagerError):
            self.accounts.change("reset-password", "demo", password="test-pass")
        self.assertTrue(call.call_args.kwargs["body"]["logout_devices"])
        self.assertNotIn("test-pass", str(APIError(500, "M_UNKNOWN", "POST")))

    def test_denies_cross_server_tokens_and_self_deactivation(self):
        with patch.object(self.accounts, "call", return_value={"user_id": "@admin:other.test"}):
            with self.assertRaises(ManagerError):
                self.accounts.verify_admin()
        self.accounts.actor = "@admin:example.test"
        with patch.object(self.accounts, "call") as call, self.assertRaises(ManagerError):
            self.accounts.change("deactivate", "admin")
        call.assert_not_called()

    def test_local_password_policy_and_mas_gate(self):
        for config in ({"mas": True}, {"local_passwords": False}):
            client = Accounts(target(**config), "test")
            with patch.object(client, "call") as call, self.assertRaises(ManagerError):
                client.create("demo", "test-pass")
            call.assert_not_called()

    def test_failed_readback_has_distinct_uncertain_exit(self):
        with patch.object(self.accounts, "call", side_effect=[
            {"name": "@demo:example.test"}, {}, {"name": "@demo:example.test", "locked": False},
        ]), self.assertRaises(ManagerError) as error:
            self.accounts.change("lock", "demo")
        self.assertEqual(error.exception.exit_code, 7)

    def test_external_reactivation_requires_a_provider(self):
        with patch.object(self.accounts, "call") as call, self.assertRaises(ManagerError):
            self.accounts.change("reactivate", "demo", external_auth=True)
        call.assert_not_called()

    def test_reactivation_waits_for_database_before_mutating(self):
        self.accounts.target.worker = Mock(side_effect=ManagerError("Profile index pending.", 2))
        with patch.object(self.accounts, "call", return_value={
            "name": "@demo:example.test", "deactivated": True,
        }) as call, self.assertRaises(ManagerError):
            self.accounts.change("reactivate", "demo", password="test-pass")
        self.accounts.target.worker.assert_called_once_with("reactivation_readiness", sqlite_path=None)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args.args[0], "GET")

    def test_host_endpoint_cannot_change_accounts(self):
        client = Accounts(target(), "test", "https://example.test")
        with patch.object(client, "call") as call, self.assertRaises(ManagerError):
            client.change("lock", "demo")
        call.assert_not_called()

    def test_rate_limited_read_gets_one_retry_and_write_does_not(self):
        limited = {"status": 429, "body": {"errcode": "M_LIMIT_EXCEEDED"}, "retry_after_ms": 10}
        result = {"status": 200, "body": {"name": "demo"}}
        self.accounts.target.worker = Mock(side_effect=[limited, result])
        with patch("matrix_manager.accounts.time.sleep") as wait:
            self.assertEqual(self.accounts.call("GET", "/test"), result["body"])
        wait.assert_called_once_with(0.01)
        self.accounts.target.worker = Mock(return_value=limited)
        with self.assertRaisesRegex(APIError, "0.01 seconds"):
            self.accounts.call("POST", "/test")
        self.accounts.target.worker.assert_called_once()

    def test_mutation_transport_failure_has_unknown_outcome(self):
        for kind in ("timeout", "process_exit"):
            self.accounts.target.worker = Mock(side_effect=ManagerError("interrupted", kind=kind))
            with self.subTest(kind=kind), self.assertRaises(ManagerError) as error:
                self.accounts.call("PUT", "/test")
            self.assertEqual(error.exception.outcome, "unknown")
            self.accounts.target.worker.assert_called_once()

    def test_invalid_worker_result_has_an_outcome_without_a_retry(self):
        for operation, outcome in (
            (lambda: self.accounts.create("demo", "test-pass"), "unknown"),
            (lambda: self.accounts.call("GET", "/test"), "failed"),
        ):
            self.accounts.target.worker = Mock(return_value={"status": 200, "body": None})
            with self.assertRaises(ManagerError) as error:
                operation()
            self.assertEqual(error.exception.kind, "invalid_response")
            self.assertEqual(error.exception.outcome, outcome)
            self.accounts.target.worker.assert_called_once()

    def test_info_returns_only_safe_fields_by_default(self):
        with patch.object(self.accounts, "call", side_effect=[
            {"name": "@demo:example.test", "threepids": ["private"]},
            {"devices": [{"device_id": "id", "last_seen_ip": "192.0.2.1"}]},
            {"memberships": {}},
        ]):
            output = self.accounts.info("demo")
        self.assertNotIn("threepids", output["account"])
        self.assertEqual(output["devices"], [{"device_id": "id"}])

    def test_a_restricted_administrator_cannot_mutate(self):
        self.accounts.actor = "@admin:example.test"
        with patch.object(self.accounts, "verify_admin"), patch.object(
            self.accounts, "_profile", return_value={"locked": True}
        ), self.assertRaises(ManagerError) as error:
            self.accounts.verify_active_admin()
        self.assertEqual(error.exception.exit_code, 6)


class SetupTests(unittest.TestCase):
    def test_confirmation_and_admin_flags_must_be_spelled_in_full(self):
        for flag in ("--y", "--adm"):
            with self.subTest(flag=flag), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parser().parse_args(["create", "demo", flag])

    def test_worker_refuses_drifted_config_before_requesting_synapse(self):
        config = {"server_name": "example.test", "listeners": [
            {"type": "http", "port": 8008, "resources": [{"names": ["client"]}]},
        ]}
        with patch("matrix_manager.runtime.load_config", return_value=config), patch(
            "matrix_manager.runtime.synapse_request"
        ) as request:
            stamp = dispatch({"action": "summary", "config": []})["config_stamp"]
            config["registration_shared_secret"] = "changed"
            with self.assertRaises(ManagerError):
                dispatch({"action": "http", "config": [], "expected_stamp": stamp,
                          "request": {"url": "http://127.0.0.1:8008"}})
        request.assert_not_called()

    def test_config_uses_explicit_or_running_paths(self):
        container = {
            "Args": ["--config-path=/custom/base.yaml", "-c", "/custom/other.yaml"],
            "Config": {"Env": ["SYNAPSE_CONFIG_PATH=/data/unused.yaml"]},
        }
        self.assertEqual(config_paths(container, None), ["/custom/base.yaml", "/custom/other.yaml"])
        self.assertEqual(config_paths(container, ["/chosen.yaml"]), ["/chosen.yaml"])

    def test_summary_gets_loopback_and_never_exposes_secrets(self):
        summary = config_summary({
            "server_name": "example.test:8448", "listeners": [
                {"type": "http", "port": 9010, "bind_addresses": ["::1"], "resources": [{"names": ["client"]}]},
            ], "registration_shared_secret": "fixture",
        })
        self.assertEqual(summary["listener_url"], "http://[::1]:9010")
        self.assertNotIn("fixture", repr(summary))
        external = config_summary({"server_name": "example.test", "oidc_providers": [{"idp_id": "test"}]})
        self.assertTrue(external["external_login"])
        with self.assertRaises(ManagerError):
            config_summary({})

    def test_url_refuses_plain_remote_and_credentials(self):
        for url in ("http://example.test", "https://a:b@example.test", "https://example.test/?secret=1",
                    "https://example.test/#secret", "https://example.test:abc"):
            with self.subTest(url=url), self.assertRaises(ManagerError):
                validate_url(url)
        self.assertEqual(validate_url("http://[::1]:8008/"), "http://[::1]:8008")

    def test_file_preserves_spaces_and_rejects_public_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "secret"
            path.write_bytes(b" a b \r\n")
            path.chmod(0o600)
            self.assertEqual(private_text(path), " a b ")
            if os.name == "posix":
                path.chmod(0o644)
                with self.assertRaises(ManagerError):
                    private_text(path)
