"""Database commands and the guided report and backup flows."""

from argparse import Namespace
from contextlib import suppress
import shutil
import sys

from .backups import BACKUP_DIRECTORY, backup
from .database import local_postgres_host
from .reports import run_report
from .terminal import choose_option, safe_text, secret
from .transport import ManagerError


POSTGRES_TOOLS = ("psql", "pg_dump", "pg_restore")
REPORT_PRESETS = {
    "all": ("All accounts", "SELECT name, admin, deactivated FROM users LIMIT 20"),
    "admins": ("Administrators", "SELECT name, deactivated FROM users WHERE admin = 1 LIMIT 20"),
    "deactivated": ("Deactivated accounts", "SELECT name FROM users WHERE deactivated = 1 LIMIT 20"),
    "custom": ("Custom SQL", None),
}


def postgres_destination(db):
    host, port = db["host"], db["port"]
    if not host or host.startswith(("/", "@")):
        return f"socket {host or '(default)'}, port {port}"
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def database_password(db, args, screen=None):
    if db["type"] == "postgres" and not args.db_no_password:
        return secret("PostgreSQL password", args.db_password_file, screen=screen)
    return None


def report_role(db, args):
    if db["type"] == "postgres" and (not args.db_read_user or args.db_read_user == db["user"]):
        raise ManagerError("Reports require a dedicated PostgreSQL role (--db-read-user).", 2)


def execute_report(target, audit, args, db, password, actor):
    with audit.track("report", target.label, actor=actor):
        return run_report(
            target, args.query, db, sqlite_path=args.sqlite_path, user=args.db_read_user, password=password,
            allow_insecure=args.allow_insecure_db, offset=args.offset,
        )


def database_command(target, audit, command, args, *, db=None, actor=None, screen=None):
    if db is None:
        db = target.worker("database", sqlite_path=args.sqlite_path)
    if db["type"] == "sqlite" and (args.db_password_file or args.db_no_password or args.allow_insecure_db
            or getattr(args, "db_user", None) or getattr(args, "db_read_user", None)
            or getattr(args, "pg_container", None)):
        raise ManagerError("PostgreSQL options require a PostgreSQL target.", 2)
    if command == "report":
        if args.query is None:
            if not sys.stdin.isatty():
                raise ManagerError("Supply the report query in command mode.", 2)
            args.query = input("SELECT query: ")
        report_role(db, args)
        return execute_report(target, audit, args, db, database_password(db, args, screen), actor)

    password = database_password(db, args, screen)
    with audit.track(command, target.label, actor=actor) as receipt:
        result = backup(
            target, db, args.directory, timeout=args.timeout, sqlite_path=args.sqlite_path,
            pg_container=args.pg_container, user=args.db_user, password=password,
            allow_insecure=args.allow_insecure_db,
        )
        receipt["result"] = result
        return result


def client_tools_available(target, container_id):
    with suppress(ManagerError):
        target.docker.run([
            "exec", container_id, "sh", "-c",
            'for tool in timeout psql pg_dump pg_restore; do command -v "$tool" >/dev/null || exit 1; done',
        ], timeout=8)
        return True
    return False


def choose_backup_client(target, db, ask, screen):
    if local_postgres_host(db["host"]):
        if not client_tools_available(target, target.container_id):
            raise ManagerError("Install psql, pg_dump, pg_restore and timeout in the selected Synapse container "
                               "to back up its local PostgreSQL database.", 2)
        return target.container_id

    candidates = [(container_id, name) for container_id, name, image in target.docker.running_containers()
                  if image in {"postgres", "postgresql"} or container_id == target.container_id]
    candidates.sort(key=lambda item: (item[1] != db["host"], item[1]))
    clients = {container_id: name for container_id, name in candidates
               if client_tools_available(target, container_id)}
    options = {key: f"Container: {name}" for key, name in clients.items()}
    if all(shutil.which(tool) for tool in POSTGRES_TOOLS):
        options["host"] = "Host PostgreSQL tools"
    options["custom"] = "Enter a client container name"
    choice = choose_option(screen, "PostgreSQL backup", "Choose where to run the PostgreSQL tools.", options)
    if choice is None:
        raise ManagerError("Cancelled.", 3)
    if choice == "host":
        return None
    if choice == "custom":
        name = ask("PostgreSQL client container").strip()
        if not name:
            raise ManagerError("Enter the PostgreSQL client container name.", 2)
        container_id = target.docker.inspect(name)["Id"]
        if not client_tools_available(target, container_id):
            raise ManagerError("The selected container needs psql, pg_dump, pg_restore and timeout.", 2)
        return container_id
    return choice


def choose_database_auth(db, args, approve, screen):
    if db["type"] != "postgres":
        return
    if not local_postgres_host(db["host"]) and db.get("sslmode") != "verify-full":
        approve("Use the configured PostgreSQL connection on a trusted private network?")
        args.allow_insecure_db = True
    choice = choose_option(screen, "PostgreSQL authentication", "Choose how to sign in to PostgreSQL.", {
        "password": "Enter a password",
        "configured": "Use configured peer or certificate authentication",
    })
    if choice is None:
        raise ManagerError("Cancelled.", 3)
    args.db_no_password = choice == "configured"


def show_report_page(screen, report, page, has_next):
    title = f"Report | Page {page}"
    text = "\n".join([
        " | ".join(report["columns"]),
        *[" | ".join("-" if cell is None else safe_text(str(cell)) for cell in row)
          for row in report["rows"]],
    ])
    if not report["rows"]:
        text += "\nNo matching accounts."
    if screen:
        return screen.view(title, text, button="Next page" if has_next else "Back") and has_next
    print(f"{title}\n{text}", flush=True)
    return has_next and not input("Enter for next page, q to go back: ").strip()


def interactive_database(target, audit, command, sqlite_path, ask, approve, screen, actor=None):
    db = target.worker("database", sqlite_path=sqlite_path)
    args = Namespace(
        sqlite_path=sqlite_path, db_password_file=None, db_no_password=False, allow_insecure_db=False,
        db_read_user=None, db_user=None, pg_container=None, query=None, offset=0,
        directory=BACKUP_DIRECTORY, timeout=300,
    )
    if command == "report":
        choice = choose_option(screen, "Account report", "Choose a report.", {
            key: label for key, (label, _) in REPORT_PRESETS.items()
        })
        if choice is None:
            return None
        args.query = REPORT_PRESETS[choice][1] or ask("SELECT query")
        if db["type"] == "postgres":
            args.db_read_user = ask("PostgreSQL read role").strip()
        report_role(db, args)
        choose_database_auth(db, args, approve, screen)
        password = database_password(db, args, screen)
        page = 1
        while True:
            result = execute_report(target, audit, args, db, password, actor)
            next_offset = result["next_offset"]
            has_next = next_offset is not None and next_offset > args.offset
            if not show_report_page(screen, result, page, has_next):
                return None
            args.offset, page = next_offset, page + 1

    directory = ask(f"Backup directory [{BACKUP_DIRECTORY}]").strip()
    args.directory = directory or BACKUP_DIRECTORY
    if db["type"] == "postgres":
        args.pg_container = choose_backup_client(target, db, ask, screen)
        args.db_user = ask("PostgreSQL backup role (Enter for configured owner)").strip() or None
        database = f"PostgreSQL database {db['dbname']} at {postgres_destination(db)}"
    else:
        database = f"SQLite database {db['path']}"
    approve(f"Back up the {database} on {target.label}?")
    choose_database_auth(db, args, approve, screen)
    return database_command(target, audit, command, args, db=db, actor=actor, screen=screen)
