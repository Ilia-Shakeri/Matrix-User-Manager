"""Small worker run with Synapse's Python interpreter inside its container."""

import hashlib
import hmac
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request


POSTGRES_IDENTITY_SQL = (
    "SELECT json_build_array(system_identifier::text, current_database(), "
    "(SELECT oid::text FROM pg_catalog.pg_database WHERE datname=current_database()), "
    "host(inet_server_addr()), inet_server_port(), current_setting('server_version_num')::int, "
    "pg_is_in_recovery())::text FROM pg_catalog.pg_control_system()"
)


class ManagerError(Exception):
    """An error safe to show to the operator."""

    def __init__(self, message, exit_code=1, *, kind=None, outcome=None, result=None):
        super().__init__(message)
        self.exit_code = exit_code
        self.kind = kind or {1: "operation_failed", 2: "invalid_input", 3: "cancelled",
                             4: "not_found", 5: "conflict", 6: "access_denied",
                             7: "verification_incomplete"}.get(exit_code, "operation_failed")
        self.outcome = outcome or ("accepted" if exit_code == 7 else "failed")
        self.result = result

    def as_record(self):
        return {"message": str(self), "code": self.exit_code, "kind": self.kind,
                "outcome": self.outcome, "result": self.result}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def validate_url(url):
    try:
        parsed = urllib.parse.urlsplit(url)
        _ = parsed.port
    except ValueError:
        raise ManagerError("Invalid Synapse URL.", 2) from None
    if (parsed.scheme not in {"https", "http"} or not parsed.hostname
            or parsed.username is not None or parsed.query or parsed.fragment
            or re.search(r"[\x00-\x20\x7f\\]", url)):
        raise ManagerError("Use an HTTPS Synapse URL or loopback HTTP URL.", 2)
    if parsed.scheme == "http":
        try:
            loopback = ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ManagerError("Plain HTTP is allowed only on numeric loopback.", 2)
    return url.rstrip("/")


def synapse_request(url, method, path, token=None, body=None, timeout=30):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        headers["Content-Type"] = "application/json"
    address = validate_url(url) + path
    request = urllib.request.Request(
        address, data=None if body is None else json.dumps(body).encode(),
        headers=headers, method=method,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        try:
            response = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            data = response.read(8 * 1024 * 1024 + 1)
            status = response.code
            retry_after = response.headers.get("Retry-After")
    except (OSError, http.client.HTTPException) as error:
        note = " Check account state before retrying." if method != "GET" else ""
        kind = "timeout" if isinstance(error, TimeoutError) or isinstance(getattr(error, "reason", None), TimeoutError) else "connection"
        raise ManagerError("Could not complete the Synapse request." + note, kind=kind,
                           outcome="unknown" if method != "GET" else "failed") from None
    if len(data) > 8 * 1024 * 1024:
        raise ManagerError("Synapse response exceeded the size limit.", kind="invalid_response",
                           outcome="unknown" if method != "GET" else "failed")
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeError):
        if 200 <= status < 300:
            raise ManagerError("Synapse returned invalid JSON.", kind="invalid_response",
                               outcome="unknown" if method != "GET" else "failed") from None
        payload = {}
    if not isinstance(payload, dict):
        raise ManagerError("Synapse returned an unexpected response.", kind="invalid_response",
                           outcome="unknown" if method != "GET" else "failed")
    delay = payload.get("retry_after_ms")
    if retry_after and retry_after.isascii() and retry_after.isdigit() and len(retry_after) < 7:
        delay = int(retry_after) * 1000
    return {"status": status, "body": payload, "retry_after_ms": delay}


def load_config(paths):
    import yaml

    config = {}
    for location in paths:
        path = Path(location)
        candidates = sorted(path.glob("*.yaml")) if path.is_dir() else [path]
        if not candidates:
            raise ManagerError("A Synapse config directory has no YAML files.", 2)
        for candidate in candidates:
            try:
                data = yaml.safe_load(candidate.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, yaml.YAMLError):
                raise ManagerError("Cannot read a Synapse YAML file.", 2) from None
            if not isinstance(data, dict):
                raise ManagerError("Synapse config must contain YAML mappings.", 2)
            config.update(data)
    return config


