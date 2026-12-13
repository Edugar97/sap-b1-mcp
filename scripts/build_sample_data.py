"""Generate sample_data/: the INVENTED data used by simulated mode.

Company: Verdant Labs, a fictitious plant nursery with three sales
stages (lab, greenhouse, nursery). Every name, code, tax number, quantity and
price here is made up. The output is deterministic, so running this script
again produces the same files.

    .venv\\Scripts\\python scripts\\build_sample_data.py
"""
from __future__ import annotations

import csv
import json
import random
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import openpyxl

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = ROOT / "sample_data"
SEED = 20260101
VAT = 0.13


def sl_date(d: date) -> str:
    """Dates as the Service Layer returns them."""
    return f"{d.isoformat()}T00:00:00Z"


# --------------------------------------------------------------------------- #
# Master data
# --------------------------------------------------------------------------- #
WAREHOUSES = ("LAB", "GH", "NUR", "MAIN")

ITEMS = [
    # code, name, sales item, sap price list 1, stock per warehouse
    ("SAMPLE-LAB-01", "In-vitro blueberry plantlet, lab stage", True, 0.27,
     {"LAB": 182400, "MAIN": 0}),
    ("SAMPLE-GH-01", "Acclimatized blueberry seedling, greenhouse stage", True, 0.40,
     {"GH": 96350, "MAIN": 1200}),
    ("SAMPLE-NUR-01", "Field-ready blueberry plant, nursery stage", True, 0.61,
     {"NUR": 64780, "MAIN": 0}),
    ("SAMPLE-LAB-02", "In-vitro raspberry plantlet, lab stage", True, 0.29,
     {"LAB": 45120}),
    ("SAMPLE-SUP-01", "Peat substrate bag 50 L", False, 0.0, {"MAIN": 340}),
    ("SAMPLE-SUP-02", "Seedling tray, 128 cells", False, 0.0, {"MAIN": 2150}),
]

# Six customers (two share the word LUNA, three are long cooperative names)
# and two vendors. AdditionalID holds the NRC, format NNNNNN-N; FederalTaxID
# holds the NIT, format NNNN-NNNNNN-NNN-N. Both are clearly fake on purpose:
# every NRC starts with 999 and every NIT with 9999.
BUSINESS_PARTNERS = [
    ("C-1001", "VERDANT FIELDS, S.A. DE C.V.", "cCustomer", "999101-1", "9999-010101-901-0"),
    ("C-1002", "ASOC. COOP. DE PRODUCCION AGROP. COLIBRI INDIGO DE R.L.", "cCustomer",
     "999102-2", "9999-010101-902-1"),
    ("C-1003", "ASOCIACION COOPERATIVA AGROPECUARIA LUNA VERDEMAR DE R.L.", "cCustomer",
     "999103-3", "9999-010101-903-2"),
    ("C-1004", "FINCA LUNA DE COBRE, S.A. DE C.V.", "cCustomer", "999104-4", "9999-010101-904-3"),
    ("C-1005", "Agrícola Cerro Turquesa, S.A.", "cCustomer", "999105-5", "9999-010101-905-4"),
    ("C-1006", "COOPERATIVA DE PRODUCTORES VIVEROS NUBE AZUL DE R.L.", "cCustomer",
     "999106-6", "9999-010101-906-5"),
    ("V-2001", "SUSTRATOS ORBITA, S.A. DE C.V.", "cSupplier", "999201-1", "9999-010101-907-6"),
    ("V-2002", "COLIBRI PACKAGING, S.A. DE C.V.", "cSupplier", "999202-2",
     "9999-010101-908-7"),
]

EMPLOYEES = [
    (1, "Lucia", None, "Herrera", "Sales manager", 1, True, date(2019, 2, 4)),
    (2, "Mateo", "Andres", "Quintanilla", "Account executive", 1, True, date(2021, 6, 14)),
    (3, "Sofia", None, "Rivas", "Account executive", 1, True, date(2022, 9, 1)),
    (4, "Diego", None, "Alvarado", "Customer service", 2, True, None),
    (5, "Elena", "Maria", "Paz", "Logistics coordinator", 3, False, date(2018, 1, 8)),
]


# Inventory data (invented): warehouse names, item groups, and per sample
# item its group, unit, valuation method and average cost.
WAREHOUSE_NAMES = {"LAB": "Laboratory", "GH": "Greenhouse", "NUR": "Nursery",
                   "MAIN": "Main store", "COLD": "Cold room"}
