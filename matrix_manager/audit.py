"""Write optional private receipts without logging request or response data."""

from contextlib import contextmanager, suppress
from datetime import datetime, timezone
import json
import os
import stat
import sys
import uuid

from .transport import ManagerError


class AuditLog:
    def __init__(self, path=None):
        self.path = path

    @contextmanager
    def track(self, action, target, *, actor=None, user=None):
        receipt = {}
        if self.path is None:
            yield receipt
            return
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            descriptor = os.open(self.path, flags, 0o600)
        except OSError:
            raise ManagerError("Cannot open the private audit log.", 2) from None
        event = {"id": uuid.uuid4().hex, "action": action, "target": target, "actor": actor, "user": user}
        try:
            mode = os.fstat(descriptor).st_mode
            if not stat.S_ISREG(mode) or (os.name == "posix" and mode & 0o077):
                raise ManagerError("The audit log must be a private regular file (chmod 600).", 2)
            self.write(descriptor, event, "started")
            try:
                yield receipt
            except BaseException as error:
                code = error.exit_code if isinstance(error, ManagerError) else None
                status = error.outcome if isinstance(error, ManagerError) else "unknown"
                try:
                    self.write(descriptor, event, status, code)
                except ManagerError:
                    print("Could not write an audit receipt.", file=sys.stderr)
                raise
            else:
                try:
                    self.write(descriptor, event, "succeeded")
                except ManagerError:
                    raise ManagerError("Operation succeeded. The audit receipt could not be written.", 7,
                                       kind="audit_receipt_failed", outcome="accepted",
                                       result=receipt.get("result")) from None
        finally:
            with suppress(OSError):
                os.close(descriptor)

    @staticmethod
    def write(descriptor, event, status, exit_code=None):
        line = json.dumps({
            **event, "time": datetime.now(timezone.utc).isoformat(), "status": status, "exit_code": exit_code,
        }).encode() + b"\n"
        try:
            if os.write(descriptor, line) != len(line):
                raise OSError("short audit write")
            os.fsync(descriptor)
        except OSError:
            raise ManagerError("Could not write the private audit log.", 2) from None
