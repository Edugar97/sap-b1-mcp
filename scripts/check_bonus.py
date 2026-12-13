"""Read-only checks behind the bonus tools: schema, counts and access only.

    .venv\\Scripts\\python scripts\\check_bonus.py --config ..\\org.toml
        --user SAP_USER [--table NAME ...] [--level-field U_FIELD]
        [--access-only]

Prints field names, counts and yes / no answers, NEVER business data or
personal data:

1. User tables (UserTablesMD): for every --table NAME (without the "@"),
   whether it is defined, its type, and whether the Service Layer exposes it
   as the entity set U_NAME ($metadata), with its fields.
2. User fields (UserFieldsMD) of OHEM, OITM, OCLG and of the --table tables:
   name, description and type (metadata, not data).
3. $metadata of EmployeeInfo, Item and Activity: their user fields and
   whether the standard fields the bonus reports need are present.
4. Counts: rows per user table, employees, employees with an SAP user and,
   with --level-field, employees per value of that field (values and counts
   only, never who).
5. Access of the signed-in user (--access-only runs this section alone):
   for every user table and for EmployeesInfo with --level-field, whether one
   row can be read and which field names come back (never their values).

--user is mandatory: the script signs in as that SAP user and asks for its
password (getpass; never stored, never shown, stored passwords never read).
If SAP rejects the login it stops at once without retrying. Only GET
requests besides Login / Logout.
"""
from __future__ import annotations

import argparse
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import load_settings  # noqa: E402
from src.script_login import (add_user_argument, ask_password, make_client,  # noqa: E402
                              sign_in)
from src.service_layer import (AccessDeniedError, ServiceLayerClient,  # noqa: E402
                               ServiceLayerError, UserSessionClient, odata_literal)

_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,49}")
_USER_FIELD = re.compile(r"U_[A-Za-z0-9_]+")
SYSTEM_UDF_TABLES = ("OHEM", "OITM", "OCLG")
# Standard Service Layer fields the bonus reports read, per entity type.
STANDARD_FIELDS = {
    "EmployeeInfo": ("EmployeeID", "EmployeeCode", "ApplicationUserID", "Branch",
                     "FirstName", "MiddleName", "LastName", "Active"),
    "Item": ("ItemCode", "ItemName"),
    "Activity": ("ActivityCode", "Activity", "Subject", "ActivityType", "StartDate",
                 "Duration", "DurationType", "HandledByEmployee", "HandledBy",
                 "PreviousActivity", "DocType", "DocTypeEx", "DocEntry", "DocNum"),
}


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


# -- metadata ---------------------------------------------------------------- #
class Metadata:
    def __init__(self, xml: bytes) -> None:
        tree = ET.fromstring(xml)
        self.types = {e.get("Name"): e for e in tree.iter() if local(e.tag) == "EntityType"}
        self.sets = {s.get("Name"): (s.get("EntityType") or "").rsplit(".", 1)[-1]
                     for s in tree.iter() if local(s.tag) == "EntitySet"}

    def fields(self, type_name: str) -> list[tuple[str, str]] | None:
        node = self.types.get(type_name)
        if node is None:
            return None
        return [(p.get("Name"), (p.get("Type") or "").rsplit(".", 1)[-1].rstrip(")"))
                for p in node if local(p.tag) == "Property"]

    def keys(self, type_name: str) -> list[str]:
        node = self.types.get(type_name)
        if node is None:
            return []
        return [r.get("Name") for k in node if local(k.tag) == "Key"
                for r in k if local(r.tag) == "PropertyRef"]


def udo_sets(sl: ServiceLayerClient, out: Callable[[str], None]) -> dict[str, str]:
    """Main table name (upper case) -> code of the user-defined object."""
    try:
        rows, _ = sl.get_collection("UserObjectsMD", ["Code", "TableName", "ObjectType"],
                                    max_rows=2000)
    except AccessDeniedError:
        out("UserObjectsMD: no permission")
        return {}
    except ServiceLayerError as exc:
        out(f"UserObjectsMD: error ({exc.status_code})")
        return {}
    out(f"UserObjectsMD: {len(rows)} user-defined objects")
    return {(r.get("TableName") or "").upper(): r.get("Code") for r in rows if r.get("Code")}


