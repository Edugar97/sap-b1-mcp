"""Simulated versions of the approved catalog queries (queries/catalog.toml).

There is no SQL engine in the simulator: each approved query code maps to a
Python function that computes the same columns from the sample data. A query
without a simulated version answers "not registered", like SAP would.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from typing import Any, Callable
from urllib.parse import unquote


def parse_param_list(text: str) -> dict[str, str]:
    """``FromDate='20300101'&ToDate=20301231`` -> {"FromDate": "20300101", ...}."""
    values: dict[str, str] = {}
    for part in filter(None, text.split("&")):
        name, sep, value = part.partition("=")
        if not sep or not name:
            raise ValueError(f"bad parameter {part!r}")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == "'":
            value = value[1:-1]
        if re.search(r"%(?![0-9A-Fa-f]{2})", value):
            # Like the Service Layer, which URL-decodes ParamList.
            raise ValueError(f"Parameter error: bare % in {part!r}")
        values[name.strip()] = unquote(value)
    return values


def _yyyymmdd(value: str) -> date:
    return date(int(value[:4]), int(value[4:6]), int(value[6:8]))


def open_sales_orders_by_due_month(sl: Any, FromDate: str, ToDate: str) -> list[dict[str, Any]]:
    """MCP_SO_OPEN_BY_DUE_MONTH: open orders per DocDueDate (one row per day;
    the connector adds the days up per month)."""
    start, end = _yyyymmdd(FromDate), _yyyymmdd(ToDate)
    groups: dict[date, list[float]] = defaultdict(list)
    for order in sl.rows("Orders"):
        if order.get("DocumentStatus") != "bost_Open":
            continue
        due = date.fromisoformat(str(order["DocDueDate"])[:10])
        if start <= due <= end:
            groups[due].append(float(order.get("DocTotal") or 0))
    return [{"DueDate": f"{d.isoformat()}T00:00:00Z", "OpenOrders": len(totals),
             "OpenTotal": round(sum(totals), 2)}
            for d, totals in sorted(groups.items())]


def _batch_rows(sl: Any, keep: Callable[[dict[str, Any], dict[str, Any]], bool],
                with_expiration: bool = False) -> list[dict[str, Any]]:
    """Batch quantities (batch_quantities.json, like OBTQ) joined with the
    batch master (BatchNumberDetails, like OBTN). Quantities only."""
    batches = {b["DocEntry"]: b for b in sl.rows("BatchNumberDetails")}
    rows = []
    for q in sl.table("batch_quantities.json"):
        batch = batches.get(q["MdAbsEntry"])
        if batch is None or not keep(q, batch):
            continue
        row = {"ItemCode": q["ItemCode"], "WhsCode": q["WhsCode"],
               "BatchEntry": q["MdAbsEntry"], "Batch": batch["Batch"]}
        if with_expiration:
            row["ExpDate"] = batch.get("ExpirationDate")
        row.update(Quantity=q["Quantity"], CommitQty=q["CommitQty"])
        rows.append(row)
    return rows


def batch_by_item(sl: Any, ItemCode: str) -> list[dict[str, Any]]:
    """MCP_INV_BATCH_BY_ITEM."""
    rows = _batch_rows(sl, lambda q, b: q["ItemCode"] == ItemCode)
    return sorted(rows, key=lambda r: (r["Batch"], r["WhsCode"]))


def batch_by_number(sl: Any, BatchNumber: str) -> list[dict[str, Any]]:
    """MCP_INV_BATCH_BY_NUMBER."""
    rows = _batch_rows(sl, lambda q, b: b["Batch"] == BatchNumber)
    return sorted(rows, key=lambda r: (r["ItemCode"], r["WhsCode"]))


def batch_expiring(sl: Any, FromDate: str, ToDate: str) -> list[dict[str, Any]]:
    """MCP_INV_BATCH_EXPIRING: batches with stock expiring in the range."""
    start, end = _yyyymmdd(FromDate), _yyyymmdd(ToDate)

    def keep(q: dict[str, Any], b: dict[str, Any]) -> bool:
        expires = b.get("ExpirationDate")
        return (bool(expires) and q["Quantity"] > 0
                and start <= date.fromisoformat(str(expires)[:10]) <= end)
    rows = _batch_rows(sl, keep, with_expiration=True)
    return sorted(rows, key=lambda r: (r["ExpDate"], r["ItemCode"], r["Batch"], r["WhsCode"]))


def _like(pattern: str) -> Callable[[Any], bool]:
    """SQL LIKE ('%' any text, '_' one character), case-sensitive like HANA."""
    regex = re.compile("".join(".*" if c == "%" else "." if c == "_" else re.escape(c)
                               for c in pattern), re.DOTALL)
    return lambda value: value is not None and regex.fullmatch(str(value)) is not None


def batch_cost(sl: Any, ItemCode: str, Warehouse: str) -> list[dict[str, Any]]:
    """MCP_INV_BATCH_COST: warehouse journal totals (quantity in / out, total
    cost) per item and warehouse of the items valued by batch. A journal line
    is a movement line (its batch rows share the line's quantities)."""
    by_batch = {i["ItemCode"] for i in sl.rows("Items")
                if i.get("CostAccountingMethod") == "bis_SNB"}
    item_ok, whs_ok = _like(ItemCode), _like(Warehouse)
    lines = {m["LogEntry"]: m for m in sl.table("batch_moves.json")
             if m["ItemCode"] in by_batch and item_ok(m["ItemCode"]) and whs_ok(m["WhsCode"])}
    groups: dict[tuple, dict[str, Any]] = {}
    for m in lines.values():
        g = groups.setdefault((m["ItemCode"], m["WhsCode"]), {
            "ItemCode": m["ItemCode"], "WhsCode": m["WhsCode"], "InQty": 0, "OutQty": 0,
            "TransValue": 0.0, "Moves": 0})
        g["InQty"] += m["InQty"]
        g["OutQty"] += m["OutQty"]
        g["TransValue"] += m["TransValue"]
        g["Moves"] += 1
    return [groups[k] for k in sorted(groups)]


def batch_moves(sl: Any, FromDate: str, ToDate: str, ItemCode: str, Warehouse: str,
                Batch: str) -> list[dict[str, Any]]:
    """MCP_INV_BATCH_MOVES: movement lines x batches of batch-managed items."""
    start, end = _yyyymmdd(FromDate), _yyyymmdd(ToDate)
    managed = {i["ItemCode"] for i in sl.rows("Items") if i.get("ManageBatchNumbers") == "tYES"}
    item_ok, whs_ok, batch_ok = _like(ItemCode), _like(Warehouse), _like(Batch)
    columns = ("DocDate", "TransNum", "ItemCode", "WhsCode", "TransType", "DocNum",
               "ProductionOrder", "BatchEntry", "Batch", "InQty", "OutQty", "BatchQty",
               "CalcPrice", "TransValue", "JrnlMemo")
    rows = [{c: m[c] for c in columns} for m in sl.table("batch_moves.json")
            if m["ItemCode"] in managed
            and start <= date.fromisoformat(str(m["DocDate"])[:10]) <= end
            and item_ok(m["ItemCode"]) and whs_ok(m["WhsCode"])
            and (m["Batch"] is None or batch_ok(m["Batch"]))]
    return sorted(rows, key=lambda r: (r["ItemCode"], r["DocDate"], r["TransNum"],
                                       r["Batch"] or ""))


SIMULATED_QUERIES: dict[str, Callable[..., list[dict[str, Any]]]] = {
    "MCP_INV_BATCH_COST": batch_cost,
    "MCP_INV_BATCH_MOVES": batch_moves,
    "MCP_SO_OPEN_BY_DUE_MONTH": open_sales_orders_by_due_month,
    "MCP_INV_BATCH_BY_ITEM": batch_by_item,
    "MCP_INV_BATCH_BY_NUMBER": batch_by_number,
    "MCP_INV_BATCH_EXPIRING": batch_expiring,
}
