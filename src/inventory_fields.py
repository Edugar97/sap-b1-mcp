"""Inventory field dictionary: labels for the inventory tools.

The dictionary is a TOML file kept OUTSIDE the repository (company data); the
repository only has an invented example in sample_data/. Its path is
``[inventory] inventory_fields_file`` in the config. Structure:

    [labels]               output key -> label of the standard fields
                           (in_stock, committed, expiration_date, ...)
    [values.batch_status]  SAP batch status -> text (released, locked...)
    [values.valuation_method]  CostAccountingMethod -> text
    [groups]               key -> label, in display order
    [[field]]              table ("item", "warehouse" or "batch"), name,
                           label, kind, group, values (choice),
                           linked_table (linked)

Kinds: quantity, number, text, choice, date, linked. Labels and values not
given keep the built-in defaults below. Dictionary fields missing from the
company database are ignored; database U_ fields missing from the
dictionary are shown with their technical name under "Unclassified".
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from src.activity_fields import ActivityFields, parse_field_defs

TABLES = ("item", "warehouse", "batch")
KINDS = ("quantity", "number", "text", "choice", "date", "linked")

# Built-in labels of the standard output keys (the dictionary may replace them).
DEFAULT_LABELS = {
    "item": "Item",
    "item_group": "Item group",
    "valuation_method": "Valuation method",
    "inventory_uom": "Inventory unit",
    "warehouse": "Warehouse",
    "in_stock": "In stock",
    "committed": "Committed",
    "ordered": "Ordered",
    "available": "Available",
    "average_cost": "Average cost",
    "value": "Value",
    "batch": "Batch",
    "quantity": "Quantity",
    "status": "Batch status",
    "admission_date": "Admission date",
    "manufacturing_date": "Manufacturing date",
    "expiration_date": "Expiration date",
    "days_to_expiration": "Days to expiration",
    "attribute_1": "Batch attribute 1",
    "attribute_2": "Batch attribute 2",
    "details": "Details",
    "unit_cost": "Unit cost",
    "cost_basis": "Cost basis",
    "user_fields": "User fields",
    "date": "Date",
    "transaction": "Transaction type",
    "document": "Document",
    "production_order": "Production order",
    "quantity_in": "Quantity in",
    "quantity_out": "Quantity out",
    "net_quantity": "Net quantity",
    "comment": "Comment",
    "movements": "Movements",
}
DEFAULT_VALUES = {
    # OINM.TransType (SAP object type of the document that moved stock).
    "transaction_type": {"13": "A/R invoice", "14": "A/R credit memo",
                         "15": "Delivery", "16": "Return",
                         "18": "A/P invoice", "19": "A/P credit memo",
                         "20": "Goods receipt PO", "21": "Goods return",
                         "59": "Goods receipt", "60": "Goods issue",
                         "67": "Inventory transfer", "69": "Landed costs",
                         "162": "Inventory revaluation", "202": "Production order",
                         "310000001": "Opening balance", "10000071": "Inventory posting"},
    "batch_status": {"bdsStatus_Released": "Released",
                     "bdsStatus_NotAccessible": "Not accessible",
                     "bdsStatus_Locked": "Locked"},
    "valuation_method": {"bis_MovingAverage": "Moving average", "bis_Standard": "Standard",
                         "bis_FIFO": "FIFO", "bis_SNB": "Serial/batch"},
}


DEFAULT_MAX_MOVEMENT_DAYS = 366
MOVEMENT_DAYS_LIMIT = 3660


class InventoryFieldsError(ValueError):
    """Invalid inventory field dictionary (message names the problem)."""


def _err(message: str) -> InventoryFieldsError:
    return InventoryFieldsError(f"Inventory field dictionary: {message}")


@dataclass(frozen=True)
class InventoryFields:
    labels: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_LABELS))
    values: dict[str, dict[str, str]] = field(
        default_factory=lambda: {k: dict(v) for k, v in DEFAULT_VALUES.items()})
    # One field dictionary per table (item, warehouse, batch), sharing [groups].
    tables: dict[str, ActivityFields] = field(default_factory=dict)
    # Longest date range of list_batch_cost_movements ([inventory]
    # max_movement_days in the config, not in the dictionary file).
    max_movement_days: int = DEFAULT_MAX_MOVEMENT_DAYS

    def label(self, key: str) -> str:
        return self.labels.get(key, key)

    def labels_for(self, keys: Any) -> dict[str, str]:
        """{key: label} for the given output keys, in the order given."""
        return {k: self.labels[k] for k in dict.fromkeys(keys) if k in self.labels}

    def value(self, kind: str, code: Any) -> Any:
        """The text of a coded value (batch status, valuation method); the code
        itself when it is unknown."""
        if code is None:
            return None
        return self.values.get(kind, {}).get(str(code), code)

    def user_fields(self, table: str, row: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """U_ fields of ``row`` with a value, labelled and grouped like the
        activity user fields."""
        return self.tables.get(table, ActivityFields()).user_fields(row)


def inventory_fields_from_dict(data: dict[str, Any]) -> InventoryFields:
    labels = dict(DEFAULT_LABELS)
    labels.update({str(k): str(v) for k, v in dict(data.get("labels") or {}).items()})
    values = {k: dict(v) for k, v in DEFAULT_VALUES.items()}
    for kind, mapping in dict(data.get("values") or {}).items():
        if not isinstance(mapping, dict):
            raise _err(f"[values.{kind}] must be a table of code = text")
        values.setdefault(str(kind), {}).update({str(k): str(v) for k, v in mapping.items()})
    groups = {str(k): str(v) for k, v in dict(data.get("groups") or {}).items()}

    raw_fields = list(data.get("field") or [])
    by_table: dict[str, list[tuple[int, dict[str, Any]]]] = {t: [] for t in TABLES}
    for n, raw in enumerate(raw_fields, 1):
        table = str(raw.get("table") or "")
        if table not in TABLES:
            raise _err(f"[[field]] #{n} ({raw.get('name') or 'no name'}): table must be one "
                       f"of {list(TABLES)}")
        by_table[table].append((n, raw))
    tables = {}
    for table, entries in by_table.items():
        fields = parse_field_defs([raw for _, raw in entries], groups, {}, kinds=KINDS,
                                  err=_err, numbering=[n for n, _ in entries])
        tables[table] = ActivityFields(groups=groups, fields=fields)
    return InventoryFields(labels=labels, values=values, tables=tables)


def load_inventory_fields(path: str | Path) -> InventoryFields:
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        raise _err(f"file not found: {path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise _err(f"{Path(path).name} is not valid TOML: {exc}") from None
    return inventory_fields_from_dict(data)


def load_inventory_fields_from_config(config_path: str | Path,
                                      root: str | Path) -> InventoryFields:
    """The dictionary named by [inventory] inventory_fields_file (relative
    paths are relative to the project root); no setting means the built-in
    labels and no user field labels. [inventory] max_movement_days sets the
    longest range of list_batch_cost_movements."""
    with open(config_path, "rb") as fh:
        section = tomllib.load(fh).get("inventory", {})
    days = section.get("max_movement_days", DEFAULT_MAX_MOVEMENT_DAYS)
    if (not isinstance(days, int) or isinstance(days, bool)
            or not 1 <= days <= MOVEMENT_DAYS_LIMIT):
        raise _err(f"[inventory] max_movement_days must be a whole number from 1 to "
                   f"{MOVEMENT_DAYS_LIMIT}")
    value = str(section.get("inventory_fields_file") or "").strip()
    if not value:
        return InventoryFields(max_movement_days=days)
    path = Path(value)
    loaded = load_inventory_fields(path if path.is_absolute() else Path(root) / path)
    return replace(loaded, max_movement_days=days)