def user_tables_report(sl: ServiceLayerClient, meta: Metadata | None, tables: list[str],
                       out: Callable[[str], None]) -> dict[str, str]:
    """Entity set of each user table exposed by the Service Layer ("" = not)."""
    exposed: dict[str, str] = {}
    try:
        rows, _ = sl.get_collection("UserTablesMD", ["TableName", "TableDescription",
                                                     "TableType", "Archivable"],
                                    max_rows=2000)
        defined = {r.get("TableName", "").upper(): r for r in rows}
        out(f"UserTablesMD: {len(rows)} user tables defined")
    except AccessDeniedError:
        defined = None
        out("UserTablesMD: no permission")
    except ServiceLayerError as exc:
        defined = None
        out(f"UserTablesMD: error ({exc.status_code})")
    udos = udo_sets(sl, out)
    for name in tables:
        info = (defined or {}).get(name.upper())
        state = ("not readable" if defined is None else
                 f"defined, type {info.get('TableType')}" if info else "NOT DEFINED")
        # Tables of type "no object" are U_<NAME>; tables of a registered
        # object (UDO) are exposed under the object's code instead.
        entity_set = udos.get(name.upper(), f"U_{name.upper()}")
        type_name = meta.sets.get(entity_set) if meta else None
        exposed[name] = entity_set if type_name else ""
        if not type_name:
            out(f"@{name.upper()}: {state}; entity set {entity_set}: NOT EXPOSED")
            continue
        fields = meta.fields(type_name) or []
        out(f"@{name.upper()}: {state}; entity set {entity_set} (key "
            f"{', '.join(meta.keys(type_name))}); fields: "
            + ", ".join(f"{f} ({t})" for f, t in fields))
    return exposed


def user_fields_report(sl: ServiceLayerClient, tables: list[str],
                       out: Callable[[str], None]) -> None:
    names = list(SYSTEM_UDF_TABLES) + [f"@{t.upper()}" for t in tables]
    flt = " or ".join(f"TableName eq {odata_literal(t)}" for t in names)
    try:
        rows, _ = sl.get_collection("UserFieldsMD", ["TableName", "Name", "Description",
                                                     "Type", "SubType", "LinkedTable"],
                                    filter=flt, orderby="TableName,FieldID", max_rows=3000)
    except AccessDeniedError:
        out("UserFieldsMD: no permission")
        return
    except ServiceLayerError as exc:
        out(f"UserFieldsMD: error ({exc.status_code})")
        return
    for table in names:
        mine = [r for r in rows if (r.get("TableName") or "").upper() == table.upper()]
        out(f"{table}: {len(mine)} user fields")
        for r in mine:
            linked = f" | linked {r['LinkedTable']}" if r.get("LinkedTable") else ""
            out(f"  U_{r.get('Name')} | {r.get('Description')} | "
                f"{r.get('Type')}/{r.get('SubType')}{linked}")


def entity_fields_report(meta: Metadata, out: Callable[[str], None]) -> None:
    for type_name, wanted in STANDARD_FIELDS.items():
        fields = meta.fields(type_name)
        if fields is None:
            out(f"{type_name}: NOT FOUND in $metadata")
            continue
        names = {f for f, _ in fields}
        user = [f"{f} ({t})" for f, t in fields if _USER_FIELD.fullmatch(f or "")]
        missing = [f for f in wanted if f not in names]
        out(f"{type_name}: {len(wanted) - len(missing)}/{len(wanted)} standard fields present"
            + (f"; MISSING {missing}" if missing else ""))
        out(f"  user fields ({len(user)}): {', '.join(user)}")


# -- counts ------------------------------------------------------------------ #
def count(sl: ServiceLayerClient, entity_set: str, flt: str | None = None) -> str:
    params = {"$filter": flt} if flt else None
    try:
        return str(sl._request("GET", f"/{entity_set}/$count", params=params))
    except AccessDeniedError:
        return "no permission"
    except ServiceLayerError as exc:
        return f"error ({exc.status_code})"


