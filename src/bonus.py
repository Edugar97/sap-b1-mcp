"""Productivity, quality, factor and bonus per operator level, and per team
responsible, from SAP task activities (read-only, Service Layer GETs only).

Every company-specific name, code and threshold comes from the bonus rules
(src/bonus_rules.py). The calculation reproduces the company's reference
queries step by step, including their joins (a row is repeated once per
matching row of a joined table), their NULL handling and the points where
they round to two decimals (half up):

Productivity (per level and per responsible team)
  Task activities with a start date in the period, state not excluded,
  subject known and not excluded. An activity counts "with production order"
  when it has a linked document whose number matches a production order
  number (as text or as a number, per rules), and "without" when it has no
  document number; any other activity is left out. Only subjects whose
  efficiency row says it counts (= 1).
  hours = Duration / 3600
  real efficiency = (final / hours) / target * 100 when target > 1, else 100
  per activity name and in total: SUM(hours * real) / SUM(hours), rounded.

Quality (levels)
  Follow-ups (follow-up subjects, linked to a production order) of a main
  activity (task, other subject, state not excluded) whose start date is in
  the window of the follow-up's product (see bonus_rules.Window). The
  operator is the main activity's employee, or else the employee with the
  highest code among those linked to the main activity's user.
  per main activity: (final - SUM(losses of its follow-ups)) / final * 100
  per stage / lot / activity: SUM(quality * final) / SUM(final)
  total: SUM(rounded group quality * group final) / SUM(group final), with
  groups by stage or by activity (rules: validation scope); any group under
  the threshold means no bonus.
  factor = productivity total * quality total / 100

Responsible teams
  Productivity as above for activities with a responsible, done by an
  employee who is not a responsible. Quality per main activity joined with
  its follow-ups of the look-back period, per responsible.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation, localcontext
from typing import Any, Callable, Iterable

from src.activity_fields import ActivityFields, fold
from src.bonus_rules import (CORRECTION_TEXT, CORRECTIONS, BonusRules, BonusRulesError, Level,
                             Step, Window)
from src.operator_hours import _cache, _subjects, activity_user_fields, operator_name
from src.service_layer import (AccessDeniedError, ServiceLayerClient, ServiceLayerError,
                               odata_literal)

TASK = "cn_Task"
CHUNK = 40
MAX_ROWS = 60000
MAX_RANGE_DAYS = 62
GROUP_BY = ("stage", "lot", "activity")
NO_PERMISSION = ("No permission to see bonuses: your SAP user cannot read the employees' "
                 "level (an HR permission in SAP).")
NOT_CONFIGURED = "Bonuses are not configured on this server ([bonus] rules_file)."
_CTX = Context(prec=34)
CENT = Decimal("0.01")
BASE_FIELDS = ["ActivityCode", "Activity", "Subject", "StartDate", "Duration",
               "HandledByEmployee", "HandledBy", "PreviousActivity", "DocType", "DocEntry",
               "DocNum"]


class BonusError(ServiceLayerError):
    """Invalid request or missing permission (message is user-facing)."""


# -- numbers (HANA semantics) ------------------------------------------------- #
def dec(value: Any) -> Decimal | None:
    """A database number as an exact decimal; None for NULL / empty / text."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def round2(value: Decimal | None) -> Decimal | None:
    """ROUND(x, 2) of a decimal: half away from zero."""
    return None if value is None else value.quantize(CENT, rounding=ROUND_HALF_UP)


def round_double(value: float | None) -> Decimal | None:
    """ROUND(x, 2) of a DOUBLE, through its shortest decimal form."""
    if value is None or math.isnan(value) or math.isinf(value):
        return None
    return round2(Decimal(repr(value)))


def to_decimal_2(value: Any) -> Decimal | None:
    """TO_DECIMAL(x, 10, 2)."""
    return round2(dec(value))


def num(value: Decimal | None) -> float | None:
    """A result number for the answer (two decimals)."""
    return None if value is None else float(value)


def ratio(pairs: Iterable[tuple[Decimal | None, Decimal | None]]) -> tuple[
        Decimal | None, Decimal | None]:
    """(SUM(w), SUM(w * v) / NULLIF(SUM(w), 0)) with SQL NULL rules: products
    with a NULL are skipped in the numerator, NULL weights in both sums."""
    with localcontext(_CTX):
        weight: Decimal | None = None
        total: Decimal | None = None
        for w, v in pairs:
            if w is not None:
                weight = w if weight is None else weight + w
                if v is not None:
                    total = w * v if total is None else total + w * v
        if weight is None or weight == 0 or total is None:
            return weight, None
        return weight, total / weight


def to_int_code(value: Any) -> int | None:
    """TO_INT of an employee code; None when empty or not a number."""
    text = str(value).strip() if value is not None else ""
    try:
        return int(text) if text else None
    except ValueError:
        try:
            return int(Decimal(text))
        except (InvalidOperation, ValueError):
            return None


def same_number(value: Any, number: float) -> bool:
    d = dec(value)
    return d is not None and d == Decimal(str(number))


def parse_day(value: Any) -> date | None:
    text = str(value or "").strip()[:10]
    try:
        return date.fromisoformat(text) if len(text) == 10 else None
    except ValueError:
        return None


def _date(value: Any, name: str) -> date:
    try:
        text = str(value).strip()
        if len(text) != 10:
            raise ValueError
        return date.fromisoformat(text)
    except ValueError:
        raise BonusError(f"Invalid {name} {value!r}: expected YYYY-MM-DD") from None


def period(date_from: Any, date_to: Any) -> tuple[date, date]:
    start, end = _date(date_from, "date_from"), _date(date_to, "date_to")
    if end < start:
        raise BonusError("date_to is before date_from")
    days = (end - start).days + 1
    if days > MAX_RANGE_DAYS:
        raise BonusError(f"The period has {days} days; the maximum is {MAX_RANGE_DAYS}.")
    return start, end


def add_days(day: date, weeks: Decimal) -> tuple[date, bool]:
    """ADD_DAYS(day, -(weeks * 7)); the day count is truncated to a whole
    number like an integer argument. Returns (date, had a fraction)."""
    days = -(weeks * 7)
    whole = int(days)
    return day + timedelta(days=whole), whole != days


