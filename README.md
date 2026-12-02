# Matrix User Manager

Manage local accounts and back up the database of a Docker-hosted Synapse server. Use the terminal menu or named commands in scripts.

## Setup

Use Python 3.10+ and Docker on Linux or WSL. The selected Synapse container must have its Python runtime and YAML module. The official image includes them. Whiptail is optional and smaller terminals use the text menu.

```bash
git clone https://github.com/Ilia-Shakeri/Matrix-User-Manager.git
cd Matrix-User-Manager
./matrix_user_manager.sh --container synapse target
./matrix_user_manager.sh --container synapse menu
```

The tool only auto-selects when one running container uses a recognized Synapse image. Use `--container`, `--docker-context` and repeated `--config /absolute/path` flags for other setups. Use `target --database` to see the database selected for reports and backups. For SQLite paths relative to the Synapse process, pass the active absolute path with `--sqlite-path`.

The default connection uses a detected loopback listener inside the Synapse container. Use `--server-url https://server.example` for a host-reachable endpoint with a trusted certificate. A numeric loopback URL such as `http://127.0.0.1:8008` also works when Docker publishes the listener on the host. The administrator identity must belong to the configured Matrix server.

## Accounts

```bash
./matrix_user_manager.sh --container synapse list --search alice --state all --limit 25
./matrix_user_manager.sh --container synapse info alice
./matrix_user_manager.sh --container synapse create alice
./matrix_user_manager.sh --container synapse reset-password alice
./matrix_user_manager.sh --container synapse lock alice
```

- List pages return `next_token` for `list --cursor`. A status filter applies within each server page, so an empty page can still have a next cursor.
- Account creation uses Synapse shared-secret registration and refuses duplicate names. Configure `registration_shared_secret` or `registration_shared_secret_path` on Synapse. [Synapse registration](https://element-hq.github.io/synapse/latest/admin_api/register_api.html)
- Lock and unlock restrict login. Suspend and unsuspend limit account activity. Deactivation revokes sessions and removes devices and room membership. Reactivation needs a new password for local login. Use `reactivate --external-auth` when a supported external login provider is configured. [Synapse account operations](https://element-hq.github.io/synapse/latest/admin_api/user_admin_api.html)
- On a fresh SQLite setup, reactivation waits briefly for Synapse's profile index. Supply `--sqlite-path` if the config uses a relative path. If the check times out, wait for the background update before running reactivation again.
- The tool detects Matrix Authentication Service and directs account changes to its own admin tools. Account lifecycle tests cover native Synapse authentication.

In scripts supply `--token-file`, `--password-file` for new passwords, and `--yes` for confirmed changes. Use owner-only files with mode `0600` on Linux. `--json` emits one JSON result for a named command. Keep scripts' parent directories private as well.

```bash
./matrix_user_manager.sh --container synapse --token-file /secure/admin.token \
  --audit-log /secure/manager.jsonl --json reset-password alice \
  --password-file /secure/new-password --yes
```

The optional audit log records operation, target, time and outcome. Exit codes distinguish failure or transport error (`1`), invalid setup or input (`2`), cancellation (`3`), missing account or endpoint (`4`), duplicate account (`5`), denied access (`6`) and incomplete verification or audit receipt (`7`). Inspect account state before retrying when the server accepted a change but verification failed.

Older versions could write credentials to `matrix_user_manager.log`. If that version was used, restrict access to its logs and rotate credentials that were written there.

## Read-only reports

```bash
./matrix_user_manager.sh --container synapse report \
  "SELECT name, admin FROM users WHERE deactivated = 0 ORDER BY name LIMIT 50"
```

The report command accepts one `SELECT` from `users` with `name`, `admin`, `deactivated`, `creation_ts` and `user_type`. Use comparisons joined by `AND`, `LIKE` on text fields, one `ORDER BY` column and `LIMIT` from 1 to 500. `creation_ts` is the database's Unix timestamp in seconds. The response has ordered columns, rows and a truncation flag.

For PostgreSQL, create a dedicated login role in the configured database. In `psql`, give it only the access needed for the report. Supply it with `--db-read-user matrix_report --db-password-file /secure/report.password`. SQLite opens the existing database in read-only mode.

```sql
CREATE ROLE matrix_report LOGIN;
\password matrix_report
GRANT CONNECT ON DATABASE synapse TO matrix_report;
GRANT USAGE ON SCHEMA public TO matrix_report;
GRANT SELECT (name, admin, deactivated, creation_ts, user_type)
ON TABLE public.users TO matrix_report;
```

## Backups and restore checks

```bash
./matrix_user_manager.sh --container synapse backup --directory /secure/backups
./matrix_user_manager.sh --container synapse backup --directory /secure/backups \
  --pg-container postgres-client --db-user synapse_backup --db-password-file /secure/backup.password
```

SQLite uses the online backup API and then checks integrity. PostgreSQL uses a compressed custom-format dump and reads the archive through `pg_restore`. The PostgreSQL client runs on the host or in the explicit client container. It uses the configured database, host, port and TLS settings, and must be able to reach that address. Use `--db-no-password` for an explicitly configured method such as certificate or peer authentication. The backup role needs read access to all database objects included in the dump.

Each backup is published under a unique name after verification. The default destination is `~/.local/state/matrix-user-manager/backups`. The database tools require a single configured Synapse database. Include the media store, Synapse settings and signing keys in your separate recovery backup.

Restore a PostgreSQL archive into an empty database on an isolated test server. After restoring, compare expected records and test Synapse startup with the matching configuration. For SQLite, make a copy of the archive and point an isolated Synapse instance at that copy.

```bash
createdb --template=template0 --locale=C --encoding=UTF8 matrix_restore_sandbox
pg_restore --exit-on-error --no-owner --no-acl \
  --dbname=matrix_restore_sandbox /secure/backups/synapse-postgres-example.dump
```

## Tests

The release test matrix covers Synapse `1.165.0` and `1.166.0`, SQLite and PostgreSQL `16`. Tests use disposable containers and databases. They cover account lifecycle, session invalidation, both terminal menus, restricted reports and backup restoration.

```bash
python3 -m unittest discover -s tests -v
MATRIX_MANAGER_LIVE=1 python3 -m unittest discover -s tests -v
```

Install Whiptail in the test environment to exercise its menu. See [the workflow](.github/workflows/test.yml) for the exact container images.
