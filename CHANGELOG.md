# Changelog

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
