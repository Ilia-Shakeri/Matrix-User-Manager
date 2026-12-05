<img src="assets/matrix-user-manager.svg" width="412" alt="User Manager emblem alongside the Matrix protocol logo">

# Matrix User Manager

A terminal tool for administering Matrix accounts on a self-hosted Synapse server. Use the menu for one-off tasks or run commands directly for scripts. Account changes go through the Synapse Admin API, and database backups run while Synapse stays online.

[![Manager tests](https://github.com/Ilia-Shakeri/Matrix-User-Manager/actions/workflows/test.yml/badge.svg)](https://github.com/Ilia-Shakeri/Matrix-User-Manager/actions/workflows/test.yml)
[![MIT license](https://img.shields.io/badge/license-MIT-59636e)](LICENSE)

![Matrix](https://img.shields.io/badge/Matrix-263238?logo=matrix&logoColor=white)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Bash](https://img.shields.io/badge/Bash-2C662D?logo=gnubash&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-086DD7?logo=docker&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-336791?logo=postgresql&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)

[Screenshots](#screenshots) · [CLI guide](docs/cli.md) · [Database guide](docs/database.md) · [Operations guide](docs/operations.md) · [Changelog](CHANGELOG.md)

## Quick start

You need Bash, Python 3.10 or later, and access to Docker on Linux or WSL. The official Synapse container image includes the Python runtime and YAML module the tool uses to read its configuration.

```bash
git clone https://github.com/Ilia-Shakeri/Matrix-User-Manager.git
cd Matrix-User-Manager

./matrix_user_manager.sh menu
```

The menu selects a single running Synapse container automatically. If it finds several, choose one by container name, server name, and detected database. The selected server and database appear in the main menu. Account tools ask for a Synapse administrator token when you first open them. Database tools use Docker access and any PostgreSQL credentials needed for the task.

Use **Change server** to choose another target in the same session. The menu displays the database type at the start of each picker row. Custom images can be selected under **Other running containers** or discovered with the Docker label `matrix-manager.synapse=true`.

For the keyboard menu on Debian or Ubuntu, install `whiptail` with `sudo apt install whiptail`. The manager uses the text menu if Whiptail is unavailable or the terminal is smaller than 56 columns by 16 rows. Set `menu --ui text` to open it directly.

## Screenshots

The v3.3.0 main menu shows the server, Docker target, and detected SQLite database. Use **Change server** to pick another target.

![Whiptail main menu showing SQLite: homeserver.db and the Change server option](assets/whiptail-menu2.png)

Search by name, filter by account state, then open an account directly from the results. Both screens use a local test server.

![Whiptail account search results showing sample accounts and an administrator label](assets/whiptail-menu.png)

## Common tasks

| I need to… | Command |
| --- | --- |
| Find an account by name | `list --search alice` |
| Check an account, its devices, and room membership | `info alice` |
| Reset a password and sign out existing devices | `reset-password alice` |
| Block sign-in or limit room activity | `lock alice` or `suspend alice` |
| Export a database backup | `backup --directory /secure/backups` |
| Pull a read-only list of user records | `report "SELECT name, admin FROM users LIMIT 25"` |

Prefix each command with `./matrix_user_manager.sh --container synapse`. Use `--help` on any command for its options.

For PostgreSQL, configure a report role and backup client first. [PostgreSQL setup](docs/database.md)

`deactivate` revokes sessions, removes devices, and queues room departures. Use `lock` or `suspend` for temporary restrictions. Creating an account requires shared-secret registration on Synapse. [Account commands and authentication](docs/cli.md#account-commands)

## Documentation

- [CLI guide](docs/cli.md) covers Docker target selection, accounts, scripting, audit logs, and exit codes.
- [Database guide](docs/database.md) covers read-only queries, PostgreSQL roles, online backups, and restore checks.
- [Operations guide](docs/operations.md) covers preflight checks, recovery, and publishing a release.
- [Security](SECURITY.md) explains how to report vulnerabilities in private.
- [Contributing](CONTRIBUTING.md) explains how to run tests with disposable Synapse containers.
- [Changelog](CHANGELOG.md) lists changes and upgrade notes by version.

## License

The project code is released under the [MIT License](LICENSE).

The [Matrix wordmark](https://matrix.org/branding/) is a trademark of [The Matrix.org Foundation](https://matrix.org/). It identifies the supported protocol. Matrix User Manager is an independent project.
