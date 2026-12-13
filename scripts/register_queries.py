"""Create or update in SAP the approved queries of queries/catalog.toml.

Run by hand only; the MCP server never imports or runs this script.

    python scripts/register_queries.py --config ../org.toml --user manager           # dry run
    python scripts/register_queries.py --config ../org.toml --user manager --apply   # write
    ... --apply --only MCP_X                                                              # some codes

--user is mandatory and its password is asked (getpass; never stored, stored
passwords never read). If SAP rejects the login, the script stops at once
without retrying.

Each query is applied on its own: if SAP rejects one (e.g. SQL syntax the
Service Layer does not accept), it is reported as [FAILED] and the others are
still applied; the exit status is then 1.

Safety rules:
- Only codes with the MCP_ prefix are ever read for comparison, created or
  updated. Other stored queries in SAP are never touched.
- Every SQL file must pass the SELECT-only validation in src/queries.py.
- Before an update, the SqlText difference (SAP -> catalog) is printed.
- Nothing is ever deleted. MCP_ queries in SAP that are not in the catalog are
  only reported.
"""
from __future__ import annotations

import argparse
import difflib
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.queries import (CODE_PREFIX, ApprovedQuery, QueryCatalogError,  # noqa: E402
                         check_code, load_catalog)
from src.script_login import (add_user_argument, ask_password, make_client,  # noqa: E402
                              sign_in)
from src.service_layer import (NotFoundError, ServiceLayerClient,  # noqa: E402
                               ServiceLayerError, UserSessionClient, _next_link)

_ITEM_PATH = re.compile(r"/SQLQueries\('MCP_[A-Z0-9_]{1,26}'\)")
_NOT_FOUND_SAP_CODES = {-2028}


class QueryAdminClient(UserSessionClient):
    """Service Layer client that may also create / update MCP_ stored queries.

    Still refuses DELETE and any write outside /SQLQueries.
    """

    def _write_allowed(self, method: str, path: str) -> bool:
        if super()._write_allowed(method, path):
            return True
        if method == "POST" and path == "/SQLQueries":
            return True
        return method == "PATCH" and bool(_ITEM_PATH.fullmatch(path))


@dataclass
class Action:
    query: ApprovedQuery
    kind: str  # "create", "update" or "unchanged"
    changes: list[str] = field(default_factory=list)
    diff: list[str] = field(default_factory=list)


def _normalize_sql(text: str | None) -> str:
    lines = [line.rstrip() for line in (text or "").replace("\r\n", "\n").split("\n")]
    return "\n".join(line for line in lines if line.strip())


def _comparable(text: str) -> str:
    return " ".join(text.replace('"', "").split())


def _get_existing(client: ServiceLayerClient, code: str) -> dict[str, Any] | None:
    check_code(code)
    try:
        return client._request("GET", f"/SQLQueries('{code}')")
    except NotFoundError:
        return None
    except ServiceLayerError as exc:
        if exc.sap_code in _NOT_FOUND_SAP_CODES:
            return None
        raise


def build_plan(client: ServiceLayerClient, catalog: dict[str, ApprovedQuery]) -> list[Action]:
    actions = []
    for query in catalog.values():
        current = _get_existing(client, query.code)
        if current is None:
            actions.append(Action(query, "create"))
            continue
        changes, diff = [], []
        if (current.get("SqlName") or "") != query.name:
            changes.append(f"SqlName: {current.get('SqlName')!r} -> {query.name!r}")
        if (current.get("ParamList") or "") != query.param_names:
            changes.append(f"ParamList: {current.get('ParamList')!r} -> {query.param_names!r}")
        old_sql, new_sql = _normalize_sql(current.get("SqlText")), _normalize_sql(query.sql)
        # SAP stores the text with its identifiers quoted ("ItemCode") and its
        # own spacing: neither alone is a change.
        if _comparable(old_sql) != _comparable(new_sql):
            changes.append("SqlText")
            diff = list(difflib.unified_diff(old_sql.splitlines(), new_sql.splitlines(),
                                             "SAP", "catalog", lineterm=""))
        actions.append(Action(query, "update" if changes else "unchanged", changes, diff))
    return actions