# -- data -------------------------------------------------------------------- #
@dataclass
class Act:
    code: int
    subject: int | None
    day: date | None
    task: bool
    hours: Decimal | None
    final: Any                      # raw final quantity
    state_excluded: bool
    doc_entry: bool                 # DocEntry not null and not ''
    doc_num: str | None             # raw DocNum, None when null or ''
    doc_type: str
    employee: int | None
    user: int | None
    previous: int | None
    responsible: str | None         # None when null or ''
    losses: dict[str, Decimal]      # TO_DECIMAL(x, 10, 2) per loss field (0 when NULL)

    @property
    def loss_total(self) -> Decimal:
        return sum(self.losses.values(), Decimal(0))


@dataclass
class Employee:
    emp_id: int
    code: str | None
    user: int | None
    level: str | None
    name: str | None


@dataclass
class Data:
    """Lookups shared by the calculations of one request."""
    employees: dict[int, Employee] = field(default_factory=dict)
    by_code: dict[str, list[Employee]] = field(default_factory=dict)
    max_code_by_user: dict[int, str] = field(default_factory=dict)
    subjects: dict[int, str] = field(default_factory=dict)
    efficiency: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    durations: dict[tuple[str, int], list[dict[str, Any]]] = field(default_factory=dict)
    stages: dict[str, str] = field(default_factory=dict)
    responsibles: dict[str, str] = field(default_factory=dict)
    items: dict[str, dict[str, Any]] = field(default_factory=dict)
    orders: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    loss_labels: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def warn(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)


class Loader:
    """Reads what the calculations need, once per request (tables once per
    Service Layer session)."""

    def __init__(self, client: ServiceLayerClient, rules: BonusRules,
                 fields: ActivityFields | None = None, strip_number: bool = False) -> None:
        if not rules.configured:
            raise BonusError(NOT_CONFIGURED)
        self.client = client
        self.rules = rules
        self.fields = fields or ActivityFields()
        self.strip = strip_number
        self.data = Data()
        self.data.loss_labels = {
            f: (self.fields.fields[f].label if f in self.fields.fields else f)
            for f in rules.loss_fields}

    # -- permission and employees ---------------------------------------- #
    def employees(self) -> None:
        """Every employee's code, user, level and name. Refuses (no bonus
        permission) when SAP does not return the level field."""
        r = self.rules
        level, code = r.f("employee_level"), r.f("employee_code")
        select = ["EmployeeID", code, "ApplicationUserID", "FirstName", "MiddleName",
                  "LastName", level]
        try:
            probe = self.client._request("GET", "/EmployeesInfo", params={
                "$select": ",".join(select), "$top": 1}).get("value") or []
            if probe and level not in probe[0]:
                raise BonusError(NO_PERMISSION)
            rows, more = self.client.get_collection("EmployeesInfo", select,
                                                    orderby="EmployeeID", max_rows=MAX_ROWS)
        except AccessDeniedError:
            raise BonusError(NO_PERMISSION) from None
        if more:
            self.data.warn("There are more employees than could be read.")
        d = self.data
        for row in rows:
            emp = Employee(emp_id=int(row["EmployeeID"]),
                           code=None if row.get(code) in (None, "") else str(row.get(code)),
                           user=row.get("ApplicationUserID"),
                           level=row.get(level), name=operator_name(row, self.strip))
            d.employees[emp.emp_id] = emp
            if emp.code is not None:
                d.by_code.setdefault(emp.code, []).append(emp)
        # (userId, MAX(Code)) of the employees linked to each SAP user.
        for emp in d.employees.values():
            if emp.user is None or emp.code is None:
                continue
            best = d.max_code_by_user.get(emp.user)
            if best is None or emp.code > best:
                d.max_code_by_user[emp.user] = emp.code
        shared = sorted(c for c, emps in d.by_code.items() if len(emps) > 1)
        if shared:
            d.warn(f"{len(shared)} employee codes are shared by several employees.")

    # -- tables ------------------------------------------------------------ #
    def _table(self, key: str, fields: list[str]) -> list[dict[str, Any]]:
        entity_set = self.rules.entity_sets[key]
        cache = _cache(self.client)
        slot = f"bonus_table:{entity_set}:{','.join(fields)}"
        if slot not in cache:
            try:
                rows, _ = self.client.get_collection(entity_set, fields, max_rows=MAX_ROWS)
            except AccessDeniedError:
                raise BonusError(f"No permission to read the user table {entity_set}.")
            cache[slot] = rows
        return cache[slot]

    def tables(self) -> None:
        r, d = self.rules, self.data
        d.subjects = _subjects(self.client)
        counts, target = r.f("efficiency_counts"), r.f("efficiency_target")
        for row in self._table("efficiency", ["Code", counts, target]):
            key = to_int_code(row.get("Code"))
            if key is not None:
                d.efficiency.setdefault(key, []).append(row)
        keys = [r.f(k) for k in ("duration_product", "duration_month", "duration_weeks",
                                 "duration_max_weeks", "duration_min_weeks")]
        for row in self._table("duration", ["Code"] + keys):
            month = dec(row.get(r.f("duration_month")))
            if row.get(r.f("duration_product")) is None or month is None:
                continue
            d.durations.setdefault((str(row[r.f("duration_product")]), int(month)), []
                                   ).append(row)
        for row in self._table("stage", ["Code", r.f("stage_name")]):
            d.stages[str(row.get("Code"))] = row.get(r.f("stage_name"))
        for row in self._table("responsibles", ["Code", r.f("responsible_name")]):
            d.responsibles[str(row.get("Code"))] = row.get(r.f("responsible_name"))

    # -- activities ------------------------------------------------------ #
    def _activity_fields(self) -> list[str]:
        r = self.rules
        wanted = [r.f("activity_final_quantity"), r.f("activity_state"),
                  r.f("activity_responsible")] + list(r.loss_fields)
        existing = activity_user_fields(self.client)
        missing = [f for f in wanted if f not in existing]
        if missing and existing:
            self.data.warn(f"Activity fields missing from this database (read as "
                           f"empty): {len(missing)}")
        return BASE_FIELDS + [f for f in dict.fromkeys(wanted) if not existing or f in existing]

    def activities(self, flt: str) -> list[Act]:
        rows, more = self.client.get_collection("Activities", self._activity_fields(),
                                                filter=flt, max_rows=MAX_ROWS)
        if more:
            raise BonusError("Too many activities for one calculation; use a shorter "
                             "period.")
        return [self._act(row) for row in rows]

    def activities_by_code(self, codes: Iterable[int]) -> dict[int, Act]:
        found: dict[int, Act] = {}
        codes = sorted(set(codes))
        for i in range(0, len(codes), CHUNK):
            flt = " or ".join(f"ActivityCode eq {int(c)}" for c in codes[i:i + CHUNK])
            for act in self.activities(flt):
                found[act.code] = act
        return found

    def _act(self, row: dict[str, Any]) -> Act:
        r = self.rules
        state = row.get(r.f("activity_state"))
        duration = dec(row.get("Duration"))
        doc_num = row.get("DocNum")
        doc_entry = row.get("DocEntry")
        resp = row.get(r.f("activity_responsible"))
        losses = {f: to_decimal_2(row.get(f)) or Decimal(0) for f in r.loss_fields}
        return Act(
            code=int(row["ActivityCode"]), subject=row.get("Subject"),
            day=parse_day(row.get("StartDate")), task=row.get("Activity") == TASK,
            hours=None if duration is None else duration / Decimal(3600),
            final=row.get(r.f("activity_final_quantity")),
            state_excluded=any(same_number(state, s) for s in r.excluded_states),
            doc_entry=doc_entry not in (None, ""),
            doc_num=None if doc_num in (None, "") else str(doc_num),
            doc_type=str(row.get("DocType") or ""),
            employee=row.get("HandledByEmployee"), user=row.get("HandledBy"),
            previous=row.get("PreviousActivity"),
            responsible=None if resp in (None, "") else str(resp), losses=losses)

    # -- production orders and items -------------------------------------- #
    def orders(self, acts: Iterable[Act]) -> None:
        numbers = set()
        for act in acts:
            if act.doc_num is not None:
                n = to_int_code(act.doc_num)
                if n is not None and n not in self.data.orders:
                    numbers.add(n)
        lot = self.rules.f("production_order_lot")
        numbers_list = sorted(numbers)
        for i in range(0, len(numbers_list), CHUNK):
            chunk = numbers_list[i:i + CHUNK]
            flt = " or ".join(f"DocumentNumber eq {n}" for n in chunk)
            try:
                rows, _ = self.client.get_collection(
                    "ProductionOrders", ["AbsoluteEntry", "DocumentNumber", "ItemNo", lot],
                    filter=flt, max_rows=MAX_ROWS)
            except AccessDeniedError:
                raise BonusError("No permission to read production orders.") from None
            for n in chunk:
                self.data.orders.setdefault(n, [])
            for row in rows:
                self.data.orders.setdefault(int(row["DocumentNumber"]), []).append(
                    {"item": row.get("ItemNo"), "lot": row.get(lot)})
        self.items({o["item"] for os in self.data.orders.values() for o in os if o["item"]})

    def items(self, codes: Iterable[str]) -> None:
        r = self.rules
        todo = sorted(c for c in set(codes) if c not in self.data.items)
        for i in range(0, len(todo), CHUNK):
            chunk = todo[i:i + CHUNK]
            flt = " or ".join(f"ItemCode eq {odata_literal(c)}" for c in chunk)
            rows, _ = self.client.get_collection(
                "Items", ["ItemCode", "ItemName", r.f("item_stage"), r.f("item_weeks")],
                filter=flt, max_rows=MAX_ROWS)
            for row in rows:
                self.data.items[str(row["ItemCode"])] = row

    def item_weeks_extremes(self) -> list[Decimal]:
        """The largest and smallest item weeks (for the read range only)."""
        weeks = self.rules.f("item_weeks")
        out = []
        for order in ("desc", "asc"):
            try:
                rows, _ = self.client.get_collection("Items", ["ItemCode", weeks],
                                                     filter=f"{weeks} ne null",
                                                     orderby=f"{weeks} {order}", max_rows=1)
            except ServiceLayerError:
                rows = []
            out += [dec(r.get(weeks)) for r in rows if dec(r.get(weeks)) is not None]
        return out