ITEM_GROUPS = [(100, "Plants"), (101, "Supplies"), (102, "Reagents")]
ITEM_INVENTORY = {   # code -> group, inventory unit, average cost, user fields
    "SAMPLE-LAB-01": (100, "Plant", 0.12, {"U_Stage": "P"}),
    "SAMPLE-GH-01": (100, "Plant", 0.21, {"U_Stage": "A"}),
    "SAMPLE-NUR-01": (100, "Plant", 0.35, {"U_Stage": "D"}),
    "SAMPLE-LAB-02": (100, "Plant", 0.13, {"U_Stage": "P"}),
    "SAMPLE-SUP-01": (101, "Bag", 4.75, {}),
    "SAMPLE-SUP-02": (101, "Unit", 0.82, {}),
}
# Batch-managed reagents: one valued by batch (no item average cost), two by
# moving average; one without stock.
BATCH_ITEMS = [
    # code, name, valuation, average cost, unit, ordered in MAIN, user fields
    ("SAMPLE-RGT-01", "Culture medium powder 1 kg", "bis_SNB", 0.0, "kg", 0,
     {"U_ShelfLife": 365}),
    ("SAMPLE-RGT-02", "Rooting hormone solution 1 L", "bis_MovingAverage", 18.5, "L", 10,
     {"U_ShelfLife": 180, "U_Hazard": "Y"}),
    ("SAMPLE-RGT-03", "Agar gel 500 g", "bis_MovingAverage", 6.2, "Unit", 0, {}),
]
BATCHES = [
    # DocEntry, item, batch, status, admission, manufacturing, expiration,
    # attribute 1, user fields, quantities {warehouse: (quantity, committed)}
    (1, "SAMPLE-RGT-01", "MED-2611", "bdsStatus_Released", date(2026, 11, 2),
     date(2026, 10, 15), date(2027, 1, 20), "SUP-A-7781", {"U_QcResult": "A"},
     {"MAIN": (12, 2), "COLD": (8, 0)}),
    (2, "SAMPLE-RGT-01", "MED-2612", "bdsStatus_Released", date(2026, 12, 1),
     date(2026, 11, 20), date(2027, 6, 30), "SUP-A-7790", {"U_QcResult": "A",
                                                            "U_Supplier": "Lab Supply Co"},
     {"COLD": (20, 0)}),
    (3, "SAMPLE-RGT-01", "MED-2508", "bdsStatus_Locked", date(2026, 8, 5),
     date(2026, 7, 30), date(2026, 12, 20), None, {"U_QcResult": "R"},
     {"MAIN": (5, 0)}),
    (4, "SAMPLE-RGT-02", "HRM-001", "bdsStatus_Released", date(2026, 10, 1),
     date(2026, 9, 25), date(2027, 1, 25), None, {}, {"MAIN": (5, 1)}),
    (5, "SAMPLE-RGT-02", "HRM-002", "bdsStatus_NotAccessible", date(2026, 11, 10),
     date(2026, 11, 1), date(2027, 3, 15), None, {}, {"MAIN": (7, 0), "COLD": (3, 0)}),
    (6, "SAMPLE-RGT-02", "LOT-100", "bdsStatus_Released", date(2026, 12, 3),
     None, None, None, {}, {"MAIN": (4, 0)}),
    (7, "SAMPLE-RGT-01", "LOT-100", "bdsStatus_Released", date(2026, 12, 3),
     date(2026, 12, 1), date(2027, 2, 10), None, {}, {"COLD": (6, 0)}),
    (8, "SAMPLE-RGT-03", "AGR-001", "bdsStatus_Released", date(2026, 6, 1),
     date(2026, 5, 20), date(2027, 2, 1), None, {}, {"MAIN": (0, 0)}),
]
INVENTORY_WAREHOUSES = ("LAB", "GH", "NUR", "MAIN", "COLD")
# Batch movements (like OINM lines with their OITL / ITL1 batch rows). Each
# line: log entry, journal number, date, item, warehouse, transaction type,
# document number, production order, line unit cost (CalcPrice), line value
# (TransValue), comment, and its batches [(batch DocEntry, signed quantity,
# the batch's own cost - for reading only, not written)]; no batches = a line
# without batch detail (revaluation). The net per batch and warehouse equals
# BATCHES. Line 7 issues two batches with different costs in one line: its
# CalcPrice is their average, so each batch row is valued qty x CalcPrice.
BATCH_MOVES = [
    (1, 9001, date(2026, 11, 2), "SAMPLE-RGT-01", "MAIN", 20, "3101", None, 42.0, 1008.0,
     "Purchase receipt", [(1, 24, 42.0)]),
    (2, 9002, date(2026, 11, 10), "SAMPLE-RGT-01", "MAIN", 67, "3102", None, 42.0, -336.0,
     "Transfer to cold room", [(1, -8, 42.0)]),
    (3, 9002, date(2026, 11, 10), "SAMPLE-RGT-01", "COLD", 67, "3102", None, 42.0, 336.0,
     "Transfer to cold room", [(1, 8, 42.0)]),
    (4, 9003, date(2026, 8, 5), "SAMPLE-RGT-01", "MAIN", 20, "3090", None, 38.0, 342.0,
     "Purchase receipt", [(3, 9, 38.0)]),
    (5, 9004, date(2026, 12, 1), "SAMPLE-RGT-01", "COLD", 20, "3110", None, 40.5, 810.0,
     "Purchase receipt", [(2, 20, 40.5)]),
    (6, 9005, date(2026, 12, 3), "SAMPLE-RGT-01", "COLD", 59, "3111", None, 44.0, 264.0,
     "Goods receipt", [(7, 6, 44.0)]),
    (7, 9006, date(2026, 12, 15), "SAMPLE-RGT-01", "MAIN", 60, "3120", 5001, 40.0, -320.0,
     "Issue for production", [(1, -4, 42.0), (3, -4, 38.0)]),
    (8, 9007, date(2026, 12, 20), "SAMPLE-RGT-01", "MAIN", 162, "3130", None, 0.0, 10.0,
     "Revaluation", []),
    (9, 9008, date(2026, 10, 1), "SAMPLE-RGT-02", "MAIN", 20, "3080", None, 18.5, 111.0,
     "Purchase receipt", [(4, 6, 18.5)]),
    (10, 9009, date(2026, 11, 5), "SAMPLE-RGT-02", "MAIN", 15, "3095", None, 18.5, -18.5,
     "Delivery", [(4, -1, 18.5)]),
    (11, 9010, date(2026, 11, 10), "SAMPLE-RGT-02", "MAIN", 20, "3105", None, 18.5, 129.5,
     "Purchase receipt", [(5, 7, 18.5)]),
    (12, 9010, date(2026, 11, 10), "SAMPLE-RGT-02", "COLD", 20, "3105", None, 18.5, 55.5,
     "Purchase receipt", [(5, 3, 18.5)]),
    (13, 9011, date(2026, 12, 3), "SAMPLE-RGT-02", "MAIN", 59, "3112", None, 18.5, 74.0,
     "Goods receipt", [(6, 4, 18.5)]),
    (14, 9012, date(2026, 6, 1), "SAMPLE-RGT-03", "MAIN", 20, "3050", None, 6.2, 12.4,
     "Purchase receipt", [(8, 2, 6.2)]),
    (15, 9013, date(2026, 7, 1), "SAMPLE-RGT-03", "MAIN", 60, "3060", None, 6.2, -12.4,
     "Goods issue", [(8, -2, 6.2)]),
]


def add_inventory_fields(items: list[dict]) -> None:
    """Group, unit, valuation and cost of the sample items (no random numbers,
    so the rest of the sample data stays the same)."""
    for item in items:
        group, uom, cost, user = ITEM_INVENTORY[item["ItemCode"]]
        item.update(ItemsGroupCode=group, InventoryUOM=uom, ManageBatchNumbers="tNO",
                    CostAccountingMethod="bis_MovingAverage", AvgStdPrice=cost, **user)
        for w in item["ItemWarehouseInfoCollection"]:
            w["StandardAveragePrice"] = 0.0


