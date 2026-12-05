"""Create and verify database backups without stopping Synapse."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
import uuid

from . import __version__
from .docker import process_error
from .database import (POSTGRES_IDENTITY_SQL, local_postgres_host, require_postgres_transport,
                       sqlite_readonly, validate_sqlite)
from .transport import ManagerError


BACKUP_DIRECTORY = Path.home() / ".local" / "state" / "matrix-user-manager" / "backups"
PG_SHELL = """set -eu
umask 077
seconds="$1"
shift
directory=$(mktemp -d)
trap 'rm -f -- "$directory/pgpass"; rmdir -- "$directory"' EXIT
trap 'exit 1' HUP INT TERM
cat > "$directory/pgpass"
timeout -k 2 "$seconds" env -i PATH="$PATH" HOME="${HOME:-/}" PGPASSFILE="$directory/pgpass" "$@"
"""


@contextmanager
def temporary_archive(directory):
    try:
        directory = Path(directory).expanduser().resolve()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix" and directory.stat().st_mode & 0o022:
            raise ManagerError("Backup directory must not be writable by other users.", 2)
        descriptor, name = tempfile.mkstemp(prefix=".matrix-backup-", suffix=".partial", dir=directory)
    except OSError:
        raise ManagerError("Cannot create a private backup file.", 2) from None
    path = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            yield path, stream
    finally:
        path.unlink(missing_ok=True)


def verify_sqlite(path, timeout=60):
    deadline = time.monotonic() + timeout
    try:
        connection = sqlite_readonly(path.resolve())
        try:
            connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            validate_sqlite(connection)
            if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ManagerError("SQLite backup did not pass its integrity check.")
        finally:
            connection.close()
    except sqlite3.Error:
        raise ManagerError("SQLite backup could not be verified.") from None


def pgpass(settings, user, password):
    if password is None:
        return b""
    host = settings["host"] or "localhost"
    if host.startswith("/"):
        host = "localhost"
    fields = [host, str(settings["port"]), settings["dbname"], user, password]
    if any(field is None or any(c in str(field) for c in ("\r", "\n", "\x00")) for field in fields):
        raise ManagerError("PostgreSQL connection has an invalid credential field.", 2)
    escaped = [str(field).replace("\\", "\\\\").replace(":", "\\:") for field in fields]
    return (":".join(escaped) + "\n").encode()


def pg_options(settings):
    options = {"PGCONNECT_TIMEOUT": "5"}
    for key in ("sslmode", "sslrootcert", "sslcert", "sslkey"):
        if settings.get(key) is not None:
            options["PG" + key.upper()] = str(settings[key])
    return options


def host_command(command, *, timeout, env=None, stdin=None, stdout=subprocess.DEVNULL):
    try:
        result = subprocess.run(
            command, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE,
            env=env, timeout=timeout, check=False,
        )
    except FileNotFoundError:
        raise ManagerError(f"Install the PostgreSQL client tool {command[0]} or use --pg-container.", 2) from None
    except subprocess.TimeoutExpired:
        raise ManagerError(f"{command[0]} timed out.", kind="timeout") from None
    if result.returncode:
        raise process_error(command[0], result.returncode, result.stderr)
    return result.stdout


def pg_command(target, command, credentials, options, timeout, *, client_container=None, output=subprocess.PIPE):
    if client_container:
        arguments = [f"{key}={value}" for key, value in options.items()]
        return target.docker.run(
            ["exec", "-i", client_container, "sh", "-c", PG_SHELL, "sh", str(timeout), *arguments, *command],
            payload=credentials, output=output, timeout=timeout + 8,
        )
    else:
        with tempfile.TemporaryDirectory(prefix="matrix-manager-") as directory:
            path = Path(directory) / "pgpass"
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(credentials)
            env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PG")}
            env.update(options, PGPASSFILE=str(path))
            return host_command(command, timeout=timeout, env=env, stdout=output)


def postgres_client_version(target, name, client):
    output = pg_command(target, [name, "--version"], b"", {}, 10, client_container=client)
    version = re.search(rb"PostgreSQL\)\s+(\d+)", output)
    if not version:
        raise ManagerError("Unable to read the PostgreSQL client version.", 2)
    return int(version[1])


def dump_postgres(target, settings, output, timeout, *, client_container=None, user=None, password=None,
                  allow_insecure=False):
    role = user or settings["user"]
    if not role:
        raise ManagerError("Use --db-user for the PostgreSQL backup role.", 2)
    if local_postgres_host(settings["host"]) and client_container != target.container_id:
        raise ManagerError("A local PostgreSQL address requires pg_dump in the selected Synapse container.", 2)
    require_postgres_transport(settings, allow_insecure)
    source = target.worker("postgres_identity", database=settings, user=role, password=password,
                           allow_insecure=allow_insecure)
    if not isinstance(source, list) or len(source) != 7:
        raise ManagerError("Unexpected PostgreSQL source identity.")
    connect = ["--username", role, "--port", str(settings["port"]), "--dbname", settings["dbname"]]
    if settings["host"]:
        connect.extend(["--host", settings["host"]])
    credentials = pgpass(settings, role, password)
    options = pg_options(settings)
    if source[3]:
        options["PGHOSTADDR"] = source[3]
    probe = ["psql", "-XAt", "--no-password", "--set", "ON_ERROR_STOP=1", "-c", POSTGRES_IDENTITY_SQL, *connect]

    def verify_destination():
        response = pg_command(target, probe, credentials, options, 10, client_container=client_container)
        try:
            identity = json.loads(response)
        except (ValueError, TypeError):
            raise ManagerError("Cannot verify the PostgreSQL backup client target.") from None
        if identity != source:
            raise ManagerError("The PostgreSQL backup client reached a different database or server.", 2)

    verify_destination()
    dump_version = postgres_client_version(target, "pg_dump", client_container)
    restore_version = postgres_client_version(target, "pg_restore", client_container)
    if dump_version < source[5] // 10000 or restore_version < dump_version:
        raise ManagerError("Select pg_dump and pg_restore versions compatible with the source PostgreSQL server.", 2)
    pg_command(
        target, ["pg_dump", "--format=custom", "--no-password", "--lock-wait-timeout=5000", *connect],
        credentials, options, timeout, client_container=client_container, output=output,
    )
    verify_destination()
    return {"database": source[1], "cluster": source[0], "database_id": source[2],
            "server_version": source[5], "pg_dump_major": dump_version}


def verify_postgres(target, path, timeout, client_container=None):
    with path.open("rb", buffering=0) as stream:
        if stream.read(5) != b"PGDMP":
            raise ManagerError("PostgreSQL output is not a custom backup archive.")
        stream.seek(0)
        if client_container:
            target.docker.run(
                ["exec", "-i", client_container, "timeout", "-k", "2", str(timeout), "pg_restore", "--file=/dev/null"],
                stdin=stream, output=subprocess.DEVNULL, timeout=timeout + 8,
            )
        else:
            host_command(["pg_restore", "--file=" + os.devnull], stdin=stream, timeout=timeout)


def backup_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sync_directory(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def backup(target, settings, directory=BACKUP_DIRECTORY, *, timeout=300, sqlite_path=None,
           pg_container=None, user=None, password=None, allow_insecure=False):
    if not 5 <= timeout <= 3600:
        raise ManagerError("Use a backup timeout between 5 and 3600 seconds.", 2)
    kind = settings["type"]
    suffix = "sqlite3" if kind == "sqlite" else "dump"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    filename = f"synapse-{kind}-{stamp}-{uuid.uuid4().hex[:12]}.{suffix}"
    client = target.docker.inspect(pg_container)["Id"] if pg_container else None
    try:
        with temporary_archive(directory) as (partial, stream):
            if kind == "sqlite":
                request = target.worker_request("sqlite_backup", database=settings, sqlite_path=sqlite_path, timeout=timeout)
                target.docker.stream_worker(target.container_id, request, stream, timeout + 5)
                source = {"database": settings["path"], "file_id": settings.get("file_id")}
            else:
                if target.worker("database") != settings:
                    raise ManagerError("The database target changed. Resolve the target again.", 2)
                source = dump_postgres(target, settings, stream, timeout, client_container=client, user=user,
                                       password=password, allow_insecure=allow_insecure)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            if kind == "sqlite":
                verify_sqlite(partial, timeout)
            else:
                verify_postgres(target, partial, timeout, client)
            size = partial.stat().st_size
            destination = partial.with_name(filename)
            manifest = destination.with_name(destination.name + ".json")
            receipt = {
                "backup": str(destination), "manifest": str(manifest), "bytes": size, "database": kind,
                "verified": True, "archive_integrity": "checked", "restore_test": "not_run",
                "sha256": backup_digest(partial), "source": source, "container_id": target.container_id,
                "created_at": stamp, "manager_version": __version__,
            }
            with temporary_archive(destination.parent) as (pending_manifest, manifest_stream):
                manifest_stream.write((json.dumps(receipt, indent=2) + "\n").encode())
                manifest_stream.flush()
                os.fsync(manifest_stream.fileno())
                manifest_stream.close()
                os.replace(partial, destination)
                try:
                    os.replace(pending_manifest, manifest)
                    sync_directory(destination.parent)
                except OSError:
                    manifest.unlink(missing_ok=True)
                    destination.unlink(missing_ok=True)
                    raise
    except OSError:
        raise ManagerError("Database backup failed while writing or verifying the archive.") from None
    return receipt
