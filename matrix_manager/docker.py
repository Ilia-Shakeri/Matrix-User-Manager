"""Resolve the Docker target and send requests over standard input."""

from dataclasses import dataclass
import json
from pathlib import Path, PurePosixPath
import re
import subprocess

from .runtime import ManagerError


WORKER = Path(__file__).with_name("runtime.py")
CONTAINER_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")


class Docker:
    def __init__(self, context=None):
        self.command = ["docker", "--context", context] if context else ["docker"]

    def run(self, args, *, payload=None, stdin=None, output=subprocess.PIPE, timeout=30):
        try:
            completed = subprocess.run(
                self.command + args, input=payload, stdin=stdin, stdout=output,
                stderr=subprocess.DEVNULL, timeout=timeout, check=False,
            )
        except FileNotFoundError:
            raise ManagerError("Docker CLI is required.", 2) from None
        except subprocess.TimeoutExpired:
            raise ManagerError("Docker operation timed out. Check server state before retrying.") from None
        if completed.returncode:
            operation = next((name for name in ("pg_dump", "pg_restore") if name in args), args[0])
            raise ManagerError(f"Docker {operation} failed (exit {completed.returncode}). Check the target and access.")
        return completed.stdout

    def inspect(self, name):
        if not CONTAINER_NAME.fullmatch(name):
            raise ManagerError("Invalid container name or ID.", 2)
        item = json.loads(self.run(["inspect", "--type", "container", name]))[0]
        if not item["State"]["Running"]:
            raise ManagerError("Selected container is stopped.", 2)
        return item

    def synapse(self, explicit=None):
        if explicit:
            return self.inspect(explicit)
        rows = self.run(["ps", "--format", "{{.ID}}\t{{.Names}}\t{{.Image}}"]).decode().splitlines()
        candidates = []
        for row in rows:
            _, name, image = row.split("\t", 2)
            image_name = image.split("@")[0].rsplit("/", 1)[-1].split(":")[0]
            if image_name in {"synapse", "matrix-synapse"}:
                candidates.append(name)
        if len(candidates) != 1:
            names = ", ".join(candidates) or "none"
            raise ManagerError(f"Select the Synapse container with --container (candidates: {names}).", 2)
        return self.inspect(candidates[0])

    def worker(self, container_id, request, timeout=40):
        output = self.run(
            ["exec", "-i", container_id, "python3", "-c", WORKER.read_text(encoding="utf-8")],
            payload=json.dumps(request).encode(), timeout=timeout,
        )
        try:
            response = json.loads(output)
            if "error" in response:
                raise ManagerError(response["error"], response.get("exit_code", 1))
            return response["result"]
        except (ValueError, KeyError, TypeError):
            raise ManagerError("Unexpected response from the Synapse container.") from None

    def stream_worker(self, container_id, request, output, timeout):
        self.run(
            ["exec", "-i", container_id, "python3", "-c", WORKER.read_text(encoding="utf-8")],
            payload=json.dumps(request).encode(), output=output, timeout=timeout,
        )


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

    @classmethod
    def resolve(cls, docker, container_name=None, configs=None):
        context = docker.run(["context", "show"]).decode().strip()
        selected = docker.synapse(container_name)
        paths = config_paths(selected, configs)
        metadata = docker.worker(selected["Id"], {"action": "summary", "config": paths})
        return cls(docker, context, selected["Id"], selected["Name"].lstrip("/"), paths, metadata)

    def worker_request(self, action, **data):
        return {"action": action, "config": self.configs, "expected_server": self.metadata["server_name"], **data}

    def worker(self, action, **data):
        return self.docker.worker(self.container_id, self.worker_request(action, **data))

    @property
    def label(self):
        return f"{self.metadata['server_name']} ({self.context}/{self.container})"