def find_orphans(client: ServiceLayerClient, catalog: dict[str, ApprovedQuery]) -> list[str]:
    """MCP_ codes registered in SAP but missing from the catalog (report only)."""
    data = client._request("GET", "/SQLQueries", params={"$select": "SqlCode"})
    codes = [r.get("SqlCode") for r in data.get("value", [])]
    link = _next_link(data)
    while link:
        data = client._request("GET", client._relative_link(link))
        codes.extend(r.get("SqlCode") for r in data.get("value", []))
        link = _next_link(data)
    return sorted(c for c in codes if c and c.startswith(CODE_PREFIX) and c not in catalog)


def apply_plan(client: ServiceLayerClient, actions: list[Action],
               out=print) -> list[str]:
    """Create / update every action on its own: a query SAP rejects is
    reported and the others are still applied. Returns the failed codes."""
    failed = []
    for action in actions:
        q = action.query
        check_code(q.code)  # never write anything without the MCP_ prefix
        body = {"SqlName": q.name, "SqlText": q.sql, "ParamList": q.param_names}
        try:
            if action.kind == "create":
                client._request("POST", "/SQLQueries", json={"SqlCode": q.code, **body})
            elif action.kind == "update":
                client._request("PATCH", f"/SQLQueries('{q.code}')", json=body)
        except ServiceLayerError as exc:
            failed.append(q.code)
            out(f"[FAILED] {q.code}: SAP error: {exc}")
            continue
        out(f"[DONE] {q.code} ({action.kind})")
    return failed


def print_plan(actions: list[Action], orphans: list[str], out=print) -> None:
    for action in actions:
        out(f"[{action.kind.upper()}] {action.query.code} - {action.query.name}")
        for change in action.changes:
            out(f"    changes {change}")
        for line in action.diff:
            out(f"    {line}")
    for code in orphans:
        out(f"[NOT IN CATALOG] {code} exists in SAP; left untouched")


def main(argv: list[str] | None = None, client_factory=None, ask=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", default=str(ROOT / "config.toml"))
    add_user_argument(parser)
    parser.add_argument("--catalog", default=str(ROOT / "queries" / "catalog.toml"))
    parser.add_argument("--apply", action="store_true",
                        help="really create / update the queries in SAP")
    parser.add_argument("--only", action="append", default=[], metavar="CODE",
                        help="register only this catalog code (repeatable)")
    args = parser.parse_args(argv)

    try:
        catalog = load_catalog(Path(args.catalog))
    except QueryCatalogError as exc:
        print(f"Catalog error: {exc}", file=sys.stderr)
        return 2
    unknown = [c for c in args.only if c not in catalog]
    if unknown:
        print(f"Not in the catalog: {unknown}", file=sys.stderr)
        return 2
    full_catalog = catalog      # other catalog codes are not "not in catalog"
    if args.only:
        catalog = {c: q for c, q in catalog.items() if c in args.only}

    if client_factory is None:
        from src.config import load_settings
        settings = load_settings(args.config)
        if settings.mode == "simulated":
            print("[service_layer] mode is 'simulated': there is no SAP to register "
                  "queries in (the simulator answers the catalog queries itself).",
                  file=sys.stderr)
            return 2

        def client_factory():
            return make_client(settings, args.user, ROOT, QueryAdminClient)

    password = ask_password(args.user, ask)
    client = client_factory()
    try:
        if not sign_in(client, password):
            return 1
        password = ""
        actions = build_plan(client, catalog)
        orphans = find_orphans(client, full_catalog)
        print_plan(actions, orphans)
        pending = [a for a in actions if a.kind != "unchanged"]
        if not pending:
            print("Nothing to do.")
            return 0
        if not args.apply:
            print(f"Dry run: {len(pending)} change(s) planned. Run again with --apply to "
                  "write them to SAP.")
            return 0
        failed = apply_plan(client, pending)
        print(f"Applied {len(pending) - len(failed)} change(s)"
              + (f"; {len(failed)} failed: {failed}" if failed else "."))
        return 1 if failed else 0
    except ServiceLayerError as exc:
        print(f"SAP error: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
