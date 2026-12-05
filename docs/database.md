# Database guide

[Back to the README](../README.md) · [CLI guide](cli.md)

Start by checking which database the tool will use.

```bash
./matrix_user_manager.sh --container synapse target --database
```

Reports and backups support a single SQLite or PostgreSQL database configured in Synapse. SQLite overrides must identify the active file. Relative paths resolve from the running container's working directory. For PostgreSQL, use a single direct endpoint or the standard `PGHOST`, `PGPORT`, `PGDATABASE`, and `PGUSER` variables in the Synapse container.

Check the PostgreSQL host and port or socket displayed in the main menu and backup confirmation, especially when several servers use the same database name.

Non-loopback PostgreSQL connections use `sslmode: verify-full`. If you control an isolated Docker network that already uses a different TLS mode, confirm that exception in the menu or pass `--allow-insecure-db` explicitly. Set the CA and certificate paths where the relevant PostgreSQL client can read them.

## Read-only reports

```bash
./matrix_user_manager.sh --container synapse --json report \
  "SELECT name, admin FROM users WHERE deactivated = 0 ORDER BY name LIMIT 25"
```

`report` accepts a single `SELECT` from `users`. You can select `name`, `admin`, `deactivated`, `creation_ts`, and `user_type`. Use `*` to select all five fields. `creation_ts` is a Unix timestamp in seconds.

In the menu, pick **All accounts**, **Administrators**, or **Deactivated accounts** without typing SQL. **Custom SQL** accepts the same queries as the command. Use **Next page** in the result to keep the same filter and credentials.

Use simple comparisons in `WHERE`, join them with `AND`, or use `LIKE` on text fields. Test missing values with `IS NULL` or `IS NOT NULL`. Text matches follow the database collation and its `LIKE` behavior. Quote text with single quotes and double any single quote inside a value. The query accepts one `ORDER BY` column. The default `LIMIT` is 100 and the maximum is 500. Pass the previous result's `next_offset` as `--offset` to get the next page.

The JSON response includes the columns in query order, rows as arrays, and a `truncated` flag. For example, a single matching account looks like this.

```json
{
  "columns": ["name", "admin"],
  "rows": [["@alice:example.org", 0]],
  "truncated": false,
  "next_offset": null
}
```

### PostgreSQL read role

Create a dedicated login role for reports and connect to the Synapse database before granting column access. In this example the database is named `synapse`.

```sql
CREATE ROLE matrix_report LOGIN;
\password matrix_report
GRANT CONNECT ON DATABASE synapse TO matrix_report;
GRANT USAGE ON SCHEMA public TO matrix_report;
GRANT SELECT (name, admin, deactivated, creation_ts, user_type)
ON TABLE public.users TO matrix_report;
```

```bash
./matrix_user_manager.sh --container synapse report \
  "SELECT name, admin FROM users LIMIT 25" \
  --db-read-user matrix_report --db-password-file /secure/report.password
```

Keep the password file private with mode `0600`. Use `--db-no-password` for a role and connection already configured for peer or certificate authentication. SQLite reports open the existing database in read-only mode.

The PostgreSQL menu offers a password or the peer or certificate authentication already configured for that connection.

Peer authentication needs a local Unix socket and a role that matches the client system user or its configured mapping. Certificate authentication uses the configured client certificate and private key. The report connects from the selected Synapse container. [PostgreSQL peer authentication](https://www.postgresql.org/docs/16/auth-peer.html) · [PostgreSQL certificate authentication](https://www.postgresql.org/docs/16/auth-cert.html)

## Make a backup

For SQLite, run the backup from the host that can access the Synapse container.

```bash
./matrix_user_manager.sh --container synapse --json backup \
  --directory /secure/backups
```

For PostgreSQL, install `psql`, `pg_dump`, and `pg_restore` on the host or in an explicit client container. Client containers also need `timeout` so backup operations end even if the caller disconnects. For a loopback or Unix-socket database, use the selected Synapse container as the client so the tools see the same local endpoint.

The menu selects the Synapse container for a local PostgreSQL endpoint and checks its tools before asking for a password. For network endpoints, choose detected tools on the host, a PostgreSQL container, or a named client container. The backup still checks that the client reaches the selected database.

```bash
./matrix_user_manager.sh --container synapse --json backup \
  --directory /secure/backups --pg-container postgres-client \
  --db-user synapse_backup --db-password-file /secure/backup.password
```

The PostgreSQL client must reach the database address shown by `target --database`. The tool compares the source and client cluster, database, and server before and after the dump. The backup role needs read access to the dumped objects and `EXECUTE` on `pg_catalog.pg_control_system()` to verify the cluster identity. For a network database, omit `--pg-container` to use host tools.

SQLite uses its online backup API and runs an integrity check on the copy. PostgreSQL streams a compressed custom-format archive and reads it back through `pg_restore`. Each archive has a private JSON manifest with a SHA-256 digest, source identity, timestamp, and tool version. `archive_integrity: checked` records the archive check. Use a separate restore drill to record recovery results. Compare a copied archive's `sha256sum` with its manifest before restoring.

The default destination is `~/.local/state/matrix-user-manager/backups`. Use a directory that other users cannot write to. The default timeout is 300 seconds per backup or verification step. Set `--timeout` from 5 to 3600 seconds to adjust it.

Set a retention period and delete expired archives together with their manifests after checking that newer recovery copies exist. Encrypt copies stored outside the trusted host and keep recovery keys separately. After a hard interruption, review any `.matrix-backup-*.partial` files after confirming that no backup is still running.

## Test a restore

Use an archive from a trusted source. Verify its checksum and, when needed, test a disposable restore with the same command.

```bash
./matrix_user_manager.sh verify-backup /secure/backups/synapse-example.dump
./matrix_user_manager.sh verify-backup /secure/backups/synapse-example.dump --restore-check
```

The command finds the archive's `.json` manifest beside it. Use `--manifest` if you stored it elsewhere. The **Verify saved backup** menu action offers the same checks. A SQLite restore check opens a disposable copy and checks the schema. A PostgreSQL restore check starts a fresh container without network access, restores as a restricted database role, and removes the container after checking the schema. It selects the PostgreSQL image from the manifest. Use `--pg-major` to pick a compatible newer image when needed. [PostgreSQL restore reference](https://www.postgresql.org/docs/16/app-pgrestore.html)

If Synapse is stopped, open **Verify saved backup** in the startup picker. Paths such as `~/backups/synapse-example.dump` work in both the menu and the command. A checksum check needs only the archive and manifest. A disposable PostgreSQL restore also needs Docker.

These checks cover the database. To verify a full Synapse recovery, start a disposable instance with the matching Synapse settings and test a login.

For SQLite, copy the archive and point a disposable Synapse instance at the copy. Compare a few expected accounts and test a login with the matching Synapse configuration.

For PostgreSQL, restore into a fresh database on an isolated test server. This example assumes that server listens on localhost port 55432.

```bash
createdb --host=127.0.0.1 --port=55432 --username=postgres \
  --template=template0 --locale=C --encoding=UTF8 matrix_restore_sandbox &&
pg_restore --host=127.0.0.1 --port=55432 --username=postgres \
  --exit-on-error --no-owner --no-acl --dbname=matrix_restore_sandbox \
  /secure/backups/synapse-postgres-example.dump
```

Check expected records in the restored database. For a full recovery drill, start an isolated Synapse instance with the restored data and matching configuration. Keep a separate copy of the media store, Synapse settings, and signing keys as part of your recovery plan.
