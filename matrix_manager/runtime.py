"""Small worker run with Synapse's Python interpreter inside its container."""

import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request


class ManagerError(Exception):
    """An error safe to show to the operator."""

    def __init__(self, message, exit_code=1):
        super().__init__(message)
        self.exit_code = exit_code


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
    except (OSError, http.client.HTTPException):
        note = " Check account state before retrying." if method != "GET" else ""
        raise ManagerError("Could not complete the Synapse request." + note) from None
    if len(data) > 8 * 1024 * 1024:
        raise ManagerError("Synapse response exceeded the size limit.")
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeError):
        if 200 <= status < 300:
            raise ManagerError("Synapse returned invalid JSON.") from None
        payload = {}
    if not isinstance(payload, dict):
        raise ManagerError("Synapse returned an unexpected response.")
    return {"status": status, "body": payload}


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
    return {
        "server_name": server_name,
        "listener_url": listener_url(config),
        "mas": bool(mas or legacy_mas),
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


def dispatch(request):
    action = request["action"]
    if action == "http":
        return synapse_request(**request["request"])
    config = load_config(request["config"])
    if action == "summary":
        return config_summary(config)
    if action == "registration_secret":
        return registration_secret(config)
    raise ManagerError("Unknown container operation.")


if __name__ == "__main__":
    try:
        result = dispatch(json.load(sys.stdin))
        json.dump({"result": result}, sys.stdout)
    except ManagerError as error:
        json.dump({"error": str(error), "exit_code": error.exit_code}, sys.stdout)
    except (ImportError, OSError, TypeError, ValueError, KeyError, AttributeError):
        json.dump({"error": "Container operation failed; check setup and dependencies."}, sys.stdout)