# -- shared row logic -------------------------------------------------------- #
def match_orders(act: Act, data: Data, rules: BonusRules, how: str) -> list[dict[str, Any]]:
    """Production orders an activity's document number joins (one per match)."""
    if not act.doc_entry or act.doc_num is None:
        return []
    if rules.on("require_production_order_doctype") and (
            act.doc_type != rules.production_order_doc_type):
        return []
    n = to_int_code(act.doc_num) if how == "number" else (
        int(act.doc_num) if act.doc_num.isdigit() and str(int(act.doc_num)) == act.doc_num
        else None)
    return data.orders.get(n, []) if n is not None else []


def real_efficiency(final: Any, hours: Decimal | None, target: Any) -> Decimal | None:
    t = dec(target)
    if t is not None and t > 1:
        f = dec(final)
        if f is None or hours is None or hours == 0:
            return None
        with localcontext(_CTX):
            return (f / hours) / t * 100
    return Decimal(100)


@dataclass
class ProdRow:
    act: Act
    activity: str
    hours: Decimal | None
    real: Decimal | None


def productivity_rows(acts: Iterable[Act], data: Data, rules: BonusRules,
                      how: str) -> list[ProdRow]:
    excluded = set(rules.productivity_excluded_subjects)
    if rules.on("exclude_extra_subjects_from_productivity"):
        excluded |= rules.extra_productivity_excluded_subjects
    counts, target = rules.f("efficiency_counts"), rules.f("efficiency_target")
    out = []
    for act in acts:
        if not act.task or act.state_excluded or act.subject is None:
            continue
        if act.subject not in data.subjects or act.subject in excluded:
            continue
        if act.doc_num is None:
            times = 1                                     # without production order
        else:
            times = len(match_orders(act, data, rules, how))
        for _ in range(times):
            for eff in data.efficiency.get(act.subject) or []:
                if not same_number(eff.get(counts), 1):
                    continue
                out.append(ProdRow(act, data.subjects[act.subject], act.hours,
                                   real_efficiency(act.final, act.hours, eff.get(target))))
    return out


