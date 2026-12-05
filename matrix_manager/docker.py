"""Resolve the Docker target and send requests over standard input."""

from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import queue
import re
import subprocess
import sys
import threading
import time
from zipfile import ZipFile

from .transport import ManagerError


WORKER_MODULES = ("__init__.py", "configuration.py", "database.py", "runtime.py", "transport.py")
WORKER_BOOTSTRAP = """
from pathlib import Path
import runpy
import sys
import tempfile

size = int(sys.stdin.buffer.readline(12))
if not 0 < size <= 262144:
    sys.exit(1)
archive = sys.stdin.buffer.read(size)
if len(archive) != size:
    sys.exit(1)
with tempfile.TemporaryDirectory(prefix="matrix-manager-worker-") as directory:
    package = Path(directory) / "worker.zip"
    package.write_bytes(archive)
    sys.path.insert(0, str(package))
    runpy.run_module("matrix_manager.runtime", run_name="__main__")
"""
CONTAINER_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
MUTATION_LOCK = """
import fcntl, os, stat, sys, tempfile, time
path = os.path.join(tempfile.gettempdir(), 'matrix-manager-mutation.lock')
fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
info = os.fstat(fd)
if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
    sys.exit(1)
deadline = time.monotonic() + 10
while True:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        if time.monotonic() >= deadline:
            print('busy', flush=True)
            sys.exit(0)
        time.sleep(0.1)
print('ready', flush=True)
sys.stdin.buffer.read(1)
"""


def decode_worker_reply(output):
    try:
        response = json.loads(output)
        if "error" in response:
            error = response["error"]
            raise ManagerError(error["message"], error["code"],
                               kind=error["kind"], outcome=error["outcome"], result=error.get("result"))
        return response["result"]
    except (ValueError, KeyError, TypeError):
        raise ManagerError("Unexpected response from the worker.", kind="invalid_response") from None


def process_error(operation, returncode, output):
    details = output.lower() if output else b""
    if returncode in {124, 137}:
        return ManagerError(f"{operation} reached its time limit.", kind="timeout")
    if any(fragment in details for fragment in (b"permission denied", b"access denied", b"authentication failed")):
        return ManagerError(f"{operation} denied access. Check permissions and credentials.", 6)
    if any(fragment in details for fragment in (b"connection refused", b"could not connect", b"could not translate host name",
                                                 b"cannot connect to the docker daemon")):
        return ManagerError(f"{operation} could not reach its target.", kind="connection")
    if any(fragment in details for fragment in (b"no such container", b"no such object")):
        return ManagerError(f"{operation} could not find the selected container.", 4)
    return ManagerError(f"{operation} failed (exit {returncode}). Check target and configuration.",
                        kind="process_exit")


@lru_cache(maxsize=1)
def worker_package():
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name in WORKER_MODULES:
            path = Path(__file__).with_name(name)
            archive.writestr("matrix_manager/" + name, path.read_bytes())
    package = buffer.getvalue()
    return str(len(package)).encode() + b"\n" + package


def worker_payload(request):
    return worker_package() + json.dumps(request).encode()


def host_read(request):
    payload = worker_payload({"action": "host_http", "request": request})
    try:
        completed = subprocess.run(
            [sys.executable, "-I", "-c", WORKER_BOOTSTRAP],
            input=payload, capture_output=True, timeout=40, check=False,
        )
    except subprocess.TimeoutExpired:
        raise ManagerError("The Synapse read reached its time limit.", kind="timeout") from None
    if completed.returncode:
        raise process_error("Synapse HTTP worker", completed.returncode, completed.stderr)
    return decode_worker_reply(completed.stdout)


