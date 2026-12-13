"""Inventory and batches: quantities and cost per warehouse, batch stock.

Sources (read-only):
- Items with ItemWarehouseInfoCollection: quantities per warehouse (in
  stock, committed, ordered) and the costs SAP lets the signed-in user see
  (AvgStdPrice of the item, StandardAveragePrice per warehouse).
- Warehouses and ItemGroups: names instead of codes.
- BatchNumberDetails: status, dates, attributes and user fields of a batch.
  It is also the gate of the batch tools: a user who may not read it gets
  the usual "no permission" error.
- Batch quantities per warehouse: only through the approved stored queries
  in INVENTORY_QUERIES (queries/catalog.toml).

Costs:
- Moving average / standard / FIFO items: the average cost per warehouse
  when SAP keeps one (StandardAveragePrice not zero), otherwise the item's
  average cost (AvgStdPrice). value = in stock x cost.
- Items valued by batch (bis_SNB): AvgStdPrice is 0 and the cost lives per
  batch, which no Service Layer entity returns. It comes from the stored
  query MCP_INV_BATCH_COST: per item and warehouse, the total cost
  (TransValue) and total quantity of the warehouse journal (OINM); unit
  cost = total cost / total quantity, so the warehouse value is the one of
  SAP's stock audit report. Each batch gets that unit cost (value = batch
  quantity x unit cost). A sum of batch quantity x CalcPrice would miss
  the value-only journal lines (production order costs have no batch).
- A stored query reads the tables directly and SAP does NOT apply the
  user's cost authorization to it. So the two cost queries (COST_QUERIES)
  run only after cost_visible() has checked, with the user's own session,
  that SAP shows that user the average cost of a moving-average item
  through Items; the answer is kept for the session. The quantity queries
  never return costs.
- A user whose cost SAP hides or refuses gets quantities without cost and a
  single warning; nothing fails.
Names that cannot be read (no permission) are shown as "<code> (code)"
with a single warning.
"""
from __future__ import annotations

import functools
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from src.activity_fields import fold
from src.activity_names import _lookup_keys
from src.inventory_fields import InventoryFields
from src.operator_hours import _cache, unresolved
from src.queries import QueryCatalogError, build_param_list, load_catalog
from src.service_layer import (AccessDeniedError, NotFoundError, ServiceLayerClient,
                               ServiceLayerError, odata_literal)

CATALOG_PATH = Path(__file__).resolve().parents[1] / "queries" / "catalog.toml"
BATCH_BY_ITEM = "MCP_INV_BATCH_BY_ITEM"
BATCH_BY_NUMBER = "MCP_INV_BATCH_BY_NUMBER"
BATCH_EXPIRING = "MCP_INV_BATCH_EXPIRING"
BATCH_COST = "MCP_INV_BATCH_COST"
BATCH_MOVES = "MCP_INV_BATCH_MOVES"
# Stored queries that return costs: only for users SAP shows costs to.
COST_QUERIES = frozenset({BATCH_COST, BATCH_MOVES})
# The only stored queries this module runs (never a free query).
INVENTORY_QUERIES = frozenset({BATCH_BY_ITEM, BATCH_BY_NUMBER, BATCH_EXPIRING}) | COST_QUERIES
SQL_MAX_ROWS = 1000
BATCH_VALUED = "bis_SNB"
MAX_TOP = 500
MAX_DAYS = 3650
DETAIL_CHUNK = 20

ITEM_FIELDS = ["ItemCode", "ItemName", "ItemsGroupCode", "InventoryItem", "ManageBatchNumbers",
               "CostAccountingMethod", "InventoryUOM", "QuantityOnStock",
               "ItemWarehouseInfoCollection"]
COST_FIELD = "AvgStdPrice"

NO_COST_PERMISSION = "no permission to see costs: quantities are shown without cost or value"
NO_COST_PERMISSION_MOVES = ("no permission to see costs: SAP does not show you item costs, so "
                            "movements with cost are not read")
BATCH_COST_UNAVAILABLE = ("valued by batch: batch costs could not be read ({reason}); "
                          "shown without cost or value")
BATCH_COST_NOT_REGISTERED = "the query MCP_INV_BATCH_COST is not registered in SAP"
BATCH_COST_QUANTITY_MISMATCH = ("the warehouse journal does not match the stock in "
                                "{warehouses}: shown without cost or value")
COST_BASIS_BATCH = ("item valued by batch: total cost / total quantity of its warehouse "
                    "journal in each warehouse (the value of the stock audit report)")
BATCH_COST_BASIS_SNB = ("item valued by batch: each batch gets the warehouse unit cost = "
                        "total cost / total quantity of its warehouse journal")
NO_WAREHOUSE_NAMES = "no permission to see warehouses: their codes are shown"
NO_GROUP_NAMES = "no permission to see item groups: their numbers are shown"
NO_ITEM_NAMES = "no permission to see items: their codes are shown"
SQL_TRUNCATED = (f"more than {SQL_MAX_ROWS} batch rows: the result is incomplete; "
                 "use narrower filters")
COST_BASIS_WAREHOUSE = "average cost of each warehouse"
COST_BASIS_ITEM = "average cost of the item (SAP keeps no cost per warehouse)"
BATCH_COST_BASIS = ("the item is not valued by batch: each batch gets the item's average "
                    "cost in that warehouse")


class InventoryError(ServiceLayerError):
    """Invalid request or unknown item / warehouse / group (readable message)."""


def today() -> date:
    """Today's date (a function so tests can freeze it)."""
    return date.today()