def in_window(day: date | None, start: date, end: date, row: dict[str, Any] | None,
              item: dict[str, Any] | None, window: Window, rules: BonusRules,
              data: Data, product: str) -> bool:
    if day is None:
        return False
    r = rules
    maxw = dec(row.get(r.f("duration_max_weeks"))) if row else None
    minw = dec(row.get(r.f("duration_min_weeks"))) if row else None
    if window.use_min_max_weeks and maxw is not None and minw is not None:
        (lo, f1), (hi, f2) = add_days(start, maxw), add_days(end, minw)
    else:
        weeks = dec(row.get(r.f("duration_weeks"))) if row else None
        if weeks is None and item is not None:
            weeks = dec(item.get(r.f("item_weeks")))
        if weeks is None:
            name = (item or {}).get("ItemName") or "product without item record"
            if not window.default_weeks:
                data.warn(f"Product without configured weeks (its activities do not count "
                          f"for quality): {name}")
                return False
            data.warn(f"Product without configured weeks ({window.default_weeks:g} weeks "
                      f"used): {name}")
            weeks = Decimal(str(window.default_weeks))
        (lo, f1), (hi, f2) = add_days(start, weeks), add_days(end, weeks)
    if f1 or f2:
        data.warn("Some configured week values give fractional days; the window drops "
                  "the fraction.")
    return lo <= day <= hi


# -- operator of a main activity (levels) ------------------------------------ #
@dataclass
class Operator:
    code: int | None
    level: str | None
    name: str | None


def level_operators(main: Act, data: Data) -> list[Operator]:
    """One entry per joined row: the main activity's employee when it has a
    code, else the user's employee with the highest code (one entry per
    employee with that code)."""
    oe = data.employees.get(main.employee) if main.employee is not None else None
    ou_code = data.max_code_by_user.get(main.user) if main.user is not None else None
    oue = data.by_code.get(ou_code, []) if ou_code is not None else []
    out = []
    for e in oue or [None]:
        if oe is not None and oe.code is not None:
            out.append(Operator(to_int_code(oe.code), oe.level, oe.name))
        else:
            out.append(Operator(to_int_code(ou_code), e.level if e else None,
                                e.name if e else None))
    return out


# -- levels: productivity ------------------------------------------------------ #
@dataclass
class OperatorResult:
    code: int
    name: str | None
    by_activity: list[dict[str, Any]] = field(default_factory=list)
    hours: Decimal | None = None
    productivity: Decimal | None = None
    quality_groups: list[dict[str, Any]] = field(default_factory=list)
    validation_groups: list[dict[str, Any]] = field(default_factory=list)
    finals: Decimal | None = None
    quality: Decimal | None = None
    invalid: bool = False
    factor: Decimal | None = None
    bonus: Decimal | None = None
    reason: str | None = None


def level_productivity(prod: list[ProdRow], data: Data, level: Level,
                       operator: int | None) -> dict[int, OperatorResult]:
    per_op: dict[int, OperatorResult] = {}
    per_act: dict[tuple[int, str], list[ProdRow]] = {}
    for row in prod:
        emp = data.employees.get(row.act.employee) if row.act.employee is not None else None
        if emp is None or emp.level != level.value:
            continue
        code = to_int_code(emp.code)
        if code is None:
            data.warn("Some employees of the level have no employee code; they are left out.")
            continue
        if operator is not None and code != operator:
            continue
        per_op.setdefault(code, OperatorResult(code, emp.name))
        per_act.setdefault((code, row.activity), []).append(row)
    for (code, activity), rows in sorted(per_act.items()):
        hours, pct = ratio((r.hours, r.real) for r in rows)
        per_op[code].by_activity.append({"activity": activity, "hours": num(round2(hours)),
                                         "productivity": num(round2(pct))})
    for code, res in per_op.items():
        rows = [r for (c, _), rs in per_act.items() if c == code for r in rs]
        res.hours, total = ratio((r.hours, r.real) for r in rows)
        res.productivity = round2(total)
    return per_op


# -- levels: quality ------------------------------------------------------------ #
@dataclass
class MainQuality:
    """One main activity of an operator (K grouped)."""
    code: int
    name: str | None
    activity: str
    main: int
    stage_code: str | None
    stage: str | None
    lot: str | None
    final: Decimal
    quality: Decimal | None
    losses: dict[str, Decimal]
    follow_ups: set[int]
    level: str = ""


def level_quality(follow_ups: Iterable[Act], mains: dict[int, Act], data: Data,
                  rules: BonusRules, level: Level | None, start: date, end: date,
                  operator: int | None) -> list[MainQuality]:
    """Quality per main activity. ``level`` None means every configured level,
    each operator with the rules of his own level."""
    r = rules
    levels = {lvl.value: lvl for lvl in r.levels.values()}
    groups: dict[tuple[Any, ...], dict[str, Any]] = {}
    for f in follow_ups:
        main = mains.get(f.previous) if f.previous is not None else None
        if main is None or not f.doc_entry:
            continue
        if not main.task or main.state_excluded or main.subject is None:
            continue
        if main.subject not in data.subjects:
            continue
        operators = level_operators(main, data)
        for op in operators:
            lvl = level if level is not None else levels.get(op.level)
            if lvl is None or op.level != lvl.value:
                continue
            if f.subject not in lvl.follow_up_subjects or main.subject in lvl.follow_up_subjects:
                continue
            if operator is not None and op.code != operator:
                continue
            for order in match_orders(f, data, r, lvl.production_order_match):
                product = str(order["item"]) if order["item"] is not None else ""
                item = data.items.get(product)
                month = start.month if lvl.window.month == "period_start" else (
                    main.day.month if main.day else 0)
                for row in data.durations.get((product, month)) or [None]:
                    if not in_window(main.day, start, end, row, item, lvl.window, r, data,
                                     product):
                        continue
                    stage_code = (item or {}).get(r.f("item_stage"))
                    stage = data.stages.get(str(stage_code)) if stage_code is not None else None
                    if stage is None:
                        stage = stage_code if stage_code is not None else (
                            lvl.stage_fallback or None)
                    # IFNULL(TO_NVARCHAR(lot), label): an empty lot stays empty.
                    lot = (lvl.no_lot_label or None) if order["lot"] is None else str(
                        order["lot"])
                    final = (dec(main.final) or Decimal(0)).quantize(Decimal("0.000001"),
                                                                     rounding=ROUND_HALF_UP)
                    key = (lvl.key, op.code, op.name, data.subjects[main.subject], main.code)
                    g = groups.setdefault(key, {"finals": [], "losses": [], "stage_code": [],
                                                "stage": [], "lot": [], "follow_ups": set()})
                    g["finals"].append(final)
                    g["losses"].append(f.losses)
                    g["stage_code"].append(stage_code)
                    g["stage"].append(stage)
                    g["lot"].append(lot)
                    g["follow_ups"].add(f.code)
    out = []
    for (lvl_key, code, name, activity, main_code), g in groups.items():
        if code is None:
            continue
        final = max(g["finals"])
        losses: dict[str, Decimal] = {}
        for row in g["losses"]:
            for k, v in row.items():
                losses[k] = losses.get(k, Decimal(0)) + v
        lost = sum(losses.values(), Decimal(0))
        with localcontext(_CTX):
            quality = None if final == 0 else round2((final - lost) / final * 100)
        out.append(MainQuality(code, name, activity, main_code,
                               _max(g["stage_code"]), _max(g["stage"]), _max(g["lot"]),
                               final, quality, losses, g["follow_ups"], lvl_key))
    return out


