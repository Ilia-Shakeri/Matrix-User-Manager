"""Resolve Synapse configuration inside the selected container."""

from pathlib import Path
import re

from .transport import ManagerError, validate_url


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