def listener_url(config):
    for ipv6 in (False, True):
        for listener in config.get("listeners", ()):
            if (listener.get("type") != "http" or listener.get("tls")
                    or not any("client" in r.get("names", ()) for r in listener.get("resources", ()))):
                continue
            addresses = listener.get("bind_addresses") or ["0.0.0.0", "::"]
            matching = ("::", "::1") if ipv6 else ("0.0.0.0", "127.0.0.1")
            if any(address in matching for address in addresses):
                host = "[::1]" if ipv6 else "127.0.0.1"
                if isinstance(listener.get("port"), int):
                    return f"http://{host}:{listener['port']}"
    return None


def config_summary(config):
    server_name = config.get("server_name")
    if not isinstance(server_name, str) or not re.fullmatch(r"[a-zA-Z0-9.\[\]:-]+", server_name):
        raise ManagerError("Synapse config needs a valid server_name.", 2)
    validate_url("https://" + server_name)
    auth = config.get("password_config") or {}
    experimental = config.get("experimental_features") or {}
    mas = (config.get("matrix_authentication_service") or {}).get("enabled", False)
    legacy_mas = (experimental.get("msc3861") or {}).get("enabled", False)
    external = bool(config.get("oidc_providers") or config.get("password_providers") or any(
        (config.get(key) or {}).get("enabled") for key in ("oidc_config", "saml2_config", "cas_config", "jwt_config")
    ))
    return {
        "server_name": server_name,
        "listener_url": listener_url(config),
        "mas": bool(mas or legacy_mas),
        "external_login": external,
        "local_passwords": auth.get("enabled", True) is not False and auth.get("localdb_enabled", True),
    }


def registration_secret(config):
    secret = config.get("registration_shared_secret")
    path = config.get("registration_shared_secret_path")
    if path and not secret:
        try:
            secret = Path(path).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise ManagerError("Cannot read the Synapse registration secret.", 2) from None
    if not isinstance(secret, str) or not secret:
        raise ManagerError("Create requires a configured Synapse registration shared secret.", 2)
    return secret


def register_account(config, request):
    url = request["url"]
    path = "/_synapse/admin/v1/register"
    nonce = synapse_request(url, "GET", path)
    if nonce["status"] != 200:
        return nonce
    value = nonce["body"].get("nonce")
    if not isinstance(value, str) or not value:
        raise ManagerError("Synapse did not issue a registration nonce.")
    localpart, password, admin = request["localpart"], request["password"], request["admin"]
    fields = (value, localpart, password, "admin" if admin else "notadmin")
    digest = hmac.new(registration_secret(config).encode(), "\x00".join(fields).encode(), hashlib.sha1).hexdigest()
    return synapse_request(url, "POST", path, body={
        "nonce": value, "username": localpart, "password": password, "admin": admin, "mac": digest,
    })


def active_sqlite_path(configured, override=None):
    if not isinstance(configured, str) or not configured:
        raise ManagerError("Configure the active SQLite database in Synapse.", 2)
    path = Path(configured)
    try:
        if not path.is_absolute():
            path = Path("/proc/1/cwd").resolve(strict=True) / path
        path = path.resolve(strict=True)
        if not path.is_file():
            raise OSError("SQLite target is not a regular file")
        if override and (not Path(override).is_absolute() or not Path(override).samefile(path)):
            raise ManagerError("--sqlite-path must identify the active Synapse database.", 2)
        return path
    except OSError:
        raise ManagerError("Cannot verify the active SQLite database path.", 2) from None


