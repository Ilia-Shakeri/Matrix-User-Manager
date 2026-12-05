"""Disposable integration tests run only when MATRIX_MANAGER_LIVE=1."""

import base64
from contextlib import suppress
import hashlib
import hmac
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.parse import quote
import uuid

from matrix_manager.accounts import Accounts
from matrix_manager.docker import Docker, Target
from matrix_manager.transport import ManagerError, synapse_request


SYNAPSE_IMAGE = os.getenv("MATRIX_MANAGER_SYNAPSE_IMAGE", "matrixdotorg/synapse:v1.166.0")
POSTGRES_IMAGE = os.getenv("MATRIX_MANAGER_POSTGRES_IMAGE", "postgres:16")
LAUNCHER = Path(__file__).resolve().parents[1] / "matrix_user_manager.sh"
DOMAIN = "matrix.test"
ADMIN = "test-admin"
ADMIN_PASS = "synthetic-admin-fixture"
SHARED = "synthetic-registration-fixture"
PG_PASS = r"synthetic:postgres\fixture"
REPORT_PASS = "synthetic-report-fixture"
JWT_SECRET = "matrix-manager-disposable-synapse-jwt-test"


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
        self.pg = self.name + "-postgres"
        self.network = self.name + "-network"
        self.image_alias = None
        directory = tempfile.TemporaryDirectory()
        case.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.directory = self.root / "synapse"
        self.directory.mkdir()
        case.addCleanup(self.cleanup)

    def cleanup(self):
        docker("rm", "-f", "-v", self.container, self.pg, check=False)
        docker("network", "rm", self.network, check=False)
        if self.image_alias:
            docker("image", "rm", self.image_alias, check=False)

    def start_postgres(self, tls=False, peer=False):
        docker("network", "create", self.network)
        options, server = [], ["postgres"]
        if peer:
            socket_directory = self.root / "postgres-socket"
            socket_directory.mkdir()
            socket_directory.chmod(0o777)
            options += ["--mount", f"type=bind,source={socket_directory},target=/fixture-socket"]
            server += ["-c", "unix_socket_directories=/var/run/postgresql,/fixture-socket"]
        if tls:
            certs = self.root / "postgres-tls"
            certs.mkdir(mode=0o700)
            subprocess.run([
                "openssl", "req", "-new", "-x509", "-nodes", "-days", "2",
                "-subj", f"/CN={self.pg}", "-addext", f"subjectAltName=DNS:{self.pg}",
                "-addext", "basicConstraints=critical,CA:TRUE",
                "-keyout", str(certs / "server.key"), "-out", str(certs / "server.crt"),
            ], capture_output=True, check=True, timeout=15)
            public = self.directory / "postgres-tls"
            public.mkdir()
            shutil.copyfile(certs / "server.crt", public / "server.crt")
            options += ["--mount", f"type=bind,source={certs},target=/data/postgres-tls,readonly",
                        "--entrypoint", "sh"]
            server += ["-c", "ssl=on", "-c", "ssl_key_file=/var/lib/postgresql/fixture.key",
                       "-c", "ssl_cert_file=/var/lib/postgresql/fixture.crt",
                       "-c", "ssl_ca_file=/var/lib/postgresql/fixture.crt"]
            server = ["-c", """
                set -eu
                install -o postgres -g postgres -m 0600 /data/postgres-tls/server.key /var/lib/postgresql/fixture.key
                install -m 0644 /data/postgres-tls/server.crt /var/lib/postgresql/fixture.crt
                exec /usr/local/bin/docker-entrypoint.sh "$@"
            """, "sh", *server]
        docker("run", "-d", "--name", self.pg, "--network", self.network,
               "--env", f"POSTGRES_PASSWORD={PG_PASS}", *options, POSTGRES_IMAGE, *server)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if b"accepting connections" in docker("exec", self.pg, "pg_isready", "-h", "127.0.0.1", check=False):
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("The test PostgreSQL server did not start.")
        self.psql("postgres", "CREATE DATABASE synapse ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C' TEMPLATE template0")

    def psql(self, database, sql):
        return docker("exec", self.pg, "psql", "-XAt", "--set", "ON_ERROR_STOP=1", "-U", "postgres", "-d", database, "-c", sql)

    def start(self, postgres=False, restore_from=None, jwt=False, tls=False, peer=False, labelled_image=False):
        config = {
            "server_name": DOMAIN, "report_stats": False, "public_baseurl": "http://127.0.0.1:8008/",
            "pid_file": "/data/homeserver.pid", "media_store_path": "/data/media_store",
            "signing_key_path": "/data/signing.key", "registration_shared_secret": SHARED,
            "trusted_key_servers": [], "suppress_key_server_warning": True,
            "listeners": [{"port": 8008, "type": "http", "tls": False, "resources": [{"names": ["client"]}]}],
            "database": {"name": "sqlite3", "args": {"database": "/data/homeserver.db"}},
        }
        if jwt:
            config["jwt_config"] = {"enabled": True, "secret": JWT_SECRET, "algorithm": "HS256"}
        network = []
        if postgres:
            self.start_postgres(tls, peer)
            network = ["--network", self.network]
            config["database"] = {"name": "psycopg2", "args": {
                "user": "postgres", "password": PG_PASS, "host": self.pg, "database": "synapse",
            }}
            if tls:
                config["database"]["args"].update(sslmode="verify-full", sslrootcert="/data/postgres-tls/server.crt")
            if peer:
                network += ["--mount", f"type=bind,source={self.root / 'postgres-socket'},target=/fixture-socket"]
                config["database"]["args"]["host"] = "/fixture-socket"
        if restore_from:
            if postgres:
                docker("exec", "-i", self.pg, "pg_restore", "--exit-on-error", "--no-owner", "--no-acl",
                       "-U", "postgres", "--dbname=synapse", data=Path(restore_from).read_bytes())
            else:
                shutil.copyfile(restore_from, self.directory / "homeserver.db")
        (self.directory / "homeserver.yaml").write_text(json.dumps(config), encoding="utf-8")
        labels = []
        if labelled_image:
            self.image_alias = self.name + ":synapse-fixture"
            docker("tag", SYNAPSE_IMAGE, self.image_alias)
            labels = ["--label", "matrix-manager.synapse=true"]
        docker(
            "run", "-d", "--name", self.container, "--publish", "127.0.0.1::8008", *network, *labels,
            "--env", f"UID={os.getuid()}", "--env", f"GID={os.getgid()}",
            "--mount", f"type=bind,source={self.directory},target=/data",
            self.image_alias or SYNAPSE_IMAGE, "run",
        )
        address = docker("port", self.container, "8008/tcp").decode().splitlines()[0]
        self.url = "http://" + address
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                if self.http("GET", "/_matrix/client/versions")["status"] == 200:
                    break
            except ManagerError:
                pass
            time.sleep(0.5)
        else:
            logs = docker("logs", self.container, check=False)
            raise RuntimeError(f"Synapse did not start: {logs.decode(errors='replace')[-3500:]}")
        if restore_from is None:
            Accounts(Target.resolve(Docker(), self.container), None).create(ADMIN, ADMIN_PASS, True)
        self.token_file = self.private("token", self.login(ADMIN, ADMIN_PASS)["body"]["access_token"])

    def add_postgres_auth_rule(self, rule, identity=""):
        docker("exec", self.pg, "sh", "-c", """
            set -eu
            pending=$(mktemp "$PGDATA/test-hba.XXXXXX")
            { printf '%s\n' "$1"; cat "$PGDATA/pg_hba.conf"; } > "$pending"
            chown postgres:postgres "$pending"
            mv "$pending" "$PGDATA/pg_hba.conf"
            if [ -n "$2" ]; then printf '%s\n' "$2" >> "$PGDATA/pg_ident.conf"; fi
        """, "sh", rule, identity)
        self.psql("postgres", "SELECT pg_reload_conf()")

    def configure_postgres_client_certificate(self, role):
        certs = self.root / "postgres-tls"
        public = self.directory / "postgres-tls"
        request = certs / "client.csr"
        client_key = public / "client.key"
        client_cert = public / "client.crt"
        extensions = certs / "client.ext"
        extensions.write_text("basicConstraints=critical,CA:FALSE\nextendedKeyUsage=clientAuth\n", encoding="utf-8")
        subprocess.run([
            "openssl", "req", "-new", "-nodes", "-subj", f"/CN={role}", "-keyout", str(client_key),
            "-out", str(request),
        ], capture_output=True, check=True, timeout=15)
        subprocess.run([
            "openssl", "x509", "-req", "-in", str(request), "-CA", str(certs / "server.crt"),
            "-CAkey", str(certs / "server.key"), "-set_serial", "2", "-days", "2",
            "-extfile", str(extensions), "-out", str(client_cert),
        ], capture_output=True, check=True, timeout=15)
        client_key.chmod(0o600)
        config_path = self.directory / "homeserver.yaml"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["database"]["args"].update(
            sslcert="/data/postgres-tls/client.crt", sslkey="/data/postgres-tls/client.key",
        )
        config_path.write_text(json.dumps(config), encoding="utf-8")
        return client_key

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

    def jwt_login(self, user):
        def encode(value):
            return base64.urlsafe_b64encode(value).rstrip(b"=")

        header = encode(b'{"alg":"HS256","typ":"JWT"}')
        now = int(time.time())
        claims = encode(json.dumps({"sub": user, "iat": now, "exp": now + 60}).encode())
        message = b".".join((header, claims))
        signature = encode(hmac.digest(JWT_SECRET.encode(), message, "sha256"))
        return self.http("POST", "/_matrix/client/v3/login", {
            "type": "org.matrix.login.jwt", "token": b".".join((message, signature)).decode(),
        })

    def options(self, authentication=True):
        options = ["--token-file", str(self.token_file)] if authentication else []
        return ["--container", self.container, *options]

    def cli(self, *args, expected=0, authentication=True, audit=None, endpoint=None):
        options = self.options(authentication)
        if audit:
            options += ["--audit-log", str(audit)]
        if endpoint:
            options += ["--server-url", endpoint]
        result = subprocess.run(
            [sys.executable, "-m", "matrix_manager", "--json", *options, *args],
            capture_output=True, text=True, timeout=60, check=False,
        )
        if result.returncode != expected:
            raise AssertionError(f"{args[0]} exit {result.returncode} wanted {expected}: {result.stderr}")
        return json.loads(result.stdout) if result.stdout else None

    def terminal(self, mode, *, columns=80, rows=24, inputs=None, steps=None, authentication=True, discover=False):
        import fcntl
        import pty
        import select
        import struct
        import termios

        pid, master = pty.fork()
        if pid == 0:
            try:
                fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
                os.chdir(self.directory)
                options = self.options(authentication)
                if discover:
                    options = options[2:]
                os.execvpe("bash", ["bash", str(LAUNCHER), *options, "menu", "--ui", mode],
                           {**os.environ, "TERM": "xterm"})
            finally:
                os._exit(127)
        if steps is None:
            steps = [(b"Main menu", b"\x1b")] if mode == "whiptail" else [(b"Choice:", inputs or b"0\n")]
        buffer = b""
        position = 0
        pending = iter(steps)
        step = next(pending, None)
        reaped = False
        deadline = time.monotonic() + 30
        try:
            while time.monotonic() < deadline:
                ready, _, _ = select.select([master], [], [], 0.2)
                if ready:
                    with suppress(OSError):
                        buffer += os.read(master, 8192)
                if step and (start := buffer.find(step[0], position)) != -1:
                    keys = step[1]
                    if isinstance(keys, tuple):
                        width, height, keys = keys
                        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))
                    os.write(master, keys)
                    position = start + len(step[0])
                    step = next(pending, None)
                done, status = os.waitpid(pid, os.WNOHANG)
                if done:
                    reaped = True
                    if step:
                        raise AssertionError(f"Terminal exited before {step[0]!r}: {buffer[-1500:]!r}")
                    return os.waitstatus_to_exitcode(status), buffer
            waiting = step[0] if step else "exit"
            raise AssertionError(f"{mode} menu stalled waiting for {waiting!r}: {buffer[-900:]!r}")
        finally:
            if not reaped:
                with suppress(ProcessLookupError):
                    os.killpg(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
            os.close(master)


@unittest.skipUnless(os.getenv("MATRIX_MANAGER_LIVE") == "1", "requires Docker and explicitly isolated fixtures")
class LiveAccounts(unittest.TestCase):
    def test_account_lifecycle_on_fresh_synapse(self):
        self.account_lifecycle(postgres=False)

    def test_account_lifecycle_on_postgres(self):
        self.account_lifecycle(postgres=True)

    def test_external_login_reactivation_and_explicit_read_endpoint(self):
        stack = Stack(self)
        stack.start(jwt=True)
        username = "external-member"
        initial = stack.jwt_login(username)
        self.assertEqual(initial["status"], 200)
        self.assertFalse(stack.cli("info", username, endpoint=stack.url)["account"]["deactivated"])
        stack.cli("deactivate", username, "--yes", endpoint=stack.url, expected=2)
        stack.cli("deactivate", username, "--yes")
        self.assertTrue(stack.cli("info", username)["account"]["deactivated"])
        self.assertNotEqual(stack.jwt_login(username)["status"], 200)
        stack.cli("reactivate", username, "--external-auth", "--yes")
        self.assertEqual(stack.jwt_login(username)["status"], 200)

    def account_lifecycle(self, postgres):
        stack = Stack(self)
        stack.start(postgres=postgres)
        doctor = stack.cli("doctor", authentication=False)
        self.assertEqual(doctor["checks"]["listener"], "reachable")
        self.assertEqual(doctor["checks"]["database"]["type"], "postgres" if postgres else "sqlite")
        target = stack.cli("target", authentication=False)
        self.assertEqual(target["server_name"], DOMAIN)
        initial = stack.private("first-password", "first ' fixture password")
        reset = stack.private("second-password", "second fixture password")
        username = "member"
        member = f"@{username}:{DOMAIN}"
        audit = stack.directory / "operations.jsonl"
        self.assertEqual(stack.cli("create", username, "--password-file", str(initial), "--yes", audit=audit)["user_id"], member)
        stack.cli("create", username, "--password-file", str(reset), "--admin", "--yes", expected=5, audit=audit)
        rows = [json.loads(line) for line in audit.read_text().splitlines()]
        self.assertEqual([row["status"] for row in rows], ["started", "succeeded", "started", "failed"])
        self.assertNotIn(initial.read_text(), audit.read_text())
        first = stack.login(username, initial.read_text())
        self.assertEqual(first["status"], 200)
        old_token = first["body"]["access_token"]
        room = stack.http("POST", "/_matrix/client/v3/createRoom", {"name": "Fixture room"}, token=old_token)
        self.assertEqual(room["status"], 200)
        room_id = room["body"]["room_id"]
        details = stack.cli("info", username)
        self.assertFalse(details["account"]["admin"])
        self.assertTrue(details["devices"])
        self.assertEqual(details["memberships"][room_id], "join")
        left = stack.http("POST", "/_matrix/client/v3/rooms/" + quote(room_id, safe="") + "/leave", {}, token=old_token)
        self.assertEqual(left["status"], 200)
        self.assertNotEqual(stack.cli("info", username)["memberships"].get(room_id), "join")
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
        deactivated = stack.cli("deactivate", username, "--yes")
        self.assertEqual(deactivated["room_departures"], "complete")
        self.assertTrue(stack.cli("info", username)["account"]["deactivated"])
        self.assertEqual(stack.cli("info", username)["devices"], [])
        stack.cli("reactivate", username, "--password-file", str(initial), "--yes")
        stack.cli("reactivate", username, "--password-file", str(reset), "--yes", expected=2)
        self.assertEqual(stack.login(username, initial.read_text())["status"], 200)
        stack.cli("info", "missing", expected=4)

    def test_real_terminal_launchers(self):
        stack = Stack(self)
        stack.start()
        (stack.directory / "matrix_manager.py").write_text("raise SystemExit(90)\n", encoding="utf-8")
        status, output = stack.terminal("text")
        self.assertEqual(status, 0)
        self.assertIn(b"Choice:", output)
        if shutil.which("whiptail"):
            token = stack.token_file.read_bytes()
            status, output = stack.terminal("whiptail", columns=56, rows=16, authentication=False, steps=[
                (b"Database tools", b"\x1bOB\x1bOB\r"),
                (b"Read-only report", b"\x1bOB\r"),
                (b"Custom SQL", b"\r"),
                (b"Report | Page 1", b"\t\r"),
                (b"Read-only report", b"\x1b"),
                (b"Database tools", b"\r"),
                (b"Open account by ID", b"\r"),
                (b"Name search", b"test-admin\r"),
                (b"Locked accounts", b"\r"),
                (b"Synapse administrator token", token + b"\r"),
                (f"@{ADMIN}:{DOMAIN}".encode(), b"\r"),
                (b"Account details", b"\t\r"),
                (b"Page 1", b"\x1b"),
                (b"Open account by ID", b"\x1b"),
                (b"Database tools", b"\x1b"),
            ])
            self.assertEqual(status, 0)
            self.assertIn(b"SQLite: homeserver.db", output)
            self.assertIn(b"Account details", output)
            self.assertIn(b"Report | Page 1", output)
            self.assertFalse(token in output, "Token was visible in the terminal transcript.")

    @unittest.skipUnless(shutil.which("whiptail"), "requires Whiptail")
    def test_whiptail_mutation_defaults_to_back(self):
        stack = Stack(self)
        stack.start()
        username = "fixture-" + "x" * 150
        status, output = stack.terminal("whiptail", columns=56, rows=16, steps=[
            (b"Database tools", b"\x1bOB\r"),
            (b"Create account", b"\r"),
            (b"User ID", username.encode() + b"\r"),
            (b"Grant administrator access", b"\r"),
            (b"<Confirm>", b"\r"),
            (b"Reactivate account", b"\x1b"),
            (b"Database tools", b"\x1b"),
        ])
        self.assertEqual(status, 0)
        self.assertIn(b"Confirm action", output)
        self.assertNotIn(b"New password", output)
        stack.cli("info", username, expected=4)

    def test_small_terminal_defaults_to_no_on_mutation(self):
        stack = Stack(self)
        stack.start()
        status, output = stack.terminal("auto", columns=40, inputs=b"x\n5\nnew-member\n\n\n0\n")
        self.assertEqual(status, 0)
        self.assertIn(b"Choose a listed action.", output)
        self.assertIn(b"Cancelled.", output)
        stack.cli("info", "new-member", expected=4)

    @unittest.skipUnless(shutil.which("whiptail"), "requires Whiptail")
    def test_whiptail_resumes_in_text_after_resize(self):
        stack = Stack(self)
        stack.start()
        status, output = stack.terminal("whiptail", authentication=False, steps=[
            (b"Database tools", (40, 14, b"\x1b")),
            (b"Choice:", b"0\n"),
        ])
        self.assertEqual(status, 0)
        self.assertIn(b"SQLite: homeserver.db", output)
        self.assertIn(b"0. Exit", output)

    @unittest.skipUnless(shutil.which("whiptail"), "requires Whiptail")
    def test_whiptail_can_verify_a_backup_when_the_target_is_absent(self):
        stack = Stack(self)
        archive = stack.directory / "recovery.sqlite3"
        with sqlite3.connect(archive) as connection:
            connection.execute("CREATE TABLE test (id INTEGER PRIMARY KEY)")
        payload = archive.read_bytes()
        archive.with_name(archive.name + ".json").write_text(json.dumps({
            "database": "sqlite", "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
        }), encoding="utf-8")
        status, output = stack.terminal("whiptail", authentication=False, steps=[
            (b"Retry server discovery", b"\r"),
            (b"Backup archive path", os.fsencode(archive) + b"\r"),
            (b"<No>", b"\r"),
            (b'"checksum": "matched"', b"\t\r"),
            (b"Retry server discovery", b"\x1b"),
        ])
        self.assertEqual(status, 0)
        self.assertNotIn(b"Synapse administrator token", output)

    def test_account_mutations_share_one_container_lock(self):
        stack = Stack(self)
        stack.start()
        first = Target.resolve(Docker(), stack.container)
        second = Target.resolve(Docker(), stack.container)
        with first.mutation_lock():
            with self.assertRaisesRegex(ManagerError, "Another account operation"):
                with second.mutation_lock():
                    self.fail("Another operation acquired the lock")
        with second.mutation_lock():
            pass

    def test_sqlite_report_and_online_backup(self):
        stack = Stack(self)
        stack.start()
        doctor = stack.cli("doctor", "--check-database", authentication=False)
        self.assertEqual(doctor["checks"]["database_connection"], "reachable")
        report = stack.cli("report", "SELECT name, admin FROM users WHERE admin = 1", authentication=False)
        self.assertEqual(report["rows"], [[f"@{ADMIN}:{DOMAIN}", 1]])
        destination = stack.directory / "archives"
        result = stack.cli("backup", "--directory", str(destination), authentication=False)
        self.assertTrue(result["verified"])
        checked = stack.cli("verify-backup", result["backup"], "--restore-check", authentication=False)
        self.assertEqual((checked["checksum"], checked["restore_check"]), ("matched", "passed"))
        with sqlite3.connect(Path(result["backup"])) as restored:
            self.assertEqual(restored.execute("SELECT name FROM users").fetchall(), [(f"@{ADMIN}:{DOMAIN}",)])
        recovered = Stack(self)
        recovered.start(restore_from=result["backup"])
        self.assertTrue(recovered.cli("info", ADMIN)["account"]["admin"])
        self.assertEqual(stack.http("GET", "/_matrix/client/versions")["status"], 200)

    def test_postgres_read_role_and_actual_archive_restore(self):
        stack = Stack(self)
        stack.start(postgres=True)
        password = stack.private("read-password", REPORT_PASS)
        pg_password = stack.private("pg-password", PG_PASS)
        stack.psql("synapse", f"CREATE ROLE matrix_report LOGIN PASSWORD '{REPORT_PASS}'")
        stack.psql("synapse", "GRANT SELECT (name, admin, deactivated, creation_ts, user_type) ON users TO matrix_report")
        query = "SELECT name FROM users WHERE admin = 1"
        result = stack.cli("report", query, "--db-read-user", "matrix_report", "--db-password-file", str(password),
                           "--allow-insecure-db", authentication=False)
        self.assertEqual(result["rows"], [[f"@{ADMIN}:{DOMAIN}"]])
        stack.cli("report", query, "--db-read-user", "postgres", authentication=False, expected=2)
        archive = stack.cli(
            "backup", "--directory", str(stack.directory / "archives"), "--pg-container", stack.pg,
            "--db-password-file", str(pg_password), "--allow-insecure-db", authentication=False,
        )
        self.assertTrue(archive["verified"])
        checked = stack.cli("verify-backup", archive["backup"], "--restore-check", authentication=False)
        self.assertEqual((checked["checksum"], checked["restore_check"]), ("matched", "passed"))
        manifest = json.loads(Path(archive["manifest"]).read_text())
        self.assertEqual(manifest["archive_integrity"], "checked")
        self.assertEqual(manifest["restore_test"], "not_run")
        self.assertEqual(manifest["sha256"], hashlib.sha256(Path(archive["backup"]).read_bytes()).hexdigest())
        recovered = Stack(self)
        recovered.start(postgres=True, restore_from=archive["backup"])
        self.assertEqual(recovered.psql("synapse", "SELECT name FROM users").decode(), f"@{ADMIN}:{DOMAIN}")
        self.assertTrue(recovered.cli("info", ADMIN)["account"]["admin"])

    def test_postgres_verified_tls_and_menu_discovery(self):
        stack = Stack(self)
        stack.start(postgres=True, tls=True)
        doctor = stack.cli("doctor", "--check-database", authentication=False)
        self.assertEqual(doctor["checks"]["database_connection"], "reachable")
        stack.psql("synapse", f"CREATE ROLE matrix_report LOGIN PASSWORD '{REPORT_PASS}'")
        stack.psql("synapse", "GRANT SELECT (name, admin, deactivated, creation_ts, user_type) ON users TO matrix_report")
        if shutil.which("whiptail"):
            other = Stack(self)
            other.start(labelled_image=True)
            choose_target = b"\r" if stack.container < other.container else b"\x1bOB\r"
            choose_other = b"\x1bOB\r" if stack.container < other.container else b"\r"
            status, output = stack.terminal("whiptail", columns=56, rows=16, authentication=False, discover=True, steps=[
                (b"Select Synapse", choose_target),
                (b"Database tools", b"\x1bOB\x1bOB\r"),
                (b"Read-only report", b"\x1bOB\r"),
                (b"Custom SQL", b"\r"),
                (b"PostgreSQL read role", b"matrix_report\r"),
                (b"Enter a password", b"\r"),
                (b"PostgreSQL password", REPORT_PASS.encode() + b"\r"),
                (f"@{ADMIN}:{DOMAIN}".encode(), b"\t\r"),
                (b"Read-only report", b"\x1b"),
                (b"Change server", b"\x1bOB\x1bOB\x1bOB\r"),
                (b"Select Synapse", choose_other),
                (b"SQLite: homeserver.db", b"\x1b"),
            ])
            self.assertEqual(status, 0)
            self.assertIn(b"PostgreSQL |", output)
            self.assertIn(b"SQLite |", output)
            self.assertIn(b"PostgreSQL: synapse", output)
            self.assertIn(b"SQLite: homeserver.db", output)
            self.assertNotIn(b"Synapse administrator token", output)
            self.assertFalse(REPORT_PASS.encode() in output, "PostgreSQL password was visible.")
        password = stack.private("pg-password", PG_PASS)
        archive = stack.cli("backup", "--directory", str(stack.directory / "archives"),
                            "--pg-container", stack.pg, "--db-password-file", str(password), authentication=False)
        self.assertTrue(archive["verified"])
        (stack.directory / "postgres-tls" / "server.crt").unlink()
        doctor = stack.cli("doctor", "--check-database", authentication=False, expected=1)
        self.assertEqual(doctor["checks"]["database_connection"]["error"]["code"], 1)

    def assert_passwordless_report(self, stack, role):
        result = stack.cli("report", "SELECT name FROM users", "--db-read-user", role,
                           "--db-no-password", authentication=False)
        self.assertEqual(result["rows"], [[f"@{ADMIN}:{DOMAIN}"]])
        if shutil.which("whiptail"):
            status, output = stack.terminal("whiptail", authentication=False, steps=[
                (b"Change server", b"\x1bOB\x1bOB\r"),
                (b"Read-only report", b"\x1bOB\r"),
                (b"Custom SQL", b"\r"),
                (b"PostgreSQL read role", role.encode() + b"\r"),
                (b"Enter a password", b"\x1bOB\r"),
                (f"@{ADMIN}:{DOMAIN}".encode(), b"\t\r"),
                (b"Read-only report", b"\x1b"),
                (b"Change server", b"\x1b"),
            ])
            self.assertEqual(status, 0)
            self.assertNotIn(b"PostgreSQL password", output)
            self.assertNotIn(b"Synapse administrator token", output)

    def test_postgres_report_with_client_certificate(self):
        stack = Stack(self)
        stack.start(postgres=True, tls=True)
        stack.psql("synapse", "CREATE ROLE matrix_cert LOGIN")
        stack.psql("synapse", "GRANT SELECT (name, admin, deactivated) ON users TO matrix_cert")
        key = stack.configure_postgres_client_certificate("matrix_cert")
        stack.add_postgres_auth_rule("hostssl synapse matrix_cert all cert")
        self.assert_passwordless_report(stack, "matrix_cert")
        key.unlink()
        stack.cli("report", "SELECT name FROM users", "--db-read-user", "matrix_cert",
                  "--db-no-password", authentication=False, expected=1)

    def test_postgres_report_with_unix_socket_peer_authentication(self):
        stack = Stack(self)
        stack.start(postgres=True, peer=True)
        stack.psql("synapse", "CREATE ROLE matrix_peer LOGIN")
        stack.psql("synapse", "GRANT SELECT (name, admin, deactivated) ON users TO matrix_peer")
        client_user = docker("exec", stack.container, "id", "-un").decode()
        stack.add_postgres_auth_rule("local synapse matrix_peer peer map=fixture", f"fixture {client_user} matrix_peer")
        self.assert_passwordless_report(stack, "matrix_peer")
