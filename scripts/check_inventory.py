"""Read-only checks behind the inventory tools: schema, counts and access only.

    .venv\\Scripts\\python scripts\\check_inventory.py --config ..\\org.toml
        --user SAP_USER [--query CODE ...] [--run-query CODE ...]

Prints field names, counts and yes / no answers, NEVER item, warehouse,
batch or cost values:

1. $metadata: fields of Item, ItemWarehouseInfo, BatchNumberDetail,
   Warehouse and ItemGroups; entity sets about batches, stock or
   warehouses; members of the valuation method enumeration.
2. Number of items per valuation method (CostAccountingMethod) and of
   batch-managed items; number of batches.
3. User-defined fields (UserFieldsMD) of OITM, OITW and OBTN: name,
   description, type and valid values (metadata, not data).
4. For every --query CODE: the tables its stored SQL reads (names only) and
   its parameters.
5. Access of the signed-in user: Items with ItemWarehouseInfoCollection
   (and whether cost fields come back non-zero), Warehouses, ItemGroups,
   BatchNumberDetails, and for every --run-query CODE whether
   POST /SQLQueries('CODE')/List answers (first page of one row), reporting
   only its column names and whether cost-like columns are non-zero. A code
   of queries/catalog.toml runs with sample parameter values chosen here (a
   batch-managed item with stock, one of its batches, a wide date range),
   never printed; for MCP_INV_BATCH_BY_ITEM it also says whether the batch
   quantities add up to the item's stock per warehouse. Other codes run
   without parameters. --access-only runs this section alone.

6. Only with --validate N: the totals the inventory tools give for the N
   items with the most stock and one batch item (its batch value, and as a
   second opinion its movement history added up per warehouse), to compare
   with SAP's stock audit report. This is the one section that prints item
   codes and figures, on purpose.

--user-query-columns TABLE prints the column names of TABLE used by the
queries saved in the SAP client's query manager (names only): the way to
learn a table's fields when the Service Layer has no schema for it.

--user is mandatory: the script signs in as that SAP user and asks for its
password (getpass; never stored, never shown, stored passwords never read).
If SAP rejects the login it stops at once without retrying. Nothing is
written to SAP: the only POST besides Login / Logout is the List action of
the --run-query codes, which only reads.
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
from src.queries import (ApprovedQuery, QueryCatalogError, build_param_list,  # noqa: E402
                         load_catalog)
from src.service_layer import (AccessDeniedError, ServiceLayerClient,  # noqa: E402
                               ServiceLayerError, UserSessionClient, odata_literal)

CATALOG_PATH = ROOT / "queries" / "catalog.toml"
ENTITY_TYPES = ("Item", "ItemWarehouseInfo", "BatchNumberDetail", "Warehouse", "ItemGroups")
ENTITY_SET_HINT = re.compile(r"batch|serial|stock|warehouse|itemgroup|inventory", re.I)
USER_FIELD_TABLES = ("OITM", "OITW", "OBTN")
QUERY_CODE = re.compile(r"[A-Za-z0-9_]{1,30}")
# Also the Spanish spellings: SAP Business One is often localized, and its
# column names and descriptions follow the localization.
COST_HINT = re.compile(r"price|cost|value|valor|costo|precio", re.I)
_TABLE = re.compile(r'\b(?:FROM|JOIN)\s+(?:"?[A-Za-z0-9_]+"?\s*\.\s*)?"?([A-Za-z][A-Za-z0-9_]*)"?',
                    re.I)


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


class ProbeClient(UserSessionClient):
    """Read-only client that may also run the List action of the stored
    queries named on the command line (reading only, one row per page)."""

    def __init__(self, *args: Any, run_codes: tuple[str, ...] = (), **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._run_paths = {f"/SQLQueries('{c}')/List" for c in run_codes}

    def _write_allowed(self, method: str, path: str) -> bool:
        return super()._write_allowed(method, path) or (
            method == "POST" and path in self._run_paths)


# -- 1. metadata ------------------------------------------------------------- #
def metadata_report(xml: bytes, out: Callable[[str], None]) -> dict[str, list[str]]:
    tree = ET.fromstring(xml)
    types = {e.get("Name"): e for e in tree.iter() if local(e.tag) in ("EntityType", "ComplexType")}
    enums = {e.get("Name"): [m.get("Name") for m in e if local(m.tag) == "Member"]
             for e in tree.iter() if local(e.tag) == "EnumType"}
    fields: dict[str, list[str]] = {}
    for name in ENTITY_TYPES:
        node = types.get(name)
        if node is None:
            out(f"{name}: NOT FOUND in $metadata")
            continue
        props = [(p.get("Name"), (p.get("Type") or "").rsplit(".", 1)[-1].rstrip(")"))
                 for p in node if local(p.tag) in ("Property", "NavigationProperty")]
        fields[name] = [p for p, _ in props]
        out(f"{name}: {', '.join(f'{p} ({t})' for p, t in props)}")
        for prop, ptype in props:
            if prop == "CostAccountingMethod":
                out(f"  CostAccountingMethod enum {ptype}: {enums.get(ptype)}")
    sets = sorted(s.get("Name") for s in tree.iter() if local(s.tag) == "EntitySet"
                  and ENTITY_SET_HINT.search(s.get("Name") or ""))
    out(f"Entity sets about batches / stock / warehouses: {sets}")
    return fields


def valuation_members(xml: bytes) -> list[str]:
    tree = ET.fromstring(xml)
    enums = {e.get("Name"): [m.get("Name") for m in e if local(m.tag) == "Member"]
             for e in tree.iter() if local(e.tag) == "EnumType"}
    for node in tree.iter():
        if local(node.tag) == "EntityType" and node.get("Name") == "Item":
            for p in node:
                if p.get("Name") == "CostAccountingMethod":
                    return enums.get((p.get("Type") or "").rsplit(".", 1)[-1], [])
    return []


# -- 2. counts --------------------------------------------------------------- #
def count(sl: ServiceLayerClient, entity_set: str, flt: str | None = None) -> str:
    params = {"$filter": flt} if flt else None
    try:
        return str(sl._request("GET", f"/{entity_set}/$count", params=params))
    except AccessDeniedError:
        return "no permission"
    except ServiceLayerError as exc:
        return f"error ({exc.status_code})"


def counts_report(sl: ServiceLayerClient, members: list[str], out: Callable[[str], None]) -> None:
    out(f"Items: {count(sl, 'Items')} in total, "
        f"{count(sl, 'Items', 'InventoryItem eq ' + odata_literal('tYES'))} inventory items")
    for m in members:
        method = "CostAccountingMethod eq " + odata_literal(m)
        out(f"  CostAccountingMethod {m}: {count(sl, 'Items', method)}; with stock "
            f"{count(sl, 'Items', method + ' and QuantityOnStock gt 0')}, of them with "
            f"AvgStdPrice zero {count(sl, 'Items', method + ' and QuantityOnStock gt 0 and AvgStdPrice eq 0')}")
    out(f"  batch-managed items: {count(sl, 'Items', 'ManageBatchNumbers eq ' + odata_literal('tYES'))}")
    out(f"BatchNumberDetails: {count(sl, 'BatchNumberDetails')} batches, "
        f"{count(sl, 'BatchNumberDetails', 'ExpirationDate ne null')} with an expiration date")
    out(f"Warehouses: {count(sl, 'Warehouses')}; ItemGroups: {count(sl, 'ItemGroups')}")


# -- 3. user fields ---------------------------------------------------------- #
def user_fields_report(sl: ServiceLayerClient, out: Callable[[str], None]) -> None:
    flt = " or ".join(f"TableName eq {odata_literal(t)}" for t in USER_FIELD_TABLES)
    try:
        rows, more = sl.get_collection(
            "UserFieldsMD", ["TableName", "Name", "Description", "Type", "SubType", "Size",
                             "LinkedTable", "LinkedUDO", "DefaultValue", "ValidValuesMD"],
            filter=flt, orderby="TableName,FieldID", max_rows=2000)
    except AccessDeniedError:
        out("UserFieldsMD: no permission")
        return
    except ServiceLayerError as exc:
        out(f"UserFieldsMD: error ({exc.status_code})")
        return
    for table in USER_FIELD_TABLES:
        mine = [r for r in rows if r.get("TableName") == table]
        out(f"{table}: {len(mine)} user fields")
        for r in mine:
            linked = r.get("LinkedTable") or r.get("LinkedUDO") or ""
            values = "; ".join(f"{v.get('Value')}={v.get('Description')}"
                               for v in r.get("ValidValuesMD") or [])
            out(f"  U_{r.get('Name')} | {r.get('Description')} | {r.get('Type')}"
                f"/{r.get('SubType')} | size {r.get('Size')}"
                + (f" | linked {linked}" if linked else "")
                + (f" | default {r.get('DefaultValue')}" if r.get("DefaultValue") else "")
                + (f" | values: {values}" if values else ""))
    if more:
        out("  (more user fields than shown)")


# -- 4. stored query tables -------------------------------------------------- #
def sql_tables(sql: str) -> list[str]:
    """Table names after FROM / JOIN (schema prefixes and quotes removed)."""
    return sorted({m.group(1).upper() for m in _TABLE.finditer(sql or "")})


_ALIASED = re.compile(r'\b(?:FROM|JOIN)\s+(?:"?[A-Za-z0-9_]+"?\s*\.\s*)?"?([A-Za-z][A-Za-z0-9_]*)"?'
                      r'(?:\s+(?:AS\s+)?"?([A-Za-z][A-Za-z0-9_]*)"?)?', re.I)
_KEYWORDS = {"ON", "WHERE", "INNER", "LEFT", "RIGHT", "FULL", "OUTER", "JOIN", "CROSS",
             "GROUP", "ORDER", "UNION", "HAVING", "WITH", "FOR", "LIMIT", "AND", "OR"}


def sql_columns(sql: str) -> dict[str, set[str]]:
    """Column names each table contributes to a query, from ``alias.column``
    and ``TABLE.column`` references (names only). An alias reused for several
    tables credits the column to all of them."""
    sql = sql or ""
    aliases: dict[str, set[str]] = {}
    for m in _ALIASED.finditer(sql):
        table = m.group(1).upper()
        aliases.setdefault(table, set()).add(table)
        alias = (m.group(2) or "").upper()
        if alias and alias not in _KEYWORDS:
            aliases.setdefault(alias, set()).add(table)
    found: dict[str, set[str]] = {}
    for m in re.finditer(r'"?\b([A-Za-z][A-Za-z0-9_]*)"?\s*\.\s*"?([A-Za-z_][A-Za-z0-9_]*)"?', sql):
        for table in aliases.get(m.group(1).upper(), ()):
            found.setdefault(table, set()).add(m.group(2))
    return found


def user_query_columns(sl: ServiceLayerClient, tables: tuple[str, ...],
                       out: Callable[[str], None]) -> None:
    """Column names of ``tables`` used by the queries saved in the SAP client's
    query manager (UserQueries): a way to learn a table's fields when the
    Service Layer has no schema for it. Names only, never data."""
    try:
        rows, _ = sl.get_collection("UserQueries", ["InternalKey", "Query"],
                                    orderby="InternalKey desc", max_rows=10000)
    except AccessDeniedError:
        out("UserQueries: no permission")
        return
    except ServiceLayerError as exc:
        out(f"UserQueries: error ({exc.status_code})")
        return
    for table in (t.upper() for t in tables):
        columns: set[str] = set()
        used = 0
        for r in rows:
            cols = sql_columns(r.get("Query") or "").get(table)
            if cols:
                used += 1
                columns |= cols
        out(f"{table}: columns used by {used} saved queries: {sorted(columns)}")


def list_query_codes(sl: ServiceLayerClient, prefix: str, out: Callable[[str], None]) -> None:
    """Codes (and parameter names) of the stored queries starting with ``prefix``."""
    try:
        flt = f"startswith(SqlCode, {odata_literal(prefix)})" if prefix else None
        rows, _ = sl.get_collection("SQLQueries", ["SqlCode", "ParamList"], filter=flt,
                                    orderby="SqlCode", max_rows=500)
    except AccessDeniedError:
        out(f"SQLQueries {prefix}*: no permission")
        return
    out(f"SQLQueries {prefix}*: {len(rows)}")
    for r in rows:
        out(f"  {r.get('SqlCode')} | parameters: {r.get('ParamList') or 'none'}")


def list_user_queries(sl: ServiceLayerClient, top: int, out: Callable[[str], None],
                      tables: tuple[str, ...] = ()) -> None:
    """Queries saved in the SAP client's query manager (UserQueries, OUQR):
    key, category, description and the tables they read. The latest ``top``,
    or, with ``tables``, every query reading any of them. These cannot be run
    through the Service Layer; only SQLQueries can."""
    try:
        if tables:
            rows, _ = sl.get_collection("UserQueries", ["InternalKey", "QueryCategory",
                                                        "QueryDescription", "Query"],
                                        orderby="InternalKey desc", max_rows=10000)
            wanted = {t.upper() for t in tables}
            rows = [r for r in rows if wanted & set(sql_tables(r.get("Query") or ""))]
        else:
            rows = sl._request("GET", "/UserQueries", params={
                "$select": "InternalKey,QueryCategory,QueryDescription,Query",
                "$orderby": "InternalKey desc",
                "$top": max(1, min(int(top), 50))}).get("value", [])
    except AccessDeniedError:
        out("UserQueries: no permission")
        return
    except ServiceLayerError as exc:
        out(f"UserQueries: error ({exc.status_code})")
        return
    out(f"UserQueries reading {list(tables)}: {len(rows)}" if tables
        else f"UserQueries (latest {len(rows)}):")
    for r in rows:
        out(f"  #{r.get('InternalKey')} category {r.get('QueryCategory')} | "
            f"{r.get('QueryDescription')} | tables {sql_tables(r.get('Query') or '')}")


def query_report(sl: ServiceLayerClient, code: str, out: Callable[[str], None]) -> None:
    try:
        row = sl._request("GET", f"/SQLQueries({odata_literal(code)})",
                          params={"$select": "SqlCode,ParamList,SqlText"})
    except AccessDeniedError:
        out(f"{code}: no permission to read the stored query")
        return
    except ServiceLayerError as exc:
        out(f"{code}: not readable ({exc.status_code})")
        return
    out(f"{code}: tables {sql_tables(row.get('SqlText') or '')}; "
        f"parameters: {row.get('ParamList') or 'none'}")


# -- 5. access --------------------------------------------------------------- #
BATCH_BY_ITEM = "MCP_INV_BATCH_BY_ITEM"


def _catalog() -> dict[str, ApprovedQuery]:
    try:
        return load_catalog(CATALOG_PATH)
    except QueryCatalogError:
        return {}


def sample_values(sl: ServiceLayerClient) -> dict[str, str]:
    """Parameter values to try the catalog queries with: the first batch-managed
    item with stock and one of its batches, and a date range that covers
    everything. Used only to run the queries; never printed."""
    values = {"FromDate": "19000101", "ToDate": "29991231", "Warehouse": "%", "Batch": "%"}
    try:
        rows = sl._request("GET", "/Items", params={
            "$filter": "ManageBatchNumbers eq 'tYES' and QuantityOnStock gt 0",
            "$orderby": "ItemCode", "$top": 1, "$select": "ItemCode"}).get("value", [])
        if rows:
            values["ItemCode"] = rows[0]["ItemCode"]
            batches = sl._request("GET", "/BatchNumberDetails", params={
                "$filter": f"ItemCode eq {odata_literal(rows[0]['ItemCode'])}",
                "$orderby": "DocEntry desc", "$top": 1, "$select": "Batch"}).get("value", [])
            if batches:
                values["BatchNumber"] = batches[0]["Batch"]
    except ServiceLayerError:
        pass
    return values


def batch_sum_report(sl: ServiceLayerClient, item_code: str, out: Callable[[str], None]) -> None:
    """Whether the batch quantities of the sample item add up to its stock per
    warehouse (counts and yes / no only)."""
    try:
        batches = sl.run_sql_query(BATCH_BY_ITEM, build_param_list(
            _catalog()[BATCH_BY_ITEM], {"ItemCode": item_code}), 1000)
        stock = sl.get_item_stock(item_code)
    except (ServiceLayerError, KeyError, QueryCatalogError) as exc:
        out(f"{BATCH_BY_ITEM}: batch sum check not possible ({type(exc).__name__})")
        return
    by_whs: dict[str, float] = {}
    for r in batches["rows"]:
        by_whs[r.get("WhsCode")] = by_whs.get(r.get("WhsCode"), 0.0) + float(r.get("Quantity") or 0)
    with_stock = [w for w in stock["warehouses"] if w["in_stock"]]
    equal = all(abs(by_whs.get(w["warehouse"], 0.0) - w["in_stock"]) < 1e-6 for w in with_stock)
    out(f"{BATCH_BY_ITEM}: sample item has {sum(1 for r in batches['rows'] if r.get('Quantity'))} "
        f"batch rows with stock in {len(with_stock)} warehouses; batch sum equals the "
        f"warehouse stock: {'yes' if equal else 'NO'}")


def _nonzero(value: Any) -> bool:
    try:
        return float(value or 0) != 0
    except (TypeError, ValueError):
        return bool(value)


def access_report(sl: ServiceLayerClient, run_codes: tuple[str, ...],
                  out: Callable[[str], None]) -> None:
    try:
        data = sl._request("GET", "/Items", params={
            "$filter": "QuantityOnStock gt 0", "$orderby": "ItemCode", "$top": 1,
            "$select": "ItemCode,AvgStdPrice,MovingAveragePrice,ItemWarehouseInfoCollection"})
        rows = data.get("value", [])
        out(f"Items with warehouses: readable ({len(rows)} row)")
        if rows:
            item = rows[0]
            for key in ("AvgStdPrice", "MovingAveragePrice"):
                out(f"  item {key}: {'absent' if key not in item else 'non-zero' if _nonzero(item[key]) else 'zero'}")
            whs = item.get("ItemWarehouseInfoCollection") or []
            out(f"  ItemWarehouseInfoCollection: {len(whs)} rows")
            keys = sorted({k for w in whs for k in w if COST_HINT.search(k)})
            for key in keys:
                state = "non-zero" if any(_nonzero(w.get(key)) for w in whs) else "zero"
                out(f"  warehouse {key}: {state}")
    except AccessDeniedError:
        out("Items: no permission")
    except ServiceLayerError as exc:
        out(f"Items: error ({exc.status_code}): {exc}")
    for entity_set in ("Warehouses", "ItemGroups", "BatchNumberDetails"):
        try:
            data = sl._request("GET", f"/{entity_set}", params={"$top": 1})
            fields = sorted((data.get("value") or [{}])[0])
            out(f"{entity_set}: readable; fields: {fields}")
        except AccessDeniedError:
            out(f"{entity_set}: no permission")
        except ServiceLayerError as exc:
            out(f"{entity_set}: error ({exc.status_code})")
    catalog = _catalog()
    sample: dict[str, str] | None = None
    for code in run_codes:
        path = f"/SQLQueries({odata_literal(code)})/List"
        body = None
        query = catalog.get(code)
        if query is not None and query.params:
            if sample is None:
                sample = sample_values(sl)
            try:
                body = {"ParamList": build_param_list(
                    query, {p.name: sample.get(p.name, "") for p in query.params})}
            except QueryCatalogError as exc:
                out(f"{code}: no sample value for its parameters ({exc})")
                continue
        if code == BATCH_BY_ITEM and sample and sample.get("ItemCode"):
            batch_sum_report(sl, sample["ItemCode"], out)
        try:
            resp = sl._http.request("POST", path, json=body,
                                    headers={"Prefer": "odata.maxpagesize=1"})
        except Exception as exc:  # network problem: report and go on
            out(f"{code} List: error ({type(exc).__name__})")
            continue
        if resp.status_code >= 400:
            try:
                message = resp.json().get("error", {}).get("message", {}).get("value", "")
            except ValueError:
                message = resp.reason_phrase
            out(f"{code} List: HTTP {resp.status_code}: {message}")
            continue
        rows = (resp.json() or {}).get("value") or []
        columns = sorted(k for k in (rows[0] if rows else {}) if not k.startswith("odata"))
        out(f"{code} List: OK ({len(rows)} row in the first page); columns: {columns}")
        for key in (k for k in columns if COST_HINT.search(k)):
            out(f"  {key}: {'non-zero' if _nonzero(rows[0].get(key)) else 'zero'}")


# -- 6. validation (prints totals on purpose) -------------------------------- #
def validate_report(sl: ServiceLayerClient, fields: Any, items: int,
                    out: Callable[[str], None]) -> None:
    """Totals of the inventory tools to compare with SAP's own reports: the
    two warehouses with the most stock, each with its totals (list_inventory)
    and its ``items`` items with the most stock (get_item_inventory); then,
    for the batch-managed item with the most stock, its batches with stock,
    their sum and whether it equals the item's stock (list_item_batches).
    Unlike the other sections this prints item codes and figures."""
    from src import inventory as inv
    codes = sorted(inv.warehouse_names(sl, []))
    listings = {c: inv.list_inventory(sl, fields, warehouse=c, order_by="quantity",
                                      top=items, include_codes=True) for c in codes}
    top_whs = sorted(codes, key=lambda c: -listings[c]["totals"]["in_stock"])[:2]
    for code in top_whs:
        totals = listings[code]["totals"]
        out(f"Warehouse {code}: {totals['items']} items with stock, quantity "
            f"{totals['in_stock']}, value {totals.get('value')} "
            f"(items without value: {totals.get('items_without_value', 0)})")
        for r in listings[code]["items"]:
            rep = inv.get_item_inventory(sl, fields, r["item"]["code"], warehouse=code)
            row = rep["warehouses"][0]
            out(f"  {rep['item']['code']} ({rep['valuation_method']}): quantity "
                f"{row['in_stock']}, value {row.get('value', 'no cost shown')}")
    rows = sl._request("GET", "/Items", params={
        "$filter": "ManageBatchNumbers eq 'tYES' and QuantityOnStock gt 0",
        "$orderby": "QuantityOnStock desc", "$top": 1, "$select": "ItemCode"}).get("value", [])
    if not rows:
        out("No batch-managed item with stock")
        return
    code = rows[0]["ItemCode"]
    batches = inv.list_item_batches(sl, fields, code, include_codes=True)
    whs = sorted({b["warehouse_code"] for b in batches["batches"]})
    check = batches["stock_check"]
    out(f"Batch item {code}: {batches['totals']['batches']} batches with stock "
        f"in {whs}; batch sum {check['batch_quantity']}, item stock {check['item_stock']}, "
        f"equal: {'yes' if check['matches'] else 'NO'}")
    out(f"  batch value {batches['totals'].get('value', 'no cost shown')} "
        f"({batches.get('cost_basis', 'no cost basis')})")
    for warning in batches.get("warnings", []):
        out(f"  warning: {warning}")
    moves_report(sl, code, out)


def moves_report(sl: ServiceLayerClient, code: str, out: Callable[[str], None]) -> None:
    """Second opinion on a batch item's value: its whole movement history
    (MCP_INV_BATCH_MOVES, batch quantity x CalcPrice) added up per
    warehouse."""
    from src import inventory as inv
    warnings: list[str] = []
    try:
        rows = inv.run_inventory_query(sl, inv.BATCH_MOVES, {
            "FromDate": "19000101", "ToDate": "29991231", "ItemCode": code,
            "Warehouse": "%", "Batch": "%"}, warnings)
    except (ServiceLayerError, QueryCatalogError) as exc:
        out(f"  movement history: not available ({exc})")
        return
    per_whs: dict[str, list[float]] = {}
    journal: dict[str, dict[Any, float]] = {}        # TransValue once per OINM line
    no_batch: dict[tuple[str, Any], list[float]] = {}  # lines without batch detail
    for r in rows:
        if r.get("ItemCode") != code:
            continue
        qty = (float(r["BatchQty"]) if r.get("BatchQty") is not None
               else float(r.get("InQty") or 0) - float(r.get("OutQty") or 0))
        value = (qty * float(r.get("CalcPrice") or 0) if r.get("BatchQty") is not None
                 else float(r.get("TransValue") or 0))
        acc = per_whs.setdefault(r.get("WhsCode"), [0.0, 0.0])
        acc[0] += qty
        acc[1] += value
        journal.setdefault(r.get("WhsCode"), {})[r.get("TransNum")] = float(
            r.get("TransValue") or 0)
        if r.get("BatchQty") is None:
            nb = no_batch.setdefault((r.get("WhsCode"), r.get("TransType")), [0, 0.0, 0.0])
            nb[0] += 1
            nb[1] += qty
            nb[2] += value
    for whs, (qty, value) in sorted(per_whs.items()):
        out(f"  movement history {whs}: net quantity {round(qty, 6)}, value {round(value, 2)}; "
            f"journal value (TransValue once per line) "
            f"{round(sum(journal.get(whs, {}).values()), 2)}")
    for (whs, ttype), (n, qty, value) in sorted(no_batch.items(), key=lambda kv: str(kv[0])):
        out(f"  lines without batch detail {whs} type {ttype}: {n} lines, quantity "
            f"{round(qty, 6)}, value {round(value, 2)}")
    out(f"  movement history complete: {'NO (more than 1000 rows)' if warnings else 'yes'}")


# -- main -------------------------------------------------------------------- #
def main(argv: list[str] | None = None,
         client_factory: Callable[[tuple[str, ...]], ServiceLayerClient] | None = None,
         out: Callable[[str], None] = print, ask=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", default=str(ROOT / "config.toml"))
    add_user_argument(parser)
    parser.add_argument("--query", action="append", default=[],
                        help="stored query code whose tables to list (repeatable)")
    parser.add_argument("--run-query", action="append", default=[],
                        help="stored query WITHOUT parameters to run with one row (repeatable)")
    parser.add_argument("--list-queries", metavar="PREFIX",
                        help="list the codes of the stored queries starting with PREFIX")
    parser.add_argument("--list-user-queries", type=int, metavar="N",
                        help="list the N latest queries of the SAP client's query manager "
                             "(description and tables only)")
    parser.add_argument("--user-queries-table", action="append", default=[], metavar="TABLE",
                        help="list every query of the SAP client's query manager that reads "
                             "TABLE (repeatable; description and tables only)")
    parser.add_argument("--user-query-columns", action="append", default=[], metavar="TABLE",
                        help="column names of TABLE used by the queries of the SAP client's "
                             "query manager (repeatable; names only)")
    parser.add_argument("--validate", type=int, metavar="N",
                        help="ONLY print the inventory tools' totals for the N items with "
                             "the most stock and one batch item (item codes and figures), "
                             "to compare with SAP's stock audit report")
    parser.add_argument("--access-only", action="store_true",
                        help="only section 5 (what the signed-in user may read)")
    args = parser.parse_args(argv)
    bad = [c for c in args.query + args.run_query if not QUERY_CODE.fullmatch(c)]
    if args.list_queries is not None and not re.fullmatch(r"[A-Za-z0-9_]{0,30}",
                                                          args.list_queries):
        bad.append(args.list_queries)
    if bad:
        parser.error(f"invalid query code(s): {bad}")
    run_codes = tuple(args.run_query)

    if client_factory is None:
        settings = load_settings(args.config)

        def client_factory(codes: tuple[str, ...]) -> ProbeClient:
            return make_client(settings, args.user, ROOT, ProbeClient, run_codes=codes)

    password = ask_password(args.user, ask)
    sl = client_factory(run_codes)
    try:
        if not sign_in(sl, password, out):
            return 1
        password = ""
        out(f"== Signed in as {sl._username}")
        if args.validate:
            from src.inventory_fields import load_inventory_fields_from_config
            fields = load_inventory_fields_from_config(args.config, ROOT)
            out("== 6. Validation totals")
            validate_report(sl, fields, args.validate, out)
            return 0
        if args.user_query_columns:
            user_query_columns(sl, tuple(args.user_query_columns), out)
            return 0
        if args.list_user_queries or args.user_queries_table:
            list_user_queries(sl, args.list_user_queries or 10, out,
                              tuple(args.user_queries_table))
            return 0
        if args.access_only:
            out("== 5. What this user can read")
            access_report(sl, run_codes, out)
            return 0
        resp = sl._http.get("/$metadata", headers={"Accept": "application/xml"})
        members: list[str] = []
        if resp.status_code == 200:
            out("== 1. Metadata")
            metadata_report(resp.content, out)
            members = valuation_members(resp.content)
        else:
            out(f"== 1. Metadata: HTTP {resp.status_code}")
        out("== 2. Counts")
        counts_report(sl, members, out)
        out("== 3. User fields")
        user_fields_report(sl, out)
        if args.query or args.list_queries is not None:
            out("== 4. Stored queries (table names only)")
            if args.list_queries is not None:
                list_query_codes(sl, args.list_queries, out)
            for code in args.query:
                query_report(sl, code, out)
        out("== 5. What this user can read")
        access_report(sl, run_codes, out)
        return 0
    except ServiceLayerError as exc:
        out(f"Error: {exc}")
        return 1
    finally:
        sl.close()


if __name__ == "__main__":
    sys.exit(main())
