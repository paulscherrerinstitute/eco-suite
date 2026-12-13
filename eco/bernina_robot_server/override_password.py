"""Password for switching the remote-motion safety override on.

Only a salted scrypt hash is stored, in a file outside the repository and
outside the shared configuration tree: by default
``~/.eco/robot_override_password.json`` of the account running the server,
mode 0600. It verifies a password but does not reveal it. A long passphrase
keeps guessing it from the hash impractical.

The password travels in the body of ``POST /api/override_remote_safety``
(never in an /eval statement, which is logged and kept for /result), and
failed attempts are limited. Switching the override *off* needs no password.

Set or change it on the server host, as the server's account::

    eco-robot-server set-override-password
    # or: python -m eco.bernina_robot_server.override_password set [--file F]

The file is read at every attempt, so a new password applies at once.

What this protects against: someone in an eco session (any account) enabling
the override without being entitled to. What it does not: the server's own
account, which can edit the server code, its config
(``override_remote_safety``) or this file.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_PASSWORD_FILE = "~/.eco/robot_override_password.json"
#: scrypt cost: ~32 MiB and roughly 0.1 s per check.
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 1
MIN_LENGTH = 10
#: After MAX_FAILURES failed attempts within FAILURE_WINDOW_S, every attempt
#: is refused for LOCKOUT_S. Each failure also costs FAILURE_DELAY_S.
MAX_FAILURES = 5
FAILURE_WINDOW_S = 600.0
LOCKOUT_S = 600.0
FAILURE_DELAY_S = 1.0


class OverridePasswordError(PermissionError):
    pass


def password_file(path=None) -> Path:
    return Path(os.path.expanduser(path or DEFAULT_PASSWORD_FILE))


def _derive(password, salt, n, r, p):
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p,
                          maxmem=128 * 1024 * 1024, dklen=32)


def make_record(password) -> dict:
    salt = secrets.token_bytes(16)
    return {"algorithm": "scrypt", "n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P,
            "salt": salt.hex(),
            "hash": _derive(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P).hex()}


def matches(record, password) -> bool:
    if not isinstance(password, str) or record.get("algorithm") != "scrypt":
        return False
    derived = _derive(password, bytes.fromhex(record["salt"]),
                      int(record["n"]), int(record["r"]), int(record["p"]))
    return hmac.compare_digest(derived, bytes.fromhex(record["hash"]))


def write_password(password, path=None) -> Path:
    """Store the hash of `password`, readable by this account only."""
    if len(password) < MIN_LENGTH:
        raise ValueError(f"use at least {MIN_LENGTH} characters")
    target = password_file(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(make_record(password), fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, target)
    return target


def read_record(path=None):
    target = password_file(path)
    if not target.exists():
        return None
    return json.loads(target.read_text())


class OverrideGuard:
    """Checks passwords for the override, with a limit on failures."""

    def __init__(self, path=None, clock=time.monotonic, sleep=time.sleep):
        self.path = path
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._failures = []
        self._locked_until = 0.0

    def check(self, password, who="?"):
        """Return normally if `password` is right, else raise
        OverridePasswordError with a message for the operator."""
        with self._lock:
            now = self._clock()
            if now < self._locked_until:
                raise OverridePasswordError(
                    "Too many wrong passwords: the override cannot be switched "
                    f"on for another {int(self._locked_until - now)} s.")
            record = read_record(self.path)
            if record is None:
                raise OverridePasswordError(
                    "No override password is set on the robot server, so the "
                    "override cannot be switched on remotely. Set one on the "
                    "server host: eco-robot-server set-override-password")
            if matches(record, password):
                self._failures.clear()
                return
            self._failures = [t for t in self._failures
                              if now - t < FAILURE_WINDOW_S] + [now]
            logger.warning("wrong override password from %s (%d in %d s)", who,
                           len(self._failures), int(FAILURE_WINDOW_S))
            if len(self._failures) >= MAX_FAILURES:
                self._locked_until = now + LOCKOUT_S
                self._failures.clear()
            self._sleep(FAILURE_DELAY_S)
            raise OverridePasswordError("Wrong password.")


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m eco.bernina_robot_server.override_password",
        description="Set the password that switches the robot's remote "
                    "safety override on.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (("set", "set or change the password"),
                       ("status", "say whether a password is set")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--file", default=None,
                       help=f"hash file (default {DEFAULT_PASSWORD_FILE})")
    args = parser.parse_args(argv)
    target = password_file(args.file)
    if args.command == "status":
        print(f"{target}: {'set' if target.exists() else 'NOT set'}")
        return 0
    first = getpass.getpass("New override password: ")
    if getpass.getpass("Repeat: ") != first:
        print("The two entries differ; nothing changed.", file=sys.stderr)
        return 1
    try:
        written = write_password(first, args.file)
    except ValueError as exc:
        print(f"Not set: {exc}", file=sys.stderr)
        return 1
    print(f"Override password stored as a hash in {written} (mode 0600).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
