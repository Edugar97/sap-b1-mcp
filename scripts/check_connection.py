"""Quick end-to-end check of the Service Layer client (read-only).

    python scripts/check_connection.py --config ../org.toml --user manager
    python scripts/check_connection.py --config ../org.toml --user manager --item X

Signs in as --user (mandatory); the password is asked (getpass; never stored,
stored passwords never read). If SAP rejects the login it stops at once
without retrying. Without --item / --customer it only confirms TLS and the
login (no data). Works in "live" and "simulated" modes of [service_layer].
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import load_settings  # noqa: E402
from src.script_login import add_user_argument, ask_password, make_client, sign_in  # noqa: E402
from src.service_layer import ServiceLayerError  # noqa: E402


def main(argv: list[str] | None = None, ask=None, client_factory=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default=str(ROOT / "config.toml"))
    add_user_argument(parser)
    parser.add_argument("--item")
    parser.add_argument("--customer")
    args = parser.parse_args(argv)
    settings = load_settings(args.config)
    password = ask_password(args.user, ask)
    sl = client_factory() if client_factory else make_client(settings, args.user, ROOT)
    try:
        if not sign_in(sl, password):
            return 1
        password = ""
        print(f"Login OK ({settings.mode} mode, SessionTimeout {sl.session_seconds // 60} min)")
        if args.item:
            print(json.dumps(sl.get_item_stock(args.item), indent=2))
        if args.customer:
            print(json.dumps(sl.get_business_partner(args.customer), indent=2))
        return 0
    except ServiceLayerError as exc:
        print(f"Error: {exc}")
        return 1
    finally:
        sl.close()


if __name__ == "__main__":
    sys.exit(main())
