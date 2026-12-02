# Changelog

## [2.0.0] - Unreleased

- Account changes use the Synapse administrative endpoints.
- Password reset revokes existing sessions and protected operations verify the resulting account state.
- SQLite reactivation waits for the Synapse profile index before changing a password.
- Target selection uses the running Docker container and parsed Synapse configuration.
- Reports use restricted read-only queries and backups are verified before publication.
- Optional private audit receipts omit secrets and raw query text.
- Continuous tests cover terminal interaction, account lifecycle and restoration against isolated databases.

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