def _max(values: list[Any]) -> Any:
    present = [v for v in values if v is not None]
    return max(present, key=lambda v: str(v)) if present else None


def group_quality(mains: list[MainQuality], key: Callable[[MainQuality], Any]) -> dict[
        Any, dict[str, Any]]:
    """Per group: finals SUM(final), quality ROUND(SUM(q*f)/SUM(f), 2) and the
    unrounded value, losses by field, follow-ups and main activities."""
    groups: dict[Any, list[MainQuality]] = {}
    for m in mains:
        groups.setdefault(key(m), []).append(m)
    out = {}
    for k, ms in groups.items():
        finals, pct = ratio((m.final, m.quality) for m in ms)
        losses: dict[str, Decimal] = {}
        for m in ms:
            for f, v in m.losses.items():
                losses[f] = losses.get(f, Decimal(0)) + v
        out[k] = {"finals": finals, "quality": round2(pct), "raw": pct, "losses": losses,
                  "follow_ups": len(set().union(*(m.follow_ups for m in ms))),
                  "mains": len(ms)}
    return out


def level_totals(results: dict[int, OperatorResult], mains: list[MainQuality],
                 level: Level, data: Data) -> None:
    by_op: dict[int, list[MainQuality]] = {}
    for m in mains:
        by_op.setdefault(m.code, []).append(m)
    for code, ms in by_op.items():
        res = results.get(code)
        if res is None:
            res = results[code] = OperatorResult(code, ms[0].name)
        scope_key = (lambda m: m.stage_code) if level.scope == "stage" else (
            lambda m: m.activity)
        groups = group_quality(ms, scope_key)
        pairs = []
        for k, g in groups.items():
            value = g["quality"] if level.rounded else g["raw"]
            failed = value is not None and value < Decimal(str(level.threshold))
            res.invalid = res.invalid or failed
            label = (data.stages.get(str(k)) or k or level.stage_fallback or None) if (
                level.scope == "stage") else k
            res.validation_groups.append({"name": label, "finals": num(round2(g["finals"])),
                                          "quality": num(g["quality"]),
                                          "below_minimum": failed})
            pairs.append((g["finals"], g["quality"]))
        res.finals, total = ratio(pairs)
        res.quality = round2(total)
        detail = group_quality(ms, lambda m: (m.stage, m.stage_code))
        lots = group_quality(ms, lambda m: (m.stage, m.stage_code, m.lot)) if (
            level.lot_breakdown) else {}
        for (stage, stage_code), g in sorted(detail.items(), key=lambda kv: str(kv[0][1])):
            entry = {"stage": stage, "finals": num(round2(g["finals"])),
                     "quality": num(g["quality"])}
            if level.lot_breakdown:
                entry["lots"] = [{"lot": k[2], "finals": num(round2(v["finals"])),
                                   "quality": num(v["quality"])}
                                  for k, v in sorted(lots.items(), key=lambda kv: str(kv[0][2]))
                                  if k[:2] == (stage, stage_code)]
            res.quality_groups.append(entry)


def bonus_value(table: Any, factor: Decimal | None) -> Decimal:
    if factor is None:
        return Decimal(str(table.otherwise))
    f = float(factor)
    if table.above is not None and f > table.above:
        extra = max(0.0, min(f - table.above, table.above_cap))
        return round_double(table.above_base + extra) or Decimal(0)
    for step in table.steps:
        if step.met(f):
            return Decimal(str(step.bonus))
    return Decimal(str(table.otherwise))


def finish_level(results: dict[int, OperatorResult], level: Level) -> None:
    for res in results.values():
        if res.productivity is not None and res.quality is not None:
            res.factor = round_double(float(res.productivity) * float(res.quality) / 100)
        if res.productivity is None:
            res.bonus = None
            res.reason = "No productivity in the period: no bonus is calculated."
        elif res.invalid:
            res.bonus = Decimal(0)
            res.reason = level.reason or (
                f"No bonus: quality below {level.threshold:g} in a "
                f"{'stage' if level.scope == 'stage' else 'activity'}.")
        else:
            res.bonus = round2(bonus_value(level.bonus, res.factor))
            if res.factor is None:
                res.reason = "No quality in the period: no factor."
            elif res.bonus == 0:
                res.reason = "The factor is below the bonus minimum."


# -- loading for levels -------------------------------------------------------- #
def task_filter(lo: date, hi: date) -> str:
    return (f"Activity eq {odata_literal(TASK)} and StartDate ge {odata_literal(lo.isoformat())}"
            f" and StartDate le {odata_literal(hi.isoformat())}")


def _subject_filter(subjects: Iterable[int]) -> str:
    return "(" + " or ".join(f"Subject eq {int(s)}" for s in sorted(subjects)) + ")"


