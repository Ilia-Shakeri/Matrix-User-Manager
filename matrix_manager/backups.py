"""Create and verify database backups without stopping Synapse."""

from contextlib import contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import uuid

from .runtime import ManagerError, sqlite_readonly, validate_sqlite


BACKUP_DIRECTORY = Path.home() / ".local" / "state" / "matrix-user-manager" / "backups"
PG_SHELL = """set -eu
umask 077
directory=$(mktemp -d)
trap 'rm -f -- "$directory/pgpass"; rmdir -- "$directory"' EXIT
trap 'exit 1' HUP INT TERM
cat > "$directory/pgpass"
env -i PATH="$PATH" HOME="${HOME:-/}" PGPASSFILE="$directory/pgpass" "$@"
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
            command, stdin=stdin, stdout=stdout, stderr=subprocess.DEVNULL,
            env=env, timeout=timeout, check=False,
        )
    except FileNotFoundError:
        raise ManagerError(f"Install the PostgreSQL client tool {command[0]} or use --pg-container.", 2) from None
    except subprocess.TimeoutExpired:
        raise ManagerError(f"{command[0]} timed out.") from None
    if result.returncode:
        raise ManagerError(f"{command[0]} failed (exit {result.returncode}). Check PostgreSQL settings and access.")


def dump_postgres(target, settings, output, timeout, *, client_container=None, user=None, password=None):
    role = user or settings["user"]
    if not role:
        raise ManagerError("Use --db-user for the PostgreSQL backup role.", 2)
    command = [
        "pg_dump", "--format=custom", "--no-password", "--lock-wait-timeout=5000",
        "--username", role, "--port", str(settings["port"]), "--dbname", settings["dbname"],
    ]
    if settings["host"]:
        command.extend(["--host", settings["host"]])
    credentials = pgpass(settings, role, password)
    options = pg_options(settings)
    if client_container:
        arguments = [f"{key}={value}" for key, value in options.items()]
        target.docker.run(
            ["exec", "-i", client_container, "sh", "-c", PG_SHELL, "sh", *arguments, *command],
            payload=credentials, output=output, timeout=timeout,
        )
    else:
        with tempfile.TemporaryDirectory(prefix="matrix-manager-") as directory:
            path = Path(directory) / "pgpass"
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(credentials)
            env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PG")}
            env.update(options, PGPASSFILE=str(path))
            host_command(command, timeout=timeout, env=env, stdout=output)


def verify_postgres(target, path, timeout, client_container=None):
    with path.open("rb", buffering=0) as stream:
        if stream.read(5) != b"PGDMP":
            raise ManagerError("PostgreSQL output is not a custom backup archive.")
        stream.seek(0)
        if client_container:
            target.docker.run(
                ["exec", "-i", client_container, "pg_restore", "--file=/dev/null"],
                stdin=stream, output=subprocess.DEVNULL, timeout=timeout,
            )
        else:
            host_command(["pg_restore", "--file=" + os.devnull], stdin=stream, timeout=timeout)


def backup(target, settings, directory=BACKUP_DIRECTORY, *, timeout=300, sqlite_path=None,
           pg_container=None, user=None, password=None):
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
            else:
                if target.worker("database") != settings:
                    raise ManagerError("The database target changed. Resolve the target again.", 2)
                dump_postgres(target, settings, stream, timeout, client_container=client, user=user, password=password)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            if kind == "sqlite":
                verify_sqlite(partial, timeout)
            else:
                verify_postgres(target, partial, timeout, client)
            size = partial.stat().st_size
            destination = partial.with_name(filename)
            os.replace(partial, destination)
    except OSError:
        raise ManagerError("Database backup failed while writing or verifying the archive.") from None
    return {"backup": str(destination), "bytes": size, "database": kind, "verified": True}
