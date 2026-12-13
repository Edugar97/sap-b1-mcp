"""Hours per operator from SAP task activities (operator_hours_report).

Rules:
- Only activities whose action is a task (Activity = cn_Task), whose START
  date (the dictionary's activity_date_property, StartDate = OCLG.Recontact;
  not the entry date) is inside the requested range, with hours > 0. Task and
  date apply to EVERY activity, linked to a document or not.
- By default only the dictionary's operation_types count (include_all_types
  to count every type; an explicit area is always used).
- Hours = Duration in hours (seconds, or converted by DurationType when the
  dictionary says storage = "by_type"), times the multiplier of the subject
  (dictionary [subjects.hours_multiplier], then [operator_hours]
  subject_multipliers; by subject name, compared without accents or case; no
  subject name lives in the code). Each subject has a category from the
  dictionary (default "operation"), with totals per category.
- When the dictionary asks for it, durations that disagree with the start and
  end times by more than the tolerance are reported in ``warnings``.
- Area and subject names come from ActivityTypes and ActivitySubjects, cached
  per Service Layer session (per client object).
- Production order data (number, item, description, lot user field) only when
  the linked document is a production order (DocType configured, "202" by
  default). Any other linked document counts as "without production order".
- Operator names come from EmployeesInfo (first, middle and last name only),
  optionally without a leading number in the last name.
- Start and end quantities come from configurable activity user fields.

Read-only: GET requests only, through ServiceLayerClient.get_collection.
"""
from __future__ import annotations

import re
import tomllib
import weakref
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from src.activity_fields import UNIT_HOURS, ActivityFields, fold
from src.service_layer import (AccessDeniedError, ServiceLayerClient, ServiceLayerError,
                               odata_literal)

GROUP_BY = ("operator", "operator_activity", "detail")
TASK = "cn_Task"
ACTIVITY_FIELDS = ["ActivityCode", "Activity", "Duration", "DurationType",
                   "ActivityType", "Subject", "HandledByEmployee", "DocType", "DocTypeEx",
                   "DocEntry", "DocNum"]
MAX_WARNED_CODES = 10
_FIELD = re.compile(r"[A-Za-z0-9_]+")
_LEADING_NUMBER = re.compile(r"^\s*\d+[\s\-_.]*")
PO_CHUNK = 20


class OperatorHoursError(ServiceLayerError):
    """Invalid request or configuration of the report (message is user-facing)."""


@dataclass(frozen=True)
class OperatorHoursSettings:
    max_range_days: int = 31
    detail_max_rows: int = 200
    max_activities: int = 20000
    subject_multipliers: dict[str, float] = field(default_factory=dict)  # folded names
    production_order_doc_type: str = "202"
    lot_field: str = ""                 # user field of the production order
    initial_quantity_field: str = ""    # user field of the activity
    final_quantity_field: str = ""      # user field of the activity
    strip_last_name_number: bool = False
    hours_per_day: float = 24.0



def _field_name(section: dict[str, Any], key: str) -> str:
    value = str(section.get(key) or "").strip()
    if value and not _FIELD.fullmatch(value):
        raise OperatorHoursError(f"[operator_hours] {key}: invalid field name {value!r}")
    return value


def _positive(section: dict[str, Any], key: str, default: float, kind: type = int) -> Any:
    try:
        value = kind(section.get(key, default))
    except (TypeError, ValueError):
        raise OperatorHoursError(f"[operator_hours] {key} must be a number") from None
    if value <= 0:
        raise OperatorHoursError(f"[operator_hours] {key} must be greater than zero")
    return value


