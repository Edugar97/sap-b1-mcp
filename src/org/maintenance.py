"""Background maintenance of organization-mode sessions, and the
administration channel used by scripts/sessions.ps1.

One thread (``SessionMaintainer``) wakes every TICK_SECONDS and:
1. closes expired sessions (absolute limit, inactivity when configured,
   codes never exchanged, takeovers never confirmed);
2. keeps every live Service Layer session alive with a minimal read
   (``UserSessionClient.ping``) when its keepalive is due. A 401 from SAP
   invalidates the token and releases the session (``keepalive_failed``);
   a network problem keeps it and retries a minute later;
3. answers administration requests and publishes the session list.

Administration channel: files in ``[org] data_dir`` (Administrators and the
service account only, see scripts/set_org_permissions.ps1), so nothing new
listens on the network:
- ``sessions.json``: open sessions (user, start, last use, expiry), written
  by the service. Never tokens, codes, cookies or passwords.
- ``admin-requests/<id>.request.json``: {"command": "close", "user": ...}
  written by the command line; the service closes the user's sessions and
  writes ``<id>.result.json``.

Command line (used by scripts/sessions.ps1):

    python -m src.org.maintenance list --config <org.toml>
    python -m src.org.maintenance close <USER> --config <org.toml>
"""
from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from src.org.audit import AuditLog
from src.org.provider import close_expired, close_sessions
from src.org.sessions import SessionStore, UserSession, user_key
from src.service_layer import ServiceLayerError, SessionExpiredError

log = logging.getLogger(__name__)

TICK_SECONDS = 2.0
SNAPSHOT_FILE = "sessions.json"
REQUESTS_DIR = "admin-requests"
SNAPSHOT_REFRESH_SECONDS = 30       # rewritten at least this often while running
SNAPSHOT_STALE_SECONDS = 120        # older than this: the service is not answering
CLOSE_WAIT_SECONDS = 60             # the command line waits this long for the result
LOCK_JOIN_SECONDS = 40              # stop(): wait for a keepalive in progress
_REQUEST_NAME = re.compile(r"^[A-Za-z0-9_-]{8,64}\.request\.json$")
MAX_USER_LENGTH = 256


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