def load_level_quality(loader: Loader, levels: list[Level], start: date,
                       end: date) -> tuple[list[Act], dict[int, Act]]:
    """Follow-ups and main activities the level quality may use: main
    activities whose start date can be inside any product's window (read
    range from the largest and smallest weeks configured) and every
    follow-up pointing to them."""
    r, d = loader.rules, loader.data
    weeks: list[Decimal] = []
    for lvl in levels:
        if lvl.window.default_weeks:
            weeks.append(Decimal(str(lvl.window.default_weeks)))
    months = {start.month} | ({m for m in range(1, 13)} if any(
        lvl.window.month == "activity" for lvl in levels) else set())
    for (_, month), rows in d.durations.items():
        if month in months:
            for row in rows:
                for key in ("duration_weeks", "duration_max_weeks", "duration_min_weeks"):
                    v = dec(row.get(r.f(key)))
                    if v is not None:
                        weeks.append(v)
    weeks += loader.item_weeks_extremes()
    if not weeks:
        return [], {}
    lo = start - timedelta(days=math.ceil(max(weeks) * 7))
    hi = end - timedelta(days=math.floor(min(weeks) * 7))
    if hi < lo:
        return [], {}
    first = loader.client.get_collection("Activities", ["ActivityCode"], filter=task_filter(
        lo, hi), orderby="ActivityCode asc", max_rows=1)[0]
    last = loader.client.get_collection("Activities", ["ActivityCode"], filter=task_filter(
        lo, hi), orderby="ActivityCode desc", max_rows=1)[0]
    if not first or not last:
        return [], {}
    subjects = set().union(*(lvl.follow_up_subjects for lvl in levels))
    follow_ups = loader.activities(
        f"{_subject_filter(subjects)} and PreviousActivity ge {int(first[0]['ActivityCode'])}"
        f" and PreviousActivity le {int(last[0]['ActivityCode'])}")
    mains = loader.activities_by_code(f.previous for f in follow_ups if f.previous)
    return follow_ups, mains


def _resolve_operator(data: Data, operator: Any, level: Level | None) -> int | None:
    if operator is None or str(operator).strip() == "":
        return None
    text = str(operator).strip()
    if text.isdigit():
        return int(text)
    words = fold(text).split()
    found = {to_int_code(e.code): e.name for e in data.employees.values()
             if e.name and to_int_code(e.code) is not None
             and (level is None or e.level == level.value)
             and all(w in fold(e.name) for w in words)}
    exact = {c: n for c, n in found.items() if fold(n) == fold(text)}
    found = exact or found
    if not found:
        raise BonusError(f"No operator matches {text!r}")
    if len(found) > 1:
        options = [f"{n} ({c})" for c, n in sorted(found.items(), key=lambda kv: kv[1])]
        raise BonusError(f"{text!r} matches several operators: {options[:10]}. "
                         "Give the code.")
    return next(iter(found))


# -- reports ----------------------------------------------------------------- #
def _operator_entry(res: OperatorResult, level: Level) -> dict[str, Any]:
    entry = {
        "code": res.code, "operator": res.name,
        "productivity": {"by_activity": res.by_activity, "hours": num(round2(res.hours)),
                          "total": num(res.productivity)},
        "quality": {"by_stage": res.quality_groups,
                    ("validation_by_stage" if level.scope == "stage"
                     else "validation_by_activity"): res.validation_groups,
                    "finals": num(round2(res.finals)), "total": num(res.quality)},
        "factor": num(res.factor), "bonus": num(res.bonus)}
    if res.reason:
        entry["reason"] = res.reason
    return entry


def compute_level(rules: BonusRules, data: Data, level: Level, start: date, end: date,
                  prod_acts: list[Act], follow_ups: list[Act], mains: dict[int, Act],
                  operator: int | None) -> dict[int, OperatorResult]:
    prod = productivity_rows(prod_acts, data, rules, level.production_order_match)
    results = level_productivity(prod, data, level, operator)
    quality = level_quality(follow_ups, mains, data, rules, level, start, end, operator)
    level_totals(results, quality, level, data)
    finish_level(results, level)
    return results


def _corrections_compare(names: list[str], rules: BonusRules,
                         run: Callable[[BonusRules], dict[Any, dict[str, Any]]],
                         official: dict[Any, dict[str, Any]], label: str) -> list[dict[str, Any]]:
    out = []
    for name in names:
        entry: dict[str, Any] = {"correction": name, "description": CORRECTION_TEXT[name]}
        if rules.on(name):
            entry["status"] = "already enabled in the rules; the official result includes it"
            out.append(entry)
            continue
        corrected = run(rules.with_correction(name))
        changes = []
        for key in sorted(set(official) | set(corrected), key=str):
            before, after = official.get(key, {}), corrected.get(key, {})
            diff = {k: {"official": before.get(k), "with_correction": after.get(k)}
                    for k in sorted(set(before) | set(after))
                    if k != label and before.get(k) != after.get(k)}
            if diff:
                changes.append({label: before.get(label) or after.get(label), **diff})
        entry["changes"] = changes
        entry["unchanged"] = len(set(official) | set(corrected)) - len(changes)
        out.append(entry)
    return out


def _level_summary(results: dict[int, OperatorResult]) -> dict[Any, dict[str, Any]]:
    return {c: {"operator": f"{r.name} ({c})", "productivity": num(r.productivity),
                "quality": num(r.quality), "factor": num(r.factor), "bonus": num(r.bonus)}
            for c, r in results.items()}


