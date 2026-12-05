"""Dispatch requests inside the selected container or a host read worker."""

import hashlib
import hmac
import json
import shutil
import signal
import sqlite3
import sys

from .configuration import config_summary, listener_url, load_config, registration_secret
from .database import (check_database_connection, database_settings, postgres_identity, postgres_report, sqlite_backup, sqlite_report,
                       wait_for_postgres_profile_index, wait_for_sqlite_profile_index)
from .transport import ManagerError, synapse_request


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
        result = {"runtime": sys.version.split()[0], "listener": "unavailable", "database_connection": "not_checked",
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
        else:
            if request.get("check_database"):
                try:
                    check_database_connection(config, result["database"], request.get("allow_insecure_db", False))
                    result["database_connection"] = "reachable"
                except ManagerError as error:
                    result["database_connection"] = {"error": error.as_record()}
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
