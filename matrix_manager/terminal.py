"""Prompts shared by the terminal menu and command mode."""

import getpass
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import warnings

from .transport import ManagerError


def private_text(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as stream:
            mode = os.fstat(stream.fileno()).st_mode
            if not stat.S_ISREG(mode) or (os.name == "posix" and mode & 0o077):
                raise ManagerError("Use a private regular secret file (chmod 600).", 2)
            data = stream.read(4097)
            if len(data) > 4096:
                raise ManagerError("Secret file is too large.", 2)
            value = data.decode("utf-8")
            return value.removesuffix("\r\n") if value.endswith("\r\n") else value.removesuffix("\n")
    except (OSError, UnicodeError):
        raise ManagerError("Cannot read the private secret file.", 2) from None


def secret(prompt, path=None, *, repeat=False):
    if path:
        value = private_text(Path(path))
    else:
        if not sys.stdin.isatty() or not sys.stderr.isatty():
            raise ManagerError("Use a private secret file when running without a terminal.", 2)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                value = getpass.getpass(prompt + ": ")
                if repeat and value != getpass.getpass("Repeat password: "):
                    raise ManagerError("Passwords differ.", 2)
        except getpass.GetPassWarning:
            raise ManagerError("Hidden input is unavailable. Use a private secret file.", 2) from None
    if not value or re.search(r"[\x00-\x1f\x7f]", value):
        raise ManagerError("A nonempty secret without control characters is required.", 2)
    return value


def confirm(message, yes=False):
    if yes:
        return
    if not sys.stdin.isatty():
        raise ManagerError("Use --yes to confirm in command mode without a terminal.", 2)
    if input(message + " [y/N]: ").strip().lower() not in ("y", "yes"):
        raise ManagerError("Cancelled.", 3)


def show(value, *, machine=False, file=None):
    data = json.dumps(value, ensure_ascii=machine, indent=None if machine else 2)
    safe = re.sub(r"[\x7f-\x9f\u202a-\u202e\u2066-\u2069]", lambda m: f"\\u{ord(m[0]):04x}", data)
    print(safe, file=file, flush=True)


def select(title, options, mode):
    executable = shutil.which("whiptail")
    try:
        columns, rows = os.get_terminal_size(sys.stdout.fileno())
    except (OSError, ValueError):
        columns, rows = 0, 0
    if (mode != "text" and executable and os.name == "posix" and columns >= 45 and rows >= 12
            and os.environ.get("TERM") not in ("dumb", None)):
        height = min(24, rows - 2)
        with tempfile.TemporaryFile() as output:
            fd = output.fileno()
            command = [
                executable, "--title", title, "--output-fd", str(fd), "--menu", "Choose an action",
                str(height), str(min(columns - 4, 90)), str(height - 7),
            ]
            command.extend(item for option in options.items() for item in option)
            result = subprocess.run(command, pass_fds=(fd,), check=False)
            if result.returncode == 0:
                output.seek(0)
                return output.read().decode().strip()
            if result.returncode in (1, 255):
                return "0"
    print(title)
    for key, label in options.items():
        print(f"  {key}. {label}")
    return input("Choice: ").strip()