def operator_bonus_report(client: ServiceLayerClient, rules: BonusRules, *, date_from: str,
                          date_to: str, level: str, operator: Any = None,
                          compare_corrections: bool = False,
                          fields: ActivityFields | None = None,
                          strip_number: bool = False) -> dict[str, Any]:
    start, end = period(date_from, date_to)
    loader = Loader(client, rules, fields, strip_number)
    try:
        lvl = rules.level(level)
    except BonusRulesError as exc:
        raise BonusError(str(exc)) from None
    loader.employees()
    op = _resolve_operator(loader.data, operator, lvl)
    loader.tables()
    prod_acts = loader.activities(task_filter(start, end))
    follow_ups, mains = load_level_quality(loader, [lvl], start, end)
    loader.orders(list(prod_acts) + follow_ups + list(mains.values()))

    def run(rs: BonusRules) -> dict[int, OperatorResult]:
        return compute_level(rs, loader.data, lvl, start, end, prod_acts, follow_ups, mains, op)

    results = run(rules)
    ordered = sorted(results.values(), key=lambda r: (r.name or "", r.code))
    answer: dict[str, Any] = {
        "level": lvl.label, "date_from": start.isoformat(), "date_to": end.isoformat(),
        "validation": f"no bonus if the quality of any "
                      f"{'stage' if lvl.scope == 'stage' else 'activity'} is below "
                      f"{lvl.threshold:g}",
        "summary": {"operators": len(ordered),
                    "hours": num(round2(sum((r.hours for r in ordered if r.hours is not None),
                                            Decimal(0))))},
        "operators": [_operator_entry(r, lvl) for r in ordered]}
    if compare_corrections:
        names = ["require_production_order_doctype", "exclude_extra_subjects_from_productivity"]
        answer["correction_comparison"] = _corrections_compare(
            names, rules, lambda rs: _level_summary(run(rs)), _level_summary(results),
            "operator")
    if loader.data.warnings:
        answer["warnings"] = loader.data.warnings
    return answer


def operator_quality_report(client: ServiceLayerClient, rules: BonusRules, *, date_from: str,
                            date_to: str, operator: Any = None, level: str | None = None,
                            group_by: str = "stage", fields: ActivityFields | None = None,
                            strip_number: bool = False) -> dict[str, Any]:
    if group_by not in GROUP_BY:
        raise BonusError(f"Invalid group_by {group_by!r}: expected one of {list(GROUP_BY)}")
    start, end = period(date_from, date_to)
    loader = Loader(client, rules, fields, strip_number)
    try:
        lvl = rules.level(level) if level not in (None, "") else None
    except BonusRulesError as exc:
        raise BonusError(str(exc)) from None
    loader.employees()
    op = _resolve_operator(loader.data, operator, lvl)
    loader.tables()
    levels = [lvl] if lvl else list(rules.levels.values())
    follow_ups, mains = load_level_quality(loader, levels, start, end)
    loader.orders(follow_ups + list(mains.values()))
    quality = level_quality(follow_ups, mains, loader.data, rules, lvl, start, end, op)
    labels = loader.data.loss_labels
    by_level = {lv.key: lv for lv in rules.levels.values()}
    operators: dict[tuple[str, int], list[MainQuality]] = {}
    for m in quality:
        operators.setdefault((m.level, m.code), []).append(m)
    key = {"stage": lambda m: m.stage, "lot": lambda m: (m.stage, m.lot),
           "activity": lambda m: m.activity}[group_by]
    out = []
    for (lvl_key, code), ms in sorted(operators.items(), key=lambda kv: (kv[1][0].name or "",
                                                                         kv[0][1])):
        results: dict[int, OperatorResult] = {}
        level_totals(results, ms, by_level[lvl_key], loader.data)
        groups = []
        for k, g in sorted(group_quality(ms, key).items(), key=lambda kv: str(kv[0])):
            name = ({"stage": k} if group_by == "stage" else {"activity": k}
                    if group_by == "activity" else {"stage": k[0], "lot": k[1]})
            groups.append({**name, "finals": num(round2(g["finals"])),
                           "quality": num(g["quality"]),
                           "losses": {labels[f]: num(v) for f, v in g["losses"].items()},
                           "total_losses": num(sum(g["losses"].values(), Decimal(0))),
                           "follow_ups": g["follow_ups"],
                           "main_activities": g["mains"]})
        res = results[code]
        out.append({"code": code, "operator": ms[0].name, "level": by_level[lvl_key].label,
                    "groups": groups, "finals": num(round2(res.finals)),
                    "total_quality": num(res.quality)})
    answer: dict[str, Any] = {"date_from": start.isoformat(), "date_to": end.isoformat(),
                              "group_by": group_by, "operators": out}
    if loader.data.warnings:
        answer["warnings"] = loader.data.warnings
    return answer


# -- responsible teams ---------------------------------------------------------- #
def _step_bonus(steps: tuple[Step, ...], value: Decimal | None) -> int | float | None:
    if value is None:
        return None
    for step in steps:
        if step.met(float(value)):
            return step.bonus
    return 0