class SessionMaintainer:
    def __init__(self, store: SessionStore, audit: AuditLog, data_dir: str | Path,
                 limit_for: Callable[[str], int], *,
                 wall_clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.audit = audit
        self.dir = Path(data_dir)
        self.limit_for = limit_for
        self.wall_clock = wall_clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_snapshot = ""
        self._last_snapshot_at = 0.0

    # -- thread --------------------------------------------------------------- #
    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="org-session-maintenance",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(LOCK_JOIN_SECONDS)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:  # noqa: BLE001  the loop must survive any error
                log.exception("Session maintenance failed; retrying")
            self._stop.wait(TICK_SECONDS)

    def run_once(self) -> None:
        close_expired(self.store, self.audit)
        self.keepalive()
        self.handle_requests()
        self.write_snapshot()

    # -- keepalive ------------------------------------------------------------ #
    def keepalive(self) -> int:
        """Ping every session whose keepalive is due. Returns how many were
        closed because SAP no longer knew them."""
        closed = 0
        for session in self.store.keepalive_due():
            if session.closed or not session.lock.acquire(blocking=False):
                continue        # a tool call is running: it renews the session itself
            try:
                session.client.ping()
            except SessionExpiredError:
                self.store.drop(session)
                session.closed = True
                session.client.close()          # already gone in SAP: no Logout sent
                self.audit.write("keepalive_failed", sap_user=session.sap_user,
                                 session=session.id, reason="session_rejected",
                                 action="session_closed")
                log.info("Keepalive: SAP ended a session of %s; token invalidated",
                         session.sap_user)
                closed += 1
            except ServiceLayerError as exc:
                self.store.keepalive_done(session, ok=False)
                self.audit.write("keepalive_failed", sap_user=session.sap_user,
                                 session=session.id, reason=type(exc).__name__,
                                 http_status=exc.status_code, action="retry")
                log.warning("Keepalive could not reach SAP (%s); retrying",
                            type(exc).__name__)
            else:
                self.store.keepalive_done(session, ok=True)
            finally:
                session.lock.release()
        return closed

    # -- administration ------------------------------------------------------- #
    def close_user(self, sap_user: str, by: str) -> int:
        sessions = self.store.take_user(sap_user)
        self.audit.write("sessions_closed_admin", sap_user=sap_user.strip(),
                         sessions=len(sessions), by=by)
        close_sessions(sessions, self.audit, "session_closed_admin")
        return len(sessions)

    def close_all(self, event: str = "service_stopped") -> int:
        sessions = self.store.take_all()
        self.audit.write(event, sessions=len(sessions))      # also with none open
        close_sessions(sessions, self.audit, "session_closed_" + event)
        return len(sessions)

    def handle_requests(self) -> None:
        folder = self.dir / REQUESTS_DIR
        if not folder.is_dir():
            return
        for path in sorted(folder.iterdir()):
            if not _REQUEST_NAME.match(path.name):
                continue
            result_path = path.with_name(path.name.replace(".request.json", ".result.json"))
            try:
                request = json.loads(path.read_text(encoding="utf-8"))
                command = request.get("command")
                user = str(request.get("user") or "").strip()
                by = str(request.get("by") or "unknown")[:128]
                if command != "close" or not user or len(user) > MAX_USER_LENGTH:
                    result: dict[str, Any] = {"ok": False, "error": "invalid request"}
                else:
                    result = {"ok": True, "user": user, "closed": self.close_user(user, by)}
            except (OSError, ValueError, AttributeError) as exc:
                result = {"ok": False, "error": f"unreadable request ({type(exc).__name__})"}
            try:
                path.unlink()
            except OSError:
                pass
            try:
                _write_json(result_path, result)
            except OSError as exc:
                log.error("Cannot write the administration result: %s", exc)

    def write_snapshot(self, running: bool = True, force: bool = False) -> None:
        rows = self.store.snapshot()
        counts: dict[str, int] = {}
        for row in rows:
            if row["state"] != "waiting_takeover":
                counts[user_key(row["user"])] = counts.get(user_key(row["user"]), 0) + 1
        sessions = [{"user": r["user"], "state": r["state"],
                     "sessions": counts.get(user_key(r["user"]), 0),
                     "limit": self.limit_for(r["user"]),
                     "started": _iso(r["started"]), "last_used": _iso(r["last_used"]),
                     "expires": _iso(r["expires"])} for r in rows]
        body = json.dumps({"running": running, "sessions": sessions}, sort_keys=True)
        now = self.wall_clock()
        if (not force and body == self._last_snapshot
                and now - self._last_snapshot_at < SNAPSHOT_REFRESH_SECONDS):
            return
        try:
            _write_json(self.dir / SNAPSHOT_FILE, {"written_at": _iso(now), "written_epoch": now,
                                                   "running": running, "sessions": sessions})
        except OSError as exc:
            log.error("Cannot write %s: %s", SNAPSHOT_FILE, exc.strerror or type(exc).__name__)
            return
        self._last_snapshot, self._last_snapshot_at = body, now

    def shutdown(self) -> int:
        """Service stop: end the thread, close every session, publish an empty list."""
        self.stop()
        closed = self.close_all()
        self.write_snapshot(running=False, force=True)
        return closed



# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #
def read_snapshot(data_dir: Path) -> dict[str, Any] | None:
    try:
        return json.loads((data_dir / SNAPSHOT_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def print_list(data_dir: Path, now: float | None = None) -> int:
    snap = read_snapshot(data_dir)
    if snap is None:
        print("No session list yet: the service has not run with this version.")
        return 1
    now = time.time() if now is None else now
    age = now - float(snap.get("written_epoch") or 0)
    if not snap.get("running"):
        print(f"The service is STOPPED (since {snap.get('written_at')}): no open sessions.")
        return 0
    if age > SNAPSHOT_STALE_SECONDS:
        print(f"WARNING: the list is {int(age)} s old ({snap.get('written_at')}); "
              "the service may not be running.")
    sessions = snap.get("sessions") or []
    if not sessions:
        print("No open sessions.")
        return 0
    print(f"{'USER':<24} {'SESSIONS':<9} {'STARTED':<20} {'LAST USE':<20} {'EXPIRES':<20} STATE")
    for s in sessions:
        print(f"{s['user']:<24} {str(s['sessions']) + '/' + str(s['limit']):<9} "
              f"{s['started'][:19].replace('T', ' '):<20} "
              f"{s['last_used'][:19].replace('T', ' '):<20} "
              f"{s['expires'][:19].replace('T', ' '):<20} {s['state']}")
    return 0


def request_close(data_dir: Path, user: str, by: str,
                  wait_seconds: float = CLOSE_WAIT_SECONDS) -> dict[str, Any] | None:
    """Ask the running service to close ``user``'s sessions; None on timeout."""
    folder = data_dir / REQUESTS_DIR
    rid = secrets.token_hex(8)
    request_path = folder / f"{rid}.request.json"
    result_path = folder / f"{rid}.result.json"
    _write_json(request_path, {"command": "close", "user": user, "by": by,
                               "requested_at": _iso(time.time())})
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if result_path.is_file():
            try:
                result = json.loads(result_path.read_text(encoding="utf-8"))
            except ValueError:
                time.sleep(0.2)     # being written
                continue
            result_path.unlink(missing_ok=True)
            return result
        time.sleep(0.5)
    request_path.unlink(missing_ok=True)
    return None


def _main(argv: list[str]) -> int:
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from src.org.config import load_org_settings

    parser = argparse.ArgumentParser(prog="python -m src.org.maintenance")
    parser.add_argument("command", choices=["list", "close"])
    parser.add_argument("user", nargs="?")
    parser.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    settings = load_org_settings(args.config, root)
    if args.command == "list":
        return print_list(settings.data_dir)
    if not args.user or not args.user.strip():
        parser.error("close needs the SAP user name")
    user = args.user.strip()
    snap = read_snapshot(settings.data_dir)
    if snap is not None and not snap.get("running"):
        print("The service is stopped: there are no open sessions to close.")
        return 0
    result = request_close(settings.data_dir, user, getpass.getuser(), CLOSE_WAIT_SECONDS)
    if result is None:
        print(f"The service did not answer in {CLOSE_WAIT_SECONDS} s: is SapB1McpOrg running?")
        return 1
    if not result.get("ok"):
        print(f"Refused by the service: {result.get('error')}")
        return 1
    print(f"{user}: {result['closed']} session(s) closed (token invalidated, SAP Logout sent).")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
