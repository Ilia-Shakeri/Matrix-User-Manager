"""Verify saved archives and restore trusted copies in disposable targets."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import uuid

from .backups import verify_sqlite
from .transport import ManagerError


POSTGRES_16_IMAGE = "postgres:16@sha256:1a6ab3f5345eb6dbe04a1349529caabdb0ab09293a09590fad07b2246bfa4b54"
ARCHIVE_HEADERS = {"sqlite": b"SQLite format 3\0", "postgres": b"PGDMP"}


@contextmanager
def read_regular_file(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ManagerError("Use a regular archive and manifest file.", 2)
        yield stream


def read_manifest(path):
    try:
        with read_regular_file(path) as stream:
            data = stream.read(65537)
        manifest = json.loads(data) if len(data) <= 65536 else None
    except (OSError, UnicodeError, ValueError):
        raise ManagerError("Cannot read the backup manifest.", 2) from None
    if (not isinstance(manifest, dict) or not isinstance(manifest.get("database"), str)
            or manifest["database"] not in ARCHIVE_HEADERS
            or type(manifest.get("bytes")) is not int or manifest["bytes"] <= 0
            or not isinstance(manifest.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", manifest["sha256"])):
        raise ManagerError("The backup manifest does not contain a supported archive type, size and SHA-256 digest.", 2)
    return manifest


def verify_archive(path, manifest, copy=None):
    digest, size = hashlib.sha256(), 0
    header = ARCHIVE_HEADERS[manifest["database"]]
    with read_regular_file(path) as source:
        if source.read(len(header)) != header:
            raise ManagerError("The archive header does not match its manifest.", 2)
        source.seek(0)
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            size += len(chunk)
            if size > manifest["bytes"]:
                raise ManagerError("The archive size does not match its manifest.", 2)
            digest.update(chunk)
            if copy is not None:
                copy.write(chunk)
    if size != manifest["bytes"] or digest.hexdigest() != manifest["sha256"]:
        raise ManagerError("The archive size or SHA-256 digest does not match its manifest.", 2)


def postgres_restore_image(manifest, pg_major=None):
    source = manifest.get("source")
    version = source.get("server_version") if isinstance(source, dict) else None
    if type(version) is not int or not 100000 <= version < 990000:
        raise ManagerError("The manifest needs a PostgreSQL server version for a restore check.", 2)
    source_major = version // 10000
    dump_major = source.get("pg_dump_major", source_major)
    if type(dump_major) is not int or not source_major <= dump_major <= 99:
        raise ManagerError("The manifest contains an invalid pg_dump version.", 2)
    major = pg_major if pg_major is not None else dump_major
    if not dump_major <= major <= 99:
        raise ManagerError(f"Choose PostgreSQL {dump_major} or newer for this restore check.", 2)
    return POSTGRES_16_IMAGE if major == 16 else f"postgres:{major}"


def cleanup_restore_container(docker, name, marker):
    try:
        container = json.loads(docker.run(["inspect", "--type", "container", name], timeout=8))[0]
    except ManagerError as error:
        if error.exit_code == 4:
            return
        raise
    if (container["Config"].get("Labels") or {}).get("matrix-manager.restore-check") != marker:
        raise ManagerError("Restore container identity changed.")
    docker.run(["rm", "--force", "--volumes", container["Id"]], timeout=15)


def restore_postgres(docker, path, manifest, timeout, pg_major):
    image = postgres_restore_image(manifest, pg_major)
    marker = uuid.uuid4().hex
    name = f"matrix-manager-restore-{marker[:12]}"
    try:
        docker.run([
            "run", "--detach", "--rm", "--network", "none", "--name", name,
            "--security-opt", "no-new-privileges", "--label", f"matrix-manager.restore-check={marker}",
            "--env", "POSTGRES_HOST_AUTH_METHOD=trust", image,
        ], timeout=timeout)
        deadline = time.monotonic() + min(timeout, 60)
        while time.monotonic() < deadline:
            try:
                docker.run(["exec", name, "pg_isready", "-h", "127.0.0.1"], timeout=5)
                break
            except ManagerError:
                time.sleep(0.5)
        else:
            raise ManagerError("The disposable PostgreSQL server did not become ready.")
        docker.run(["exec", name, "createuser", "-U", "postgres", "matrix_restore"], timeout=15)
        docker.run(["exec", name, "createdb", "-U", "postgres", "--owner=matrix_restore", "matrix_restore"], timeout=15)
        with path.open("rb") as stream:
            docker.run([
                "exec", "-i", name, "timeout", "-k", "2", str(timeout), "pg_restore", "--exit-on-error",
                "--single-transaction", "--no-owner", "--no-acl", "--no-tablespaces",
                "-U", "matrix_restore", "--dbname=matrix_restore",
            ], stdin=stream, timeout=timeout + 8)
        docker.run([
            "exec", name, "psql", "-X", "-v", "ON_ERROR_STOP=1", "-U", "matrix_restore", "-d", "matrix_restore",
            "-c", "SELECT name FROM public.users LIMIT 0",
            "-c", "SELECT user_id FROM public.profiles LIMIT 0",
            "-c", "SELECT version FROM public.schema_version LIMIT 0",
        ], timeout=15)
    finally:
        try:
            cleanup_restore_container(docker, name, marker)
        except ManagerError:
            raise ManagerError(f"Could not confirm cleanup of the restore container {name}.") from None


def verify_saved_backup(path, *, manifest_path=None, restore_check=False, docker=None, timeout=300, pg_major=None):
    if not 5 <= timeout <= 3600:
        raise ManagerError("Use a restore timeout between 5 and 3600 seconds.", 2)
    try:
        archive = Path(path).expanduser().absolute()
        sidecar = Path(manifest_path).expanduser().absolute() if manifest_path else archive.with_name(archive.name + ".json")
    except RuntimeError:
        raise ManagerError("Could not expand the home directory in the backup path.", 2) from None
    manifest = read_manifest(sidecar)
    if pg_major is not None and (not restore_check or manifest["database"] != "postgres"):
        raise ManagerError("Use --pg-major with a PostgreSQL restore check.", 2)
    try:
        if restore_check:
            with tempfile.TemporaryDirectory(prefix="matrix-manager-restore-") as directory:
                snapshot = Path(directory) / "archive"
                with snapshot.open("wb") as copy:
                    verify_archive(archive, manifest, copy)
                if manifest["database"] == "sqlite":
                    verify_sqlite(snapshot, timeout)
                else:
                    restore_postgres(docker, snapshot, manifest, timeout, pg_major)
        else:
            verify_archive(archive, manifest)
    except OSError:
        raise ManagerError("Could not read the backup or write the disposable restore copy.", 2) from None
    return {
        "backup": str(archive), "manifest": str(sidecar), "database": manifest["database"],
        "sha256": manifest["sha256"], "checksum": "matched",
        "restore_check": "passed" if restore_check else "not_run",
    }