def counts_report(sl: ServiceLayerClient, tables: list[str], exposed: dict[str, str],
                  level_field: str | None, out: Callable[[str], None]) -> None:
    for name in tables:
        if exposed.get(name):
            out(f"{exposed[name]}: {count(sl, exposed[name])} rows")
    out(f"EmployeesInfo: {count(sl, 'EmployeesInfo')} employees, "
        f"{count(sl, 'EmployeesInfo', 'ApplicationUserID gt 0')} with an SAP user")
    if level_field:
        level_counts(sl, level_field, out)


def activity_counts(sl: ServiceLayerClient, date_from: str, date_to: str,
                    out: Callable[[str], None]) -> None:
    for value in (date_from, date_to):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            out(f"Activity counts: invalid date {value!r}")
            return
    base = (f"Activity eq 'cn_Task' and StartDate ge {odata_literal(date_from)} "
            f"and StartDate le {odata_literal(date_to)}")
    out(f"Task activities {date_from}..{date_to}: {count(sl, 'Activities', base)}; "
        f"with a linked document {count(sl, 'Activities', base + ' and DocEntry ne null')}; "
        f"with a previous activity {count(sl, 'Activities', base + ' and PreviousActivity gt 0')}")


def level_counts(sl: ServiceLayerClient, level_field: str, out: Callable[[str], None]) -> None:
    """Employees per value of the level field: values and counts only."""
    try:
        rows, more = sl.get_collection("EmployeesInfo", ["EmployeeID", level_field],
                                       max_rows=20000)
    except AccessDeniedError:
        out(f"EmployeesInfo {level_field}: no permission")
        return
    except ServiceLayerError as exc:
        out(f"EmployeesInfo {level_field}: error ({exc.status_code})")
        return
    per_value: dict[str, int] = {}
    hidden = 0
    for r in rows:
        if level_field not in r:
            hidden += 1
            continue
        key = str(r.get(level_field)) if r.get(level_field) not in (None, "") else "(empty)"
        per_value[key] = per_value.get(key, 0) + 1
    out(f"EmployeesInfo per {level_field}: "
        + ", ".join(f"{k}: {v}" for k, v in sorted(per_value.items()))
        + (f"; field not returned for {hidden}" if hidden else "")
        + ("; (more rows than read)" if more else ""))


# -- access ------------------------------------------------------------------ #
def _first_row_fields(sl: ServiceLayerClient, entity_set: str,
                      select: str | None = None) -> str:
    params: dict[str, Any] = {"$top": 1}
    if select:
        params["$select"] = select
    try:
        rows = sl._request("GET", f"/{entity_set}", params=params).get("value") or []
    except AccessDeniedError:
        return "no permission"
    except ServiceLayerError as exc:
        return f"error ({exc.status_code}): {exc}"
    fields = sorted(k for k in (rows[0] if rows else {}) if not k.startswith("odata"))
    return f"readable ({len(rows)} row); fields returned: {fields}"


def access_report(sl: ServiceLayerClient, tables: list[str], level_field: str | None,
                  out: Callable[[str], None]) -> None:
    udos = udo_sets(sl, lambda _line: None)
    for name in tables:
        entity_set = udos.get(name.upper(), f"U_{name.upper()}")
        out(f"@{name.upper()} as {entity_set}: {_first_row_fields(sl, entity_set)}")
    select = "EmployeeID,EmployeeCode,ApplicationUserID,Branch,FirstName,LastName"
    if level_field:
        select += f",{level_field}"
    out(f"EmployeesInfo ({select}): {_first_row_fields(sl, 'EmployeesInfo', select)}")
    out(f"Activities: {_first_row_fields(sl, 'Activities', 'ActivityCode,PreviousActivity')}")


