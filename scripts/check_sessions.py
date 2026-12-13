"""Checks that the Service Layer accepts several sessions of the SAME SAP user
at once, and that none blocks the other (needed by [org] session_overrides).

    .venv\\Scripts\\python scripts\\check_sessions.py --config ..\\org.toml --user USER

Read-only and without business data: it opens N sessions (POST /Login),
sends the connector's keepalive read (one activity type code, not shown) on
each, interleaved, closes the first one and checks the others still work,
then logs out of all. Output: only HTTP outcomes, the SessionTimeout and the
verdict. --user is mandatory and its password is asked (getpass; never
stored, stored passwords never read). If SAP rejects the first login the
script stops at once without retrying. Works with [service_layer] mode =
"simulated" too (invented users in sample_data/sim_users.json).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import Settings, load_settings  # noqa: E402
from src.script_login import (LOGIN_REJECTED, add_user_argument,  # noqa: E402
                              ask_password)
from src.service_layer import (AuthenticationError, ServiceLayerError,  # noqa: E402
                               SessionExpiredError, UserSessionClient)


def _ping(client: UserSessionClient) -> str:
    try:
        client.ping()
        return "ok"
    except SessionExpiredError:
        return "REJECTED (401)"
    except ServiceLayerError as exc:
        return f"error ({type(exc).__name__}, HTTP {exc.status_code})"


def check(settings: Settings, user: str, password: str, count: int = 2,
          transport=None) -> bool:
    clients: list[UserSessionClient] = []
    try:
        for n in range(1, count + 1):
            client = UserSessionClient(settings.base_url, settings.company_db, user,
                                       verify=settings.verify, timeout=settings.timeout,
                                       transport=transport)
            try:
                client.open(password)
            except AuthenticationError as exc:
                # SAP's code only: its text could name the user or the database.
                print(f"Session {n}: {LOGIN_REJECTED} (HTTP {exc.status_code}, "
                      f"SAP code {exc.sap_code})")
                client.close()
                return False
            clients.append(client)
            print(f"Session {n}: login ok (SessionTimeout {client.session_seconds // 60} min)")
        results = []
        for round_ in (1, 2):                    # interleaved: 1, 2, ..., 1, 2, ...
            for n, client in enumerate(clients, 1):
                outcome = _ping(client)
                results.append(outcome == "ok")
                print(f"Round {round_}, session {n}: keepalive read {outcome}")
        if count > 1:
            clients[0].close()
            print("Session 1: logged out")
            for n, client in enumerate(clients[1:], 2):
                outcome = _ping(client)
                results.append(outcome == "ok")
                print(f"After closing session 1, session {n}: keepalive read {outcome}")
        accepted = all(results)
        print(f"VERDICT: SAP {'ACCEPTS' if accepted else 'DOES NOT ACCEPT'} {count} "
              f"simultaneous sessions of {user}"
              + ("; none blocked the other." if accepted else "."))
        return accepted
    finally:
        for client in clients:
            client.close()                       # POST /Logout (skipped if already closed)


def main(argv: list[str] | None = None, ask=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", required=True, help="org.toml or config.toml")
    add_user_argument(parser)
    parser.add_argument("--sessions", type=int, default=2, choices=range(2, 6))
    args = parser.parse_args(argv)
    settings = load_settings(args.config)
    transport = None
    if settings.mode == "simulated":
        from src.simulator import SimulatedServiceLayer
        transport = SimulatedServiceLayer.with_users_file(ROOT / settings.sample_data_dir)
    print(f"Service Layer: {settings.mode} mode, database {settings.company_db}")
    ok = check(settings, args.user.strip(), ask_password(args.user.strip(), ask),
               args.sessions, transport)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
