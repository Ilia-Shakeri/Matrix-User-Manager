"""Compile a restricted SQL report against the safe columns in users."""

import re

from .runtime import ManagerError


COLUMNS = ("name", "admin", "deactivated", "creation_ts", "user_type")
DEFAULT_LIMIT = 100
MAX_LIMIT = 500
IDENTIFIER = r"[a-z_][a-z_0-9]*"
VALUE = r"(?:-?[0-9]{1,18}|'(?:[^']|'')*')"
CONDITION = rf"{IDENTIFIER}\s*(?:<=|>=|<>|!=|=|<|>|\bLIKE\b)\s*{VALUE}"
STATEMENT = re.compile(
    rf"SELECT\s+(?P<columns>\*|{IDENTIFIER}(?:\s*,\s*{IDENTIFIER})*)\s+FROM\s+users"
    rf"(?:\s+WHERE\s+(?P<conditions>{CONDITION}(?:\s+AND\s+{CONDITION}){{0,7}}))?"
    rf"(?:\s+ORDER\s+BY\s+(?P<order>{IDENTIFIER})(?:\s+(?P<dir>ASC|DESC))?)?"
    rf"(?:\s+LIMIT\s+(?P<limit>[0-9]{{1,3}}))?\s*;?",
    re.IGNORECASE | re.ASCII,
)
PREDICATE = re.compile(
    rf"({IDENTIFIER})\s*(<=|>=|<>|!=|=|<|>|\bLIKE\b)\s*({VALUE})",
    re.IGNORECASE | re.ASCII,
)


def compile_report(query):
    match = STATEMENT.fullmatch(query.strip()) if len(query) <= 2048 else None
    if not match:
        raise ManagerError("Use one SELECT from users with optional WHERE, ORDER BY and LIMIT.", 2)
    if match["columns"] == "*":
        columns = list(COLUMNS)
    else:
        columns = [column.strip().lower() for column in match["columns"].split(",")]
    order = (match["order"] or "name").lower()
    if any(column not in COLUMNS for column in [*columns, order]):
        raise ManagerError("Reports are limited to name, admin, deactivated, creation_ts and user_type.", 2)
    if len(set(columns)) != len(columns):
        raise ManagerError("Each report column may appear once.", 2)
    direction = (match["dir"] or "ASC").upper()
    limit = int(match["limit"] or DEFAULT_LIMIT)
    if not 1 <= limit <= MAX_LIMIT:
        raise ManagerError(f"Report LIMIT must be between 1 and {MAX_LIMIT}.", 2)
    sql = "SELECT " + ", ".join(columns) + " FROM users"
    predicates, parameters = [], []
    for column, operator, raw in PREDICATE.findall(match["conditions"] or ""):
        column, operator = column.lower(), operator.upper()
        if column not in COLUMNS:
            raise ManagerError("Unknown report filter column.", 2)
        textual = column in {"name", "user_type"}
        if textual != raw.startswith("'") or (operator == "LIKE" and not textual):
            raise ManagerError("Use quoted text for name and user_type, and numbers for other columns.", 2)
        predicates.append(f"{column} {operator} ?")
        parameters.append(raw[1:-1].replace("''", "'") if textual else int(raw))
    if predicates:
        sql += " WHERE " + " AND ".join(predicates)
    sql += f" ORDER BY {order} {direction}"
    if order != "name":
        sql += ", name ASC"
    sql += " LIMIT ?"
    parameters.append(limit + 1)
    return {"columns": columns, "statement": sql, "parameters": parameters, "limit": limit}


def run_report(target, query, db, *, sqlite_path=None, user=None, password=None, allow_insecure=False):
    report = compile_report(query)
    if db["type"] == "postgres" and (not user or user == db["user"]):
        raise ManagerError("Reports require a dedicated PostgreSQL read role (--db-read-user).", 2)
    return target.worker(
        "report", report=report, database=db, sqlite_path=sqlite_path, user=user, password=password,
        allow_insecure=allow_insecure,
    )
