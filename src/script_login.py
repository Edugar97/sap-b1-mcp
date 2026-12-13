"""Sign-in of the command-line scripts that talk to the Service Layer.

Rules (there is no technical user with a stored password):
- ``--user`` is mandatory: the person running the script signs in as
  themselves.
- The password is ALWAYS asked with getpass (not shown, never stored). Stored
  passwords (credential manager) are never read.
- One login only. If SAP rejects it, the script stops at once without
  retrying, so the account does not get closer to SAP's lockout,
  and it never logs in again during the run: a session that ends mid-run
  stops the script (``SessionExpiredError``).
"""
from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path
from typing import Any, Callable, TypeVar

from src.config import Settings
from src.service_layer import AuthenticationError, UserSessionClient

LOGIN_REJECTED = "SAP rejected the login. The script does not retry, so the account gets no closer to a lockout."
NO_CONSOLE = ("This script asks for the SAP password for {user}: run it in a separate "
              "PowerShell window (not from Claude Code).")

C = TypeVar("C", bound=UserSessionClient)
Ask = Callable[[str], str]


def add_user_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--user", required=True,
                        help="SAP user to sign in with; its password is asked (not stored)")


def ask_password(user: str, ask: Ask | None = None) -> str:
    """The password of ``user``, typed by the person (getpass)."""
    if ask is None:
        if not sys.stdin or not sys.stdin.isatty():
            raise SystemExit(NO_CONSOLE.format(user=user))
        ask = getpass.getpass
    return ask(f"SAP password for {user} (not shown, not stored): ")


def make_client(settings: Settings, user: str, root: str | Path,
                cls: type[C] = UserSessionClient, **kwargs: Any) -> C:
    """A single-login client of ``cls`` for the configured mode (live, or the
    in-process simulator, which accepts any credentials)."""
    transport = None
    if settings.mode == "simulated":
        from src.simulator import SimulatedServiceLayer

        data_dir = Path(settings.sample_data_dir)
        if not data_dir.is_absolute():
            data_dir = Path(root) / data_dir
        transport = SimulatedServiceLayer(data_dir)
    return cls(settings.base_url, settings.company_db, user.strip(), verify=settings.verify,
               timeout=settings.timeout, transport=transport, **kwargs)


def sign_in(client: UserSessionClient, password: str,
            out: Callable[[str], None] = print) -> bool:
    """POST /Login once. False (message printed, client closed) when SAP
    rejects it; the caller must stop."""
    try:
        client.open(password)
    except AuthenticationError as exc:
        # SAP's numeric code only: its text could name the user or the database.
        out(f"{LOGIN_REJECTED} (HTTP {exc.status_code}, SAP code {exc.sap_code})")
        client.close()
        return False
    return True
