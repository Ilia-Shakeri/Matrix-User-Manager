"""Command-line and interactive entry points."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import PurePosixPath
import shutil
import sys
import time

from . import __version__
from .accounts import Accounts
from .audit import AuditLog
from .backups import BACKUP_DIRECTORY
from .dbcommands import database_command, interactive_database, postgres_destination
from .docker import Docker, Target, host_read
from .recovery import verify_saved_backup
from .transport import ManagerError, validate_url
from .terminal import Whiptail, choose_option, confirm, safe_text, secret, show, text_select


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
    doctor = commands.add_parser("doctor", help="Check the selected configuration, listener and client tools")
    doctor.add_argument("--check-database", action="store_true", help="Open the configured database read-only")
    doctor.add_argument("--allow-insecure-db", action="store_true",
                        help="Allow the database check on a trusted private PostgreSQL network")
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
    verify = commands.add_parser("verify-backup", help="Check an archive against its saved manifest")
    verify.add_argument("archive", help="Path to the backup archive")
    verify.add_argument("--manifest", help="Path to the manifest, defaulting to ARCHIVE.json")
    verify.add_argument("--restore-check", action="store_true", help="Check a disposable restore of a trusted backup")
    verify.add_argument("--timeout", type=int, default=300, help="Seconds per restore step")
    verify.add_argument("--pg-major", type=int, help="PostgreSQL major version for the disposable restore")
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


def apply_change(client, audit, action, user, *, yes=False, admin=False, password_file=None,
                 external_auth=False, screen=None):
    client.require_mutation_target()
    user_id = client.user_id(user, create=action == "create")
    if external_auth and password_file:
        raise ManagerError("Choose either an external login or a password file.", 2)
    if action in ("create", "reset-password", "reactivate") and not external_auth:
        client.require_local_passwords()
    extra = " as a server administrator" if admin else ""
    question = f"{CHANGES[action]} {user_id}{extra} on {client.target.label} via {client.url}?"
    if screen is not None and not yes:
        screen.confirm(question)
    else:
        confirm(question, yes)
    password = None
    if action in ("create", "reset-password", "reactivate") and not external_auth:
        password = secret("New password", password_file, repeat=True, screen=screen)
    with client.target.mutation_lock():
        client.verify_active_admin()
        with audit.track(action, client.target.label, actor=client.actor, user=user_id) as receipt:
            if action == "create":
                result = client.create(user_id, password, admin)
            else:
                result = client.change(action, user_id, password=password, external_auth=external_auth)
            receipt["result"] = result
            return result


def browse(client, screen, search, state):
    cursor = None
    page_number = 1
    while True:
        page = client.list_page(cursor=cursor, search=search, state=state, size=10 if screen else 25)
        next_cursor = page["next_token"]
        has_next = next_cursor is not None and next_cursor != cursor
        if screen:
            rows = {f"user-{index}": row for index, row in enumerate(page["users"])
                    if isinstance(row.get("name"), str)}
            choices = {key: f"{row['name']}{'  [admin]' if row.get('admin') else ''}"
                       for key, row in rows.items()}
            if has_next:
                choices["next"] = "Next page"
            title = f"Accounts  |  Page {page_number}"
            if not choices:
                screen.view(title, "No accounts match this filter.")
                return
            prompt = "Open an account to view its details." if rows else "No matches on this page."
            while (choice := screen.choose(title, prompt, choices)) in rows:
                profile = client.info(rows[choice]["name"])
                screen.view("Account details", json.dumps(profile, indent=2, ensure_ascii=False))
            if choice != "next":
                return
        else:
            show(page)
            if not has_next or input("Enter for next page, q to return: ").strip():
                return
        cursor = next_cursor
        page_number += 1


def database_label(target, sqlite_path):
    try:
        database = target.worker("database", sqlite_path=sqlite_path)
    except ManagerError as error:
        if error.kind == "multiple_databases":
            return "Multiple databases (backup and reports unavailable)"
        return "Database unavailable (see Database tools)"
    if database["type"] == "sqlite":
        return "SQLite: " + PurePosixPath(database["path"]).name
    return f"PostgreSQL: {database['dbname']} at {postgres_destination(database)}"


def show_menu_result(screen, value):
    if screen:
        screen.view("Result", json.dumps(value, indent=2, ensure_ascii=False))
    else:
        show(value)


def show_menu_error(screen, error):
    if screen:
        if error.exit_code != 3:
            detail = f"\n\n{json.dumps(error.result, indent=2)}" if error.result else ""
            screen.view("Action needs attention", str(error) + detail)
    else:
        print(str(error), file=sys.stderr)
        if error.result:
            show(error.result, file=sys.stderr)


def verify_menu_backup(docker, screen):
    try:
        archive = (screen.ask("Verify saved backup", "Backup archive path") if screen
                   else input("Backup archive path: ")).strip()
        if not archive:
            raise ManagerError("Enter the backup archive path.", 2)
        question = "Run a disposable restore check for this trusted backup?"
        restore = (screen.agree("Verify saved backup", question) if screen
                   else input(question + " [y/N]: ").strip().lower() in ("y", "yes"))
        show_menu_result(screen, verify_saved_backup(archive, restore_check=restore, docker=docker))
    except ManagerError as error:
        show_menu_error(screen, error)


def select_menu_target(docker, args, screen, *, switching=False):
    if args.container:
        target = Target.resolve(docker, args.container, args.config)
        return target, database_label(target, args.sqlite_path)
    candidates = docker.synapse_candidates()
    if len(candidates) == 1 and not switching:
        target = Target.resolve(docker, candidates[0], args.config)
        return target, database_label(target, args.sqlite_path)

    preview_docker = docker.with_deadline(time.monotonic() + 6)

    def preview(name):
        try:
            target = Target.resolve(preview_docker, name, args.config)
            label = database_label(target, args.sqlite_path)
            engine, separator, detail = label.partition(": ")
            if separator:
                return f"{engine} | {name} | {target.metadata['server_name']} | {detail}"
            return f"{engine.partition(' (')[0]} | {name} | {target.metadata['server_name']}"
        except ManagerError:
            return f"Check on open | {name}"

    names = {str(index): name for index, name in enumerate(candidates, 1)}
    with ThreadPoolExecutor(max_workers=4) as previews:
        labels = dict(zip(names, previews.map(preview, names.values())))
    labels["verify"] = "Verify saved backup"
    labels["other"] = "Other running containers"
    prompt = "Choose the server you want to manage." if names else "No Synapse detected. Choose a recovery or discovery option."

    while True:
        choice = choose_option(screen, "Select Synapse", prompt, labels, back="Back" if switching else "Exit")
        if choice is None:
            return None
        if choice == "verify":
            verify_menu_backup(docker, screen)
            continue
        try:
            if choice == "other":
                other = {name: name for _, name, _ in docker.running_containers() if name not in candidates}
                if not other:
                    raise ManagerError("There are no other running containers.", 2)
                name = choose_option(screen, "Other running containers", "Choose the container running Synapse.", other)
                if name is None:
                    continue
            else:
                name = names[choice]
            target = Target.resolve(docker, name, args.config)
            return target, database_label(target, args.sqlite_path)
        except ManagerError as error:
            show_menu_error(screen, error)


def open_menu_target(docker, args, screen, *, switching=False):
    while True:
        try:
            return select_menu_target(docker, args, screen, switching=switching)
        except ManagerError as error:
            choice = choose_option(screen, "Synapse unavailable", str(error), {
                "verify": "Verify saved backup",
                "retry": "Retry server discovery",
            }, back="Back" if switching else "Exit")
        if choice is None:
            return None
        if choice == "verify":
            verify_menu_backup(docker, screen)


def account_changes_available(target, server_url):
    return (bool(target.metadata["listener_url"]) and not server_url
            and not target.shared_network and not target.metadata["mas"])


def interactive(target, audit, args, screen, database_caption):
    actions = {"0": "Exit", "1": "List users", "2": "User details", "3": "Database backup", "4": "Read-only report"}
    writes_available = account_changes_available(target, args.server_url)
    if writes_available:
        actions.update({str(index): CHANGES[action] for index, action in enumerate(CHANGES, 5)})
    changes = {key: actions[key].partition(",")[0].partition(" and ")[0]
               for key in actions if int(key) >= 5}
    verify_choice = str(5 + len(CHANGES))
    actions[verify_choice] = "Verify saved backup"
    switch_choice = str(6 + len(CHANGES))
    actions[switch_choice] = "Change server"
    sections = {
        "accounts": ("Browse accounts", {"1": "Find accounts", "2": "Open account by ID"}),
        "changes": ("Manage access", changes),
        "database": ("Database tools", {key: actions[key] for key in ("3", "4", verify_choice)}),
    }
    if not writes_available:
        del sections["changes"]
    client = None

    def account_client():
        nonlocal client
        if client is None:
            token = secret("Synapse administrator token", args.token_file, screen=screen)
            selected = Accounts(target, token, args.server_url, args.sqlite_path)
            selected.verify_admin()
            client = selected
        return client

    section = None
    while True:
        if screen:
            if section is None:
                menu_items = {key: title for key, (title, _) in sections.items()}
                menu_items["switch"] = "Change server"
                section = screen.choose("Main menu", database_caption, menu_items, back="Exit")
                if section is None:
                    return
                if section == "switch":
                    return True
                continue
            title, menu_items = sections[section]
            choice = screen.choose(title, "Choose an action.", menu_items)
            if choice is None:
                section = None
                continue
        else:
            choice = text_select("Matrix User Manager", actions)
            title = "Matrix User Manager"

        def ask(prompt):
            return screen.ask(title, prompt) if screen else input(prompt + ": ")

        def agree(prompt):
            return screen.agree(title, prompt) if screen else input(prompt + " [y/N]: ").strip().lower() in ("y", "yes")

        try:
            if choice == "0":
                return
            if choice == switch_choice:
                return True
            if choice == "1":
                search = ask("Name search (Enter for all)").strip()
                states = {"all": "All accounts", "active": "Active accounts",
                          "deactivated": "Deactivated accounts", "locked": "Locked accounts"}
                state = (screen.choose(title, "Filter by account state.", states) if screen else
                         input("State (all/active/deactivated/locked): ").strip() or "all")
                if state is None:
                    continue
                if state not in {"all", "active", "deactivated", "locked"}:
                    raise ManagerError("Unknown account state.", 2)
                browse(account_client(), screen, search, state)
            elif choice == "2":
                show_menu_result(screen, account_client().info(ask("User ID")))
            elif choice in ("3", "4"):
                result = interactive_database(
                    target, audit, "backup" if choice == "3" else "report", args.sqlite_path,
                    ask, screen.confirm if screen else confirm, screen, actor=client.actor if client else None,
                )
                if result is not None:
                    show_menu_result(screen, result)
            elif choice == verify_choice:
                verify_menu_backup(target.docker, screen)
            elif choice in actions:
                action = tuple(CHANGES)[int(choice) - 5]
                user = ask("User ID")
                admin = action == "create" and agree("Grant administrator access?")
                external = action == "reactivate" and agree("Use external login?")
                show_menu_result(screen, apply_change(account_client(), audit, action, user, admin=admin,
                                                      external_auth=external, screen=screen))
            else:
                print("Choose a listed action.", file=sys.stderr)
        except ManagerError as error:
            show_menu_error(screen, error)


def run_menu(docker, audit, args, screen):
    selected = open_menu_target(docker, args, screen)
    while selected is not None:
        target, caption = selected
        if screen:
            screen.target = safe_text(target.label)
        else:
            print(f"Target: {safe_text(target.label)} | {safe_text(caption)}")
        if not interactive(target, audit, args, screen, caption):
            return

        # Target-specific overrides and credentials belong to the initial server only.
        new_args = argparse.Namespace(**vars(args))
        new_args.container = new_args.config = new_args.sqlite_path = None
        new_args.token_file = new_args.server_url = None
        if screen:
            screen.target = "Choose a Synapse server"
        replacement = open_menu_target(docker, new_args, screen, switching=True)
        if replacement is not None:
            args, selected = new_args, replacement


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
        docker = Docker(args.docker_context)
        if command == "verify-backup":
            result = verify_saved_backup(args.archive, manifest_path=args.manifest, restore_check=args.restore_check,
                                         timeout=args.timeout, pg_major=args.pg_major, docker=docker)
            show(result, machine=args.json)
            return 0
        if command == "menu":
            screen = Whiptail.open(getattr(args, "ui", "auto"), "Choose a Synapse server")
            run_menu(docker, audit, args, screen)
            return 0
        target = Target.resolve(docker, args.container, args.config)
        if command in ("target", "doctor"):
            result = {
                "context": target.context, "container": target.container, "configs": target.configs,
                "server_url": args.server_url or target.metadata["listener_url"], **target.metadata,
            }
            if command == "doctor":
                if args.allow_insecure_db and not args.check_database:
                    raise ManagerError("Use --allow-insecure-db with --check-database.", 2)
                result["python"] = sys.version.split()[0]
                result["local_postgres_client"] = {name: bool(shutil.which(name))
                                                   for name in ("psql", "pg_dump", "pg_restore")}
                result["account_changes"] = ("container_listener"
                                             if account_changes_available(target, args.server_url) else "unavailable")
                checks = target.worker("doctor", sqlite_path=args.sqlite_path, check_database=args.check_database,
                                       allow_insecure_db=args.allow_insecure_db)
                if args.server_url:
                    try:
                        reply = host_read({"url": args.server_url, "method": "GET",
                                           "path": "/_matrix/client/versions", "timeout": 5})
                        checks["listener"] = "reachable" if reply["status"] == 200 else "unexpected_response"
                    except ManagerError as error:
                        checks["listener"] = error.kind
                result["checks"] = checks
                show(result, machine=args.json)
                for check in (checks["database"], checks["database_connection"]):
                    if isinstance(check, dict) and "error" in check:
                        return check["error"]["code"]
                return int(checks["listener"] != "reachable")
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
        if command == "list":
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
