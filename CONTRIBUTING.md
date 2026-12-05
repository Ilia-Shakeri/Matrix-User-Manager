# Contributing

[Back to the README](README.md) · [CLI guide](docs/cli.md)

## Run the tests

From the repository root, run the Python tests and check the Bash entry point.

```bash
python3 -m unittest discover -s tests -v
bash -n matrix_user_manager.sh
shellcheck matrix_user_manager.sh
```

To run the integration tests, use a Linux or WSL host with Docker and OpenSSL. Install Whiptail to exercise both menu modes.

```bash
MATRIX_MANAGER_LIVE=1 python3 -m unittest discover -s tests -v
```

The integration suite creates disposable Synapse and PostgreSQL containers. It checks account lifecycle, session invalidation, external login, terminal resizing, and both report paths. It switches between two servers in a 56-column picker, including a labelled custom image. PostgreSQL tests cover password login over verified TLS, client certificate authentication, and Unix-socket peer authentication. Both backup tests start a separate Synapse instance with restored data and verify an administrator login. CI runs the unit tests on Python 3.10 and 3.14 and the integration tests on Synapse 1.165.0 and 1.166.0 with PostgreSQL 16. The exact image digests are in the [test workflow](.github/workflows/test.yml).

The [operations guide](docs/operations.md) has the optional backup and restore benchmark and the release checks.

## Report a problem

Include the manager version from `./matrix_user_manager.sh --version`, the Synapse image tag, the database type, the command you ran, and a short error excerpt. Redact tokens, passwords, user IDs, and private addresses before posting. [Open an issue](https://github.com/Ilia-Shakeri/Matrix-User-Manager/issues)

Send vulnerabilities through private reporting. [Security policy](SECURITY.md)

If a change affects a command or its output, update the relevant guide and add the test result to your pull request.
