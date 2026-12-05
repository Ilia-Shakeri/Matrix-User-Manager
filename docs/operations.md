# Operations guide

[Back to the README](../README.md) · [CLI reference](cli.md) · [Database guide](database.md)

## Before changing accounts

Run `doctor` in the Docker context used to administer Synapse. Confirm the container name, server name, configuration, and database. For account changes, use the listener in the selected container. Give Docker access only to operators who already have permission to administer the container and its data.

Add `--check-database` to also verify a read-only connection and the Synapse schema. A failing check gives a nonzero exit code. Before using a trusted private PostgreSQL network, read the [database guide](database.md).

Sign in to Synapse as an administrator on a trusted client and use its access token from that session. An automation should use a dedicated administrator session. Store its token in an owner-only file and pass `--token-file`. Rotate the token when operator access changes. Keep a second active administrator session available for recovery.

Coordinate account changes with operators using other tools. Manager instances sharing one Synapse container take the same lock, and the acting administrator is rechecked while it is held. During recovery, inspect the account and recent audit receipts before resetting, disabling, or reactivating it.

## Recover after a failed change

Read the error outcome. `failed` means the tool rejected or failed the operation. `accepted` indicates that the change reached Synapse or the work completed and a later check failed. `unknown` calls for a fresh read of the account before any retry. For a backup, inspect the result in an audit receipt error for its existing archive path.

Check the archive digest before restoring. Keep the matching Synapse configuration, media store, and signing keys with the recovery material. Use a disposable recovery target first, then verify account counts, a test login, and the expected service features before planning a production cutover.

Record the database size, elapsed backup and restore times, and free space used on your supported host. Choose recovery time and retention goals for that environment. Test again when the database grows or the tool, Synapse, or PostgreSQL changes major version.

To collect a local baseline, run the disposable benchmark with a 16 MiB synthetic workload in each database. The reported recovery time includes container startup and a verified login.

```bash
MATRIX_MANAGER_LIVE=1 MATRIX_MANAGER_BENCHMARK=1 python3 -m unittest discover -s tests -p test_benchmark.py -v
```

One run on WSL with Synapse 1.166.0 and PostgreSQL 16 used a 16 MiB payload per database. SQLite backup took 2.15 seconds and recovery took 9.26 seconds. PostgreSQL backup took 5.38 seconds and recovery took 14.30 seconds. Measure again on your own workload before setting a recovery time target.

## Publish a version

1. Update the version and the changelog date in a pull request.
2. Verify the required CI jobs on the commit to merge. Wait for the new `main` commit to pass too.
3. Tag that exact commit with a new version. Run `python3 tools/check_release.py VERSION COMMIT --archives` after pushing the tag.
4. Publish the release from the matching changelog section and verify the version, tag, notes, and source downloads on GitHub.

Use a new patch release for corrections to a published version.
