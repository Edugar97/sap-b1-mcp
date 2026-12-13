"""Audit trail of organization mode: one JSON object per line, one file per day.

Files: <audit_dir>/org_audit-YYYY-MM-DD.jsonl (local date). Files older than
``retention_days`` are deleted when the day changes (and at start-up).

Never written here: passwords, access tokens, authorization codes, Service
Layer cookies or session ids. Sessions are identified by
``sessions.fingerprint`` (a hash prefix). Tool results are summarized as a row
count, never copied.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

_FILE = re.compile(r"^org_audit-(\d{4}-\d{2}-\d{2})\.jsonl$")
# Keys that must never reach the audit trail, whatever the caller passes.
_SECRET_KEYS = {"password", "token", "access_token", "code", "client_secret", "cookie",
                "b1session", "routeid", "authorization"}


def _now() -> datetime:
    return datetime.now().astimezone()


def row_count(result: Any) -> int | None:
    """Rows in a tool result: list length, the "count" field, or 1 for one object."""
    if isinstance(result, list):
        return len(result)
    if isinstance(result, dict):
        count = result.get("count")
        return count if isinstance(count, int) else 1
    return None


class AuditLog:
    def __init__(self, directory: str | Path, retention_days: int = 90,
                 now: Callable[[], datetime] = _now) -> None:
        self.directory = Path(directory)
        self.retention_days = retention_days
        self.now = now
        self._lock = threading.Lock()
        self._day: date | None = None

    def path_for(self, day: date) -> Path:
        return self.directory / f"org_audit-{day.isoformat()}.jsonl"

    def write(self, event: str, **fields: Any) -> None:
        moment = self.now()
        record = {"ts": moment.isoformat(timespec="milliseconds"), "event": event}
        record.update({k: v for k, v in fields.items() if k.lower() not in _SECRET_KEYS})
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                if self._day != moment.date():
                    self._day = moment.date()
                    self._prune(moment.date())
                with open(self.path_for(moment.date()), "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError as exc:
                # The service keeps working; the failure itself is logged.
                log.error("Cannot write the audit log: %s", exc.strerror or type(exc).__name__)

    def _prune(self, today: date) -> None:
        oldest = today - timedelta(days=self.retention_days)
        for path in self.directory.iterdir():
            match = _FILE.match(path.name)
            if not match:
                continue
            try:
                day = date.fromisoformat(match.group(1))
            except ValueError:
                continue
            if day < oldest:
                try:
                    path.unlink()
                except OSError:
                    log.warning("Cannot delete old audit file %s", path.name)


# --------------------------------------------------------------------------- #
# Command line (used by scripts/update_org.ps1)
# --------------------------------------------------------------------------- #
OPERATOR_EVENTS = ("update_failed", "update_ok")


def _main(argv: list[str]) -> int:
    """python -m src.org.audit write <event> --config <org.toml> [--reason R]"""
    import argparse
    import getpass
    import sys

    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from src.org.config import load_org_settings

    parser = argparse.ArgumentParser(prog="python -m src.org.audit")
    parser.add_argument("command", choices=["write"])
    parser.add_argument("event", choices=OPERATOR_EVENTS)
    parser.add_argument("--config", required=True)
    parser.add_argument("--reason", default="")
    args = parser.parse_args(argv)
    settings = load_org_settings(args.config, root)
    AuditLog(settings.audit_dir, settings.audit_retention_days).write(
        args.event, reason=args.reason[:300], by=getpass.getuser())
    return 0


if __name__ == "__main__":
    import sys as _sys
    _sys.exit(_main(_sys.argv[1:]))