def compute_responsibles(rules: BonusRules, data: Data, start: date, end: date,
                         prod_acts: list[Act], follow_ups: list[Act],
                         mains: dict[int, Act]) -> dict[str, dict[str, Any]]:
    rs = rules.responsibles
    resp_codes = set(data.responsibles)
    # Productivity (Q)
    per_resp: dict[str, list[ProdRow]] = {}
    for row in productivity_rows(prod_acts, data, rules, rs.production_order_match):
        emp = data.employees.get(row.act.employee) if row.act.employee is not None else None
        if not row.act.responsible or emp is None:
            continue
        if emp.code is not None and emp.code in resp_codes:
            continue                                  # done by a responsible
        per_resp.setdefault(row.act.responsible, []).append(row)
    # Quality (C)
    window = rs.window
    if rules.on("leads_window_like_levels"):
        window = rules.levels[rules.levels_window].window
    lookback = start - timedelta(days=rs.follow_up_lookback_days)
    s_rows: dict[int, list[Decimal]] = {}           # main code -> losses per S row
    s_once: dict[int, dict[int, Decimal]] = {}      # main code -> follow-up -> losses
    for f in follow_ups:
        if f.subject not in rs.follow_up_subjects or not f.doc_entry or f.previous is None:
            continue
        if f.day is None or not lookback <= f.day <= end:
            continue
        for _ in match_orders(f, data, rules, rs.production_order_match):
            s_rows.setdefault(f.previous, []).append(f.loss_total)
            s_once.setdefault(f.previous, {})[f.code] = f.loss_total
    groups: dict[tuple[str, int, str], dict[str, Any]] = {}
    for main_code, losses in s_rows.items():
        m = mains.get(main_code)
        if m is None or not m.doc_entry or not m.task or m.state_excluded:
            continue
        if m.subject is None or m.subject not in data.subjects or (
                m.subject in rs.follow_up_subjects):
            continue
        oe = data.employees.get(m.employee) if m.employee is not None else None
        ou = data.max_code_by_user.get(m.user) if m.user is not None else None
        code = to_int_code(oe.code if oe is not None and oe.code is not None else ou)
        if not m.responsible or code is None or str(code) in resp_codes:
            continue
        final = dec(m.final)
        m_rows = 0
        for order in match_orders(m, data, rules, rs.production_order_match):
            product = str(order["item"]) if order["item"] is not None else ""
            item = data.items.get(product)
            month = start.month if window.month == "period_start" else (
                m.day.month if m.day else 0)
            for row in data.durations.get((product, month)) or [None]:
                if in_window(m.day, start, end, row, item, window, rules, data, product):
                    m_rows += 1
        if not m_rows:
            continue
        key = (m.responsible, m.code, data.subjects[m.subject])
        if rules.on("leads_quality_dedupe"):
            fin = None if final is None else float(final)
            cont = sum(s_once[main_code].values(), Decimal(0))
        else:
            fin = None if final is None else float(final) * m_rows * len(losses)
            cont = sum(losses, Decimal(0)) * m_rows
        groups[key] = {"final": fin, "cont": cont}
    quality: dict[str, list[tuple[float | None, float | None]]] = {}
    for (resp, _, _), g in groups.items():
        fin = g["final"]
        cal = None
        if fin is not None and fin != 0:
            cal = round_double((fin - float(g["cont"])) / fin * 100)
        quality.setdefault(resp, []).append((fin, None if cal is None else float(cal)))
    out: dict[str, dict[str, Any]] = {}
    for resp, rows in per_resp.items():
        hours, pct = ratio((r.hours, r.real) for r in rows)
        q = quality.get(resp)
        cal = None
        if q:
            weight = sum(f for f, _ in q if f is not None)
            total = sum(f * c for f, c in q if f is not None and c is not None)
            has = any(f is not None and c is not None for f, c in q)
            cal = round_double(total / weight) if has and weight else None
        name = data.responsibles.get(resp)
        out[resp] = {"code": resp, "responsible": name if name else f"{resp} (code)",
                     "hours": num(round2(hours)), "productivity": num(round2(pct)),
                     "productivity_bonus": _step_bonus(rs.productivity_bonus, pct),
                     "quality": num(cal), "quality_bonus": _step_bonus(rs.quality_bonus, cal)}
    return out


def responsible_team_report(client: ServiceLayerClient, rules: BonusRules, *, date_from: str,
                            date_to: str, compare_corrections: bool = False,
                            fields: ActivityFields | None = None,
                            strip_number: bool = False) -> dict[str, Any]:
    start, end = period(date_from, date_to)
    loader = Loader(client, rules, fields, strip_number)
    loader.employees()
    loader.tables()
    rs = rules.responsibles
    prod_acts = loader.activities(task_filter(start, end))
    lookback = start - timedelta(days=rs.follow_up_lookback_days)
    follow_ups = loader.activities(
        f"{_subject_filter(rs.follow_up_subjects)} and StartDate ge "
        f"{odata_literal(lookback.isoformat())} and StartDate le {odata_literal(end.isoformat())}"
    ) if rs.follow_up_subjects else []
    mains = loader.activities_by_code(f.previous for f in follow_ups if f.previous)
    loader.orders(list(prod_acts) + follow_ups + list(mains.values()))

    def run(rs_: BonusRules) -> dict[str, dict[str, Any]]:
        return compute_responsibles(rs_, loader.data, start, end, prod_acts, follow_ups, mains)

    results = run(rules)
    rows = sorted(results.values(), key=lambda r: r["responsible"] or "")
    answer: dict[str, Any] = {"date_from": start.isoformat(), "date_to": end.isoformat(),
                              "responsibles": rows}
    if compare_corrections:
        answer["correction_comparison"] = _corrections_compare(
            list(CORRECTIONS), rules, run, results, "responsible")
    if loader.data.warnings:
        answer["warnings"] = loader.data.warnings
    return answer


# -- follow-ups of one activity (get_activity) ---------------------------------- #
def activity_links(client: ServiceLayerClient, activity: dict[str, Any], rules: BonusRules,
                   fields: ActivityFields) -> dict[str, Any]:
    """For a follow-up: its main activity. For any activity: the activities
    that follow it, with their losses. Read-only; no bonus permission needed."""
    losses = list(rules.loss_fields) if rules.configured else list(fields.loss_fields)
    existing = activity_user_fields(client)
    losses = [f for f in losses if not existing or f in existing]
    labels = {f: (fields.fields[f].label if f in fields.fields else f) for f in losses}
    subjects = _subjects(client)
    out: dict[str, Any] = {}
    code = activity.get("ActivityCode")
    previous = activity.get("PreviousActivity")
    if previous:
        try:
            main = client.get_activity(int(previous), True)
            final_field = rules.f("activity_final_quantity") if rules.configured else ""
            entry = {"code": main.get("ActivityCode"),
                     "subject": subjects.get(main.get("Subject")),
                     "date": str(main.get("StartDate") or "")[:10] or None}
            if final_field and main.get(final_field) is not None:
                entry["final_quantity"] = num(dec(main.get(final_field)))
            out["main_activity"] = entry
        except ServiceLayerError:
            out["main_activity"] = {"code": previous,
                                          "warning": "the main activity could not be read"}
    if code is not None:
        rows, more = client.get_collection(
            "Activities", ["ActivityCode", "Subject", "StartDate"] + losses,
            filter=f"PreviousActivity eq {int(code)}", orderby="ActivityCode", max_rows=200)
        follow = []
        for row in rows:
            values = {labels[f]: num(to_decimal_2(row.get(f)) or Decimal(0)) for f in losses}
            follow.append({"code": row.get("ActivityCode"),
                           "subject": subjects.get(row.get("Subject")),
                           "date": str(row.get("StartDate") or "")[:10] or None,
                           "losses": values,
                           "total_losses": round(sum(v or 0 for v in values.values()), 2)})
        if follow:
            out["follow_ups"] = follow
            if more:
                out["incomplete_follow_ups"] = True
    return out