def database_settings(config, sqlite_path=None):
    if config.get("databases"):
        raise ManagerError("Database operations require a single configured Synapse database.", 2)
    database = config.get("database") or {}
    settings = database.get("args") or {}
    engine = database.get("name")
    if engine == "sqlite3":
        path = active_sqlite_path(settings.get("database"), sqlite_path)
        attributes = path.stat()
        return {"type": "sqlite", "path": str(path), "file_id": [attributes.st_dev, attributes.st_ino]}
    if engine == "psycopg2":
        if sqlite_path:
            raise ManagerError("--sqlite-path can only be used with SQLite.", 2)
        if any(settings.get(key) or os.environ.get("PG" + key.upper()) for key in ("service", "hostaddr")):
            raise ManagerError("Specify the PostgreSQL target directly for reports and backups.", 2)
        name = settings.get("dbname") or settings.get("database") or os.environ.get("PGDATABASE")
        if not isinstance(name, str) or not name or "=" in name or "://" in name:
            raise ManagerError("Use a plain database name in the Synapse PostgreSQL config.", 2)
        try:
            port = int(settings.get("port") or os.environ.get("PGPORT") or 5432)
        except (ValueError, TypeError):
            raise ManagerError("PostgreSQL port must be a number.", 2) from None
        if not 1 <= port <= 65535:
            raise ManagerError("PostgreSQL port must be between 1 and 65535.", 2)
        connection_options = {
            key: settings.get(key) or os.environ.get("PG" + key.upper())
            for key in ("host", "user", "sslmode", "sslrootcert", "sslcert", "sslkey")
        }
        host = connection_options["host"]
        if host is not None and (not isinstance(host, str) or "," in host):
            raise ManagerError("Specify one PostgreSQL host for reports and backups.", 2)
        return {
            "type": "postgres", "dbname": name, "port": port, **connection_options,
        }
    raise ManagerError("Synapse must have an explicit SQLite or PostgreSQL database.", 2)


def local_postgres_host(host):
    if not host or host == "localhost" or host.startswith(("/", "@")):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def require_postgres_transport(settings, allow_insecure=False):
    if not local_postgres_host(settings["host"]) and settings.get("sslmode") != "verify-full" and not allow_insecure:
        raise ManagerError("Set PostgreSQL sslmode to verify-full or explicitly allow a trusted private network.", 2)


def postgres_arguments(settings):
    return {key: value for key, value in settings.items() if key not in {"type", "user"} and value is not None}


def postgres_identity(settings, user, password, allow_insecure):
    import psycopg2

    require_postgres_transport(settings, allow_insecure)
    try:
        connection = psycopg2.connect(**postgres_arguments(settings), user=user, password=password or "", connect_timeout=5)
        try:
            connection.set_session(readonly=True)
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout = '5s'")
                cursor.execute(POSTGRES_IDENTITY_SQL)
                return json.loads(cursor.fetchone()[0])
        finally:
            connection.close()
    except psycopg2.Error:
        raise ManagerError("Cannot verify the source PostgreSQL identity. Check the backup role and its pg_control_system access.") from None


def sqlite_readonly(path, seconds=5):
    connection = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=seconds)
    connection.execute("PRAGMA query_only=ON")
    return connection


def validate_sqlite(connection):
    connection.execute("SELECT name, admin, password_hash FROM users LIMIT 0")
    connection.execute("SELECT user_id FROM profiles LIMIT 0")
    connection.execute("SELECT version FROM schema_version LIMIT 0")


def wait_for_sqlite_profile_index(config, sqlite_path=None, timeout=30):
    database = config.get("database") or {}
    if database.get("name") != "sqlite3":
        return
    filename = active_sqlite_path((database.get("args") or {}).get("database"), sqlite_path)
    try:
        connection = sqlite_readonly(filename)
    except sqlite3.Error:
        raise ManagerError("Cannot verify the SQLite database before reactivation.", 2) from None
    try:
        profile_columns = connection.execute("SELECT name FROM pragma_table_info('profiles')").fetchall()
        if ("full_user_id",) not in profile_columns:
            raise ManagerError("The SQLite profiles table is not ready for reactivation.", 2)
        deadline = time.monotonic() + timeout
        while True:
            index = connection.execute(
                "SELECT 1 FROM pragma_index_list('profiles') AS idx "
                "JOIN pragma_index_info(idx.name) AS col WHERE idx.[unique] = 1 AND idx.partial = 0 "
                "GROUP BY idx.name HAVING COUNT(*) = 1 AND MAX(col.name) = 'full_user_id' LIMIT 1"
            ).fetchone()
            if index:
                return
            if time.monotonic() >= deadline:
                raise ManagerError("Wait for Synapse to finish its SQLite profile index before reactivating the account.", 2)
            time.sleep(0.5)
    finally:
        connection.close()


