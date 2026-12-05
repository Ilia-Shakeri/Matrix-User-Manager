"""Identify the active Synapse database and run read-only operations."""

from contextlib import closing
import ipaddress
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import time

from .transport import ManagerError


POSTGRES_IDENTITY_SQL = (
    "SELECT json_build_array(system_identifier::text, current_database(), "
    "(SELECT oid::text FROM pg_catalog.pg_database WHERE datname=current_database()), "
    "host(inet_server_addr()), inet_server_port(), current_setting('server_version_num')::int, "
    "pg_is_in_recovery())::text FROM pg_catalog.pg_control_system()"
)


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
        raise ManagerError("Synapse is configured with multiple databases. Backup and reports require one database.",
                           2, kind="multiple_databases")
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


def postgres_application_options(config, settings):
    options = postgres_arguments(settings)
    if settings["user"]:
        options["user"] = settings["user"]
    auth = config["database"].get("args") or {}
    if "password" in auth:
        options["password"] = auth["password"]
    return options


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


def check_database_connection(config, settings, allow_insecure=False):
    if settings["type"] == "sqlite":
        try:
            with closing(sqlite_readonly(settings["path"])) as connection:
                validate_sqlite(connection)
        except sqlite3.Error:
            raise ManagerError("Cannot read the Synapse schema in the configured SQLite database.") from None
        return

    import psycopg2

    require_postgres_transport(settings, allow_insecure)
    try:
        with closing(psycopg2.connect(**postgres_application_options(config, settings), connect_timeout=5)) as connection:
            connection.set_session(readonly=True)
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout = '5s'")
                cursor.execute("SELECT name FROM public.users LIMIT 0")
    except psycopg2.Error:
        raise ManagerError("Cannot read the Synapse schema using the configured PostgreSQL connection.") from None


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
    options = postgres_application_options(config, settings)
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
