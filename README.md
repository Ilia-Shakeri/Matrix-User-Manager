# Matrix User Manager

Manage local Matrix accounts on Docker-hosted Synapse through its administrative endpoints. The tool uses Python 3.10+ and Docker on the host. The Bash entry point and `python3 -m matrix_manager` expose the same commands and a terminal menu.

```bash
git clone https://github.com/Ilia-shakeri/Matrix-User-Manager.git
cd Matrix-User-Manager
./matrix_user_manager.sh --help
./matrix_user_manager.sh --container synapse target
./matrix_user_manager.sh --container synapse
```

The tool prompts for a Synapse administrator token. For unattended commands use `--token-file` and, for password operations, `--password-file` with owner-only permissions (mode `0600` on Linux). Account changes require explicit confirmation. Account creation requires Synapse shared-secret registration. Deactivation revokes sessions and removes room memberships; use lock or suspend for reversible restrictions.

Use `target --database` to check the selected database. The `backup` command writes a verified online SQLite snapshot or a compressed PostgreSQL archive. PostgreSQL uses host client tools or an explicitly named `--pg-container`. The `report` command accepts a restricted `SELECT` over user metadata. PostgreSQL reports require a dedicated read role with grants on the selected columns.

Run `python3 -m unittest discover -s tests -v`. Set `MATRIX_MANAGER_LIVE=1` on a Linux host with Docker to test against a disposable Synapse instance.
