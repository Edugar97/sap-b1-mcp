"""Configuration loading. Secrets live in the OS credential store (keyring),
never in the TOML file.

[service_layer] mode:
- "live" (default): connect to the real Service Layer; the password is read
  from the OS credential manager.
- "simulated": no network and no credential manager; a local simulator
  (src/simulator/) answers with the invented data in ``sample_data_dir``.

Store credentials once (live mode only):
    python -m src.config set-credentials --company-db MY_COMPANY_DB --user mcp_readonly
"""
from __future__ import annotations

import argparse
import getpass
import tomllib
from dataclasses import dataclass
from pathlib import Path

KEYRING_SERVICE = "sap-b1-mcp"
MODES = ("live", "simulated")


@dataclass(frozen=True)
class Settings:
    base_url: str
    company_db: str
    username: str
    verify: bool | str
    timeout: float
    mode: str = "live"
    sample_data_dir: str = "sample_data"
    company_label: str = ""        # e.g. "TEST_DB (test copy)"; shown in every tool answer
    test_database: bool = False

    def database_info(self) -> dict[str, object]:
        """The connected database, attached to every tool answer so the model
        knows where the data comes from (and that a test copy may be old)."""
        return {"company_db": self.company_db,
                "label": self.company_label or self.company_db,
                "test_database": self.test_database}


def _account(company_db: str, username: str) -> str:
    return f"{company_db}:{username}"


def load_settings(path: str | Path = "config.toml") -> Settings:
    """Read [service_layer] without touching the credential manager."""
    with open(path, "rb") as fh:
        sl = tomllib.load(fh)["service_layer"]
    mode = str(sl.get("mode", "live")).strip().lower()
    if mode not in MODES:
        raise ValueError(f"[service_layer] mode must be one of {list(MODES)}, not {mode!r}")
    if mode == "simulated":
        return Settings(base_url="https://simulated.invalid/b1s/v1",
                        company_db="SIMULATED", username="simulated", verify=True,
                        timeout=float(sl.get("timeout_seconds", 30)), mode=mode,
                        sample_data_dir=str(sl.get("sample_data_dir") or "sample_data"),
                        company_label=str(sl.get("company_label")
                                          or "Simulator (invented data)"),
                        test_database=True)
    ca_bundle = sl.get("ca_bundle") or ""
    verify: bool | str = ca_bundle if ca_bundle else bool(sl.get("verify_tls", True))
    return Settings(
        base_url=sl["base_url"],
        company_db=sl["company_db"],
        # Organization mode signs in with each person's SAP user: no technical
        # user in its config. stdio mode needs one (load_config checks it).
        username=str(sl.get("username") or ""),
        verify=verify,
        timeout=float(sl.get("timeout_seconds", 30)),
        mode=mode,
        company_label=str(sl.get("company_label") or ""),
        test_database=bool(sl.get("test_database", False)),
    )


def load_config(path: str | Path = "config.toml") -> tuple[Settings, str]:
    """Return (settings, password). In simulated mode the password is empty and
    the credential manager is never read. Raises if live credentials are missing."""
    settings = load_settings(path)
    if settings.mode == "simulated":
        return settings, ""
    if not settings.username:
        raise RuntimeError("[service_layer] username is required for the technical user "
                           "(stdio mode)")
    import keyring  # live mode only

    password = keyring.get_password(KEYRING_SERVICE, _account(settings.company_db, settings.username))
    if not password:
        raise RuntimeError(
            "No credentials found. Run: python -m src.config set-credentials "
            f"--company-db {settings.company_db} --user {settings.username}"
        )
    return settings, password


def _main() -> None:
    import keyring

    parser = argparse.ArgumentParser(description="Manage SAP B1 MCP credentials")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("set-credentials", "delete-credentials"):
        p = sub.add_parser(name)
        p.add_argument("--company-db", required=True)
        p.add_argument("--user", required=True)
    args = parser.parse_args()
    account = _account(args.company_db, args.user)
    if args.cmd == "set-credentials":
        keyring.set_password(KEYRING_SERVICE, account, getpass.getpass("SAP password: "))
        print("Stored in the OS credential manager.")
    else:
        keyring.delete_password(KEYRING_SERVICE, account)
        print("Removed.")


if __name__ == "__main__":
    _main()
