"""Activities as the SAP screen shows them: names instead of codes.

- Type (ActivityType) -> ActivityTypes.Name; subject (Subject) ->
  ActivitySubjects.Description; both tables read once per Service Layer
  session (the operator_hours cache).
- Business partner -> code and name (BusinessPartners: CardCode, CardName).
- Assigned employee (HandledByEmployee) -> name only (first, middle and last
  name; without a leading number in the last name when [operator_hours]
  strip_last_name_number is on, the same option as operator_hours_report).
- Assigned to user (HandledBy) and assigned by (UserSignature) -> user name
  (Users: InternalKey, UserName).
- Linked document -> document type name (standard SAP B1 object types) and
  its number.

A name that cannot be resolved (no permission, or it does not exist) is
shown as the code followed by "(code)"; the response never fails because of
a name. Type, subject, employee and user codes only appear with
include_codes. Read-only: GET requests only.
"""
from __future__ import annotations

from typing import Any

from src.activity_fields import ActivityFields
from src.operator_hours import (_areas, _cache, _employees, _name_or_code, _subjects,
                                operator_name, unresolved)
from src.service_layer import AccessDeniedError, ServiceLayerClient, odata_literal

LOOKUP_CHUNK = 20

# Standard SAP Business One object types (OCLG.DocType), as the English client names them.
DOCUMENT_TYPES = {
    "2": "Business partner",
    "4": "Item",
    "13": "A/R invoice",
    "14": "A/R credit memo",
    "15": "Delivery",
    "16": "Return",
    "17": "Sales order",
    "18": "A/P invoice",
    "19": "A/P credit memo",
    "20": "Goods receipt PO",
    "21": "Goods return",
    "22": "Purchase order",
    "23": "Sales quotation",
    "24": "Incoming payment",
    "30": "Journal entry",
    "33": "Activity",
    "46": "Outgoing payment",
    "59": "Goods receipt",
    "60": "Goods issue",
    "67": "Inventory transfer",
    "97": "Sales opportunity",
    "191": "Service call",
    "202": "Production order",
    "203": "A/R down payment invoice",
    "204": "A/P down payment invoice",
    "540000006": "Purchase quotation",
    "1250000001": "Inventory transfer request",
    "1470000113": "Purchase request",
    "234000031": "Return request",
    "234000032": "Goods return request",
}
# Raw keys replaced by readable ones (kept under "codes" with include_codes).
CODE_FIELDS = ("ActivityType", "Subject", "HandledByEmployee", "HandledBy", "UserSignature",
               "CardCode", "DocType", "DocTypeEx", "DocEntry", "DocNum")


def _lookup_keys(client: ServiceLayerClient, slot: str, entity_set: str, key: str,
                 name_field: str, keys: set[Any], quoted: bool) -> dict[Any, str | None]:
    """Names for ``keys``, read in small chunks and cached per session (a key
    that does not exist is cached as None). Denied access: every key unknown."""
    cache = _cache(client).setdefault(slot, {})
    if cache.get("__denied__"):
        return cache
    missing = sorted(k for k in keys if k not in cache)
    for i in range(0, len(missing), LOOKUP_CHUNK):
        chunk = missing[i:i + LOOKUP_CHUNK]
        flt = " or ".join(f"{key} eq {odata_literal(k) if quoted else int(k)}" for k in chunk)
        try:
            rows, _ = client.get_collection(entity_set, [key, name_field], filter=flt,
                                            max_rows=len(chunk))
        except AccessDeniedError:
            cache["__denied__"] = True
            return cache
        found = {r.get(key): r.get(name_field) for r in rows}
        for k in chunk:
            cache[k] = found.get(k)
    return cache


def _int_keys(rows: list[dict[str, Any]], field: str) -> set[int]:
    keys = set()
    for r in rows:
        try:
            value = int(r.get(field))
        except (TypeError, ValueError):
            continue
        if value >= 0:
            keys.add(value)
    return keys


def _user(names: dict[Any, str | None], code: Any) -> Any:
    try:
        key = int(code)
    except (TypeError, ValueError):
        return None
    return _name_or_code(names.get(key) if key >= 0 else None, code)


def present_activities(client: ServiceLayerClient, rows: list[dict[str, Any]],
                       fields: ActivityFields, *, include_user_fields: bool = False,
                       include_codes: bool = False,
                       strip_last_name_number: bool = False) -> list[dict[str, Any]]:
    """Activities with names instead of codes (see the module docstring)."""
    areas, subjects = _areas(client), _subjects(client)
    needs_employees = any(r.get("HandledByEmployee") is not None for r in rows)
    employees = _employees(client) if needs_employees else {}
    partners = _lookup_keys(client, "partner_names", "BusinessPartners", "CardCode",
                            "CardName", {r["CardCode"] for r in rows if r.get("CardCode")},
                            quoted=True)
    users = _lookup_keys(client, "user_names", "Users", "InternalKey", "UserName",
                         _int_keys(rows, "HandledBy") | _int_keys(rows, "UserSignature"),
                         quoted=False)
    out = []
    for row in rows:
        shown = fields.present(row, include_user_fields)
        codes = {k: shown.pop(k, None) for k in CODE_FIELDS}
        named: dict[str, Any] = {}
        named["ActivityType"] = _name_or_code(areas.get(codes["ActivityType"]),
                                              codes["ActivityType"])
        named["Subject"] = _name_or_code(subjects.get(codes["Subject"]), codes["Subject"])
        card = codes["CardCode"]
        named["BusinessPartner"] = ({"CardCode": card,
                                     "CardName": partners.get(card) or unresolved(card)}
                                    if card else None)
        emp = codes["HandledByEmployee"]
        named["AssignedEmployee"] = (operator_name(employees[emp], strip_last_name_number)
                                     if emp in employees else _name_or_code(None, emp))
        named["AssignedToUser"] = _user(users, codes["HandledBy"])
        named["AssignedBy"] = _user(users, codes["UserSignature"])
        doc_type = str(codes["DocType"] or codes["DocTypeEx"] or "").strip()
        if doc_type and doc_type != "-1":
            named["LinkedDocument"] = {
                "type": DOCUMENT_TYPES.get(doc_type, unresolved(doc_type)),
                "number": codes["DocNum"] if codes["DocNum"] not in ("", None) else None}
        else:
            named["LinkedDocument"] = None
        result = {"ActivityCode": shown.pop("ActivityCode", None), **named, **shown}
        if include_codes:
            result["codes"] = codes
        out.append(result)
    return out