def build_batch_items() -> list[dict]:
    rows = []
    for code, name, method, cost, uom, ordered_main, user in BATCH_ITEMS:
        info = []
        for wh in INVENTORY_WAREHOUSES:
            quantities = [b[9][wh] for b in BATCHES if b[1] == code and wh in b[9]]
            info.append({"ItemCode": code, "WarehouseCode": wh,
                         "InStock": sum(q for q, _ in quantities),
                         "Committed": sum(c for _, c in quantities),
                         "Ordered": ordered_main if wh == "MAIN" else 0,
                         "StandardAveragePrice": 0.0})
        rows.append({
            "ItemCode": code, "ItemName": name, "ItemType": "itItems",
            "InventoryItem": "tYES", "SalesItem": "tNO", "PurchaseItem": "tYES",
            "Frozen": "tNO", "ItemsGroupCode": 102, "InventoryUOM": uom,
            "ManageBatchNumbers": "tYES", "CostAccountingMethod": method, "AvgStdPrice": cost,
            "QuantityOnStock": sum(w["InStock"] for w in info),
            "QuantityOrderedFromVendors": sum(w["Ordered"] for w in info),
            "QuantityOrderedByCustomers": sum(w["Committed"] for w in info),
            "ItemPrices": [], "ItemWarehouseInfoCollection": info, **user,
        })
    return rows


def build_batches(items: list[dict]) -> tuple[list[dict], list[dict]]:
    """BatchNumberDetails rows and batch quantities per warehouse (OBTQ-like)."""
    names = {i["ItemCode"]: i["ItemName"] for i in items}
    details, quantities = [], []
    for (entry, code, batch, status, admitted, made, expires, attr1, user,
         per_wh) in BATCHES:
        details.append({
            "DocEntry": entry, "ItemCode": code, "ItemDescription": names[code],
            "Status": status, "Batch": batch, "BatchAttribute1": attr1,
            "BatchAttribute2": None, "AdmissionDate": sl_date(admitted),
            "ManufacturingDate": sl_date(made) if made else None,
            "ExpirationDate": sl_date(expires) if expires else None,
            "Details": None, "SystemNumber": entry, **user})
        for wh, (qty, committed) in per_wh.items():
            quantities.append({"ItemCode": code, "WhsCode": wh, "MdAbsEntry": entry,
                               "Quantity": qty, "CommitQty": committed})
    return details, quantities


def build_batch_moves() -> list[dict]:
    """One row per movement line and batch (a line without batches gives one
    row with no batch)."""
    batches = {b[0]: b[2] for b in BATCHES}
    rows = []
    for (log, trans, day, code, wh, ttype, doc, wo, price, value, memo, parts) in BATCH_MOVES:
        line_qty = sum(q for _, q, _ in parts)
        base = {"LogEntry": log, "TransNum": trans, "DocDate": sl_date(day), "ItemCode": code,
                "WhsCode": wh, "TransType": ttype, "DocNum": doc, "ProductionOrder": wo,
                "InQty": max(line_qty, 0), "OutQty": max(-line_qty, 0), "CalcPrice": price,
                "TransValue": value, "JrnlMemo": memo}
        if not parts:
            rows.append({**base, "BatchEntry": None, "Batch": None, "BatchQty": None})
        for entry, qty, _cost in parts:
            rows.append({**base, "BatchEntry": entry, "Batch": batches[entry], "BatchQty": qty})
    return rows


def build_items() -> list[dict]:
    rows = []
    for code, name, sales, price, stock in ITEMS:
        rng = random.Random(f"{SEED}-{code}")
        info = []
        for wh in WAREHOUSES:
            in_stock = stock.get(wh, 0)
            committed = int(in_stock * rng.uniform(0.1, 0.5)) if in_stock and sales else 0
            ordered = rng.choice((0, 0, 5000, 12000)) if sales and wh in stock else 0
            info.append({"ItemCode": code, "WarehouseCode": wh, "InStock": in_stock,
                         "Committed": committed, "Ordered": ordered})
        rows.append({
            "ItemCode": code, "ItemName": name, "ItemType": "itItems",
            "InventoryItem": "tYES", "SalesItem": "tYES" if sales else "tNO",
            "PurchaseItem": "tNO" if sales else "tYES", "Frozen": "tNO",
            "QuantityOnStock": sum(w["InStock"] for w in info),
            "QuantityOrderedFromVendors": sum(w["Ordered"] for w in info),
            "QuantityOrderedByCustomers": sum(w["Committed"] for w in info),
            "ItemPrices": [{"PriceList": 1, "Price": price, "Currency": "USD"},
                           {"PriceList": 2, "Price": round(price * 1.1, 4), "Currency": "USD"}],
            "ItemWarehouseInfoCollection": info,
        })
    return rows


def build_business_partners() -> list[dict]:
    rows = []
    for i, (code, name, kind, nrc, nit) in enumerate(BUSINESS_PARTNERS):
        rng = random.Random(f"{SEED}-{code}")
        rows.append({
            "CardCode": code, "CardName": name, "CardType": kind, "Currency": "USD",
            "CurrentAccountBalance": round(rng.uniform(0, 25000), 2),
            "OpenOrdersBalance": 0.0, "OpenDeliveryNotesBalance": 0.0,
            "Frozen": "tYES" if code == "C-1005" else "tNO",
            "PriceListNum": 1, "FederalTaxID": nit, "AdditionalID": nrc,
            "UnifiedFederalTaxID": None,
            "U_CustomerSegment": ("Cooperative" if "COOP" in name.upper()
                                  else "Vendor" if kind == "cSupplier" else "Company"),
        })
    return rows


