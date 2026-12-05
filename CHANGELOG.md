# Changelog

## [3.3.0] - 2026-12-05

- Keep database types visible in the narrow server picker and switch servers from the main menu.
- Discover labelled and Compose Synapse containers, and give the picker a shared time limit for previews.
- Show the PostgreSQL endpoint and report account-write availability consistently in the menus and `doctor`.
- Offer backup verification from the server picker even when Synapse is unavailable, and expand home-directory paths.

## [3.2.0] - 2026-12-05

- Select a running Synapse server in the menu and see the database detected from its configuration.
- Open database tools before signing in to the Synapse Admin API.
- Pick PostgreSQL client tools and an authentication method in the menu, and browse preset reports a page at a time.
- Continue a Whiptail session in text prompts after a resize and return a failing exit code when a `doctor` check fails.
- Verify a saved backup against its manifest and optionally check recovery in a disposable SQLite copy or PostgreSQL container.

## [3.1.0] - 2026-12-05

- Group Whiptail actions into account browsing, access changes, and database tools.
- Open account details from search results and keep results and errors in scrollable dialogs.
- Add masked credential prompts and default account confirmations to Back.
- Refresh the keyboard guide and README screenshots using a local Synapse fixture.

## [3.0.0] - 2026-12-02

### Accounts

- Bind account changes to the loopback listener in the selected Synapse container. Changes share a lock across manager sessions on that container.
- Report a rejected, accepted, or unknown result so operators can check account state before retrying. Room departures have a separate status.
- Hide external identifiers and sensitive device fields by default. Use `info --include-private` when you need them.
- Verify reactivation with a local password on SQLite and PostgreSQL and with Synapse JWT login for an external account.

### Database and operations

- Check the active SQLite file and PostgreSQL server identity before backup. Write a checksum and source manifest with each verified archive.
- Restore both archive types into fresh Synapse containers and check administrator sign-in.
- Add `doctor` for preflight checks and support SQL report paging and `IS NULL` filters.
- Add a private reporting policy, backup and recovery benchmarks, and checks for both GitHub source archives.

### Upgrading from 2.x

- Use `--server-url` for reads. For account changes, use a client listener inside the selected container and an isolated Docker network.
- For network PostgreSQL connections, use `sslmode=verify-full` or opt in explicitly to a trusted private network with `--allow-insecure-db`. Backups need a compatible client and access to read the PostgreSQL system identifier. See the [database guide](docs/database.md).
- Configure a separate read role for PostgreSQL reports. For scripts, update error handling to check `kind` and `outcome` in JSON errors.

## [2.0.0] - 2026-12-02

### Accounts

- Moved account changes to the Synapse Admin API.
- Added lock, unlock, suspend, and unsuspend commands.
- Password reset signs out existing devices. Account state is checked after lock, suspension, deactivation, and reactivation changes.
- On fresh SQLite servers, reactivation waits for the Synapse profile index before changing the password.

### Operations

- Added explicit Docker target selection, parsed YAML configuration, and a machine-readable command mode.
- Added read-only reports, verified online backups, and private audit receipts.
- Added Docker tests for account lifecycle, terminal menus, and backup restoration.

### Upgrading from 1.x

- Run the existing Bash entry point with Python 3.10 or later installed.
- Use a Synapse administrator token for account commands. Set up shared-secret registration to create accounts.
- Review any old `matrix_user_manager.log` files and rotate credentials written by earlier versions. See the [CLI guide](docs/cli.md).

## [1.1.0] - 2025-09-27

### Major Updates
- Complete script rewrite with improved architecture
- Enhanced error handling and user experience
- Better container detection and configuration parsing
- More reliable SQLite operations
- Improved password hashing with multiple fallback methods

### New Features
- Auto-install missing dependencies (whiptail, sqlite3, bcrypt)
- Better UI with smart fallbacks
- Enhanced logging and debugging
- More robust database operations

### Bug Fixes
- Fixed SQLite write operations in WAL mode
- Better handling of container permissions
- Improved bcrypt installation process

## [1.0.0] - 2025-08-20
- Initial release
- Basic user management for Matrix/Synapse
- PostgreSQL and SQLite support
