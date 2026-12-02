"""Command-line and interactive entry points."""

import argparse
import os
import shutil
import sys

from . import __version__
from .accounts import Accounts
from .audit import AuditLog
from .backups import BACKUP_DIRECTORY, backup
from .docker import Docker, Target
from .reports import run_report
from .database import local_postgres_host
from .transport import ManagerError, validate_url
from .terminal import confirm, secret, select, show


CHANGES = {
    "create": "Create account",
    "reset-password": "Reset password and sign out devices",
    "deactivate": "Deactivate account, revoke sessions and remove devices, their keys and linked identifiers",
    "reactivate": "Reactivate account",
    "lock": "Lock account",
    "unlock": "Unlock account",
    "suspend": "Suspend account",
    "unsuspend": "Unsuspend account",
}


class CommandParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)


def parser():
    root = CommandParser(description="Manage local accounts on a Docker-hosted Synapse server.")
    root.add_argument("--version", action="version", version=__version__)
    root.add_argument("--docker-context")
    root.add_argument("--container", help="Synapse container name or ID")
    root.add_argument("--config", action="append", help="Absolute Synapse config path or directory, repeatable")
    root.add_argument("--sqlite-path", help="Override the absolute path of the active SQLite database")
    root.add_argument("--server-url", help="Read-only HTTPS or numeric loopback endpoint accessible from this host")
    root.add_argument("--token-file", help="Private file holding a Synapse administrator token")
    root.add_argument("--audit-log", help="Append operation outcomes to a private JSON lines file")
    root.add_argument("--json", action="store_true", help="Print command results as JSON")
    commands = root.add_subparsers(dest="command")
    menu = commands.add_parser("menu", help="Open the interactive menu (default)")
    menu.add_argument("--ui", choices=("auto", "text", "whiptail"), default="auto")
    target = commands.add_parser("target", help="Show the resolved Docker container and server")
    target.add_argument("--database", action="store_true", help="Include the configured database target")
    commands.add_parser("doctor", help="Check the selected configuration, listener and client tools")
    users = commands.add_parser("list", help="Show a page of users")
    users.add_argument("--search")
    users.add_argument("--state", choices=("all", "active", "deactivated", "locked"), default="all")
    users.add_argument("--limit", type=int, default=25)
    users.add_argument("--cursor", type=int)
    info = commands.add_parser("info", help="Show account, devices and current room memberships")
    info.add_argument("user")
    info.add_argument("--include-private", action="store_true", help="Include private account and device fields")
    report = commands.add_parser("report", help="Run a restricted, read-only SQL user report")
    report.add_argument("query", nargs="?", help="SELECT columns FROM users with optional filters")
    report.add_argument("--db-read-user", help="Dedicated PostgreSQL read role")
    report.add_argument("--offset", type=int, default=0, help="Offset from the previous report page")
    archive = commands.add_parser("backup", help="Write and verify a compressed PostgreSQL or SQLite backup")
    archive.add_argument("--directory", default=BACKUP_DIRECTORY)
    archive.add_argument("--timeout", type=int, default=300, help="Seconds per backup or verification step")
    archive.add_argument("--pg-container", help="Container with pg_dump and pg_restore instead of host tools")
    archive.add_argument("--db-user", help="Override the configured Synapse PostgreSQL backup role")
    for operation in (report, archive):
        operation.add_argument("--allow-insecure-db", action="store_true", help="Allow unverified PostgreSQL transport on a trusted private network")
        auth = operation.add_mutually_exclusive_group()
        auth.add_argument("--db-password-file", help="Private PostgreSQL password file")
        auth.add_argument("--db-no-password", action="store_true", help="Use PostgreSQL peer or certificate authentication")
    for action, label in CHANGES.items():
        operation = commands.add_parser(action, help=label)
        operation.add_argument("user")
        operation.add_argument("--yes", action="store_true")
        if action in ("create", "reset-password", "reactivate"):
            operation.add_argument("--password-file", help="Private file holding the new password")
        if action == "create":
            operation.add_argument("--admin", action="store_true")
        if action == "reactivate":
            operation.add_argument("--external-auth", action="store_true", help="Reactivate for an external login provider")
    return root


