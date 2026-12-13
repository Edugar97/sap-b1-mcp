"""Per-user login lockout of organization mode, kept on disk.

SAP Business One locks a user after its own limit of consecutive failed
logins (configurable in SAP), and that
counter never resets with time. The connector therefore counts, per SAP user
name (case-insensitive), the consecutive logins that SAP REJECTED, and after
``max_failures`` (3 by default, never more than 4) it stops sending that
user's attempts to SAP. The count does not expire: only a successful login
through the connector or a manual unlock (scripts/unlock_user.ps1) resets it.
Attempts refused before SAP is called (lists, empty fields, the IP limit)
never count: they do not touch SAP's counter.

The state lives in ``<[org] data_dir>/login_failures.json`` so a restart does
not forget it. Every operation re-reads the file under a cross-process lock,
so the unlock script and the running service never overwrite each other.

Command line (used by scripts/unlock_user.ps1):

    python -m src.org.lockout unlock <USER> --config <org.toml>
    python -m src.org.lockout list --config <org.toml>
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

STATE_FILE = "login_failures.json"
LOCK_FILE = "login_failures.lock"
SAP_LOCK_THRESHOLD = 5          # SAP locks the user at this many consecutive failures
MAX_TRACKED_USERS = 10_000      # unlocked entries beyond this are pruned (oldest first)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Exclusive lock between processes (the service and the unlock script)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as fh:
        if os.name == "nt":
            import msvcrt
            deadline = time.monotonic() + 10
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.05)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)


class UserLockout:
    def __init__(self, data_dir: str | Path, max_failures: int = 3) -> None:
        if not 1 <= max_failures < SAP_LOCK_THRESHOLD:
            raise ValueError(f"max_failures must be between 1 and {SAP_LOCK_THRESHOLD - 1}")
        self.dir = Path(data_dir)
        self.path = self.dir / STATE_FILE
        self.max_failures = max_failures
        self._thread_lock = threading.Lock()

    @staticmethod
    def key(user: str) -> str:
        return user.strip().casefold()

    # -- storage --------------------------------------------------------------- #
    @contextmanager
    def _state(self, write: bool) -> Iterator[dict[str, dict[str, Any]]]:
        with self._thread_lock, _file_lock(self.dir / LOCK_FILE):
            users = self._read()
            yield users
            if write:
                self._write(users)

    def _read(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        # A damaged file must not open the door: the error reaches the caller,
        # and the login page answers "SAP unavailable" until it is fixed.
        users = data.get("users")
        if not isinstance(users, dict):
            raise ValueError(f"{self.path} is not a valid lockout file")
        return users

    def _write(self, users: dict[str, dict[str, Any]]) -> None:
        if len(users) > MAX_TRACKED_USERS:
            unlocked = sorted((u for u, e in users.items() if not e.get("locked_at")),
                              key=lambda u: users[u].get("last_failure") or "")
            for name in unlocked[:len(users) - MAX_TRACKED_USERS]:
                del users[name]
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"users": users}, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        os.replace(tmp, self.path)

    # -- policy ---------------------------------------------------------------- #
    def is_locked(self, user: str) -> bool:
        with self._state(write=False) as users:
            entry = users.get(self.key(user))
            return bool(entry and entry.get("failures", 0) >= self.max_failures)

    def failures(self, user: str) -> int:
        with self._state(write=False) as users:
            return int((users.get(self.key(user)) or {}).get("failures", 0))

    def record_failure(self, user: str) -> tuple[int, bool]:
        """One more failure rejected by SAP. Returns (failures, locked now)."""
        with self._state(write=True) as users:
            entry = users.setdefault(self.key(user), {"failures": 0})
            entry["failures"] = int(entry.get("failures", 0)) + 1
            entry["last_failure"] = _now()
            locked = entry["failures"] >= self.max_failures
            if locked and not entry.get("locked_at"):
                entry["locked_at"] = entry["last_failure"]
            return entry["failures"], locked

    def reset(self, user: str) -> int:
        """Forget the user's failures (successful login or manual unlock).
        Returns the count it had."""
        with self._state(write=True) as users:
            entry = users.pop(self.key(user), None)
            return int(entry.get("failures", 0)) if entry else 0

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self._state(write=False) as users:
            return dict(users)


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #
def _main(argv: list[str]) -> int:
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from src.org.audit import AuditLog
    from src.org.config import load_org_settings

    parser = argparse.ArgumentParser(prog="python -m src.org.lockout")
    parser.add_argument("command", choices=["unlock", "list"])
    parser.add_argument("user", nargs="?")
    parser.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    settings = load_org_settings(args.config, root)
    lockout = UserLockout(settings.data_dir, settings.login_max_failures_per_user)

    if args.command == "list":
        users = lockout.snapshot()
        if not users:
            print("No failed logins recorded.")
        for name, entry in sorted(users.items()):
            state = "LOCKED" if entry.get("failures", 0) >= lockout.max_failures else "ok"
            print(f"{name:<24} failures={entry.get('failures', 0)}  {state:<6} "
                  f"last={entry.get('last_failure', '')}  locked_at={entry.get('locked_at') or '-'}")
        return 0

    if not args.user or not args.user.strip():
        parser.error("unlock needs the SAP user name")
    previous = lockout.reset(args.user)
    AuditLog(settings.audit_dir, settings.audit_retention_days).write(
        "user_unlocked", sap_user=args.user.strip(), previous_failures=previous,
        was_locked=previous >= lockout.max_failures, by=getpass.getuser())
    print(f"{args.user.strip()}: counter reset (had {previous} failed login(s)"
          f"{', was LOCKED' if previous >= lockout.max_failures else ''}).")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