def settings_from_dict(section: dict[str, Any]) -> OperatorHoursSettings:
    multipliers = {}
    for name, value in dict(section.get("subject_multipliers") or {}).items():
        try:
            factor = float(value)
        except (TypeError, ValueError):
            raise OperatorHoursError(
                "[operator_hours] subject_multipliers values must be numbers") from None
        if factor <= 0:
            raise OperatorHoursError("[operator_hours] subject_multipliers must be > 0")
        multipliers[fold(name)] = factor
    doc_type = str(section.get("production_order_doc_type", "202")).strip()
    if not doc_type.isdigit():
        raise OperatorHoursError("[operator_hours] production_order_doc_type must be digits")
    return OperatorHoursSettings(
        max_range_days=_positive(section, "max_range_days", 31),
        detail_max_rows=_positive(section, "detail_max_rows", 200),
        max_activities=_positive(section, "max_activities", 20000),
        subject_multipliers=multipliers,
        production_order_doc_type=doc_type,
        lot_field=_field_name(section, "lot_field"),
        initial_quantity_field=_field_name(section, "initial_quantity_field"),
        final_quantity_field=_field_name(section, "final_quantity_field"),
        strip_last_name_number=bool(section.get("strip_last_name_number", False)),
        hours_per_day=_positive(section, "hours_per_day", 24, float),
    )


def load_operator_hours_settings(config_path: str | Path) -> OperatorHoursSettings:
    """[operator_hours] of the config; a missing section means the defaults."""
    with open(config_path, "rb") as fh:
        return settings_from_dict(tomllib.load(fh).get("operator_hours", {}))


def duration_hours(duration: Any, unit: Any, hours_per_day: float = 24.0) -> float | None:
    """Duration in hours, or None when the unit is unknown."""
    try:
        value = float(duration or 0)
    except (TypeError, ValueError):
        return None
    if unit == "du_Days":
        return value * hours_per_day
    factor = UNIT_HOURS.get(str(unit or ""))
    return None if factor is None else value * factor


def operator_name(row: dict[str, Any], strip_number: bool) -> str | None:
    last = str(row.get("LastName") or "")
    if strip_number:
        last = _LEADING_NUMBER.sub("", last)
    parts = [str(row.get(k) or "").strip() for k in ("FirstName", "MiddleName")] + [last.strip()]
    return " ".join(p for p in parts if p) or None


# -- per-session lookups ---------------------------------------------------- #
_CACHES: "weakref.WeakKeyDictionary[ServiceLayerClient, dict[str, Any]]" = (
    weakref.WeakKeyDictionary())


def _cache(client: ServiceLayerClient) -> dict[str, Any]:
    cache = _CACHES.get(client)
    if cache is None:
        cache = {}
        _CACHES[client] = cache
    return cache


def _lookup_table(client: ServiceLayerClient, slot: str, entity_set: str, key: str,
                  fields: list[str], **kwargs: Any) -> dict[int, dict[str, Any]]:
    """A whole lookup table, read once per session. When SAP denies access the
    table is cached empty: names then fall back to codes, nothing fails."""
    cache = _cache(client)
    if slot not in cache:
        try:
            rows, _ = client.get_collection(entity_set, fields, **kwargs)
        except AccessDeniedError:
            rows = []
        cache[slot] = {int(r[key]): r for r in rows if r.get(key) is not None}
    return cache[slot]


def unresolved(code: Any) -> str:
    """Shown instead of a name that cannot be resolved (no permission or unknown)."""
    return f"{code} (code)"


def _name_or_code(name: Any, code: Any) -> Any:
    """The name; the code marked as such when the name is unknown; None when
    there is no code (or SAP's "none" value, -1)."""
    if name:
        return name
    if code is None or str(code).strip() in ("", "-1"):
        return None
    return unresolved(code)


CODE_KEYS = ("operator_code", "area_code", "subject_code")


def without_codes(result: dict[str, Any]) -> dict[str, Any]:
    """The report without type, subject and employee codes (shown only on request)."""
    for key in ("rows", "groups"):
        for entry in result.get(key) or []:
            for code_key in CODE_KEYS:
                entry.pop(code_key, None)
    if isinstance(result.get("operator"), dict):
        result["operator"] = result["operator"]["name"]
    if isinstance(result.get("area"), dict):
        result["area"] = result["area"]["name"]
    if isinstance(result.get("activity_types"), list):
        result["activity_types"] = [t["name"] for t in result["activity_types"]]
    return result