def apply_change(client, audit, action, user, *, yes=False, admin=False, password_file=None, external_auth=False):
    client.require_mutation_target()
    user_id = client.user_id(user, create=action == "create")
    if external_auth and password_file:
        raise ManagerError("Choose either an external login or a password file.", 2)
    if action in ("create", "reset-password", "reactivate") and not external_auth:
        client.require_local_passwords()
    extra = " as a server administrator" if admin else ""
    confirm(f"{CHANGES[action]} {user_id}{extra} on {client.target.label} via {client.url}?", yes)
    password = None
    if action in ("create", "reset-password", "reactivate") and not external_auth:
        password = secret("New password", password_file, repeat=True)
    with client.target.mutation_lock():
        client.verify_active_admin()
        with audit.track(action, client.target.label, actor=client.actor, user=user_id) as receipt:
            if action == "create":
                result = client.create(user_id, password, admin)
            else:
                result = client.change(action, user_id, password=password, external_auth=external_auth)
            receipt["result"] = result
            return result


def database_command(target, audit, command, args, *, db=None, actor=None):
    if db is None:
        db = target.worker("database", sqlite_path=args.sqlite_path)
    if db["type"] == "sqlite" and (args.db_password_file or args.db_no_password or args.allow_insecure_db
            or getattr(args, "db_user", None) or getattr(args, "db_read_user", None)
            or getattr(args, "pg_container", None)):
        raise ManagerError("PostgreSQL options require a PostgreSQL target.", 2)
    if command == "report":
        query = args.query
        if query is None:
            if not sys.stdin.isatty():
                raise ManagerError("Supply the report query in command mode.", 2)
            query = input("SELECT query: ")
        if db["type"] == "postgres" and (not args.db_read_user or args.db_read_user == db["user"]):
            raise ManagerError("Reports require a dedicated PostgreSQL role (--db-read-user).", 2)
        password = database_password(db, args)
        with audit.track(command, target.label, actor=actor):
            return run_report(
                target, query, db, sqlite_path=args.sqlite_path, user=args.db_read_user, password=password,
                allow_insecure=args.allow_insecure_db, offset=args.offset,
            )
    password = database_password(db, args)
    with audit.track(command, target.label, actor=actor) as receipt:
        result = backup(
            target, db, args.directory, timeout=args.timeout, sqlite_path=args.sqlite_path,
            pg_container=args.pg_container, user=args.db_user, password=password,
            allow_insecure=args.allow_insecure_db,
        )
        receipt["result"] = result
        return result


def database_password(db, args):
    if db["type"] == "postgres" and not args.db_no_password:
        return secret("PostgreSQL password", args.db_password_file)
    return None


def interactive_database(client, audit, command, sqlite_path):
    target = client.target
    db = target.worker("database", sqlite_path=sqlite_path)
    args = argparse.Namespace(
        sqlite_path=sqlite_path, db_password_file=None, db_no_password=False, allow_insecure_db=False,
        db_read_user=None, db_user=None, pg_container=None, query=None, offset=0,
        directory=BACKUP_DIRECTORY, timeout=300,
    )
    if command == "report":
        args.query = input("SELECT query: ")
        if db["type"] == "postgres":
            args.db_read_user = input("PostgreSQL read role: ").strip()
    else:
        directory = input(f"Backup directory [{BACKUP_DIRECTORY}]: ").strip()
        args.directory = directory or BACKUP_DIRECTORY
        if db["type"] == "postgres":
            args.pg_container = input("PostgreSQL client container (Enter for host): ").strip() or None
            args.db_user = input("PostgreSQL backup role (Enter for configured owner): ").strip() or None
        confirm(f"Back up the {db['type']} database on {target.label}?")
    if db["type"] == "postgres" and not local_postgres_host(db["host"]) and db.get("sslmode") != "verify-full":
        confirm("Use the configured PostgreSQL connection on a trusted private network?")
        args.allow_insecure_db = True
    return database_command(target, audit, command, args, db=db, actor=client.actor)


