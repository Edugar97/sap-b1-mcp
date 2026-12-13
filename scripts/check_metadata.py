"""Confirm in the Service Layer $metadata the field names used by the
production order tools (read-only: one GET /$metadata after the login).

    .venv\\Scripts\\python scripts\\check_metadata.py --config ..\\org.toml --user manager

Signs in as --user (mandatory); the password is asked (getpass; never stored,
stored passwords never read). If SAP rejects the login it stops at once
without retrying. Prints,
for ProductionOrder and ProductionOrderLine, which expected fields exist, and
the members of the status enumeration. Exit status 1 if anything is missing.
"""
from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.config import load_settings  # noqa: E402
from src.script_login import add_user_argument, ask_password, make_client, sign_in  # noqa: E402
from src.service_layer import ServiceLayerClient, ServiceLayerError  # noqa: E402

LINE_FIELDS = ("LineNumber", "ItemNo", "ItemName", "ItemType", "BaseQuantity",
               "PlannedQuantity", "IssuedQuantity", "ProductionOrderIssueType", "Warehouse")
FILTER_FIELDS = ("ProductionOrderStatus", "ItemNo", "DueDate", "PostingDate", "StartDate",
                 "DocumentNumber", "AbsoluteEntry")
STATUS_ENUM = "BoProductionOrderStatusEnum"


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def main(argv: list[str] | None = None, ask=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=str(ROOT / "config.toml"))
    add_user_argument(parser)
    parser.add_argument("--entity-set", action="append", default=[],
                        help="also list every field name (and type) of this entity set, "
                             "e.g. Activities; repeatable. Schema only, no data")
    args = parser.parse_args(argv)
    settings = load_settings(args.config)
    password = ask_password(args.user, ask)
    sl = make_client(settings, args.user, ROOT)
    try:
        if not sign_in(sl, password):
            return 1
        password = ""
        resp = sl._http.get("/$metadata", headers={"Accept": "application/xml"})
    except ServiceLayerError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        sl.close()
    if resp.status_code != 200:
        print(f"GET /$metadata answered {resp.status_code}", file=sys.stderr)
        return 1

    tree = ET.fromstring(resp.content)
    # Document lines are complex types in the Service Layer, not entity types.
    entities = {e.get("Name"): {p.get("Name") for p in e if local(p.tag) in
                                ("Property", "NavigationProperty")}
                for e in tree.iter() if local(e.tag) in ("EntityType", "ComplexType")}
    enums = {e.get("Name"): [m.get("Name") for m in e if local(m.tag) == "Member"]
             for e in tree.iter() if local(e.tag) == "EnumType"}

    if args.entity_set:
        types = {e.get("Name"): e for e in tree.iter() if local(e.tag) == "EntityType"}
        sets = {s.get("Name"): s.get("EntityType", "").rsplit(".", 1)[-1]
                for s in tree.iter() if local(s.tag) == "EntitySet"}
        for name in args.entity_set:
            type_name = sets.get(name)
            node = types.get(type_name or "")
            if node is None:
                print(f"\n{name}: entity set NOT FOUND")
                continue
            print(f"\n{name} (EntityType {type_name})")
            for p in node:
                kind = local(p.tag)
                if kind not in ("Key", "Property", "NavigationProperty"):
                    continue
                if kind == "Key":
                    keys = [r.get("Name") for r in p if local(r.tag) == "PropertyRef"]
                    print(f"  key: {', '.join(keys)}")
                    continue
                ptype = (p.get("Type") or p.get("ToRole") or "").rsplit(".", 1)[-1]
                members = enums.get(ptype)
                extra = f"  [{', '.join(members)}]" if members else ""
                print(f"  {p.get('Name')}: {ptype}{extra}")
        return 0

    missing = 0
    checks = (("ProductionOrder", tuple(dict.fromkeys(
                  ServiceLayerClient.PRODUCTION_ORDER_FIELDS + FILTER_FIELDS
                  + ("ProductionOrderLines",))),),
              ("ProductionOrderLine", LINE_FIELDS))
    for entity, fields in checks:
        found = entities.get(entity)
        if found is None:
            print(f"{entity}: entity type NOT FOUND")
            missing += 1
            continue
        absent = [f for f in fields if f not in found]
        print(f"{entity}: {len(fields) - len(absent)}/{len(fields)} expected fields present")
        for f in absent:
            print(f"  MISSING: {f}")
        missing += len(absent)
    print(f"{STATUS_ENUM}: {enums.get(STATUS_ENUM, 'NOT FOUND')}")
    expected = set(ServiceLayerClient.PRODUCTION_ORDER_STATUSES.values())
    if not expected <= set(enums.get(STATUS_ENUM, [])):
        print(f"  MISSING members: {sorted(expected - set(enums.get(STATUS_ENUM, [])))}")
        missing += 1
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