def wait_for_postgres_profile_index(config, timeout=30):
    import psycopg2

    settings = database_settings(config)
    auth = (config["database"].get("args") or {})
    options = postgres_arguments(settings)
    if settings["user"]:
        options["user"] = settings["user"]
    if "password" in auth:
        options["password"] = auth["password"]
    deadline = time.monotonic() + timeout
    try:
        connection = psycopg2.connect(**options, connect_timeout=5)
        try:
            connection.set_session(readonly=True, autocommit=True)
            with connection.cursor() as cursor:
                cursor.execute("SET statement_timeout = '2s'")
                while True:
                    cursor.execute(
                        "SELECT 1 FROM pg_catalog.pg_index i "
                        "JOIN pg_catalog.pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=i.indkey[0] "
                        "WHERE i.indrelid=to_regclass('public.profiles') AND a.attname='full_user_id' "
                        "AND i.indisunique AND i.indisvalid AND i.indisready AND i.indnkeyatts=1 "
                        "AND i.indpred IS NULL AND i.indexprs IS NULL LIMIT 1"
                    )
                    if cursor.fetchone():
                        return
                    if time.monotonic() >= deadline:
                        raise ManagerError("Wait for Synapse to finish its PostgreSQL profile index before reactivating the account.", 2)
                    time.sleep(0.5)
        finally:
            connection.close()
    except psycopg2.Error:
        raise ManagerError("Cannot verify the PostgreSQL profiles table before reactivation.", 2) from None


def sqlite_backup(path, timeout):
    deadline = time.monotonic() + timeout

    def progress(_status, _remaining, _total):
        if time.monotonic() > deadline:
            raise ManagerError("SQLite backup timed out.")

    with tempfile.TemporaryDirectory(prefix="matrix-manager-") as directory:
        filename = Path(directory) / "backup.db"
        source = sqlite_readonly(path)
        destination = sqlite3.connect(filename)
        try:
            validate_sqlite(source)
            source.backup(destination, pages=256, progress=progress, sleep=0.1)
            destination.execute("PRAGMA journal_mode=DELETE")
        finally:
            destination.close()
            source.close()
        with filename.open("rb") as stream:
            shutil.copyfileobj(stream, sys.stdout.buffer, length=1024 * 1024)


def sqlite_report(path, report):
    connection = sqlite_readonly(path)
    deadline = time.monotonic() + 5
    connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
    try:
        validate_sqlite(connection)
        return connection.execute(report["statement"], report["parameters"]).fetchall()
    finally:
        connection.close()


def postgres_report(settings, report, user, password, allow_insecure=False):
    import psycopg2

    if not user or user == settings["user"]:
        raise ManagerError("Select a dedicated PostgreSQL read role.", 2)
    require_postgres_transport(settings, allow_insecure)
    try:
        connection = psycopg2.connect(**postgres_arguments(settings), user=user, password=password or "", connect_timeout=5)
        try:
            connection.set_session(readonly=True)
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout = '5s'")
                cursor.execute("SET LOCAL lock_timeout = '2s'")
                cursor.execute("SET LOCAL search_path TO pg_catalog, public")
                cursor.execute(
                    "SELECT current_database(), session_user, "
                    "(rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls) "
                    "FROM pg_catalog.pg_roles WHERE rolname = session_user"
                )
                if cursor.fetchone() != (settings["dbname"], user, False):
                    raise ManagerError("PostgreSQL connection did not match the database and restricted role.", 2)
                statement = report["statement"].replace(" FROM users", " FROM public.users").replace("?", "%s")
                cursor.execute(statement, report["parameters"])
                return cursor.fetchall()
        finally:
            connection.close()
    except psycopg2.Error:
        raise ManagerError("PostgreSQL report failed. Check the read role, database and timeout.") from None