def _areas(client: ServiceLayerClient) -> dict[int, str]:
    rows = _lookup_table(client, "areas", "ActivityTypes", "Code", ["Code", "Name"])
    return {code: r.get("Name") for code, r in rows.items()}


def _subjects(client: ServiceLayerClient) -> dict[int, str]:
    rows = _lookup_table(client, "subjects", "ActivitySubjects", "Code", ["Code", "Description"])
    return {code: r.get("Description") for code, r in rows.items()}


def activity_user_fields(client: ServiceLayerClient) -> frozenset[str]:
    """U_ fields of Activities in this company database (read from one row,
    cached per session), so dictionary fields the database lacks are skipped
    instead of breaking $select."""
    cache = _cache(client)
    if "activity_user_fields" not in cache:
        rows = client.list_recent_activities(top=1, include_user_fields=True)
        cache["activity_user_fields"] = frozenset(
            k for k in (rows[0] if rows else {}) if k.startswith("U_"))
    return cache["activity_user_fields"]


def _employees(client: ServiceLayerClient) -> dict[int, dict[str, Any]]:
    return _lookup_table(client, "employees", "EmployeesInfo", "EmployeeID",
                         ["EmployeeID", "FirstName", "MiddleName", "LastName"],
                         orderby="EmployeeID", max_rows=50000)


# -- request validation ------------------------------------------------------ #
def _parse_date(value: Any, name: str) -> date:
    try:
        text = str(value).strip()
        if len(text) != 10:
            raise ValueError
        return date.fromisoformat(text)
    except ValueError:
        raise OperatorHoursError(f"Invalid {name} {value!r}: expected YYYY-MM-DD") from None


def _resolve_area(client: ServiceLayerClient, area: str | int | None) -> tuple[int, str] | None:
    if area is None or str(area).strip() == "":
        return None
    areas = _areas(client)
    text = str(area).strip()
    if text.isdigit():
        code = int(text)
        if not areas:            # names not readable: the code is still usable
            return code, unresolved(code)
        if code not in areas:
            raise OperatorHoursError(f"Unknown area {text}")
        return code, areas[code]
    wanted = fold(text)
    exact = [c for c, n in areas.items() if fold(n) == wanted]
    found = exact or [c for c, n in areas.items() if wanted in fold(n)]
    if len(found) != 1:
        names = sorted(areas[c] or str(c) for c in found) if found else sorted(
            n or str(c) for c, n in areas.items())
        what = "matches several areas" if found else "matches no area"
        raise OperatorHoursError(f"Area {text!r} {what}. Areas: {names[:20]}")
    return found[0], areas[found[0]]


def _resolve_operator(client: ServiceLayerClient, operator: str | int | None,
                      strip: bool) -> tuple[int, str | None] | None:
    if operator is None or str(operator).strip() == "":
        return None
    employees = _employees(client)
    text = str(operator).strip()
    if text.isdigit():
        code = int(text)
        if not employees:        # names not readable: the code is still usable
            return code, unresolved(code)
        if code not in employees:
            raise OperatorHoursError(f"Unknown employee code {code}")
        return code, operator_name(employees[code], strip)
    names = {code: operator_name(row, strip) for code, row in employees.items()}
    words = fold(text).split()
    found = [c for c, n in names.items() if n and all(w in fold(n) for w in words)]
    exact = [c for c in found if fold(names[c]) == fold(text)]
    found = exact or found
    if not found:
        raise OperatorHoursError(f"No employee matches {text!r}")
    if len(found) > 1:
        options = [f"{names[c]} ({c})" for c in sorted(found, key=lambda c: names[c] or "")]
        raise OperatorHoursError(f"{text!r} matches several employees: {options[:10]}. "
                                 "Give the employee code.")
    return found[0], names[found[0]]