# -- small helpers ------------------------------------------------------------ #
def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _q(value: float) -> float | int:
    """A quantity as shown: integers without decimals, else 6 decimals."""
    value = round(value, 6)
    return int(value) if value.is_integer() else value


def _money(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


def _day(value: Any) -> str | None:
    text = str(value or "").strip()[:10]
    return text if len(text) == 10 else None


def _warn(warnings: list[str], text: str) -> None:
    if text not in warnings:
        warnings.append(text)


def _quantities(rows: list[dict[str, Any]]) -> dict[str, float]:
    in_stock = sum(_num(r.get("InStock")) for r in rows)
    committed = sum(_num(r.get("Committed")) for r in rows)
    ordered = sum(_num(r.get("Ordered")) for r in rows)
    return {"in_stock": in_stock, "committed": committed, "ordered": ordered,
            "available": in_stock - committed + ordered}


def _shown(quantities: dict[str, float]) -> dict[str, float | int]:
    return {k: _q(v) for k, v in quantities.items()}


# -- names -------------------------------------------------------------------- #
def _table_names(client: ServiceLayerClient, slot: str, entity_set: str, key: str,
                 name: str) -> dict[Any, str] | None:
    """A whole name table, read once per session; None when SAP denies it."""
    cache = _cache(client)
    if slot not in cache:
        try:
            rows, _ = client.get_collection(entity_set, [key, name], max_rows=50000)
            cache[slot] = {r.get(key): r.get(name) for r in rows if r.get(key) is not None}
        except AccessDeniedError:
            cache[slot] = None
    return cache[slot]


def warehouse_names(client: ServiceLayerClient, warnings: list[str]) -> dict[str, str]:
    names = _table_names(client, "inv_warehouses", "Warehouses", "WarehouseCode",
                         "WarehouseName")
    if names is None:
        _warn(warnings, NO_WAREHOUSE_NAMES)
        return {}
    return names


def group_names(client: ServiceLayerClient, warnings: list[str]) -> dict[int, str]:
    names = _table_names(client, "inv_groups", "ItemGroups", "Number", "GroupName")
    if names is None:
        _warn(warnings, NO_GROUP_NAMES)
        return {}
    return names


def _name(names: dict[Any, str], code: Any) -> Any:
    if code is None or str(code).strip() == "":
        return None
    return names.get(code) or unresolved(code)


def item_names(client: ServiceLayerClient, codes: set[str],
               warnings: list[str]) -> dict[str, str | None]:
    names = _lookup_keys(client, "inv_item_names", "Items", "ItemCode", "ItemName", codes,
                         quoted=True)
    if names.get("__denied__"):
        _warn(warnings, NO_ITEM_NAMES)
    return names


def _item_ref(code: Any, name: Any) -> dict[str, Any]:
    return {"code": code, "name": name or unresolved(code)}


def resolve_warehouse(client: ServiceLayerClient, text: str, warnings: list[str],
                      known_codes: set[str] = frozenset()) -> str:
    """The warehouse code for a code or a name (case and accents ignored)."""
    names = warehouse_names(client, warnings)
    wanted = fold(text)
    codes = set(names) | set(known_codes)
    for code in sorted(codes):
        if fold(code) == wanted:
            return code
    by_name = [c for c, n in names.items() if fold(n) == wanted]
    if len(by_name) == 1:
        return by_name[0]
    partial = [c for c, n in names.items() if wanted and wanted in fold(n)]
    if len(partial) == 1:
        return partial[0]
    options = ", ".join(f"{c} ({names[c]})" if names.get(c) else c for c in sorted(codes))
    if len(partial) > 1:
        raise InventoryError(f"Several warehouses match {text!r}: {options}. Give one of them.")
    raise InventoryError(f"Unknown warehouse {text!r}. Warehouses: {options or 'none readable'}")


def resolve_group(client: ServiceLayerClient, text: str | int, warnings: list[str]) -> int:
    names = group_names(client, warnings)
    raw = str(text).strip()
    if raw.lstrip("-").isdigit():
        return int(raw)
    wanted = fold(raw)
    exact = [n for n, g in names.items() if fold(g) == wanted]
    partial = [n for n, g in names.items() if wanted and wanted in fold(g)]
    found = exact if len(exact) == 1 else partial
    if len(found) == 1:
        return int(found[0])
    options = ", ".join(f"{n} ({g})" for n, g in sorted(names.items()))
    raise InventoryError(f"Unknown or ambiguous item group {text!r}. "
                         f"Groups: {options or 'none readable (use the group number)'}")


# -- items ---------------------------------------------------------------------- #
def _read_item(client: ServiceLayerClient, code: str) -> dict[str, Any]:
    """One item with every field (user fields included). If SAP refuses the
    whole record, it is read again without its cost (``AvgStdPrice`` then
    missing)."""
    path = f"/Items({odata_literal(code)})"
    try:
        return client._request("GET", path)
    except AccessDeniedError:
        return client._request("GET", path, params={"$select": ",".join(ITEM_FIELDS)})


def _case_variants(word: str) -> list[str]:
    """HANA compares text case-sensitively: the spellings to try."""
    return list(dict.fromkeys((word, word.upper(), word.lower(), word.title(),
                               word[:1].upper() + word[1:].lower())))


def search_item_names(client: ServiceLayerClient, text: str,
                      max_rows: int = 200) -> list[dict[str, Any]]:
    """Items whose name contains every word of ``text`` (case and accents
    ignored): SAP is searched for the longest word in several spellings and
    the other words are checked here."""
    words = text.split()
    longest = max(words, key=len)
    flt = " or ".join(f"substringof({odata_literal(v)}, ItemName)"
                      for v in _case_variants(longest))
    rows, _ = client.get_collection("Items", ["ItemCode", "ItemName"], filter=flt,
                                    orderby="ItemCode", max_rows=max_rows)
    wanted = [fold(w) for w in words]
    return [r for r in rows if all(w in fold(r.get("ItemName")) for w in wanted)]


def resolve_item(client: ServiceLayerClient, item: str) -> dict[str, Any]:
    """The item for a code (exact) or a name: a unique match of the words
    given (case and accents ignored), or an error listing the candidates."""
    text = str(item or "").strip()
    if not text:
        raise InventoryError("Give an item code or name")
    for code in dict.fromkeys((text, text.upper())):
        try:
            return _read_item(client, code)
        except NotFoundError:
            continue
    rows = search_item_names(client, text)
    exact = [r for r in rows if fold(r.get("ItemName")) == fold(text)]
    found = exact if len(exact) == 1 else rows
    if len(found) == 1:
        return _read_item(client, found[0]["ItemCode"])
    if not found:
        raise InventoryError(f"No item has the code or name {text!r}")
    options = "; ".join(f"{r['ItemCode']} - {r.get('ItemName')}" for r in found[:8])
    more = " (and more)" if len(found) > 8 else ""
    raise InventoryError(f"Several items match {text!r}: {options}{more}. "
                         "Call again with the item code.")


# -- cost permission and batch costs ------------------------------------------- #
COST_PROBE_FILTER = "CostAccountingMethod eq 'bis_MovingAverage' and QuantityOnStock gt 0"
COST_PROBE_ITEMS = 5


def cost_visible(client: ServiceLayerClient) -> bool:
    """Whether SAP shows this session's user item costs: the average cost of
    a few moving-average items with stock, read through Items with the
    user's own session, is present and not zero for at least one. Asked
    once per session. A stored query with costs runs only when this is True,
    because SAP does not apply the user's cost authorization to SQL."""
    cache = _cache(client)
    if "inv_cost_visible" not in cache:
        try:
            rows, _ = client.get_collection("Items", ["ItemCode", COST_FIELD],
                                            filter=COST_PROBE_FILTER, orderby="ItemCode",
                                            max_rows=COST_PROBE_ITEMS)
            cache["inv_cost_visible"] = any(_num(r.get(COST_FIELD)) != 0 for r in rows)
        except AccessDeniedError:
            cache["inv_cost_visible"] = False
    return cache["inv_cost_visible"]


# (item, warehouse) -> {"quantity": in - out, "value": total cost}
BatchCosts = dict[tuple[str, str], dict[str, float]]


def load_batch_costs(client: ServiceLayerClient, warnings: list[str], label: str | None,
                     item_code: str = "%", warehouse: str = "%") -> BatchCosts | None:
    """Total quantity and total cost per (item, warehouse) of the items
    valued by batch, from the warehouse journal (MCP_INV_BATCH_COST); None
    (with one warning) when the user may not see costs or the query cannot
    run. ``item_code`` / ``warehouse`` are exact codes or '%' for all."""
    if not cost_visible(client):
        _warn(warnings, NO_COST_PERMISSION)
        return None
    reason = None
    try:
        rows = run_inventory_query(client, BATCH_COST, {
            "ItemCode": item_code, "Warehouse": warehouse}, warnings)
    except NotFoundError:
        reason = BATCH_COST_NOT_REGISTERED
    except AccessDeniedError:
        reason = "no permission to run stored queries in SAP"
    except InventoryError:
        raise
    except ServiceLayerError as exc:
        reason = f"SAP error: {exc}"
    if reason is not None:
        text = BATCH_COST_UNAVAILABLE.format(reason=reason)
        _warn(warnings, f"{label}: {text}" if label else f"items {text}")
        return None
    costs: BatchCosts = {}
    for r in rows:
        if (item_code != "%" and r.get("ItemCode") != item_code) or (
                warehouse != "%" and r.get("WhsCode") != warehouse):
            continue                      # '_' in a code is a LIKE wildcard
        costs[(r.get("ItemCode"), r.get("WhsCode"))] = {
            "quantity": _num(r.get("InQty")) - _num(r.get("OutQty")),
            "value": _num(r.get("TransValue"))}
    return costs


def unit_costs(item: dict[str, Any], batch_costs: BatchCosts, warnings: list[str],
               label: str, names: dict[str, str],
               only: str | None = None) -> dict[str, float | None]:
    """Unit cost per warehouse of an item valued by batch: total cost / total
    quantity of its warehouse journal there. None (with a warning) for a
    warehouse whose journal quantity differs from its stock."""
    code = item.get("ItemCode")
    out: dict[str, float | None] = {}
    unbalanced: list[str] = []
    for w in item.get("ItemWarehouseInfoCollection") or []:
        whs = w.get("WarehouseCode")
        if only is not None and whs != only:
            continue
        in_stock = _num(w.get("InStock"))
        journal = batch_costs.get((code, whs))
        out[whs] = None
        if abs(in_stock) <= 1e-9:
            continue
        if journal is None or abs(journal["quantity"] - in_stock) > 1e-6:
            unbalanced.append(str(_name(names, whs)))
            continue
        out[whs] = journal["value"] / journal["quantity"]
    if unbalanced:
        _warn(warnings, f"{label}: " + BATCH_COST_QUANTITY_MISMATCH.format(
            warehouses=", ".join(unbalanced)))
    return out


def warehouse_costs(item: dict[str, Any], warnings: list[str], label: str | None = None,
                    batch_costs: BatchCosts | None = None, names: dict[str, str] | None = None,
                    only: str | None = None) -> tuple[dict[str, float | None], str | None]:
    """Cost per warehouse code (None when unknown) and its basis text. Items
    valued by batch need ``batch_costs`` (load_batch_costs); without them
    they have no cost (the loader already said why)."""
    rows = item.get("ItemWarehouseInfoCollection") or []
    codes = [r.get("WarehouseCode") for r in rows]
    if item.get(COST_FIELD) is None:                 # hidden or refused by SAP
        _warn(warnings, NO_COST_PERMISSION)
        return {c: None for c in codes}, None
    if item.get("CostAccountingMethod") == BATCH_VALUED:
        if batch_costs is None:
            return {c: None for c in codes}, None
        return (unit_costs(item, batch_costs, warnings, label or item.get("ItemCode"),
                           names or {}, only), COST_BASIS_BATCH)
    if any(_num(r.get("StandardAveragePrice")) for r in rows):
        return ({r.get("WarehouseCode"): _num(r.get("StandardAveragePrice")) for r in rows},
                COST_BASIS_WAREHOUSE)
    cost = _num(item.get(COST_FIELD))
    return {c: cost for c in codes}, COST_BASIS_ITEM


def _has_stock(q: dict[str, float]) -> bool:
    return any(abs(q[k]) > 1e-9 for k in ("in_stock", "committed", "ordered"))


def get_item_inventory(client: ServiceLayerClient, fields: InventoryFields, item: str,
                       warehouse: str | None = None,
                       include_codes: bool = False) -> dict[str, Any]:
    warnings: list[str] = []
    row = resolve_item(client, item)
    names = warehouse_names(client, warnings)
    groups = group_names(client, warnings)
    whs = list(row.get("ItemWarehouseInfoCollection") or [])
    wanted = None
    if warehouse:
        wanted = resolve_warehouse(client, warehouse, warnings,
                                   {w.get("WarehouseCode") for w in whs})
        whs = [w for w in whs if w.get("WarehouseCode") == wanted]
    label = row.get("ItemName") or row.get("ItemCode")
    batch_costs = None
    if row.get(COST_FIELD) is not None and row.get("CostAccountingMethod") == BATCH_VALUED:
        batch_costs = load_batch_costs(client, warnings, label, row["ItemCode"], wanted or "%")
    costs, basis = warehouse_costs(row, warnings, label, batch_costs, names, wanted)

    out_rows, omitted = [], 0
    total_value: float | None = 0.0
    for w in whs:
        q = _quantities([w])
        if not _has_stock(q) and wanted is None:
            omitted += 1
            continue
        code = w.get("WarehouseCode")
        shown: dict[str, Any] = {"warehouse": _name(names, code), **_shown(q)}
        cost = costs.get(code)
        if cost is not None:
            value = q["in_stock"] * cost
            shown.update(average_cost=round(cost, 6), value=_money(value))
            if total_value is not None:
                total_value += value
        elif abs(q["in_stock"]) > 1e-9:
            total_value = None
        user = fields.user_fields("warehouse", w)
        if user:
            shown["user_fields"] = user
        if include_codes:
            shown["warehouse_code"] = code
        out_rows.append(shown)

    totals: dict[str, Any] = _shown(_quantities(whs))
    if basis is not None:
        totals["value"] = _money(total_value)
    result: dict[str, Any] = {
        "item": _item_ref(row.get("ItemCode"), row.get("ItemName")),
        "item_group": _name(groups, row.get("ItemsGroupCode")),
        "valuation_method": fields.value("valuation_method", row.get("CostAccountingMethod")),
        "inventory_uom": row.get("InventoryUOM") or None,
        "manages_batches": row.get("ManageBatchNumbers") == "tYES",
        "warehouses": out_rows,
        "totals": totals,
    }
    if basis is not None:
        result["cost_basis"] = basis
    if omitted:
        result["warehouses_without_stock_omitted"] = omitted
    user = fields.user_fields("item", row)
    if user:
        result["user_fields"] = user
    if include_codes:
        result["codes"] = {"item_group": row.get("ItemsGroupCode"),
                           "valuation_method": row.get("CostAccountingMethod")}
    result["labels"] = fields.labels_for(
        ["item", "item_group", "valuation_method", "inventory_uom", "warehouse", "in_stock",
         "committed", "ordered", "available", "average_cost", "value", "cost_basis"])
    if warnings:
        result["warnings"] = warnings
    return result


ORDER_BY = ("value", "quantity", "item")


def list_inventory(client: ServiceLayerClient, fields: InventoryFields, *,
                   warehouse: str | None = None, item_group: str | int | None = None,
                   search: str | None = None, only_with_stock: bool = True,
                   order_by: str = "value", top: int = 50,
                   include_codes: bool = False) -> dict[str, Any]:
    if order_by not in ORDER_BY:
        raise InventoryError(f"Invalid order_by {order_by!r}: expected one of {list(ORDER_BY)}")
    limit = max(1, min(int(top), MAX_TOP))
    warnings: list[str] = []
    names = warehouse_names(client, warnings)
    groups = group_names(client, warnings)
    filters = ["InventoryItem eq 'tYES'"]
    wanted = resolve_warehouse(client, warehouse, warnings) if warehouse else None
    if only_with_stock and wanted is None:
        filters.append("QuantityOnStock ne 0")
    group_number = None
    if item_group not in (None, ""):
        group_number = resolve_group(client, item_group, warnings)
        filters.append(f"ItemsGroupCode eq {group_number}")
    if search and search.strip():
        text = search.strip()
        variants = _case_variants(text)
        filters.append("(" + " or ".join(
            f"substringof({odata_literal(v)}, ItemCode) or substringof({odata_literal(v)}, "
            "ItemName)" for v in variants) + ")")
    flt = " and ".join(filters)
    try:
        rows, truncated = client.get_collection("Items", ITEM_FIELDS + [COST_FIELD], filter=flt,
                                                orderby="ItemCode", max_rows=20000)
    except AccessDeniedError:
        # SAP may refuse the cost column only: read again without it.
        rows, truncated = client.get_collection("Items", ITEM_FIELDS, filter=flt,
                                                orderby="ItemCode", max_rows=20000)
    if truncated:
        _warn(warnings, "more than 20000 items: the list is incomplete")

    entries = []
    batch_costs = None
    if any(r.get(COST_FIELD) is not None and r.get("CostAccountingMethod") == BATCH_VALUED
           for r in rows):
        # One query for every item valued by batch in the list.
        batch_costs = load_batch_costs(client, warnings, None, "%", wanted or "%")
    for r in rows:
        whs = list(r.get("ItemWarehouseInfoCollection") or [])
        if wanted is not None:
            whs = [w for w in whs if w.get("WarehouseCode") == wanted]
        q = _quantities(whs)
        if only_with_stock and abs(q["in_stock"]) <= 1e-9:
            continue
        if not only_with_stock and wanted is not None and not whs:
            continue
        batch_valued = r.get("CostAccountingMethod") == BATCH_VALUED
        cost_warnings: list[str] = []
        costs, basis = warehouse_costs(r, warnings if batch_valued else cost_warnings,
                                       r.get("ItemName") or r.get("ItemCode"), batch_costs,
                                       names, wanted)
        if r.get(COST_FIELD) is None:
            _warn(warnings, NO_COST_PERMISSION)
        value: float | None = None
        if basis is not None:
            value = 0.0
            for w in whs:
                cost = costs.get(w.get("WarehouseCode"))
                if cost is None and abs(_num(w.get("InStock"))) <= 1e-9:
                    continue                      # nothing in stock: adds nothing
                value = None if cost is None or value is None else value + _num(
                    w.get("InStock")) * cost
        entries.append((r, q, value))

    def key(entry: tuple[dict[str, Any], dict[str, float], float | None]) -> Any:
        r, q, value = entry
        if order_by == "value":
            return (value is None, -(value or 0), -q["in_stock"], r.get("ItemCode"))
        if order_by == "quantity":
            return (-q["in_stock"], r.get("ItemCode"))
        return (str(r.get("ItemCode")),)
    entries.sort(key=key)

    items = []
    for r, q, value in entries[:limit]:
        shown: dict[str, Any] = {"item": _item_ref(r.get("ItemCode"), r.get("ItemName")),
                                 "item_group": _name(groups, r.get("ItemsGroupCode")),
                                 "inventory_uom": r.get("InventoryUOM") or None, **_shown(q)}
        if value is not None:
            shown["value"] = _money(value)
            if abs(q["in_stock"]) > 1e-9:
                shown["average_cost"] = round(value / q["in_stock"], 6)
        if include_codes:
            shown["item_group_code"] = r.get("ItemsGroupCode")
        items.append(shown)

    totals: dict[str, Any] = {"items": len(entries),
                              **_shown(_quantities([w for r, _, _ in entries for w in (
                                  r.get("ItemWarehouseInfoCollection") or [])
                                  if wanted is None or w.get("WarehouseCode") == wanted]))}
    known = [v for _, _, v in entries if v is not None]
    if known or not entries:
        totals["value"] = _money(sum(known))
        missing = len(entries) - len(known)
        if missing:
            totals["items_without_value"] = missing
    result: dict[str, Any] = {
        "filters": {"warehouse": _name(names, wanted) if wanted else None,
                    "item_group": _name(groups, group_number) if group_number is not None
                    else None,
                    "search": search or None, "only_with_stock": only_with_stock,
                    "order_by": order_by},
        "items": items, "count": len(items), "has_more": len(entries) > limit or truncated,
        "totals": totals,
        "labels": fields.labels_for(["item", "item_group", "inventory_uom", "in_stock",
                                     "committed", "ordered", "available", "average_cost",
                                     "value"]),
    }
    if warnings:
        result["warnings"] = warnings
    return result


# -- batches -------------------------------------------------------------------- #
@functools.lru_cache(maxsize=1)
def _catalog() -> dict[str, Any]:
    return load_catalog(CATALOG_PATH)


def run_inventory_query(client: ServiceLayerClient, code: str, params: dict[str, Any],
                        warnings: list[str]) -> list[dict[str, Any]]:
    """Rows of one of the INVENTORY_QUERIES (never any other stored query)."""
    if code not in INVENTORY_QUERIES:
        raise InventoryError(f"{code} is not an inventory query")
    if code in COST_QUERIES and not cost_visible(client):
        # Last line of defence: callers check first and degrade with a warning.
        raise InventoryError(f"{code} returns costs and SAP does not show costs to this user")
    try:
        param_list = build_param_list(_catalog()[code], params)
    except (QueryCatalogError, KeyError) as exc:
        raise InventoryError(f"Inventory query {code}: {exc}") from None
    result = client.run_sql_query(code, param_list, SQL_MAX_ROWS)
    if result["has_more"]:
        _warn(warnings, SQL_TRUNCATED)
    return result["rows"]


def batch_details(client: ServiceLayerClient, entries: set[int]) -> dict[int, dict[str, Any]]:
    """BatchNumberDetails by DocEntry (every field, user fields included).
    A denied read raises AccessDeniedError: batches need that permission."""
    found: dict[int, dict[str, Any]] = {}
    keys = sorted(int(e) for e in entries if e is not None)
    for i in range(0, len(keys), DETAIL_CHUNK):
        chunk = keys[i:i + DETAIL_CHUNK]
        rows, _ = client.get_collection(
            "BatchNumberDetails", None,
            filter=" or ".join(f"DocEntry eq {k}" for k in chunk), max_rows=len(chunk))
        found.update({int(r["DocEntry"]): r for r in rows if r.get("DocEntry") is not None})
    return found


def check_batch_access(client: ServiceLayerClient) -> None:
    """Raise AccessDeniedError when the user may not read batches."""
    client.get_collection("BatchNumberDetails", ["DocEntry"], max_rows=1)


def _batch_row(q: dict[str, Any], detail: dict[str, Any], names: dict[str, str],
               fields: InventoryFields, include_codes: bool) -> dict[str, Any]:
    quantity, committed = _num(q.get("Quantity")), _num(q.get("CommitQty"))
    expiration = _day(detail.get("ExpirationDate") or q.get("ExpDate"))
    row: dict[str, Any] = {
        "batch": q.get("Batch") or detail.get("Batch"),
        "warehouse": _name(names, q.get("WhsCode")),
        "quantity": _q(quantity), "committed": _q(committed),
        "available": _q(quantity - committed),
        "status": fields.value("batch_status", detail.get("Status")),
        "admission_date": _day(detail.get("AdmissionDate")),
        "manufacturing_date": _day(detail.get("ManufacturingDate")),
        "expiration_date": expiration,
    }
    if expiration:
        row["days_to_expiration"] = (date.fromisoformat(expiration) - today()).days
    for key, source in (("attribute_1", "BatchAttribute1"), ("attribute_2", "BatchAttribute2"),
                        ("details", "Details")):
        if str(detail.get(source) or "").strip():
            row[key] = detail[source]
    user = fields.user_fields("batch", detail)
    if user:
        row["user_fields"] = user
    if include_codes:
        row["warehouse_code"] = q.get("WhsCode")
        row["batch_entry"] = q.get("BatchEntry")
    return row


BATCH_LABEL_KEYS = ["batch", "warehouse", "quantity", "committed", "available", "status",
                    "admission_date", "manufacturing_date", "expiration_date",
                    "days_to_expiration", "attribute_1", "attribute_2", "details",
                    "unit_cost", "value", "cost_basis", "user_fields"]


def _expiry_key(row: dict[str, Any]) -> Any:
    return (row.get("expiration_date") is None, row.get("expiration_date") or "",
            str(row.get("batch")), str(row.get("warehouse")))


def list_item_batches(client: ServiceLayerClient, fields: InventoryFields, item: str,
                      warehouse: str | None = None, only_with_stock: bool = True,
                      include_codes: bool = False) -> dict[str, Any]:
    warnings: list[str] = []
    check_batch_access(client)
    row = resolve_item(client, item)
    ref = _item_ref(row.get("ItemCode"), row.get("ItemName"))
    result: dict[str, Any] = {
        "item": ref,
        "valuation_method": fields.value("valuation_method", row.get("CostAccountingMethod"))}
    if row.get("ManageBatchNumbers") != "tYES":
        result.update(batches=[], count=0,
                      note="The item is not managed by batches: use get_item_inventory")
        return result
    names = warehouse_names(client, warnings)
    whs = list(row.get("ItemWarehouseInfoCollection") or [])
    wanted = (resolve_warehouse(client, warehouse, warnings, {w.get("WarehouseCode")
                                                             for w in whs})
              if warehouse else None)
    rows = run_inventory_query(client, BATCH_BY_ITEM, {"ItemCode": row["ItemCode"]}, warnings)
    if wanted is not None:
        rows = [r for r in rows if r.get("WhsCode") == wanted]
    if only_with_stock:
        rows = [r for r in rows if abs(_num(r.get("Quantity"))) > 1e-9]
    details = batch_details(client, {r.get("BatchEntry") for r in rows})
    by_batch = row.get("CostAccountingMethod") == BATCH_VALUED
    batch_costs = None
    if by_batch and row.get(COST_FIELD) is not None:
        batch_costs = load_batch_costs(client, warnings, ref["name"], row["ItemCode"],
                                       wanted or "%")
    if by_batch:
        costs: dict[Any, float | None] = {}
        basis = None
        if row.get(COST_FIELD) is None:
            _warn(warnings, NO_COST_PERMISSION)
        elif batch_costs is not None:
            costs = unit_costs(row, batch_costs, warnings, ref["name"], names, wanted)
            basis = BATCH_COST_BASIS_SNB
    else:
        costs, basis = warehouse_costs(row, warnings, ref["name"])

    batches = []
    total_value: float | None = 0.0
    for q in rows:
        shown = _batch_row(q, details.get(int(q.get("BatchEntry") or -1), {}), names, fields,
                           include_codes)
        cost = costs.get(q.get("WhsCode")) if basis is not None else None
        if cost is not None:
            value = _num(q.get("Quantity")) * cost
            shown.update(unit_cost=round(cost, 6), value=_money(value))
            if total_value is not None:
                total_value += value
        elif abs(_num(q.get("Quantity"))) > 1e-9:
            total_value = None
        batches.append(shown)
    batches.sort(key=_expiry_key)

    quantity = sum(_num(r.get("Quantity")) for r in rows)
    committed = sum(_num(r.get("CommitQty")) for r in rows)
    scope = [w for w in whs if wanted is None or w.get("WarehouseCode") == wanted]
    item_stock = sum(_num(w.get("InStock")) for w in scope)
    totals: dict[str, Any] = {"batches": len({r.get("BatchEntry") for r in rows}),
                              "quantity": _q(quantity), "committed": _q(committed),
                              "available": _q(quantity - committed)}
    if basis is not None and total_value is not None:
        totals["value"] = _money(total_value)
    result.update(batches=batches, count=len(batches), totals=totals,
                  stock_check={"batch_quantity": _q(quantity), "item_stock": _q(item_stock),
                               "matches": abs(quantity - item_stock) < 1e-6})
    if basis is not None:
        result["cost_basis"] = basis if by_batch else BATCH_COST_BASIS
    result["labels"] = fields.labels_for(BATCH_LABEL_KEYS)
    if warnings:
        result["warnings"] = warnings
    return result


def find_batch(client: ServiceLayerClient, fields: InventoryFields, batch_number: str,
               include_codes: bool = False) -> dict[str, Any]:
    text = str(batch_number or "").strip()
    if not text:
        raise InventoryError("Give a batch number")
    warnings: list[str] = []
    check_batch_access(client)
    rows = run_inventory_query(client, BATCH_BY_NUMBER, {"BatchNumber": text}, warnings)
    if not rows:
        raise InventoryError(f"No batch has the number {text!r}")
    names = warehouse_names(client, warnings)
    items = item_names(client, {r.get("ItemCode") for r in rows}, warnings)
    details = batch_details(client, {r.get("BatchEntry") for r in rows})

    groups: dict[Any, list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault(r.get("BatchEntry"), []).append(r)
    found = []
    for entry, quantities in groups.items():
        detail = details.get(int(entry or -1), {})
        first = _batch_row(quantities[0], detail, names, fields, include_codes)
        warehouses = []
        for q in quantities:
            quantity, committed = _num(q.get("Quantity")), _num(q.get("CommitQty"))
            if abs(quantity) <= 1e-9 and abs(committed) <= 1e-9:
                continue
            whs: dict[str, Any] = {"warehouse": _name(names, q.get("WhsCode")),
                                   "quantity": _q(quantity), "committed": _q(committed),
                                   "available": _q(quantity - committed)}
            if include_codes:
                whs["warehouse_code"] = q.get("WhsCode")
            warehouses.append(whs)
        code = quantities[0].get("ItemCode")
        batch = {"item": _item_ref(code, items.get(code)), "batch": first["batch"],
                 **{k: v for k, v in first.items() if k not in (
                     "batch", "warehouse", "quantity", "committed", "available",
                     "warehouse_code")},
                 "warehouses": warehouses,
                 "total_quantity": _q(sum(_num(q.get("Quantity")) for q in quantities))}
        if not warehouses:
            batch["note"] = "No stock in any warehouse"
        found.append(batch)
    found.sort(key=lambda b: (str(b["item"]["code"]), str(b.get("batch_entry"))))
    result: dict[str, Any] = {"batch_number": text, "items": found, "count": len(found),
                              "labels": fields.labels_for(BATCH_LABEL_KEYS + ["item"])}
    if warnings:
        result["warnings"] = warnings
    return result


def _parse_day(value: str, name: str) -> date:
    try:
        text = str(value).strip()
        if len(text) != 10:
            raise ValueError
        return date.fromisoformat(text)
    except ValueError:
        raise InventoryError(f"Invalid {name} {value!r}: expected YYYY-MM-DD") from None


MOVE_LABEL_KEYS = ["date", "transaction", "document", "production_order", "item", "warehouse",
                   "batch", "quantity", "unit_cost", "value", "comment", "quantity_in",
                   "quantity_out", "net_quantity", "movements"]


def _pattern(text: str | None) -> str:
    return text if text else "%"


def list_batch_cost_movements(client: ServiceLayerClient, fields: InventoryFields, *,
                              date_from: str, date_to: str, item: str | None = None,
                              warehouse: str | None = None, batch: str | None = None,
                              top: int = 100, include_codes: bool = False) -> dict[str, Any]:
    """Stock movements of batch-managed items with their cost, one row per
    movement line and batch (MCP_INV_BATCH_MOVES), plus totals per item and
    warehouse. Value of a row = batch quantity x the line's unit cost
    (CalcPrice); a line without batch detail keeps its own value."""
    start = _parse_day(date_from, "date_from")
    end = _parse_day(date_to, "date_to")
    if end < start:
        raise InventoryError("date_to is before date_from")
    if (end - start).days + 1 > fields.max_movement_days:
        raise InventoryError(f"The range is longer than {fields.max_movement_days} days: "
                             "use a shorter one")
    limit = max(1, min(int(top), MAX_TOP))
    warnings: list[str] = []
    check_batch_access(client)
    item_code = resolve_item(client, item)["ItemCode"] if item else None
    wanted = resolve_warehouse(client, warehouse, warnings) if warehouse else None
    batch_text = str(batch or "").strip() or None
    result: dict[str, Any] = {
        "date_from": start.isoformat(), "date_to": end.isoformat(),
        "filters": {"item": item_code, "warehouse": None, "batch": batch_text}}
    if not cost_visible(client):
        result.update(movements=[], count=0, has_more=False, warnings=[NO_COST_PERMISSION_MOVES])
        return result
    sql_truncated: list[str] = []
    rows = run_inventory_query(client, BATCH_MOVES, {
        "FromDate": start.strftime("%Y%m%d"), "ToDate": end.strftime("%Y%m%d"),
        "ItemCode": _pattern(item_code), "Warehouse": _pattern(wanted),
        "Batch": _pattern(batch_text)}, sql_truncated)
    rows = [r for r in rows
            if (item_code is None or r.get("ItemCode") == item_code)
            and (wanted is None or r.get("WhsCode") == wanted)
            and (batch_text is None or r.get("Batch") is not None)]
    names = warehouse_names(client, warnings)
    result["filters"]["warehouse"] = _name(names, wanted) if wanted else None
    items = item_names(client, {r.get("ItemCode") for r in rows}, warnings)

    movements, totals = [], {}
    for r in rows:
        in_qty, out_qty = _num(r.get("InQty")), _num(r.get("OutQty"))
        price = _num(r.get("CalcPrice"))
        if r.get("BatchQty") is not None:
            quantity = _num(r.get("BatchQty"))
            value = quantity * price
        else:                                  # no batch detail (e.g. revaluation)
            quantity = in_qty - out_qty
            value = _num(r.get("TransValue"))
        code, whs = r.get("ItemCode"), r.get("WhsCode")
        key = (code, whs)
        total = totals.setdefault(key, {"in": 0.0, "out": 0.0, "value": 0.0, "moves": 0})
        total["in" if quantity >= 0 else "out"] += abs(quantity)
        total["value"] += value
        total["moves"] += 1
        row: dict[str, Any] = {
            "date": _day(r.get("DocDate")),
            "transaction": fields.value("transaction_type", r.get("TransType")),
            "document": r.get("DocNum") or None,
            "item": _item_ref(code, items.get(code)),
            "warehouse": _name(names, whs),
            "batch": r.get("Batch"),
            "quantity": _q(quantity), "unit_cost": round(price, 6), "value": _money(value)}
        if r.get("ProductionOrder"):
            row["production_order"] = r["ProductionOrder"]
        if str(r.get("JrnlMemo") or "").strip():
            row["comment"] = r["JrnlMemo"]
        if include_codes:
            row.update(warehouse_code=whs, batch_entry=r.get("BatchEntry"),
                       transaction_code=r.get("TransType"), journal_number=r.get("TransNum"))
        movements.append(row)

    per_item = []
    for (code, whs), t in sorted(totals.items(), key=lambda kv: (str(kv[0][0]), str(kv[0][1]))):
        entry: dict[str, Any] = {"item": _item_ref(code, items.get(code)),
                                 "warehouse": _name(names, whs),
                                 "quantity_in": _q(t["in"]), "quantity_out": _q(t["out"]),
                                 "net_quantity": _q(t["in"] - t["out"]),
                                 "value": _money(t["value"]), "movements": t["moves"]}
        if include_codes:
            entry["warehouse_code"] = whs
        per_item.append(entry)
    result.update(movements=movements[:limit], count=len(movements[:limit]),
                  has_more=len(movements) > limit or bool(sql_truncated),
                  totals={"movements": len(movements),
                          "value": _money(sum(t["value"] for t in totals.values())),
                          "by_item_and_warehouse": per_item},
                  labels=fields.labels_for(MOVE_LABEL_KEYS))
    if sql_truncated:
        _warn(warnings, f"more than {SQL_MAX_ROWS} movements in the range: the list and the "
                        "totals are incomplete; use a shorter range or narrower filters")
    if warnings:
        result["warnings"] = warnings
    return result


def list_expiring_batches(client: ServiceLayerClient, fields: InventoryFields, *,
                          days: int = 30, date_from: str | None = None,
                          date_to: str | None = None, warehouse: str | None = None,
                          item: str | None = None, top: int = 100,
                          include_codes: bool = False) -> dict[str, Any]:
    if not 1 <= int(days) <= MAX_DAYS:
        raise InventoryError(f"days must be between 1 and {MAX_DAYS}")
    start = _parse_day(date_from, "date_from") if date_from else today()
    end = _parse_day(date_to, "date_to") if date_to else start + timedelta(days=int(days))
    if end < start:
        raise InventoryError("date_to is before date_from")
    limit = max(1, min(int(top), MAX_TOP))
    warnings: list[str] = []
    check_batch_access(client)
    item_code = resolve_item(client, item)["ItemCode"] if item else None
    wanted = resolve_warehouse(client, warehouse, warnings) if warehouse else None
    rows = run_inventory_query(client, BATCH_EXPIRING, {
        "FromDate": start.strftime("%Y%m%d"), "ToDate": end.strftime("%Y%m%d")}, warnings)
    rows = [r for r in rows if (item_code is None or r.get("ItemCode") == item_code)
            and (wanted is None or r.get("WhsCode") == wanted)]
    names = warehouse_names(client, warnings)
    shown_rows = rows[:limit]
    items = item_names(client, {r.get("ItemCode") for r in shown_rows}, warnings)
    details = batch_details(client, {r.get("BatchEntry") for r in shown_rows})
    batches = []
    for q in shown_rows:
        code = q.get("ItemCode")
        batches.append({"item": _item_ref(code, items.get(code)),
                        **_batch_row(q, details.get(int(q.get("BatchEntry") or -1), {}),
                                     names, fields, include_codes)})
    batches.sort(key=lambda b: (*_expiry_key(b)[:2], str(b["item"]["code"]),
                                *_expiry_key(b)[2:]))
    result: dict[str, Any] = {
        "date_from": start.isoformat(), "date_to": end.isoformat(),
        "batches": batches, "count": len(batches), "has_more": len(rows) > limit,
        "totals": {"batches": len({r.get("BatchEntry") for r in rows}),
                   "items": len({r.get("ItemCode") for r in rows}),
                   "quantity": _q(sum(_num(r.get("Quantity")) for r in rows))},
        "labels": fields.labels_for(BATCH_LABEL_KEYS + ["item"]),
    }
    if warnings:
        result["warnings"] = warnings
    return result