def dispatch(request):
    action = request["action"]
    if action == "host_http":
        if request["request"]["method"] != "GET":
            raise ManagerError("Host requests are limited to read operations.", 2)
        return synapse_request(**request["request"])
    config = load_config(request["config"])
    stamp = hashlib.sha256(json.dumps(config, sort_keys=True, default=str).encode()).hexdigest()
    if request.get("expected_stamp") is not None and stamp != request["expected_stamp"]:
        raise ManagerError("The selected Synapse configuration changed. Resolve the target again.", 2)
    if action == "summary":
        return {**config_summary(config), "config_stamp": stamp}
    if action in {"http", "register"}:
        url = request["request"]["url"] if action == "http" else request["url"]
        if url != listener_url(config):
            raise ManagerError("The selected listener does not match the Synapse configuration.", 2)
        if action == "http":
            return synapse_request(**request["request"])
        return register_account(config, request)
    if action == "reactivation_readiness":
        if (config.get("database") or {}).get("name") == "psycopg2":
            return wait_for_postgres_profile_index(config)
        return wait_for_sqlite_profile_index(config, request.get("sqlite_path"))
    if action == "doctor":
        result = {"runtime": sys.version.split()[0], "listener": "unknown",
                  "postgres_client": {name: bool(shutil.which(name)) for name in ("psql", "pg_dump", "pg_restore")}}
        url = listener_url(config)
        if url:
            try:
                status = synapse_request(url, "GET", "/_matrix/client/versions", timeout=5)["status"]
                result["listener"] = "reachable" if status == 200 else "unexpected_response"
            except ManagerError as error:
                result["listener"] = error.kind
        try:
            result["database"] = database_settings(config, request.get("sqlite_path"))
        except ManagerError as error:
            result["database"] = {"error": error.as_record()}
        return result
    settings = database_settings(config, request.get("sqlite_path"))
    if action == "database":
        return settings
    if action == "postgres_identity":
        if settings != request["database"] or settings["type"] != "postgres":
            raise ManagerError("The PostgreSQL target changed. Resolve the target again.", 2)
        return postgres_identity(settings, request["user"], request.get("password"), request.get("allow_insecure", False))
    if action == "report":
        if settings != request["database"]:
            raise ManagerError("The database target changed. Resolve the target again.", 2)
        report = request["report"]
        if settings["type"] == "sqlite":
            rows = sqlite_report(settings["path"], report)
        else:
            rows = postgres_report(settings, report, request.get("user"), request.get("password"),
                                   request.get("allow_insecure", False))
        limit = report["limit"]
        truncated = len(rows) > limit
        return {"columns": report["columns"], "rows": rows[:limit], "truncated": truncated,
                "next_offset": report.get("offset", 0) + limit if truncated else None}
    raise ManagerError("Unknown container operation.")


def worker_main():
    binary = False
    try:
        request = json.load(sys.stdin)
        action = request["action"]
        binary = action == "sqlite_backup"
        if hasattr(signal, "SIGALRM"):
            mutating = action == "register" or (
                action == "http" and request["request"]["method"] != "GET"
            )

            def expired(_signal, _frame):
                raise ManagerError("The operation reached its time limit.", kind="timeout",
                                   outcome="unknown" if mutating else "failed")

            signal.signal(signal.SIGALRM, expired)
            signal.alarm(request["timeout"] if binary else 35)
        if binary:
            settings = dispatch({**request, "action": "database"})
            if settings != request["database"] or settings["type"] != "sqlite":
                raise ManagerError("The SQLite database target changed.", 2)
            sqlite_backup(settings["path"], request["timeout"])
        else:
            sys.stdout.write(json.dumps({"result": dispatch(request)}))
    except ManagerError as error:
        if binary:
            sys.exit(124 if error.kind == "timeout" else error.exit_code)
        json.dump({"error": error.as_record()}, sys.stdout)
    except (ImportError, OSError, TypeError, ValueError, KeyError, AttributeError, sqlite3.Error):
        if binary:
            sys.exit(1)
        json.dump({"error": ManagerError("Worker operation failed. Check setup and dependencies.").as_record()}, sys.stdout)
    finally:
        if hasattr(signal, "SIGALRM"):
            signal.alarm(0)


if __name__ == "__main__":
    worker_main()