# -- validation (prints codes and figures on purpose) ------------------------- #
def validate_report(sl: ServiceLayerClient, config: str, date_from: str, date_to: str,
                    out: Callable[[str], None]) -> None:
    """The bonus tools' totals for the period: per level, operators and hours,
    and per operator code, productivity, quality, factor and bonus (no
    names); per responsible its code and results."""
    import time
    from src import bonus
    from src.bonus_rules import load_bonus_rules_from_config
    rules = load_bonus_rules_from_config(config, ROOT)
    if not rules.configured:
        out("No bonus rules: set [bonus] rules_file")
        return
    for key in rules.levels:
        began = time.monotonic()
        rep = bonus.operator_bonus_report(sl, rules, date_from=date_from, date_to=date_to,
                                          level=key)
        out(f"== Level {key}: {rep['summary']['operators']} operators, hours "
            f"{rep['summary']['hours']} ({time.monotonic() - began:.0f} s)")
        for op in sorted(rep["operators"], key=lambda o: o["code"]):
            out(f"  {op['code']}: productivity {op['productivity']['total']}, quality "
                f"{op['quality']['total']}, factor {op['factor']}, bonus {op['bonus']}")
        for warning in rep.get("warnings", []):
            out(f"  warning: {warning}")
    began = time.monotonic()
    rep = bonus.responsible_team_report(sl, rules, date_from=date_from, date_to=date_to)
    out(f"== Team leads: {len(rep['responsibles'])} ({time.monotonic() - began:.0f} s)")
    for row in rep["responsibles"]:
        out(f"  {row['code']}: productivity {row['productivity']} "
            f"(bonus {row['productivity_bonus']}), quality {row['quality']} "
            f"(bonus {row['quality_bonus']})")
    for warning in rep.get("warnings", []):
        out(f"  warning: {warning}")


# -- main -------------------------------------------------------------------- #
def main(argv: list[str] | None = None,
         client_factory: Callable[[], UserSessionClient] | None = None,
         out: Callable[[str], None] = print, ask=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", default=str(ROOT / "config.toml"))
    add_user_argument(parser)
    parser.add_argument("--table", action="append", default=[],
                        help="user table name without '@' (repeatable)")
    parser.add_argument("--level-field", help="user field of the employee holding the level")
    parser.add_argument("--activity-counts", nargs=2, metavar=("FROM", "TO"),
                        help="also count the task activities with a start date in the "
                             "range (YYYY-MM-DD), with a linked document and with a "
                             "previous activity (counts only)")
    parser.add_argument("--validate", nargs=2, metavar=("FROM", "TO"),
                        help="ONLY print, per level of the bonus rules, the number of "
                             "operators and their hours, and per operator its code, total "
                             "productivity, total quality, factor and bonus; then per "
                             "responsible its code, productivity, quality and bonuses. To "
                             "compare with the reference queries in SAP")
    parser.add_argument("--access-only", action="store_true",
                        help="only section 5 (what the signed-in user may read)")
    args = parser.parse_args(argv)
    bad = [t for t in args.table if not _NAME.fullmatch(t)]
    if args.level_field and not _USER_FIELD.fullmatch(args.level_field):
        bad.append(args.level_field)
    if bad:
        parser.error(f"invalid name(s): {bad}")

    if client_factory is None:
        settings = load_settings(args.config)

        def client_factory() -> UserSessionClient:
            return make_client(settings, args.user, ROOT)

    password = ask_password(args.user, ask)
    sl = client_factory()
    try:
        if not sign_in(sl, password, out):
            return 1
        password = ""
        out(f"== Signed in as {sl._username}")
        if args.validate:
            validate_report(sl, args.config, *args.validate, out)
            return 0
        if not args.access_only:
            resp = sl._http.get("/$metadata", headers={"Accept": "application/xml"})
            meta = Metadata(resp.content) if resp.status_code == 200 else None
            if meta is None:
                out(f"$metadata: HTTP {resp.status_code}")
            out("== 1. User tables")
            exposed = user_tables_report(sl, meta, args.table, out)
            out("== 2. User fields")
            user_fields_report(sl, args.table, out)
            if meta is not None:
                out("== 3. Entity fields")
                entity_fields_report(meta, out)
            out("== 4. Counts")
            counts_report(sl, args.table, exposed, args.level_field, out)
            if args.activity_counts:
                activity_counts(sl, *args.activity_counts, out)
        out("== 5. What this user can read")
        access_report(sl, args.table, args.level_field, out)
        return 0
    except ServiceLayerError as exc:
        out(f"Error: {exc}")
        return 1
    finally:
        sl.close()


if __name__ == "__main__":
    sys.exit(main())