def interactive(client, audit, mode, sqlite_path=None):
    actions = {"0": "Exit", "1": "List users", "2": "User details", "3": "Database backup", "4": "Read-only report"}
    actions.update({str(index): CHANGES[action] for index, action in enumerate(CHANGES, 5)})
    while True:
        choice = select("Matrix User Manager", actions, mode)
        try:
            if choice == "0":
                return
            if choice == "1":
                search = input("Name search (Enter for all): ").strip()
                state = input("State (all/active/deactivated/locked): ").strip() or "all"
                if state not in {"all", "active", "deactivated", "locked"}:
                    raise ManagerError("Unknown account state.", 2)
                cursor = None
                while True:
                    page = client.list_page(cursor=cursor, search=search, state=state)
                    show(page)
                    next_cursor = page["next_token"]
                    if next_cursor is None or next_cursor == cursor or input("Enter for next page, q to return: ").strip():
                        break
                    cursor = next_cursor
            elif choice == "2":
                show(client.info(input("User ID: ")))
            elif choice in ("3", "4"):
                show(interactive_database(client, audit, "backup" if choice == "3" else "report", sqlite_path))
            elif choice in actions:
                action = tuple(CHANGES)[int(choice) - 5]
                user = input("User ID: ")
                admin = action == "create" and input("Grant administrator access? [y/N]: ").strip().lower() in ("y", "yes")
                external = action == "reactivate" and input("Use external login? [y/N]: ").strip().lower() in ("y", "yes")
                show(apply_change(client, audit, action, user, admin=admin, external_auth=external))
            else:
                print("Choose a listed action.", file=sys.stderr)
        except ManagerError as error:
            print(str(error), file=sys.stderr)


def main(argv=None):
    root = parser()
    args = root.parse_args(argv)
    command = args.command or "menu"
    audit = AuditLog(args.audit_log)
    try:
        if command == "menu" and not sys.stdin.isatty():
            raise ManagerError("The menu needs a terminal. See --help for commands.", 2)
        if command == "list" and args.cursor is not None and args.cursor < 0:
            raise ManagerError("Use a nonnegative cursor from the previous page.", 2)
        if args.server_url:
            args.server_url = validate_url(args.server_url)
        target = Target.resolve(Docker(args.docker_context), args.container, args.config)
        if command in ("target", "doctor"):
            result = {
                "context": target.context, "container": target.container, "configs": target.configs,
                "server_url": args.server_url or target.metadata["listener_url"], **target.metadata,
            }
            if command == "doctor":
                result["python"] = sys.version.split()[0]
                result["local_postgres_client"] = {name: bool(shutil.which(name))
                                                   for name in ("psql", "pg_dump", "pg_restore")}
                result["account_changes"] = ("container_listener" if target.metadata["listener_url"]
                                             and not target.shared_network else "unavailable")
                result["checks"] = target.worker("doctor", sqlite_path=args.sqlite_path)
            elif args.database:
                result["database"] = target.worker("database", sqlite_path=args.sqlite_path)
            show(result, machine=args.json)
            return 0
        if command in ("backup", "report"):
            show(database_command(target, audit, command, args), machine=args.json)
            return 0
        token = secret("Synapse administrator token", args.token_file)
        client = Accounts(target, token, args.server_url, args.sqlite_path)
        client.verify_admin()
        if command == "menu":
            print(f"Target: {target.label} via {client.url}")
            interactive(client, audit, getattr(args, "ui", "auto"), args.sqlite_path)
        elif command == "list":
            show(client.list_page(size=args.limit, cursor=args.cursor, search=args.search, state=args.state), machine=args.json)
        elif command == "info":
            show(client.info(args.user, include_private=args.include_private), machine=args.json)
        else:
            show(apply_change(
                client, audit, command, args.user, yes=args.yes, admin=getattr(args, "admin", False),
                password_file=getattr(args, "password_file", None), external_auth=getattr(args, "external_auth", False),
            ), machine=args.json)
        return 0
    except ManagerError as error:
        if args.json:
            show({"error": error.as_record()}, machine=True, file=sys.stderr)
        else:
            print(str(error), file=sys.stderr)
            if error.result:
                show(error.result, file=sys.stderr)
        return error.exit_code
    except BrokenPipeError:
        try:
            with open(os.devnull, "w") as sink:
                os.dup2(sink.fileno(), sys.stdout.fileno())
        except OSError:
            pass
        print("Output was closed. Check the operation outcome before retrying.", file=sys.stderr)
        return 7
    except (EOFError, KeyboardInterrupt):
        print("Stopped. Check account state if a change was in progress.", file=sys.stderr)
        return 3