# -- report ------------------------------------------------------------------ #
def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


NO_PRODUCTION_ORDER_PERMISSION = ("no permission to see production orders; "
                                  "hours are shown without their data")


def _production_orders(client: ServiceLayerClient, entries: list[int],
                       lot_field: str) -> dict[int, dict[str, Any]] | None:
    """Number, item, description and lot of the linked production orders, or
    None when SAP does not let this user read production orders."""
    fields = ["AbsoluteEntry", "DocumentNumber", "ItemNo", "ProductDescription"]
    if lot_field:
        fields.append(lot_field)
    found: dict[int, dict[str, Any]] = {}
    for i in range(0, len(entries), PO_CHUNK):
        chunk = entries[i:i + PO_CHUNK]
        flt = " or ".join(f"AbsoluteEntry eq {int(e)}" for e in chunk)
        try:
            rows, _ = client.get_collection("ProductionOrders", fields, filter=flt,
                                            max_rows=len(chunk))
        except AccessDeniedError:
            return None
        for r in rows:
            found[int(r["AbsoluteEntry"])] = {
                "doc_num": r.get("DocumentNumber"), "item_code": r.get("ItemNo"),
                "item_description": r.get("ProductDescription"),
                "lot": r.get(lot_field) if lot_field else None}
    return found


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


def check_quantity_fields(settings: OperatorHoursSettings, fields: ActivityFields) -> None:
    """With a dictionary, the start / end quantity fields must be quantities in it."""
    if not fields.fields:
        return
    for key in ("initial_quantity_field", "final_quantity_field"):
        name = getattr(settings, key)
        if name and (name not in fields.fields or fields.fields[name].kind != "quantity"):
            raise OperatorHoursError(f"[operator_hours] {key} = {name!r} is not a quantity "
                                     "field of the activity field dictionary")


