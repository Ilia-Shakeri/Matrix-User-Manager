"""Command-line and interactive entry points."""

import argparse
import sys

from . import __version__
from .accounts import Accounts
from .docker import Docker, Target
from .runtime import ManagerError
from .terminal import confirm, secret, select, show


CHANGES = {
    "create": "Create account",
    "reset-password": "Reset password and sign out devices",
    "deactivate": "Deactivate account and remove devices and memberships",
    "reactivate": "Reactivate account",
    "lock": "Lock account",
    "unlock": "Unlock account",
    "suspend": "Suspend account",
    "unsuspend": "Unsuspend account",
}


def parser():
    root = argparse.ArgumentParser(description="Manage local accounts on a Docker-hosted Synapse server.")
    root.add_argument("--version", action="version", version=__version__)
    root.add_argument("--docker-context")
    root.add_argument("--container", help="Synapse container name or ID")
    root.add_argument("--config", action="append", help="Absolute Synapse config path or directory, repeatable")
    root.add_argument("--server-url", help="HTTPS or numeric loopback URL accessible from this host")
    root.add_argument("--token-file", help="Private file holding a Synapse administrator token")
    root.add_argument("--json", action="store_true", help="Print command results as JSON")
    commands = root.add_subparsers(dest="command")
    menu = commands.add_parser("menu", help="Open the interactive menu (default)")
    menu.add_argument("--ui", choices=("auto", "text", "whiptail"), default="auto")
    commands.add_parser("target", help="Show the resolved Docker container and server")
    users = commands.add_parser("list", help="Show a page of users")
    users.add_argument("--search")
    users.add_argument("--state", choices=("all", "active", "deactivated", "locked"), default="all")
    users.add_argument("--limit", type=int, default=25)
    users.add_argument("--cursor", type=int)
    commands.add_parser("info", help="Show account, devices and current room memberships").add_argument("user")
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


def apply_change(client, action, user, *, yes=False, admin=False, password_file=None, external_auth=False):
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
    if action == "create":
        return client.create(user_id, password, admin)
    return client.change(action, user_id, password=password, external_auth=external_auth)


def interactive(client, mode):
    actions = {"0": "Exit", "1": "List users", "2": "User details"}
    actions.update({str(index): CHANGES[action] for index, action in enumerate(CHANGES, 3)})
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
            elif choice in actions:
                action = tuple(CHANGES)[int(choice) - 3]
                user = input("User ID: ")
                admin = action == "create" and input("Grant administrator access? [y/N]: ").strip().lower() in ("y", "yes")
                external = action == "reactivate" and input("Use external login? [y/N]: ").strip().lower() in ("y", "yes")
                show(apply_change(client, action, user, admin=admin, external_auth=external))
            else:
                print("Choose a listed action.", file=sys.stderr)
        except ManagerError as error:
            print(str(error), file=sys.stderr)


def main(argv=None):
    root = parser()
    args = root.parse_args(argv)
    command = args.command or "menu"
    try:
        if command == "menu" and not sys.stdin.isatty():
            raise ManagerError("The menu needs a terminal; see --help for commands.", 2)
        if command == "list" and args.cursor is not None and args.cursor < 0:
            raise ManagerError("Use a nonnegative cursor from the previous page.", 2)
        target = Target.resolve(Docker(args.docker_context), args.container, args.config)
        if command == "target":
            show({
                "context": target.context, "container": target.container, "configs": target.configs,
                "server_url": args.server_url or target.metadata["listener_url"], **target.metadata,
            }, machine=args.json)
            return 0
        token = secret("Synapse administrator token", args.token_file)
        client = Accounts(target, token, args.server_url)
        client.verify_admin()
        if command == "menu":
            print(f"Target: {target.label} via {client.url}")
            interactive(client, getattr(args, "ui", "auto"))
        elif command == "list":
            show(client.list_page(size=args.limit, cursor=args.cursor, search=args.search, state=args.state), machine=args.json)
        elif command == "info":
            show(client.info(args.user), machine=args.json)
        else:
            show(apply_change(
                client, command, args.user, yes=args.yes, admin=getattr(args, "admin", False),
                password_file=getattr(args, "password_file", None), external_auth=getattr(args, "external_auth", False),
            ), machine=args.json)
        return 0
    except ManagerError as error:
        print(str(error), file=sys.stderr)
        return error.exit_code
    except (EOFError, KeyboardInterrupt):
        print("Stopped. Check account state if a change was in progress.", file=sys.stderr)
        return 3
