"""Disposable integration tests run only when MATRIX_MANAGER_LIVE=1."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
import uuid

from matrix_manager.accounts import Accounts
from matrix_manager.runtime import synapse_request


SYNAPSE_IMAGE = os.getenv("MATRIX_MANAGER_SYNAPSE_IMAGE", "matrixdotorg/synapse:v1.166.0")
DOMAIN = "matrix.test"
ADMIN = "test-admin"
ADMIN_PASS = "synthetic-admin-fixture"
SHARED = "synthetic-registration-fixture"


def docker(*args, check=True, data=None):
    result = subprocess.run(
        ["docker", *args], input=data, capture_output=True, timeout=180, check=False,
    )
    if check and result.returncode:
        raise RuntimeError(f"Docker {args[0]} failed: {result.stderr.decode(errors='replace')}")
    return result.stdout.strip()


class Stack:
    def __init__(self, case):
        self.name = "matrix-manager-test-" + uuid.uuid4().hex[:12]
        self.container = self.name + "-synapse"
        self.directory = Path(case.enterContext(tempfile.TemporaryDirectory()))
        case.addCleanup(docker, "rm", "-f", "-v", self.container, check=False)

    def start(self):
        config = {
            "server_name": DOMAIN, "report_stats": False, "public_baseurl": "http://127.0.0.1:8008/",
            "pid_file": "/data/homeserver.pid", "media_store_path": "/data/media_store",
            "signing_key_path": "/data/signing.key", "registration_shared_secret": SHARED,
            "trusted_key_servers": [], "suppress_key_server_warning": True,
            "listeners": [{"port": 8008, "type": "http", "tls": False, "resources": [{"names": ["client"]}]}],
            "database": {"name": "sqlite3", "args": {"database": "/data/homeserver.db"}},
        }
        (self.directory / "homeserver.yaml").write_text(json.dumps(config), encoding="utf-8")
        docker(
            "run", "-d", "--name", self.container, "--publish", "127.0.0.1::8008",
            "--env", f"UID={os.getuid()}", "--env", f"GID={os.getgid()}",
            "--mount", f"type=bind,source={self.directory},target=/data",
            SYNAPSE_IMAGE, "run",
        )
        address = docker("port", self.container, "8008/tcp").decode().splitlines()[0]
        self.url = "http://" + address
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                if self.http("GET", "/_matrix/client/versions")["status"] == 200:
                    break
            except Exception:
                time.sleep(0.5)
        else:
            logs = docker("logs", self.container, check=False)
            raise RuntimeError(f"Synapse did not start: {logs.decode(errors='replace')[-3500:]}")
        local = SimpleNamespace(
            metadata={"server_name": DOMAIN, "mas": False, "local_passwords": True,
                      "listener_url": None},
            worker=lambda action: SHARED,
        )
        Accounts(local, None, self.url).create(ADMIN, ADMIN_PASS, True)
        self.token_file = self.private("token", self.login(ADMIN, ADMIN_PASS)["body"]["access_token"])

    def private(self, name, contents):
        path = self.directory / name
        path.write_text(contents, encoding="utf-8")
        path.chmod(0o600)
        return path

    def http(self, method, path, body=None, token=None):
        return synapse_request(self.url, method, path, token=token, body=body, timeout=3)

    def login(self, user, password):
        return self.http("POST", "/_matrix/client/v3/login", {
            "type": "m.login.password", "identifier": {"type": "m.id.user", "user": user},
            "password": password,
        })

    def cli(self, *args, expected=0, authentication=True):
        options = ["--token-file", str(self.token_file)] if authentication else []
        result = subprocess.run(
            [sys.executable, "-m", "matrix_manager", "--container", self.container, "--json", *options, *args],
            capture_output=True, text=True, timeout=60, check=False,
        )
        if result.returncode != expected:
            raise AssertionError(f"{args[0]} exit {result.returncode} wanted {expected}: {result.stderr}")
        return json.loads(result.stdout) if result.stdout else None


@unittest.skipUnless(os.getenv("MATRIX_MANAGER_LIVE") == "1", "requires Docker and explicitly isolated fixtures")
class LiveAccounts(unittest.TestCase):
    def test_account_lifecycle_on_fresh_synapse(self):
        stack = Stack(self)
        stack.start()
        target = stack.cli("target", authentication=False)
        self.assertEqual(target["server_name"], DOMAIN)
        initial = stack.private("first-password", "first ' fixture password")
        reset = stack.private("second-password", "second fixture password")
        username = "member"
        member = f"@{username}:{DOMAIN}"
        self.assertEqual(stack.cli("create", username, "--password-file", str(initial), "--yes")["user_id"], member)
        stack.cli("create", username, "--password-file", str(reset), "--admin", "--yes", expected=5)
        first = stack.login(username, initial.read_text())
        self.assertEqual(first["status"], 200)
        old_token = first["body"]["access_token"]
        details = stack.cli("info", username)
        self.assertFalse(details["account"]["admin"])
        self.assertTrue(details["devices"])
        page = stack.cli("list", "--limit", "1")
        self.assertIsNotNone(page["next_token"])
        self.assertNotEqual(page["users"], stack.cli("list", "--limit", "1", "--cursor", str(page["next_token"]))["users"])
        self.assertEqual(stack.cli("list", "--search", username)["users"][0]["name"], member)
        stack.cli("reset-password", username, "--password-file", str(reset), "--yes")
        self.assertEqual(stack.http("GET", "/_matrix/client/v3/account/whoami", token=old_token)["status"], 401)
        self.assertEqual(stack.login(username, reset.read_text())["status"], 200)
        stack.cli("lock", username, "--yes")
        self.assertTrue(stack.cli("info", username)["account"]["locked"])
        stack.cli("unlock", username, "--yes")
        stack.cli("suspend", username, "--yes")
        stack.cli("unsuspend", username, "--yes")
        stack.cli("deactivate", username, "--yes")
        self.assertTrue(stack.cli("info", username)["account"]["deactivated"])
        self.assertEqual(stack.cli("info", username)["devices"], [])
        stack.cli("reactivate", username, "--password-file", str(initial), "--yes")
        self.assertEqual(stack.login(username, initial.read_text())["status"], 200)
        stack.cli("info", "missing", expected=4)