class Docker:
    def __init__(self, context=None, *, deadline=None):
        self.context = context
        self.command = ["docker", "--context", context] if context else ["docker"]
        self.deadline = deadline

    def with_deadline(self, deadline):
        return Docker(self.context, deadline=deadline)

    def run(self, args, *, payload=None, stdin=None, output=subprocess.PIPE, timeout=30):
        if self.deadline is not None:
            timeout = min(timeout, self.deadline - time.monotonic())
            if timeout <= 0:
                raise ManagerError("The Docker preview reached its time limit.", kind="timeout")
        try:
            completed = subprocess.run(
                self.command + args, input=payload, stdin=stdin, stdout=output,
                stderr=subprocess.PIPE, timeout=timeout, check=False,
            )
        except FileNotFoundError:
            raise ManagerError("Docker CLI is required.", 2) from None
        except subprocess.TimeoutExpired:
            raise ManagerError("Docker operation timed out. Check server state before retrying.", kind="timeout") from None
        if completed.returncode:
            operation = next((name for name in ("pg_dump", "pg_restore") if name in args), args[0])
            raise process_error("Docker " + operation, completed.returncode, completed.stderr)
        return completed.stdout

    def inspect(self, name):
        if not CONTAINER_NAME.fullmatch(name):
            raise ManagerError("Invalid container name or ID.", 2)
        item = json.loads(self.run(["inspect", "--type", "container", name]))[0]
        if not item["State"]["Running"]:
            raise ManagerError("Selected container is stopped.", 2)
        return item

    def container_inventory(self):
        template = "\t".join((
            "{{json .ID}}", "{{json .Names}}", "{{json .Image}}",
            '{{json (.Label "com.docker.compose.service")}}',
            '{{json (.Label "matrix-manager.synapse")}}',
        ))
        rows = self.run(["ps", "--format", template]).decode().splitlines()
        for row in rows:
            container_id, name, image, service, marked = map(json.loads, row.split("\t"))
            image_name = image.split("@")[0].rsplit("/", 1)[-1].split(":")[0]
            yield container_id, name, image_name, service, marked

    def running_containers(self):
        for container_id, name, image, _, _ in self.container_inventory():
            yield container_id, name, image

    def synapse_candidates(self):
        known = {"synapse", "matrix-synapse"}
        return sorted(name for _, name, image, service, marked in self.container_inventory()
                      if image in known or service in known or marked == "true")

    def synapse(self, explicit=None):
        if explicit:
            return self.inspect(explicit)
        candidates = self.synapse_candidates()
        if len(candidates) != 1:
            names = ", ".join(candidates) or "none"
            raise ManagerError(f"Select the Synapse container with --container (candidates: {names}).", 2)
        return self.inspect(candidates[0])

    def worker(self, container_id, request, timeout=40):
        output = self.run(
            ["exec", "-i", container_id, "python3", "-I", "-c", WORKER_BOOTSTRAP],
            payload=worker_payload(request), timeout=timeout,
        )
        return decode_worker_reply(output)

    def stream_worker(self, container_id, request, output, timeout):
        self.run(
            ["exec", "-i", container_id, "python3", "-I", "-c", WORKER_BOOTSTRAP],
            payload=worker_payload(request), output=output, timeout=timeout,
        )

    @contextmanager
    def mutation_lock(self, container_id):
        try:
            process = subprocess.Popen(
                self.command + ["exec", "-i", container_id, "python3", "-c", MUTATION_LOCK],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
        except OSError:
            raise ManagerError("Could not start the account operation lock.") from None
        response = queue.Queue(maxsize=1)
        reader = threading.Thread(target=lambda: response.put(process.stdout.readline()), daemon=True)
        reader.start()
        try:
            try:
                status = response.get(timeout=15).strip()
            except queue.Empty:
                raise ManagerError("The account operation lock timed out.", 2) from None
            if status == b"busy":
                raise ManagerError("Another account operation is in progress. Try again after it completes.", 2)
            if status != b"ready":
                raise ManagerError("Could not acquire the account operation lock.")
            yield
        finally:
            with suppress(OSError):
                process.stdin.close()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            reader.join(timeout=1)
            process.stdout.close()


def config_paths(container, overrides):
    if overrides:
        paths = overrides
    else:
        paths = []
        args = iter(container.get("Args") or ())
        for value in args:
            if value in ("-c", "--config-path"):
                paths.append(next(args, ""))
            elif value.startswith("--config-path="):
                paths.append(value.partition("=")[2])
        if not paths:
            values = container["Config"].get("Env") or ()
            path = next((v.partition("=")[2] for v in values if v.startswith("SYNAPSE_CONFIG_PATH=")), None)
            directory = next((v.partition("=")[2] for v in values if v.startswith("SYNAPSE_CONFIG_DIR=")), "/data")
            paths = [path if path is not None else str(PurePosixPath(directory) / "homeserver.yaml")]
    if any(not path.startswith("/") for path in paths):
        raise ManagerError("Use --config with an absolute path inside the Synapse container.", 2)
    return paths


@dataclass(frozen=True)
class Target:
    docker: Docker
    context: str
    container_id: str
    container: str
    configs: list
    metadata: dict
    config_stamp: str
    shared_network: bool

    @classmethod
    def resolve(cls, docker, container_name=None, configs=None):
        context = docker.run(["context", "show"]).decode().strip()
        selected = docker.synapse(container_name)
        paths = config_paths(selected, configs)
        metadata = docker.worker(selected["Id"], {"action": "summary", "config": paths})
        config_stamp = metadata.pop("config_stamp")
        network = (selected.get("HostConfig") or {}).get("NetworkMode", "")
        shared_network = network == "host" or network.startswith("container:")
        return cls(docker, context, selected["Id"], selected["Name"].lstrip("/"), paths,
                   metadata, config_stamp, shared_network)

    def worker_request(self, action, **data):
        return {"action": action, "config": self.configs, "expected_stamp": self.config_stamp, **data}

    def worker(self, action, **data):
        return self.docker.worker(self.container_id, self.worker_request(action, **data))

    def mutation_lock(self):
        return self.docker.mutation_lock(self.container_id)

    @property
    def label(self):
        return f"{self.metadata['server_name']} ({self.context}/{self.container})"
