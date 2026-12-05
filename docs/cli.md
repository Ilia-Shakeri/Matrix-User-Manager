# CLI guide

[Back to the README](../README.md) · [Database guide](database.md)

## Choose a server

Start with `target` to see the Docker context, Synapse container, server name, configuration, and URL. Add `--database` to see the database target.

```bash
./matrix_user_manager.sh --container synapse target --database
```

The tool discovers running containers with a Synapse image or Compose service named `synapse` or `matrix-synapse`. Containers labelled `matrix-manager.synapse=true` also qualify. The menu selects a single match and lists previews when there are several. Slow previews say **Check on open** so you can still choose a server. Use **Other running containers** for a custom image with different metadata. Named commands use `--container` when discovery is ambiguous. [Docker container labels](https://docs.docker.com/reference/cli/docker/container/ls/#label)

The tool reads configuration paths from the container's command, then its Synapse environment variables, with `/data/homeserver.yaml` as the default. By default, account requests use a compatible loopback listener inside that container.

Put global options before the command.

| Option | Use |
| --- | --- |
| `--container NAME` | Select a running Synapse container by name or ID. |
| `--docker-context NAME` | Select the Docker context. |
| `--config PATH` | Use an absolute YAML path or config directory inside the container. Repeat for multiple paths. |
| `--server-url URL` | Read through a host-reachable HTTPS endpoint or a numeric loopback URL such as `http://127.0.0.1:8008`. |
| `--sqlite-path PATH` | Select the active SQLite file using its absolute path inside the container. |
| `--token-file PATH` | Read a Synapse administrator token from a private file. |
| `--audit-log PATH` | Append operation receipts to a private JSON Lines file. |
| `--json` | Write one JSON result to stdout for a named command. |

Run `doctor` to check the resolved configuration, listener, database target, and PostgreSQL client tools. Add `--check-database` to open the configured database read-only and check the Synapse schema. It returns a nonzero code when a check fails and prints no credentials. Use `--allow-insecure-db` with the database check only for a trusted private PostgreSQL network.

`doctor` and both menus use the same account-write check. A compatible container listener and an isolated network are required for writes. Matrix Authentication Service and explicit `--server-url` sessions use account browsing only.

## Use the keyboard menu

`menu` is the default command. It needs an interactive terminal. The default `--ui auto` and `--ui whiptail` use Whiptail when installed and the terminal has at least 56 columns and 16 rows. Otherwise the manager opens the numbered text menu. Use `--ui text` to open that menu directly.

If you shrink an open Whiptail session, press **Esc** to continue at the same prompt in text mode. Later prompts use Whiptail again when the terminal fits.

The main menu shows the detected database before asking for credentials. It requests and remembers a Synapse administrator token when you first use an account action in that session. Backup and reports use the detected database. PostgreSQL asks for the credentials needed for the selected task.

| Key | What it does |
| --- | --- |
| ↑ / ↓ | Move through items or scroll a result. |
| Enter | Open the highlighted item or activate the focused button. |
| Tab | Move between fields, the list, and buttons. |
| Esc | Go back, cancel the current prompt, or exit from the main menu. |

- **Browse accounts** opens a name search and state filter. Choose a result to view account details. Use **Next page** when there are more results.
- **Manage access** groups account changes. Each change shows the account and server before asking for confirmation. **Back** is the default. This group appears when account writes are available through the selected container.
- **Database tools** opens backup and report prompts. Results and errors stay open until dismissed.
- **Change server** returns to the server picker. The database type comes first in each row so it stays visible in narrow terminals. Each new target starts a fresh administrator session. Explicit config, database path, server URL, and token file options apply to the initial target.

Token and password dialogs hide input. The manager honors a terminal theme set through `NEWT_COLORS` or `NEWT_COLORS_FILE`.

## Account commands

Enter a local name such as `alice` or a full ID such as `@alice:example.org`. The ID and administrator token must belong to the selected server.

| Command | What it does |
| --- | --- |
| `list` | Page through accounts. Use `--search`, `--state`, `--limit`, or `--cursor`. |
| `info USER` | Show the profile, devices, and current room membership. Select `--include-private` when you need external identifiers or device addresses. |
| `create USER` | Register a new account. Use `--admin` to grant administrator access. |
| `reset-password USER` | Set a new password and sign out existing devices. |
| `lock USER` / `unlock USER` | Toggle the account lock. |
| `suspend USER` / `unsuspend USER` | Toggle limits on activities such as sending messages and joining rooms. |
| `deactivate USER` | Clear the password, revoke sessions, remove device keys and linked identifiers, and queue room departures. The result includes the observed room departure state. |
| `reactivate USER` | Restore account access. Supply a new password for local login. |

Account changes ask for confirmation, with No as the default. Use `--yes` after confirming the target in your script. Use another administrator to reset, lock, suspend, or deactivate the account that owns your current token.

Account changes use the configured loopback listener inside a Synapse container with its own network namespace. The tool checks the configuration again before calling Synapse. Manager instances sharing that container serialize their account changes and recheck the acting administrator while holding the lock. Coordinate changes sent through other tools with the same operator procedure.

### Find and page through users

```bash
./matrix_user_manager.sh --container synapse --json list \
  --search alice --state all --limit 25
```

`--state` accepts `all`, `active`, `deactivated`, and `locked`. The default page size is 25 with a range of 1–100. Copy `next_token` from the response into `--cursor` on the next request. The status filter applies within each server page, so continue if a page is empty and still has a cursor. `server_total` is the count returned by Synapse before any per-page filtering in this tool.

### Register and reactivate accounts

Set `registration_shared_secret` or `registration_shared_secret_path` on Synapse before using `create`. The registration endpoint rejects duplicate names. [Synapse shared-secret registration](https://element-hq.github.io/synapse/latest/admin_api/register_api.html)

Use `reactivate --external-auth` for an account whose login comes from a configured external provider. After reactivation, start fresh sessions and restore any needed room access separately. For a server integrated with Matrix Authentication Service, use its admin tools for account changes. [Synapse account operations](https://element-hq.github.io/synapse/latest/admin_api/user_admin_api.html)

The integration tests use Synapse's JWT login to verify that an external account can sign in again after reactivation. Other supported external providers still need a login check in the target deployment.

## Run from a script

Keep tokens and passwords in owner-only files with mode `0600` on Linux. For interactive use, the tool prompts for secrets with input hidden. For a script, supply `--token-file` and `--password-file` where a new password is needed.

```bash
./matrix_user_manager.sh --container synapse \
  --token-file /secure/admin.token --audit-log /secure/manager.jsonl --json \
  reset-password alice --password-file /secure/new-password --yes
```

`target`, `report`, and `backup` can run directly with Docker access and any database credentials needed for the command. Account actions in the menu require administrator authentication.

The optional audit log records the operation, target, time, and outcome. Account receipts also identify the operator and target user. Passwords, tokens, and raw SQL stay out of these receipts. Restrict access to this file since it contains account identifiers.

For `--json`, operation errors go to stderr with `kind`, `code`, `outcome`, and `message`. When a successful operation loses its final audit receipt, the error also contains the available result, such as the path of a completed backup. A lost or invalid worker response can leave the outcome of a change unknown. Read back the account before retrying. Short rate limits on reads can be retried once. Account writes are sent once.

### Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Success. |
| `1` | Operation or connection failed. Check account state before retrying an interrupted change. |
| `2` | Invalid arguments, configuration, or account state. |
| `3` | Cancelled or interrupted. |
| `4` | Account or endpoint unavailable. |
| `5` | Account already exists. |
| `6` | Access denied or token belongs to another server. |
| `7` | Synapse accepted the change but readback or the audit receipt could not be completed. Check the result before retrying. |

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Synapse container is ambiguous | Run `docker ps` in the chosen context and pass `--container`. |
| Config file is missing | Pass the running server's absolute `--config` path or directory. |
| No loopback listener was found | Configure a client listener inside the Synapse container for account changes. For reads, pass an explicit `--server-url`. |
| Token is rejected | Confirm it belongs to a Synapse administrator on the server shown by `target`. |
| Reactivation is waiting on a new server | Let Synapse finish building its profile index, then retry. Use `doctor` to verify the configured database. |
| Reports or backups cannot connect | Run `target --database` and check the role, path, or client host. See the [database guide](database.md). |
