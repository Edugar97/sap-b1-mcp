"""Bonus rules: everything the bonus reports need that is company data.

The rules are a TOML file kept OUTSIDE the repository; the repository only has
an invented example in sample_data/bonus_rules.example.toml. Its path is
``[bonus] rules_file`` in the config. Structure:

    [entity_sets]   efficiency, duration, stage, responsibles: Service Layer
                    entity sets of the user tables (U_<TABLE> for tables
                    without object, the object code for a registered object)
    [fields]        user fields and properties read (see FIELD_KEYS)
    [activities]    excluded_states, productivity_excluded_subjects,
                    loss_fields, production_order_doc_type
    [levels.<key>]  label, value (employee level), follow_up_subjects,
                    production_order_match ("text" | "number"),
                    stage_fallback, lot_breakdown, no_lot_label,
                    [validation] threshold, scope ("stage" | "activity"),
                    rounded, reason; [window]; [bonus]
    [responsibles]  label, follow_up_subjects, production_order_match,
                    follow_up_lookback_days, [window],
                    productivity_bonus, quality_bonus (lists of steps)
    [corrections]   optional fixes, all false by default (CORRECTIONS), and
                    [corrections.settings]

A window says which main activities a period's quality uses:
    month              "period_start" (month of the period's first day) or
                       "activity" (month of the activity's own date): the
                       month of the duration table row
    use_min_max_weeks  when the row has both maximum and minimum weeks:
                       from (start - max weeks) to (end - min weeks)
    default_weeks      otherwise both ends move back by the row's weeks, else
                       the item's weeks, else this number; 0 = no default
                       (the activity is left out)

A bonus table: factor above ``above`` gives above_base + min(factor - above,
above_cap); otherwise the first step whose limit is met ({from = x} means
>= x, {above = x} means > x); otherwise ``otherwise``.
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_FIELD = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_USER_FIELD = re.compile(r"U_[A-Za-z0-9_]+")
_ENTITY_SET = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,59}")
_LEVEL_KEY = re.compile(r"[A-Za-z0-9_\-]{1,30}")

ENTITY_SET_KEYS = ("efficiency", "duration", "stage", "responsibles")
# key -> (default, must be a user field)
FIELD_KEYS: dict[str, tuple[str, bool]] = {
    "employee_level": ("", True),           # EmployeesInfo: level of the employee
    "employee_code": ("EmployeeCode", False),
    "activity_final_quantity": ("", True),  # Activities: final quantity
    "activity_state": ("", True),           # Activities: state (excluded_states)
    "activity_responsible": ("", True),     # Activities: responsible code
    "production_order_lot": ("", True),     # ProductionOrders: lot
    "item_stage": ("", True),               # Items: stage code
    "item_weeks": ("", True),               # Items: weeks of the stage
    "efficiency_counts": ("", True),        # efficiency table: 1 = counts
    "efficiency_target": ("", True),        # efficiency table: target per hour
    "duration_product": ("", True),         # duration table: item code
    "duration_month": ("", True),
    "duration_weeks": ("", True),
    "duration_max_weeks": ("", True),
    "duration_min_weeks": ("", True),
    "stage_name": ("Name", False),          # stage table: name shown
    "responsible_name": ("Name", False),    # responsibles table: name shown
}
CORRECTIONS = ("leads_quality_dedupe", "leads_window_like_levels",
               "require_production_order_doctype", "exclude_extra_subjects_from_productivity")
CORRECTION_TEXT = {
    "leads_quality_dedupe":
        "team leads' quality: the final quantity of each main activity counts "
        "once (not once per follow-up)",
    "leads_window_like_levels":
        "team leads' quality: the week window is computed as for the levels",
    "require_production_order_doctype":
        "only activities linked to a document of type production order count as "
        "activities with a production order",
    "exclude_extra_subjects_from_productivity":
        "productivity also leaves out the configured extra subjects",
}
MATCHES = ("text", "number")
SCOPES = ("stage", "activity")
MONTHS = ("period_start", "activity")


class BonusRulesError(ValueError):
    """Invalid bonus rules (message names the problem)."""


def _err(message: str) -> BonusRulesError:
    return BonusRulesError(f"Bonus rules: {message}")


@dataclass(frozen=True)
class Step:
    limit: float
    strict: bool        # True: factor > limit; False: factor >= limit
    bonus: float

    def met(self, value: float) -> bool:
        return value > self.limit if self.strict else value >= self.limit


@dataclass(frozen=True)
class BonusTable:
    above: float | None = None
    above_base: float = 0
    above_cap: float = 0
    steps: tuple[Step, ...] = ()
    otherwise: float = 0


@dataclass(frozen=True)
class Window:
    month: str = "period_start"
    use_min_max_weeks: bool = True
    default_weeks: float = 6


@dataclass(frozen=True)
class Level:
    key: str
    label: str
    value: str
    follow_up_subjects: frozenset[int]
    production_order_match: str = "text"
    stage_fallback: str = ""
    lot_breakdown: bool = False
    no_lot_label: str = ""
    threshold: float = 88
    scope: str = "stage"
    rounded: bool = True
    reason: str = ""
    window: Window = Window()
    bonus: BonusTable = BonusTable()


@dataclass(frozen=True)
class Responsibles:
    label: str = "Team leads"
    follow_up_subjects: frozenset[int] = frozenset()
    production_order_match: str = "number"
    follow_up_lookback_days: int = 0
    window: Window = Window(month="activity", use_min_max_weeks=False, default_weeks=0)
    productivity_bonus: tuple[Step, ...] = ()
    quality_bonus: tuple[Step, ...] = ()


@dataclass(frozen=True)
class BonusRules:
    entity_sets: dict[str, str] = field(default_factory=dict)
    fields: dict[str, str] = field(default_factory=dict)
    excluded_states: tuple[float, ...] = ()
    productivity_excluded_subjects: frozenset[int] = frozenset()
    loss_fields: tuple[str, ...] = ()
    production_order_doc_type: str = "202"
    levels: dict[str, Level] = field(default_factory=dict)
    responsibles: Responsibles = Responsibles()
    corrections: dict[str, bool] = field(default_factory=dict)
    levels_window: str = ""                     # level whose window the correction uses
    extra_productivity_excluded_subjects: frozenset[int] = frozenset()

    @property
    def configured(self) -> bool:
        return bool(self.levels)

    def f(self, key: str) -> str:
        return self.fields.get(key) or FIELD_KEYS[key][0]

    def level(self, wanted: Any) -> Level:
        """The level by key, label or level value (case-insensitive)."""
        text = str(wanted or "").strip().casefold()
        for lvl in self.levels.values():
            if text in (lvl.key.casefold(), lvl.label.casefold(), lvl.value.casefold()):
                return lvl
        names = [lvl.key for lvl in self.levels.values()]
        raise BonusRulesError(f"Unknown level {wanted!r}. Levels: {names}")

    def with_correction(self, name: str, on: bool = True) -> "BonusRules":
        from dataclasses import replace
        return replace(self, corrections={**self.corrections, name: on})

    def on(self, name: str) -> bool:
        return bool(self.corrections.get(name))


# -- parsing ----------------------------------------------------------------- #
def _codes(value: Any, where: str) -> frozenset[int]:
    try:
        return frozenset(int(v) for v in value or [])
    except (TypeError, ValueError):
        raise _err(f"{where} must be a list of numeric codes") from None


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _err(f"{where} must be a number")
    return float(value)


def _steps(raw: Any, where: str) -> tuple[Step, ...]:
    steps = []
    for i, entry in enumerate(raw or []):
        if not isinstance(entry, dict) or "bonus" not in entry or (
                ("from" in entry) == ("above" in entry)):
            raise _err(f"{where} #{i + 1}: needs bonus and exactly one of from / above")
        strict = "above" in entry
        steps.append(Step(limit=_number(entry["above" if strict else "from"], where),
                          strict=strict, bonus=_number(entry["bonus"], where)))
    return tuple(steps)


def _window(raw: Any, where: str, default: Window) -> Window:
    raw = dict(raw or {})
    month = str(raw.get("month", default.month))
    if month not in MONTHS:
        raise _err(f"{where} month must be one of {list(MONTHS)}")
    weeks = _number(raw.get("default_weeks", default.default_weeks), f"{where} default_weeks")
    if weeks < 0:
        raise _err(f"{where} default_weeks must be >= 0")
    return Window(month=month, use_min_max_weeks=bool(raw.get(
        "use_min_max_weeks", default.use_min_max_weeks)), default_weeks=weeks)


def _bonus(raw: Any, where: str) -> BonusTable:
    raw = dict(raw or {})
    above = raw.get("above")
    return BonusTable(
        above=None if above is None else _number(above, f"{where} above"),
        above_base=_number(raw.get("above_base", 0), f"{where} above_base"),
        above_cap=_number(raw.get("above_cap", 0), f"{where} above_cap"),
        steps=_steps(raw.get("steps"), f"{where} steps"),
        otherwise=_number(raw.get("otherwise", 0), f"{where} otherwise"))


def _match(raw: dict[str, Any], where: str, default: str) -> str:
    value = str(raw.get("production_order_match", default))
    if value not in MATCHES:
        raise _err(f"{where} production_order_match must be one of {list(MATCHES)}")
    return value


def _level(key: str, raw: dict[str, Any]) -> Level:
    where = f"[levels.{key}]"
    if not _LEVEL_KEY.fullmatch(key):
        raise _err(f"{where}: invalid level key")
    value = str(raw.get("value") or "").strip()
    if not value:
        raise _err(f"{where} value (the employee level) is required")
    subjects = _codes(raw.get("follow_up_subjects"), f"{where} follow_up_subjects")
    if not subjects:
        raise _err(f"{where} follow_up_subjects is required")
    validation = dict(raw.get("validation") or {})
    scope = str(validation.get("scope", "stage"))
    if scope not in SCOPES:
        raise _err(f"{where} validation scope must be one of {list(SCOPES)}")
    return Level(
        key=key, label=str(raw.get("label") or key), value=value,
        follow_up_subjects=subjects,
        production_order_match=_match(raw, where, "text"),
        stage_fallback=str(raw.get("stage_fallback") or ""),
        lot_breakdown=bool(raw.get("lot_breakdown", False)),
        no_lot_label=str(raw.get("no_lot_label") or ""),
        threshold=_number(validation.get("threshold", Level.threshold), f"{where} validation threshold"),
        scope=scope, rounded=bool(validation.get("rounded", True)),
        reason=str(validation.get("reason") or ""),
        window=_window(raw.get("window"), f"{where} window", Window()),
        bonus=_bonus(raw.get("bonus"), f"{where} bonus"))


def rules_from_dict(data: dict[str, Any]) -> BonusRules:
    sets = {str(k): str(v) for k, v in dict(data.get("entity_sets") or {}).items()}
    for key in ENTITY_SET_KEYS:
        if not _ENTITY_SET.fullmatch(sets.get(key, "")):
            raise _err(f"[entity_sets] {key} must be an entity set name")
    fields = {str(k): str(v).strip() for k, v in dict(data.get("fields") or {}).items()}
    for key in fields:
        if key not in FIELD_KEYS:
            raise _err(f"[fields] unknown key {key!r}")
    for key, (default, user) in FIELD_KEYS.items():
        value = fields.get(key) or default
        pattern = _USER_FIELD if user else _FIELD
        if not pattern.fullmatch(value):
            raise _err(f"[fields] {key} must be " + ("a user field like U_Name" if user
                                                     else "a property name"))
    acts = dict(data.get("activities") or {})
    losses = tuple(str(f) for f in acts.get("loss_fields") or [])
    if not losses or not all(_USER_FIELD.fullmatch(f) for f in losses):
        raise _err("[activities] loss_fields must be a list of user fields")
    try:
        states = tuple(float(s) for s in acts.get("excluded_states") or [])
    except (TypeError, ValueError):
        raise _err("[activities] excluded_states must be numbers") from None
    doc_type = str(acts.get("production_order_doc_type", "202")).strip()
    if not doc_type.isdigit():
        raise _err("[activities] production_order_doc_type must be digits")
    levels = {str(k): _level(str(k), dict(v or {}))
              for k, v in dict(data.get("levels") or {}).items()}
    if not levels:
        raise _err("at least one [levels.<key>] is required")
    values = [lvl.value.casefold() for lvl in levels.values()]
    if len(set(values)) != len(values):
        raise _err("two levels have the same value")

    resp_raw = dict(data.get("responsibles") or {})
    responsibles = Responsibles(
        label=str(resp_raw.get("label") or Responsibles.label),
        follow_up_subjects=_codes(resp_raw.get("follow_up_subjects"),
                                  "[responsibles] follow_up_subjects"),
        production_order_match=_match(resp_raw, "[responsibles]", "number"),
        follow_up_lookback_days=int(_number(resp_raw.get("follow_up_lookback_days", 0),
                                            "[responsibles] follow_up_lookback_days")),
        window=_window(resp_raw.get("window"), "[responsibles] window",
                       Responsibles().window),
        productivity_bonus=_steps(resp_raw.get("productivity_bonus"),
                                  "[responsibles] productivity_bonus"),
        quality_bonus=_steps(resp_raw.get("quality_bonus"), "[responsibles] quality_bonus"))

    corr_raw = dict(data.get("corrections") or {})
    settings = dict(corr_raw.pop("settings", None) or {})
    for key, value in corr_raw.items():
        if key not in CORRECTIONS:
            raise _err(f"[corrections] unknown correction {key!r}; known: {list(CORRECTIONS)}")
        if not isinstance(value, bool):
            raise _err(f"[corrections] {key} must be true or false")
    levels_window = str(settings.get("levels_window") or next(iter(levels)))
    if levels_window not in levels:
        raise _err("[corrections.settings] levels_window must be a level key")
    return BonusRules(
        entity_sets=sets, fields=fields, excluded_states=states,
        productivity_excluded_subjects=_codes(acts.get("productivity_excluded_subjects"),
                                              "[activities] productivity_excluded_subjects"),
        loss_fields=losses, production_order_doc_type=doc_type, levels=levels,
        responsibles=responsibles,
        corrections={k: bool(corr_raw.get(k, False)) for k in CORRECTIONS},
        levels_window=levels_window,
        extra_productivity_excluded_subjects=_codes(
            settings.get("extra_productivity_excluded_subjects"),
            "[corrections.settings] extra_productivity_excluded_subjects"))


def load_bonus_rules(path: str | Path) -> BonusRules:
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        raise _err(f"file not found: {path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise _err(f"{Path(path).name} is not valid TOML: {exc}") from None
    return rules_from_dict(data)


def load_bonus_rules_from_config(config_path: str | Path, root: str | Path) -> BonusRules:
    """The rules named by [bonus] rules_file (relative paths are relative to
    the project root); no setting means no rules (the bonus tools then say
    they are not configured)."""
    with open(config_path, "rb") as fh:
        section = tomllib.load(fh).get("bonus", {})
    value = str(section.get("rules_file") or "").strip()
    if not value:
        return BonusRules()
    path = Path(value)
    return load_bonus_rules(path if path.is_absolute() else Path(root) / path)