def operator_hours_report(client: ServiceLayerClient, settings: OperatorHoursSettings, *,
                          date_from: str, date_to: str, operator: str | int | None = None,
                          area: str | int | None = None,
                          group_by: str = "operator",
                          include_all_types: bool = False,
                          fields: ActivityFields | None = None) -> dict[str, Any]:
    fields = fields or ActivityFields(storage="by_type")
    check_quantity_fields(settings, fields)
    if group_by not in GROUP_BY:
        raise OperatorHoursError(f"Invalid group_by {group_by!r}: expected one of "
                                 f"{list(GROUP_BY)}")
    start, end = _parse_date(date_from, "date_from"), _parse_date(date_to, "date_to")
    if end < start:
        raise OperatorHoursError("date_to is before date_from")
    days = (end - start).days + 1
    if days > settings.max_range_days:
        raise OperatorHoursError(f"The range has {days} days; the maximum is "
                                 f"{settings.max_range_days}. Split it into shorter ranges.")
    area_ref = _resolve_area(client, area)
    operator_ref = _resolve_operator(client, operator, settings.strip_last_name_number)

    warnings: list[str] = []
    qty_fields = [f for f in (settings.initial_quantity_field, settings.final_quantity_field) if f]
    if qty_fields and fields.fields:
        existing = activity_user_fields(client)
        missing = [f for f in qty_fields if f not in existing]
        if missing:
            warnings.append(f"Quantity fields not in this company database (ignored): {missing}")
        qty_fields = [f for f in qty_fields if f in existing]
    initial_field = settings.initial_quantity_field if (
        settings.initial_quantity_field in qty_fields) else ""
    final_field = settings.final_quantity_field if (
        settings.final_quantity_field in qty_fields) else ""

    # The activity date is the START date (OCLG.Recontact), not the entry date.
    day_prop = fields.activity_date_property
    types = None if (include_all_types or area_ref or not fields.operation_types) else sorted(
        fields.operation_types)
    filters = [f"Activity eq {odata_literal(TASK)}",
               f"{day_prop} ge {odata_literal(start.isoformat())}",
               f"{day_prop} le {odata_literal(end.isoformat())}",
               "Duration gt 0"]
    if operator_ref:
        filters.append(f"HandledByEmployee eq {operator_ref[0]}")
    if area_ref:
        filters.append(f"ActivityType eq {area_ref[0]}")
    if types:
        filters.append("(" + " or ".join(f"ActivityType eq {t}" for t in types) + ")")
    select = list(dict.fromkeys(
        ACTIVITY_FIELDS + [day_prop, fields.entry_date_property]
        + ([fields.start_time_property, fields.end_time_property, fields.end_date_property]
           if fields.check_against_times else []) + qty_fields))
    rows, more = client.get_collection(
        "Activities", select, filter=" and ".join(filters),
        orderby=f"{day_prop} asc,ActivityCode asc", max_rows=settings.max_activities)
    if more:
        raise OperatorHoursError(f"More than {settings.max_activities} task activities in "
                                 "the range: use a shorter range or filter by operator or area.")

    areas, subjects = _areas(client), _subjects(client)
    employees = _employees(client)
    po_type = settings.production_order_doc_type
    unknown_units = 0
    inconsistent: list[Any] = []
    items = []
    for r in rows:
        # The task / date conditions apply to every activity, linked or not.
        if r.get("Activity") != TASK:
            continue
        day = str(r.get(day_prop) or "")[:10]
        if not (start.isoformat() <= day <= end.isoformat()):
            continue
        if types and r.get("ActivityType") not in types:
            continue
        if area_ref and r.get("ActivityType") != area_ref[0]:
            continue
        if operator_ref and r.get("HandledByEmployee") != operator_ref[0]:
            continue
        base = fields.hours(r, settings.hours_per_day)
        if base is None:
            unknown_units += 1
            continue
        if base <= 0:
            continue
        subject_name = subjects.get(r.get("Subject")) if r.get("Subject") is not None else None
        multiplier = fields.multiplier(subject_name)
        if multiplier is None:
            multiplier = settings.subject_multipliers.get(fold(subject_name), 1.0)
        warning = fields.duration_warning(r, base)
        if warning:
            inconsistent.append(r.get("ActivityCode"))
        doc_type = str(r.get("DocType") or r.get("DocTypeEx") or "").strip()
        entry = r.get("DocEntry")
        po_entry = int(entry) if doc_type == po_type and str(entry or "").isdigit() else None
        emp = r.get("HandledByEmployee")
        items.append({
            "date": day, "activity_code": r.get("ActivityCode"),
            "operator_code": emp,
            "operator": (operator_name(employees[emp], settings.strip_last_name_number)
                         if emp in employees else _name_or_code(None, emp)),
            "area_code": r.get("ActivityType"),
            "area": _name_or_code(areas.get(r.get("ActivityType")), r.get("ActivityType")),
            "subject_code": r.get("Subject"),
            "subject": _name_or_code(subject_name, r.get("Subject")),
            "category": fields.category(subject_name),
            "duration": r.get("Duration"), "duration_unit": r.get("DurationType"),
            "multiplier": multiplier, "hours": base * multiplier,
            "initial_quantity": _number(r.get(initial_field)) if initial_field else None,
            "final_quantity": _number(r.get(final_field)) if final_field else None,
            "_po_entry": po_entry, "_po_doc_num": r.get("DocNum"),
        })
        if r.get(fields.entry_date_property) and str(
                r.get(fields.entry_date_property))[:10] != day:
            items[-1]["entry_date"] = str(r.get(fields.entry_date_property))[:10]
        if warning:
            items[-1]["duration_warning"] = warning

    entries = sorted({i["_po_entry"] for i in items if i["_po_entry"] is not None})
    po_by_entry = _production_orders(client, entries, settings.lot_field) if entries else {}
    if po_by_entry is None:     # no permission: hours are shown without the order's data
        warnings.append(NO_PRODUCTION_ORDER_PERMISSION)
        po_by_entry = {}
    for i in items:
        entry = i.pop("_po_entry")
        doc_num = i.pop("_po_doc_num")
        if entry is None:
            i["production_order"] = None
        else:
            i["production_order"] = po_by_entry.get(entry) or {
                "doc_num": int(doc_num) if str(doc_num or "").isdigit() else doc_num,
                "item_code": None, "item_description": None, "lot": None}

    def totals(group: list[dict[str, Any]]) -> dict[str, Any]:
        def total(key: str) -> float | None:
            values = [g[key] for g in group if g[key] is not None]
            return _round(sum(values)) if values else None
        by_category: dict[str, dict[str, Any]] = {}
        for g in group:
            slot = by_category.setdefault(g["category"], {"hours": 0.0, "activities": 0})
            slot["hours"] += g["hours"]
            slot["activities"] += 1
        return {"hours": _round(sum(g["hours"] for g in group)),
                "hours_by_category": {k: {"hours": _round(v["hours"]),
                                          "activities": v["activities"]}
                                      for k, v in sorted(by_category.items())},
                "initial_quantity": total("initial_quantity"),
                "final_quantity": total("final_quantity"),
                "activities": len(group),
                "with_production_order": sum(1 for g in group if g["production_order"]),
                "without_production_order": sum(1 for g in group if not g["production_order"])}

    def label(name: str) -> str | None:
        if not name:
            return None
        return fields.fields[name].label if name in fields.fields else name

    result: dict[str, Any] = {
        "date_from": start.isoformat(), "date_to": end.isoformat(),
        "date_basis": f"start date ({day_prop})", "group_by": group_by,
        "operator": ({"code": operator_ref[0], "name": operator_ref[1]}
                     if operator_ref else None),
        "area": {"code": area_ref[0], "name": area_ref[1]} if area_ref else None,
        "activity_types": ("all" if not types else
                           [{"code": t, "name": fields.operation_types[t]} for t in types]),
        "quantity_fields": {"initial": label(initial_field), "final": label(final_field)},
    }
    if group_by == "detail":
        shown = items[:settings.detail_max_rows]
        for i in shown:
            i["hours"] = _round(i["hours"])
        result.update(rows=shown, count=len(shown),
                      has_more=len(items) > settings.detail_max_rows)
    else:
        groups: dict[tuple, list[dict[str, Any]]] = {}
        for i in items:
            key = ((i["operator_code"],) if group_by == "operator"
                   else (i["operator_code"], i["area_code"], i["subject_code"]))
            groups.setdefault(key, []).append(i)
        out = []
        for key, group in groups.items():
            first = group[0]
            entry = {"operator_code": first["operator_code"], "operator": first["operator"]}
            if group_by == "operator_activity":
                entry.update(area=first["area"], subject=first["subject"])
            entry.update(totals(group))
            out.append(entry)
        out.sort(key=lambda g: (fold(g["operator"]), g["operator_code"] or 0,
                                fold(g.get("area")), fold(g.get("subject"))))
        result.update(groups=out, count=len(out))
    result["totals"] = totals(items)
    if unknown_units:
        warnings.append(f"{unknown_units} activities skipped: unknown duration unit")
    if inconsistent:
        codes = ", ".join(str(c) for c in inconsistent[:MAX_WARNED_CODES])
        more_codes = " ..." if len(inconsistent) > MAX_WARNED_CODES else ""
        warnings.append(f"{len(inconsistent)} activities have a duration that differs from "
                        f"their start and end times by more than "
                        f"{fields.tolerance_minutes:g} min (activity codes: {codes}{more_codes}); "
                        "hours use the duration")
    if warnings:
        result["warnings"] = warnings
    return result