def build_orders(items: list[dict], partners: list[dict]) -> list[dict]:
    rng = random.Random(f"{SEED}-orders")
    customers = [p for p in partners if p["CardType"] == "cCustomer"]
    sellable = [i for i in items if i["SalesItem"] == "tYES"]
    orders = []
    for entry in range(1, 21):
        customer = customers[(entry - 1) % len(customers)]
        doc_date = date(2026, 8, 3) + timedelta(days=6 * entry)
        due = doc_date + timedelta(days=rng.choice((21, 35, 49, 70, 120, 180)))
        is_open = entry not in (2, 6, 9, 13, 17, 19)
        lines = []
        for line_num in range(rng.choice((1, 1, 2, 3))):
            item = sellable[rng.randrange(len(sellable))]
            qty = rng.choice((2000, 5000, 8000, 10000, 15000, 25000))
            price = item["ItemPrices"][0]["Price"]
            discount = rng.choice((0.0, 0.0, 3.0, 5.0))
            total = round(qty * price * (1 - discount / 100), 2)
            delivered = 0 if is_open and rng.random() < 0.7 else (qty if not is_open
                                                                   else qty // 2)
            lines.append({
                "LineNum": line_num, "ItemCode": item["ItemCode"],
                "ItemDescription": item["ItemName"], "Quantity": qty,
                "RemainingOpenQuantity": qty - delivered,
                "ShipDate": sl_date(due), "Price": price, "DiscountPercent": discount,
                "TaxCode": "VAT13", "TaxTotal": round(total * VAT, 2), "LineTotal": total,
                "WarehouseCode": {"SAMPLE-LAB": "LAB", "SAMPLE-GH-": "GH",
                                  "SAMPLE-NUR": "NUR"}.get(item["ItemCode"][:10], "MAIN"),
                "U_PlantingLot": f"LOT-{entry:02d}{line_num}",
            })
        net = round(sum(l["LineTotal"] for l in lines), 2)
        orders.append({
            "DocEntry": entry,
            # DocNum 1005 exists twice (two numbering series), like real data can.
            "DocNum": 1005 if entry == 20 else 1000 + entry,
            "Series": 2 if entry == 20 else 1,
            "CardCode": customer["CardCode"], "CardName": customer["CardName"],
            "DocDate": sl_date(doc_date), "DocDueDate": sl_date(due),
            "DocTotal": round(net * (1 + VAT), 2), "VatSum": round(net * VAT, 2),
            "DocCurrency": "USD",
            "DocumentStatus": "bost_Open" if is_open else "bost_Close",
            "Cancelled": "tNO", "SalesPersonCode": rng.choice((1, 2, 3)),
            "Comments": rng.choice((None, "Deliver in the morning.", "Call before shipping.",
                                    "Split delivery allowed.")),
            "U_DeliveryRoute": rng.choice(("North", "Coast", "West")),
            "DocumentLines": lines,
        })
    return orders


ACTIVITY_KINDS = [("cn_Conversation", 1), ("cn_Meeting", 2), ("cn_Task", 3), ("cn_Note", 4)]
ACTIVITY_NOTES = [
    "Follow-up call about the delivery schedule.",
    "Visit to the farm to review the planting plan.",
    "Sent the updated quotation by e-mail.",
    "Customer asked about acclimatization times.",
    "Confirmed the delivery route for next week.",
    "Reminder: check payment of the last invoice.",
]


def build_activities(orders: list[dict], partners: list[dict]) -> list[dict]:
    rng = random.Random(f"{SEED}-activities")
    customers = [p for p in partners if p["CardType"] == "cCustomer"]
    rows = []
    for code in range(1, 21):
        kind, kind_type = ACTIVITY_KINDS[code % len(ACTIVITY_KINDS)]
        day = date(2026, 9, 1) + timedelta(days=3 * code)
        linked = orders[code - 1] if code % 3 == 0 else None
        closed = code < 14
        employee = rng.choice((1, 2, 3, 4))
        rows.append({
            "ActivityCode": code, "ActivityDate": sl_date(day),
            "ActivityTime": f"{8 + code % 9:02d}:{(code * 7) % 60:02d}:00",
            "StartDate": sl_date(day), "StartTime": f"{8 + code % 9:02d}:00:00",
            "Activity": kind, "ActivityType": kind_type, "Subject": 10 + code % 5,
            "Priority": "pr_Normal" if code % 4 else "pr_High",
            "CardCode": (linked or {}).get("CardCode") or customers[code % len(customers)][
                "CardCode"],
            "HandledBy": 100 + employee, "HandledByEmployee": employee,
            "UserSignature": 100 + (code % 4) + 1,
            "DocType": "17" if linked else "-1", "DocTypeEx": "17" if linked else "-1",
            "DocEntry": str(linked["DocEntry"]) if linked else None,
            "DocNum": str(linked["DocNum"]) if linked else None,
            "Notes": ACTIVITY_NOTES[code % len(ACTIVITY_NOTES)], "Details": None,
            "Status": -3 if closed else -2, "Closed": "tYES" if closed else "tNO",
            "CloseDate": sl_date(day + timedelta(days=2)) if closed else None,
            "U_FollowUpChannel": rng.choice(("Phone", "E-mail", "Visit")),
        })
    return rows


def build_employees() -> list[dict]:
    office = [{
        "EmployeeID": emp_id, "FirstName": first, "MiddleName": middle, "LastName": last,
        "JobTitle": title, "Department": dept, "Position": dept, "Branch": 1,
        "ApplicationUserID": 100 + emp_id,
        "StartDate": sl_date(start) if start else None,
        "Active": "tYES" if active else "tNO",
    } for emp_id, first, middle, last, title, dept, active, start in EMPLOYEES]
    operators = [{
        "EmployeeID": emp_id, "FirstName": first, "MiddleName": middle, "LastName": last,
        "JobTitle": "Production operator", "Department": 4, "Position": 4, "Branch": 1,
        "ApplicationUserID": None, "StartDate": None, "Active": "tYES",
    } for emp_id, first, middle, last in OPERATORS]
    return office + operators


# Activity areas (ActivityTypes) and subjects (ActivitySubjects). Codes 1-4 and
# 10-14 are used by the CRM activities above; the rest by operator tasks.
ACTIVITY_TYPES = [(1, "Sales calls"), (2, "Customer meetings"), (3, "Lab propagation"),
                  (4, "Notes"), (5, "Greenhouse"), (6, "Packing")]
ACTIVITY_SUBJECTS = [
    (10, "Follow-up", 1), (11, "Delivery", 1), (12, "Visit", 2), (13, "Quotation", 2),
    (14, "Payment", 4),
    (20, "Subculture", 3), (21, "Rooting", 3), (22, "Transplant", 5),
    (23, "Night shift transplant", 5), (24, "Tray packing", 6), (25, "Cleaning", 6),
    (26, "Quality follow-up", 3), (27, "Vacation leave", 5),
]
FOLLOW_UP_SUBJECT, ABSENCE_SUBJECT = 26, 27
SUBJECTS_BY_AREA = {3: (20, 21), 5: (22, 23), 6: (24, 25)}
# Operators: invented names; two last names start with a payroll-style number.
OPERATORS = [
    (11, "Carmen", "Elisa", "Aguilar"), (12, "Rosa", None, "07 Morales"),
    (13, "Julio", "Cesar", "Benitez"), (14, "Marta", None, "15 Castillo"),
    (15, "Ernesto", None, "Pineda"), (16, "Julia", "Ines", "Pineda"),
]
# Display unit only: the Service Layer keeps Duration in seconds whatever the unit.
DURATION_UNITS = ["du_Minuts", "du_Hours", "du_Seconds", "du_Minuts", "du_Hours"]


# SAP users (Users: InternalKey, UserName); invented. 101-104 match HandledBy of
# the CRM activities (100 + employee); 105 signs operator tasks.
SAP_USERS = [(101, "SALES01", "Sales desk one"), (102, "SALES02", "Sales desk two"),
             (103, "SALES03", "Sales desk three"), (104, "SALES04", "Sales desk four"),
             (105, "PROD01", "Production clerk")]


def build_users() -> list[dict]:
    return [{"InternalKey": key, "UserCode": code, "UserName": name}
            for key, code, name in SAP_USERS]


def build_activity_types() -> list[dict]:
    return [{"Code": code, "Name": name} for code, name in ACTIVITY_TYPES]


def build_activity_subjects() -> list[dict]:
    return [{"Code": code, "Description": text, "ActivityType": area, "IsActive": "tYES"}
            for code, text, area in ACTIVITY_SUBJECTS]


def build_operator_tasks(first_code: int, production: list[dict],
                         orders: list[dict]) -> list[dict]:
    """Operator tasks (cn_Task) with duration, area, subject and start / end
    quantities; most are linked to a production order (DocType 202), some to
    a sales order (17) or to nothing, a few have no duration, and a few
    meetings are linked to production orders (not tasks: never counted).

    Duration is in seconds (as in the Service Layer). Some tasks were entered
    the day after they started (ActivityDate = StartDate + 1), one end time
    disagrees with the duration, some are quality follow-ups with losses that
    point to the original activity (PreviousActivity), and some are absences."""
    rng = random.Random(f"{SEED}-operator-tasks")
    rows = []
    for n in range(40):
        code = first_code + n
        day = date(2026, 10, 1) + timedelta(days=n % 30)
        area = (3, 5, 6)[n % 3]
        subject = SUBJECTS_BY_AREA[area][n % 2]
        if area == 3 and n % 10 == 9:
            subject = FOLLOW_UP_SUBJECT
        if area == 5 and n % 8 == 7:
            subject = ABSENCE_SUBJECT
        unit = DURATION_UNITS[n % len(DURATION_UNITS)]
        hours = rng.choice((1.5, 2, 3.25, 4, 6))
        duration = 0 if n % 13 == 6 else int(hours * 3600)
        kind = "cn_Meeting" if n % 11 == 4 else "cn_Task"
        start_hour = 7 + n % 8
        end_minutes = start_hour * 60 + int(hours * 60) + (30 if n == 11 else 0)
        entered = day + timedelta(days=1) if n % 4 == 1 else day
        if n % 5 == 3:
            doc_type, doc = "17", orders[n % len(orders)]
            entry, number = str(doc["DocEntry"]), str(doc["DocNum"])
        elif n % 7 == 5:
            doc_type, entry, number = "-1", None, None
        else:
            order = production[n % len(production)]
            doc_type = "202"
            entry, number = str(order["AbsoluteEntry"]), str(order["DocumentNumber"])
        start_qty = rng.choice((500, 800, 1200, 2000))
        follow_up = subject == FOLLOW_UP_SUBJECT
        rows.append({
            "ActivityCode": code, "ActivityDate": sl_date(entered),
            "ActivityTime": f"{16 + n % 3:02d}:{(n * 7) % 60:02d}:00",
            "StartDate": sl_date(day), "StartTime": f"{start_hour:02d}:00:00",
            "EndDueDate": sl_date(day + timedelta(days=end_minutes // 1440)),
            "EndTime": f"{(end_minutes // 60) % 24:02d}:{end_minutes % 60:02d}:00",
            "Activity": kind, "ActivityType": area, "Subject": subject,
            "Priority": "pr_Normal", "CardCode": None,
            "HandledBy": None, "HandledByEmployee": OPERATORS[n % len(OPERATORS)][0],
            "UserSignature": 105 if n % 2 else 101,
            "DocType": doc_type, "DocTypeEx": doc_type, "DocEntry": entry, "DocNum": number,
            "Duration": duration, "DurationType": unit,
            "PreviousActivity": code - 3 if follow_up else None,
            "Notes": "Operator task (sample).", "Details": None,
            "Status": -3, "Closed": "tYES", "CloseDate": sl_date(day),
            "U_QtyStart": start_qty, "U_QtyEnd": start_qty - rng.choice((0, 10, 25, 40)),
            "U_LossContaminated": rng.choice((3, 8, 12)) if follow_up else 0,
            "U_LossWilted": rng.choice((0, 2, 5)) if follow_up else 0,
            "U_LossStunted": 1 if follow_up else 0,
            "U_TrayRating": (n % 5) + 1 if n % 3 == 0 else None,
            "U_WorkStatus": ("A", "B", "C")[n % 3] if n % 2 == 0 else "",
            "U_BenchNote": "Bench B" if n % 6 == 0 else None,
        })
    return rows


PRODUCTION_STATUSES = ("boposPlanned", "boposReleased", "boposReleased", "boposClosed",
                       "boposCancelled", "boposPlanned")
PRODUCED_ITEMS = (("SAMPLE-LAB-01", "LAB"), ("SAMPLE-GH-01", "GH"), ("SAMPLE-NUR-01", "NUR"),
                  ("SAMPLE-LAB-02", "LAB"))


def build_production_orders(items: list[dict]) -> list[dict]:
    rng = random.Random(f"{SEED}-production")
    names = {i["ItemCode"]: i["ItemName"] for i in items}
    rows = []
    for n in range(1, 19):
        item, warehouse = PRODUCED_ITEMS[n % len(PRODUCED_ITEMS)]
        status = PRODUCTION_STATUSES[n % len(PRODUCTION_STATUSES)]
        posted = date(2026, 9, 7) + timedelta(days=4 * n)
        start = posted + timedelta(days=2)
        due = start + timedelta(days=rng.choice((14, 21, 28)))
        planned = rng.choice((2000, 5000, 8000, 12000))
        done = {"boposClosed": planned, "boposReleased": planned // rng.choice((2, 3, 4))}.get(
            status, 0)
        lines = [
            {"DocumentAbsoluteEntry": 500 + n, "LineNumber": 0, "ItemNo": "SAMPLE-SUP-01",
             "ItemName": names["SAMPLE-SUP-01"], "ItemType": "pit_Item",
             "BaseQuantity": 0.002, "PlannedQuantity": round(planned * 0.002, 3),
             "IssuedQuantity": round(done * 0.002, 3), "ProductionOrderIssueType": "im_Manual",
             "Warehouse": "MAIN", "StartDate": sl_date(start), "EndDate": sl_date(due)},
            {"DocumentAbsoluteEntry": 500 + n, "LineNumber": 1, "ItemNo": "SAMPLE-SUP-02",
             "ItemName": names["SAMPLE-SUP-02"], "ItemType": "pit_Item",
             "BaseQuantity": round(1 / 128, 6), "PlannedQuantity": -(-planned // 128),
             "IssuedQuantity": -(-done // 128), "ProductionOrderIssueType": "im_Backflush",
             "Warehouse": "MAIN", "StartDate": sl_date(start), "EndDate": sl_date(due)},
        ]
        rows.append({
            "AbsoluteEntry": 500 + n, "DocumentNumber": 7000 + n, "Series": 25,
            "ItemNo": item, "ProductDescription": names[item],
            "ProductionOrderStatus": status, "ProductionOrderType": "bopotStandard",
            "PlannedQuantity": planned, "CompletedQuantity": done, "RejectedQuantity": 0,
            "PostingDate": sl_date(posted), "StartDate": sl_date(start), "DueDate": sl_date(due),
            "ClosingDate": sl_date(due) if status == "boposClosed" else None,
            "Warehouse": warehouse, "InventoryUOM": "Unit", "Priority": 100,
            "Remarks": rng.choice(("Weekly lot", "Customer contract lot", None)),
            "U_LotReference": f"LOT-{2026}-{n:03d}",
            "ProductionOrderLines": lines,
        })
    return rows


# --------------------------------------------------------------------------- #
# Bonus block (operator_bonus_report, operator_quality_report,
# responsible_team_report with sample_data/bonus_rules.example.toml)
# --------------------------------------------------------------------------- #
# A separate block with its own operators, production orders, lots and dates
# (main activities in May 2026, the period to report is June 2026), so the
# other tools keep returning the same results. Every value is invented; the
# scale is the one in bonus_rules.example.toml.
BONUS_PERIOD = ("2026-06-01", "2026-06-30")
BONUS_SUBJECTS = [   # code, description, activity area
    (901, "Seedling transplant", 5), (902, "Tray sowing", 3), (903, "Bench cleaning", 6),
    (950, "Quality check", 3), (951, "Quality recheck", 3), (952, "Quality recount", 3),
]
BONUS_OPERATORS = [  # employee id, first name, last name, employee code, level
    (21, "Nadia", "Fuentes", "401", "LV-A"), (22, "Tomas", "Orellana", "402", "LV-A"),
    (23, "Irene", "Campos", "411", "LV-B"), (24, "Hugo", "Serrano", "412", "LV-B"),
    (25, "Andrea", "Lemus", "421", None), (26, "Oscar", "Villeda", "422", None),
]
BONUS_LEADS = [("421", "Andrea Lemus"), ("422", "Oscar Villeda")]
BONUS_ORDERS = [     # absolute entry, number, item, lot
    (541, 7041, "SAMPLE-GH-01", "B-0601"), (542, 7042, "SAMPLE-NUR-01", "B-0602"),
    (543, 7043, "SAMPLE-GH-01", "B-0603"), (544, 7044, "SAMPLE-NUR-01", "B-0604"),
]
BONUS_USER_TABLES = {
    # target plants per hour of each subject (U_Counts = 1: counts for productivity)
    "U_TARGETS": [{"Code": "901", "Name": "901", "U_Counts": 1, "U_Target": 40},
                  {"Code": "902", "Name": "902", "U_Counts": 1, "U_Target": 25},
                  {"Code": "903", "Name": "903", "U_Counts": 1, "U_Target": 5},
                  {"Code": "952", "Name": "952", "U_Counts": 1, "U_Target": 0}],
    # weeks from the main activity to the quality check, per product and month
    "U_WEEKS": [
        {"Code": "1", "Name": "1", "U_Product": "SAMPLE-GH-01", "U_Month": 6, "U_WeeksN": 3,
         "U_WeeksMax": 5, "U_WeeksMin": 2},
        {"Code": "2", "Name": "2", "U_Product": "SAMPLE-NUR-01", "U_Month": 6, "U_WeeksN": 3,
         "U_WeeksMax": 5, "U_WeeksMin": 2},
        {"Code": "3", "Name": "3", "U_Product": "SAMPLE-GH-01", "U_Month": 5, "U_WeeksN": 2,
         "U_WeeksMax": 4, "U_WeeksMin": 1},
        {"Code": "4", "Name": "4", "U_Product": "SAMPLE-NUR-01", "U_Month": 5, "U_WeeksN": 2,
         "U_WeeksMax": 4, "U_WeeksMin": 1}],
    "STAGES": [{"Code": "P", "Name": "Rooting bench"}, {"Code": "A", "Name": "Hardening"},
               {"Code": "D", "Name": "Dispatch"}],
    "U_LEADS": [{"Code": code, "Name": name} for code, name in BONUS_LEADS],
}
# code offset, subject, start date, employee id, hours, final quantity,
# production order number, team lead, state, main activity (offset), losses A, B
BONUS_ACTIVITIES = [
    # main activities (May): their quality checks come in June
    (0, 901, date(2026, 5, 18), 21, 4, 400, 7041, "421", None, None, None, None),
    (1, 901, date(2026, 5, 19), 22, 4, 250, 7042, "422", None, None, None, None),
    (2, 901, date(2026, 5, 20), 23, 4, 300, 7043, "421", None, None, None, None),
    (3, 902, date(2026, 5, 21), 24, 4, 200, 7044, "422", None, None, None, None),
    # productivity in June
    (4, 901, date(2026, 6, 2), 21, 4, 192, 7041, "421", None, None, None, None),
    (5, 902, date(2026, 6, 3), 21, 3, 76, 7041, "421", None, None, None, None),
    (6, 901, date(2026, 6, 4), 21, 3, 30, 7041, "421", 9, None, None, None),   # state 9: out
    (7, 901, date(2026, 6, 2), 22, 5, 190, 7042, "422", None, None, None, None),
    (8, 902, date(2026, 6, 5), 22, 2, 52, 7042, "422", None, None, None, None),
    (9, 901, date(2026, 6, 3), 23, 3, 132, 7043, "421", None, None, None, None),
    (10, 903, date(2026, 6, 5), 23, 2, None, None, None, None, None, None, None),  # excluded
    (11, 902, date(2026, 6, 4), 24, 4, 96, 7044, "422", None, None, None, None),
    # quality checks (follow-ups) with their losses, done by the team leads
    (12, 950, date(2026, 6, 8), 25, 0.5, None, 7041, None, None, 0, 8, 4),
    (13, 951, date(2026, 6, 15), 26, 0.5, None, 7042, None, None, 1, 20, 6),
    (14, 952, date(2026, 6, 22), 26, 0.5, None, 7042, None, None, 1, 6, None),
    (15, 950, date(2026, 6, 9), 25, 0.5, None, 7043, None, None, 2, None, 6),
    (16, 950, date(2026, 6, 10), 26, 0.5, None, 7044, None, None, 3, 4, None),
]
# The operator-task user fields, so the newest activity still lists them.
OPERATOR_TASK_FIELDS = ("U_QtyStart", "U_QtyEnd", "U_LossContaminated", "U_LossWilted",
                        "U_LossStunted", "U_TrayRating", "U_WorkStatus", "U_BenchNote")


def build_bonus_employees() -> list[dict]:
    return [{
        "EmployeeID": emp_id, "FirstName": first, "MiddleName": None, "LastName": last,
        "JobTitle": "Team lead" if level is None else "Production operator",
        "Department": 4, "Position": 4, "Branch": 1, "ApplicationUserID": None,
        "StartDate": None, "Active": "tYES", "EmployeeCode": code, "U_Level": level,
    } for emp_id, first, last, code, level in BONUS_OPERATORS]


def build_bonus_production_orders(items: list[dict]) -> list[dict]:
    names = {i["ItemCode"]: i["ItemName"] for i in items}
    warehouses = dict(PRODUCED_ITEMS)
    rows = []
    for n, (entry, number, item, lot) in enumerate(BONUS_ORDERS):
        posted = date(2026, 5, 11) + timedelta(days=n)
        start, due = posted + timedelta(days=2), posted + timedelta(days=30)
        planned = (1500, 1200, 1000, 800)[n]
        rows.append({
            "AbsoluteEntry": entry, "DocumentNumber": number, "Series": 25,
            "ItemNo": item, "ProductDescription": names[item],
            "ProductionOrderStatus": "boposClosed", "ProductionOrderType": "bopotStandard",
            "PlannedQuantity": planned, "CompletedQuantity": planned, "RejectedQuantity": 0,
            "PostingDate": sl_date(posted), "StartDate": sl_date(start), "DueDate": sl_date(due),
            "ClosingDate": sl_date(due), "Warehouse": warehouses[item], "InventoryUOM": "Unit",
            "Priority": 100, "Remarks": "Bonus sample lot",
            "U_LotReference": f"LOT-2026-{number - 7000:03d}", "U_Lot": lot,
            "ProductionOrderLines": [],
        })
    return rows


def build_bonus_activities(first_code: int, production: list[dict]) -> list[dict]:
    entries = {o["DocumentNumber"]: o["AbsoluteEntry"] for o in production}
    areas = {code: area for code, _, area in BONUS_SUBJECTS}
    rows = []
    for (offset, subject, day, emp, hours, final, doc, lead, state, main, loss_a,
         loss_b) in BONUS_ACTIVITIES:
        start_minutes = (7 + offset % 6) * 60
        end_minutes = start_minutes + int(hours * 60)
        rows.append({
            "ActivityCode": first_code + offset, "ActivityDate": sl_date(day),
            "ActivityTime": f"{(end_minutes // 60) % 24:02d}:{end_minutes % 60:02d}:00",
            "StartDate": sl_date(day), "StartTime": f"{start_minutes // 60:02d}:00:00",
            "EndDueDate": sl_date(day),
            "EndTime": f"{end_minutes // 60:02d}:{end_minutes % 60:02d}:00",
            "Activity": "cn_Task", "ActivityType": areas[subject], "Subject": subject,
            "Priority": "pr_Normal", "CardCode": None, "HandledBy": None,
            "HandledByEmployee": emp, "UserSignature": 105,
            "DocType": "202" if doc else "-1", "DocTypeEx": "202" if doc else "-1",
            "DocEntry": str(entries[doc]) if doc else None,
            "DocNum": str(doc) if doc else None,
            "Duration": int(hours * 3600), "DurationType": "du_Hours",
            "PreviousActivity": first_code + main if main is not None else None,
            "Notes": "Bonus sample task.", "Details": None,
            "Status": -3, "Closed": "tYES", "CloseDate": sl_date(day),
            **{f: None for f in OPERATOR_TASK_FIELDS},
            "U_Final": final, "U_State": state, "U_Lead": lead,
            "U_LossA": loss_a, "U_LossB": loss_b,
        })
    return rows


# Invented users for organization mode in simulated mode. Demo credentials only.
SIM_USERS = [
    {"UserName": "ana.demo", "Password": "Demo-Ana-2026"},
    {"UserName": "luis.demo", "Password": "Demo-Luis-2026"},
]


# --------------------------------------------------------------------------- #
# Availability snapshot (generic headers; same generator as simulated mode)
# --------------------------------------------------------------------------- #
# Simulated mode does not read this file: it generates the same kind of rows
# relative to the current date on every load (src/simulator/snapshot.py). The
# file is written with the same generator as a reference of the CSV format,
# and works with provider = "csv". It is anchored to a fixed date so that the
# script stays deterministic.
SNAPSHOT_ANCHOR = date(2027, 1, 4)     # plays the role of "today" for the file


def build_snapshot(path: Path) -> None:
    from src.simulator.snapshot import (HEADERS, WEEKS_AFTER, WEEKS_BEFORE, generate_rows,
                                        window_start)
    rows = generate_rows(window_start(SNAPSHOT_ANCHOR), WEEKS_BEFORE + 1 + WEEKS_AFTER,
                         current_index=WEEKS_BEFORE)
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=HEADERS)
        writer.writeheader()
        writer.writerows(rows)


# --------------------------------------------------------------------------- #
# Price list workbook (same sheets and columns as the real one)
# --------------------------------------------------------------------------- #
PUBLICATIONS = [
    (datetime(2026, 1, 1), {"nursery": 0.63, "greenhouse": 0.41, "lab": 0.29}),
    (datetime(2026, 7, 1), {"nursery": 0.66, "greenhouse": 0.44, "lab": 0.31}),
    (datetime(2027, 1, 1), {"nursery": 0.71, "greenhouse": 0.47, "lab": 0.34}),
]
PRODUCT_NAMES = {"nursery": "Nursery plant", "greenhouse": "Greenhouse seedling",
                 "lab": "Lab plantlet"}
DISCOUNT_BANDS = [
    ("eventual", 1, 15000, 0.03), ("eventual", 15001, 45000, 0.05),
    ("eventual", 45001, 90000, 0.07),
    ("1_year", 1, 80000, 0.08), ("1_year", 80001, 250000, 0.10),
    ("1_year", 250001, 600000, 0.12), ("1_year", 600001, None, 0.135),
    ("5_years", 1, 80000, 0.14), ("5_years", 80001, 250000, 0.165),
    ("5_years", 250001, None, 0.19),
]
RULES = [
    ("currency", "USD", "All prices in US dollars."),
    ("price_rule", "list_price * (1 - discount_pct)", "Unit price, not rounded."),
    ("list_price_month", "latest valid_from <= quotation date",
     "Months without a new publication keep the last published price."),
    ("volume_basis_eventual", "total plants in the order", "One-off orders."),
    ("volume_basis_contracts", "plants per year", "Applies to 1_year and 5_years."),
    ("eventual_to_annual_threshold", 90000,
     "An eventual order above this quantity is priced with the 1_year bands."),
    ("open_ended_band", "max_qty empty", "Empty max_qty means no upper limit."),
    ("stage_mapping", "lab = Lab plantlet, greenhouse = Greenhouse seedling, "
     "nursery = Nursery plant", "Item codes per stage live in the config file."),
]


def build_price_list(path: Path) -> None:
    wb = openpyxl.Workbook()
    about = wb.active
    about.title = "about"
    for line in ("Price data for the sales assistant (SAMPLE, invented numbers).",
                 "Fictional company: Verdant Labs.",
                 "The assistant reads only the sheets list_prices, discount_bands and rules."):
        about.append((line,))
    prices = wb.create_sheet("list_prices")
    prices.append(("valid_from", "stage", "product_name", "list_price_usd"))
    for valid_from, by_stage in PUBLICATIONS:
        for stage, price in by_stage.items():
            prices.append((valid_from, stage, PRODUCT_NAMES[stage], price))
    bands = wb.create_sheet("discount_bands")
    bands.append(("contract_type", "min_qty", "max_qty", "discount_pct"))
    for band in DISCOUNT_BANDS:
        bands.append(band)
    rules = wb.create_sheet("rules")
    rules.append(("key", "value", "note"))
    for rule in RULES:
        rules.append(rule)
    wb.save(path)


def write_json(name: str, rows: list[dict]) -> None:
    with open(OUT / name, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(rows, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


def main() -> None:
    OUT.mkdir(exist_ok=True)
    items = build_items()
    partners = build_business_partners()
    orders = build_orders(items, partners)
    open_totals: dict[str, float] = {}
    for o in orders:
        if o["DocumentStatus"] == "bost_Open":
            open_totals[o["CardCode"]] = open_totals.get(o["CardCode"], 0) + o["DocTotal"]
    for p in partners:
        p["OpenOrdersBalance"] = round(open_totals.get(p["CardCode"], 0.0), 2)
    # Inventory data is added after the orders, so the orders do not change.
    add_inventory_fields(items)
    items += build_batch_items()
    batches, batch_quantities = build_batches(items)
    write_json("items.json", items)
    write_json("warehouses.json", [{"WarehouseCode": c, "WarehouseName": n}
                                   for c, n in WAREHOUSE_NAMES.items()])
    write_json("item_groups.json", [{"Number": n, "GroupName": g} for n, g in ITEM_GROUPS])
    write_json("batches.json", batches)
    write_json("batch_quantities.json", batch_quantities)
    write_json("batch_moves.json", build_batch_moves())
    write_json("business_partners.json", partners)
    write_json("orders.json", orders)
    production = build_production_orders(items)
    activities = build_activities(orders, partners)
    activities += build_operator_tasks(len(activities) + 1, production, orders)
    # The bonus block is appended last, so the rows above do not change.
    production += build_bonus_production_orders(items)
    activities += build_bonus_activities(len(activities) + 1, production)
    write_json("activities.json", activities)
    write_json("activity_types.json", build_activity_types())
    write_json("activity_subjects.json", build_activity_subjects() + [
        {"Code": code, "Description": text, "ActivityType": area, "IsActive": "tYES"}
        for code, text, area in BONUS_SUBJECTS])
    write_json("users.json", build_users())
    write_json("employees.json", build_employees() + build_bonus_employees())
    write_json("production_orders.json", production)
    write_json("user_tables.json", BONUS_USER_TABLES)
    write_json("sim_users.json", SIM_USERS)
    build_snapshot(OUT / "availability_snapshot.csv")
    build_price_list(OUT / "price_list.xlsx")
    print(f"Sample data written to {OUT}")


if __name__ == "__main__":
    main()
