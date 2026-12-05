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
import textwrap
import warnings

from .transport import ManagerError


UNSAFE_TEXT = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
PALETTE = (
    "root=lightgray,black roottext=cyan,black window=lightgray,black border=cyan,black "
    "title=white,black shadow=black,black button=lightgray,black compactbutton=white,black "
    "actbutton=black,cyan label=lightgray,black entry=white,blue listbox=lightgray,black "
    "actlistbox=black,cyan sellistbox=black,cyan actsellistbox=black,cyan "
    "textbox=lightgray,black acttextbox=lightgray,black"
)
RESIZED = object()


def safe_text(value):
    return UNSAFE_TEXT.sub(lambda match: f"\\u{ord(match[0]):04x}", value)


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


def secret(prompt, path=None, *, repeat=False, screen=None):
    if path:
        value = private_text(Path(path))
    elif screen is not None:
        value = screen.ask("Authentication", prompt, hidden=True)
        if repeat and value != screen.ask("Authentication", "Repeat password", hidden=True):
            raise ManagerError("Passwords differ.", 2)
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
    safe = "\n".join(map(safe_text, data.split("\n")))
    print(safe, file=file, flush=True)


def terminal_dimensions():
    try:
        return os.get_terminal_size(sys.stdout.fileno())
    except (OSError, ValueError):
        return 0, 0


class Whiptail:
    @classmethod
    def open(cls, mode, target):
        if mode == "text" or os.name != "posix" or os.environ.get("TERM") in ("dumb", None):
            return None
        columns, rows = terminal_dimensions()
        executable = shutil.which("whiptail")
        if executable and columns >= 56 and rows >= 16:
            return cls(executable, target)
        return None

    def __init__(self, executable, target):
        self.executable = executable
        self.target = safe_text(target)
        self.env = os.environ.copy()
        if "NEWT_COLORS_FILE" not in self.env:
            self.env.setdefault("NEWT_COLORS", PALETTE)

    def dimensions(self):
        columns, rows = terminal_dimensions()
        if columns < 56 or rows < 16:
            return None
        return min(columns - 6, 90), min(rows - 3, 26)

    def dialog(self, title, widget, label, width, height, *arguments, options=(), cancel_on_escape=False):
        backtitle = "Matrix User Manager  |  " + self.target
        if len(backtitle) > width + 4:
            backtitle = backtitle[:width + 1] + "..."
        command = [
            self.executable, "--backtitle", backtitle, "--title", title, "--output-fd", "2",
            *options, widget, label, str(height), str(width), *arguments,
        ]
        try:
            result = subprocess.run(command, stderr=subprocess.PIPE, env=self.env, check=False)
        except OSError:
            raise ManagerError("Could not open Whiptail. Use menu --ui text.") from None
        if result.returncode == 0:
            return result.stderr.decode("utf-8", errors="replace")
        if self.dimensions() is None:
            return RESIZED
        if result.returncode == 255 and cancel_on_escape:
            raise ManagerError("Cancelled.", 3)
        if result.returncode in (1, 255):
            return None
        raise ManagerError("Whiptail could not display this dialog. Resize the terminal or use menu --ui text.")

    def choose(self, title, prompt, choices, *, back="Back"):
        size = self.dimensions()
        if size:
            width, maximum = size
            lines = max(1, min(len(choices), maximum - 9))
            items = [item for key, label in choices.items() for item in (key, safe_text(label))]
            answer = self.dialog(title, "--menu", safe_text(prompt), width, 9 + lines, str(lines), *items,
                                 options=("--notags", "--ok-button", "Open", "--cancel-button", back))
            if answer is not RESIZED:
                return answer
        return choose_option(None, title, prompt, choices, back=back)

    def ask(self, title, prompt, *, hidden=False):
        label = safe_text(prompt)
        size = self.dimensions()
        if size:
            width, maximum = size
            height = min(maximum, max(9, 7 + len(textwrap.wrap(label, width - 8))))
            widget = "--passwordbox" if hidden else "--inputbox"
            answer = self.dialog(title, widget, label, width, height, options=("--cancel-button", "Back",))
            if answer is None:
                raise ManagerError("Cancelled.", 3)
            if answer is not RESIZED:
                return answer
        return secret(label) if hidden else input(label + ": ")

    def agree(self, title, prompt, *, yes="Yes", no="No"):
        label = safe_text(prompt)
        size = self.dimensions()
        if size:
            width, maximum = size
            requested = max(9, 6 + len(textwrap.wrap(label, width - 8)))
            options = ("--defaultno", "--yes-button", yes, "--no-button", no)
            if requested > maximum:
                options += ("--scrolltext",)
            answer = self.dialog(title, "--yesno", label, width, min(maximum, requested), options=options,
                                 cancel_on_escape=True)
            if answer is not RESIZED:
                return answer is not None
        return input(label + " [y/N]: ").strip().lower() in ("y", "yes")

    def confirm(self, prompt):
        if not self.agree("Confirm action", prompt, yes="Confirm", no="Back"):
            raise ManagerError("Cancelled.", 3)

    def view(self, title, text, *, button="Back"):
        safe_lines = list(map(safe_text, text.split("\n")))
        size = self.dimensions()
        if size:
            width, maximum = size
            lines = [line for value in safe_lines
                     for line in (textwrap.wrap(value, width - 6, replace_whitespace=False) or [""])]
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as output:
                output.write("\n".join(lines) + "\n")
                output.flush()
                answer = self.dialog(title, "--textbox", output.name, width, min(maximum, max(9, len(lines) + 5)),
                                     options=("--scrolltext", "--ok-button", button))
                if answer is not RESIZED:
                    return answer is not None
        print("\n".join([title, *safe_lines]), flush=True)
        return not input(f"Enter for {button.lower()}, q to go back: ").strip()


def text_select(title, options):
    print(title)
    for key, label in options.items():
        print(f"  {key}. {label}")
    return input("Choice: ").strip()


def choose_option(screen, title, prompt, options, *, back="Back"):
    if screen:
        return screen.choose(title, prompt, options, back=back)
    numbered = {str(index): key for index, key in enumerate(options, 1)}
    labels = {index: safe_text(options[key]) for index, key in numbered.items()}
    while True:
        choice = text_select(f"{title}\n{safe_text(prompt)}", {**labels, "0": back})
        if choice == "0":
            return None
        if choice in numbered:
            return numbered[choice]
        print("Choose a listed option.", file=sys.stderr)
