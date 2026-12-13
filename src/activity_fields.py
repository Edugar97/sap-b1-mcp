"""Activity field dictionary: how to read and show SAP activities (OCLG).

The dictionary is a TOML file kept OUTSIDE the repository (company data); the
repository only has an invented example in sample_data/. Its path is
``[activities] activity_fields_file`` in the config. Structure:

    [dates]                activity_date_property, start_time_property,
                           end_time_property, entry_date_property
    [duration]             storage ("seconds" | "by_type"), check_against_times,
                           tolerance_minutes
    [scales.<name>]        code -> text (e.g. [scales.rating_1_5])
    [groups]               key -> label, in display order
    [[field]]              name, label, kind, group, values (choice),
                           linked_table (linked), scale (rating, optional)
    [subjects]             operation_types (type code -> name),
                           follow_up_subjects (subject codes), loss_fields
    [subjects.hours_multiplier]  subject name -> factor
    [subjects.categories]        category -> [subject names]
    [notes]                hide_patterns (regexes removed from Notes)

Kinds: quantity, number, text, choice, rating, date, linked. Subject names
are compared without accents or case. Dictionary fields missing from the
company database are ignored; database U_ fields missing from the dictionary
are shown with their technical name under UNCLASSIFIED.
"""
from __future__ import annotations

import re
import tomllib
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

KINDS = ("quantity", "number", "text", "choice", "rating", "date", "linked")
STORAGES = ("seconds", "by_type")
UNCLASSIFIED = "Unclassified"
DEFAULT_CATEGORY = "operation"
DEFAULT_SCALE = "rating_1_5"
_PROPERTY = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_USER_FIELD = re.compile(r"U_[A-Za-z0-9_]+")
# Service Layer spells minutes "du_Minuts"; the correct spelling is accepted too.
UNIT_HOURS = {"du_Seconds": 1 / 3600, "du_Minuts": 1 / 60, "du_Minutes": 1 / 60,
              "du_Hours": 1.0}


class ActivityFieldsError(ValueError):
    """Invalid activity field dictionary (message names the problem)."""


def fold(text: Any) -> str:
    """Lower case, no accents, single spaces: for name matching."""
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    return " ".join(text.split())


@dataclass(frozen=True)
class FieldDef:
    name: str
    label: str
    kind: str
    group: str
    values: dict[str, str] = field(default_factory=dict)
    linked_table: str = ""
    scale: str = ""


@dataclass(frozen=True)
class ActivityFields:
    activity_date_property: str = "StartDate"   # start date (OCLG.Recontact)
    start_time_property: str = "StartTime"
    end_time_property: str = "EndTime"
    end_date_property: str = "EndDueDate"
    entry_date_property: str = "ActivityDate"   # date entered (OCLG.CntctDate)
    storage: str = "seconds"        # OCLG.Duration holds seconds
    check_against_times: bool = False
    tolerance_minutes: float = 1.0
    scales: dict[str, dict[str, str]] = field(default_factory=dict)
    groups: dict[str, str] = field(default_factory=dict)
    fields: dict[str, FieldDef] = field(default_factory=dict)
    operation_types: dict[int, str] = field(default_factory=dict)
    follow_up_subjects: frozenset[int] = frozenset()
    loss_fields: tuple[str, ...] = ()
    hours_multiplier: dict[str, float] = field(default_factory=dict)   # folded names
    categories: dict[str, str] = field(default_factory=dict)           # folded name -> cat
    note_patterns: tuple[re.Pattern[str], ...] = ()   # hidden from Notes

    # -- notes ---------------------------------------------------------------- #
    def clean_note(self, value: Any) -> str | None:
        """The note without the configured patterns; None when nothing is left."""
        if value is None:
            return None
        text = str(value)
        for pattern in self.note_patterns:
            text = pattern.sub(" ", text)
        text = " ".join(text.split())
        return text or None

    # -- subjects ------------------------------------------------------------ #
    def multiplier(self, subject_name: Any) -> float | None:
        return self.hours_multiplier.get(fold(subject_name))

    def category(self, subject_name: Any) -> str:
        return self.categories.get(fold(subject_name), DEFAULT_CATEGORY)

    def is_follow_up(self, subject: Any) -> bool:
        try:
            return int(subject) in self.follow_up_subjects
        except (TypeError, ValueError):
            return False

    # -- duration ------------------------------------------------------------ #
    def hours(self, row: dict[str, Any], hours_per_day: float = 24.0) -> float | None:
        """Duration in hours, or None when it cannot be read."""
        try:
            value = float(row.get("Duration") or 0)
        except (TypeError, ValueError):
            return None
        if self.storage == "seconds":       # OCLG.Duration always holds seconds
            return value / 3600
        unit = str(row.get("DurationType") or "")
        if unit == "du_Days":
            return value * hours_per_day
        factor = UNIT_HOURS.get(unit)
        return None if factor is None else value * factor

    def span_hours(self, row: dict[str, Any]) -> float | None:
        """Hours between start (date + time) and end (end date + time), if known."""
        start_time = parse_time(row.get(self.start_time_property))
        end_time = parse_time(row.get(self.end_time_property))
        start_day = parse_day(row.get(self.activity_date_property))
        if start_time is None or end_time is None or start_day is None:
            return None
        end_day = parse_day(row.get(self.end_date_property)) or start_day
        begin = datetime.combine(start_day, datetime.min.time()) + start_time
        finish = datetime.combine(end_day, datetime.min.time()) + end_time
        return (finish - begin).total_seconds() / 3600

    def duration_warning(self, row: dict[str, Any], hours: float | None) -> str | None:
        """Text when the duration and the start / end times disagree by more
        than tolerance_minutes; None otherwise or when not checked."""
        if not self.check_against_times or hours is None:
            return None
        span = self.span_hours(row)
        if span is None:
            return None
        if abs(span - hours) * 60 <= self.tolerance_minutes:
            return None
        return (f"Duration is {hours:.2f} h but the start and end times give "
                f"{span:.2f} h (difference above {self.tolerance_minutes:g} min)")

    # -- presentation ---------------------------------------------------------- #
    def user_fields(self, row: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """U_ fields with a value, as {group label: {field label: value}}, in
        dictionary order; unknown U_ fields by technical name under UNCLASSIFIED."""
        grouped: dict[str, dict[str, Any]] = {}
        for name in self.fields:                      # dictionary order
            if name not in row:                       # not in this company database
                continue
            fdef = self.fields[name]
            shown = self.display_value(fdef, row[name])
            if shown is not None:
                group = self.groups.get(fdef.group, fdef.group)
                grouped.setdefault(group, {})[fdef.label] = shown
        for name in sorted(k for k in row if k.startswith("U_") and k not in self.fields):
            if has_value(row[name]):
                grouped.setdefault(UNCLASSIFIED, {})[name] = row[name]
        order = list(self.groups.values()) + [UNCLASSIFIED]
        return {g: grouped[g] for g in sorted(grouped, key=lambda g: (
            order.index(g) if g in order else len(order), g))}

    def display_value(self, fdef: FieldDef, value: Any) -> Any:
        """The value as shown to the user, or None when it is empty."""
        if fdef.kind == "choice":
            text = _choice(fdef.values, value)
            if text is not None:          # a defined code is shown even if it is "0"
                return text
        if not has_value(value):
            return None
        if fdef.kind == "rating":
            scale = self.scales.get(fdef.scale or DEFAULT_SCALE, {})
            key = _number_key(value)
            return f"{scale[key]} ({key})" if key in scale else value
        if fdef.kind == "date":
            day = parse_day(value)
            return day.isoformat() if day else value
        if fdef.kind in ("quantity", "number"):
            return _clean_number(value)
        return value

    def present(self, row: dict[str, Any], include_user_fields: bool) -> dict[str, Any]:
        """An activity for the tools: key fields, computed hours (and a warning
        when they disagree with the start / end times), follow-up losses and,
        on request, the labelled user fields. Raw U_ fields are never returned."""
        out = {k: v for k, v in row.items() if not k.startswith("U_")}
        if "Notes" in out:
            note = self.clean_note(out["Notes"])
            if note is None:
                del out["Notes"]          # an empty note is not shown
            else:
                out["Notes"] = note
        if row.get("Duration") is not None:
            hours = self.hours(row)
            out["hours"] = None if hours is None else round(hours, 4)
            warning = self.duration_warning(row, hours)
            if warning:
                out["duration_warning"] = warning
        follow = self.follow_up(row)
        if follow is not None:
            out["follow_up"] = follow
        if include_user_fields:
            out["user_fields"] = self.user_fields(row)
        return out

    def follow_up(self, row: dict[str, Any]) -> dict[str, Any] | None:
        """Losses and original activity of a follow-up activity, else None."""
        if not self.is_follow_up(row.get("Subject")):
            return None
        losses: dict[str, Any] = {}
        total = 0.0
        for name in self.loss_fields:
            if name not in row:               # not in this company database
                continue
            amount = _number(row.get(name))
            label = self.fields[name].label if name in self.fields else name
            losses[label] = _clean_number(amount)
            total += amount
        return {"losses": losses, "total_losses": _clean_number(total),
                "original_activity": row.get("PreviousActivity")}


# -- value helpers ------------------------------------------------------------ #
def has_value(value: Any) -> bool:
    """Not null, not empty and not zero."""
    if value is None:
        return False
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return False
        try:
            return float(text) != 0
        except ValueError:
            return True
    if isinstance(value, (int, float)):
        return value != 0
    return True


def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _clean_number(value: Any) -> Any:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return value
    return int(number) if number.is_integer() else round(number, 4)


def _number_key(value: Any) -> str:
    try:
        number = float(value)
        return str(int(number)) if number.is_integer() else str(number)
    except (TypeError, ValueError):
        return str(value).strip()


def _choice(values: dict[str, str], value: Any) -> str | None:
    if value is None:
        return None
    key = _number_key(value) if isinstance(value, (int, float)) else str(value).strip()
    if key in values:
        return values[key]
    lowered = {k.casefold(): v for k, v in values.items()}
    return lowered.get(key.casefold())


def parse_day(value: Any) -> date | None:
    text = str(value or "").strip()[:10]
    try:
        return date.fromisoformat(text) if len(text) == 10 else None
    except ValueError:
        return None


def parse_time(value: Any) -> timedelta | None:
    """'07:00:00', '07:00', 700 or '0700' -> time of day."""
    if value is None or value == "":
        return None
    text = str(value).strip()
    try:
        if ":" in text:
            parts = [int(p) for p in text.split(":")]
            hours, minutes = parts[0], parts[1] if len(parts) > 1 else 0
            seconds = parts[2] if len(parts) > 2 else 0
        else:
            number = int(float(text))
            hours, minutes, seconds = number // 100, number % 100, 0
    except ValueError:
        return None
    if not (0 <= hours <= 24 and 0 <= minutes < 60 and 0 <= seconds < 60):
        return None
    return timedelta(hours=hours, minutes=minutes, seconds=seconds)


# -- loading ------------------------------------------------------------------ #
def _err(message: str) -> ActivityFieldsError:
    return ActivityFieldsError(f"Activity field dictionary: {message}")


def _property(section: dict[str, Any], key: str, default: str) -> str:
    value = str(section.get(key, default) or "").strip()
    if not _PROPERTY.fullmatch(value):
        raise _err(f"[dates] {key}: invalid property name {value!r}")
    return value


def parse_field_defs(raw_fields: list[dict[str, Any]], groups: dict[str, str],
                     scales: dict[str, dict[str, str]], *, kinds: tuple[str, ...] = KINDS,
                     err: Any = _err, numbering: list[int] | None = None) -> dict[str, FieldDef]:
    """Validate a list of [[field]] tables (shared by the activity and the
    inventory dictionaries). ``err`` builds the exception from a message;
    ``numbering`` gives the [[field]] position of each entry for messages."""
    fields: dict[str, FieldDef] = {}
    for i, raw in enumerate(raw_fields):
        n = numbering[i] if numbering else i + 1
        name = str(raw.get("name") or "").strip()
        where = f"[[field]] #{n} ({name or 'no name'})"
        if not _USER_FIELD.fullmatch(name):
            raise err(f"{where}: name must be a user field like U_Name")
        if name in fields:
            raise err(f"{where}: duplicated")
        kind = str(raw.get("kind") or "")
        if kind not in kinds:
            raise err(f"{where}: kind must be one of {list(kinds)}")
        group = str(raw.get("group") or "")
        if group not in groups:
            raise err(f"{where}: group {group!r} is not in [groups]")
        values = {str(k): str(v) for k, v in dict(raw.get("values") or {}).items()}
        if kind == "choice" and not values:
            raise err(f"{where}: a choice needs values")
        linked = str(raw.get("linked_table") or "")
        if kind == "linked" and not linked:
            raise err(f"{where}: a linked field needs linked_table")
        scale = str(raw.get("scale") or "")
        if kind == "rating" and (scale or DEFAULT_SCALE) not in scales:
            raise err(f"{where}: scale {(scale or DEFAULT_SCALE)!r} is not in [scales]")
        fields[name] = FieldDef(name=name, label=str(raw.get("label") or name), kind=kind,
                                group=group, values=values, linked_table=linked, scale=scale)
    return fields


def fields_from_dict(data: dict[str, Any]) -> ActivityFields:
    dates = dict(data.get("dates") or {})
    duration = dict(data.get("duration") or {})
    storage = str(duration.get("storage", "seconds"))
    if storage not in STORAGES:
        raise _err(f"[duration] storage must be one of {list(STORAGES)}")
    try:
        tolerance = float(duration.get("tolerance_minutes", 1))
    except (TypeError, ValueError):
        raise _err("[duration] tolerance_minutes must be a number") from None
    if tolerance < 0:
        raise _err("[duration] tolerance_minutes must be >= 0")

    scales = {str(name): {_number_key(k): str(v) for k, v in dict(values).items()}
              for name, values in dict(data.get("scales") or {}).items()}
    groups = {str(k): str(v) for k, v in dict(data.get("groups") or {}).items()}
    fields = parse_field_defs(data.get("field") or [], groups, scales)

    subjects = dict(data.get("subjects") or {})
    try:
        operation_types = {int(k): str(v)
                           for k, v in dict(subjects.get("operation_types") or {}).items()}
        follow_ups = frozenset(int(s) for s in subjects.get("follow_up_subjects") or [])
    except (TypeError, ValueError):
        raise _err("[subjects] operation_types keys and follow_up_subjects must be "
                   "numeric codes") from None
    losses = tuple(str(f) for f in subjects.get("loss_fields") or [])
    for name in losses:
        if not _USER_FIELD.fullmatch(name):
            raise _err(f"[subjects] loss_fields: {name!r} is not a user field")
        if name in fields and fields[name].kind != "quantity":
            raise _err(f"[subjects] loss_fields: {name} must be a quantity")
    multipliers = {}
    for name, value in dict(subjects.get("hours_multiplier") or {}).items():
        try:
            factor = float(value)
        except (TypeError, ValueError):
            raise _err("[subjects.hours_multiplier] values must be numbers") from None
        if factor <= 0:
            raise _err("[subjects.hours_multiplier] values must be > 0")
        multipliers[fold(name)] = factor
    categories: dict[str, str] = {}
    for category, names in dict(subjects.get("categories") or {}).items():
        for name in names or []:
            key = fold(name)
            if key in categories and categories[key] != category:
                raise _err(f"[subjects.categories] {name!r} is in two categories")
            categories[key] = str(category)

    patterns = []
    for text in dict(data.get("notes") or {}).get("hide_patterns") or []:
        try:
            patterns.append(re.compile(str(text)))
        except re.error as exc:
            raise _err(f"[notes] hide_patterns: invalid regex {text!r}: {exc}") from None

    return ActivityFields(
        note_patterns=tuple(patterns),
        activity_date_property=_property(dates, "activity_date_property", "StartDate"),
        start_time_property=_property(dates, "start_time_property", "StartTime"),
        end_time_property=_property(dates, "end_time_property", "EndTime"),
        end_date_property=_property(dates, "end_date_property", "EndDueDate"),
        entry_date_property=_property(dates, "entry_date_property", "ActivityDate"),
        storage=storage,
        check_against_times=bool(duration.get("check_against_times", False)),
        tolerance_minutes=tolerance,
        scales=scales, groups=groups, fields=fields,
        operation_types=operation_types, follow_up_subjects=follow_ups,
        loss_fields=losses, hours_multiplier=multipliers, categories=categories,
    )


def load_activity_fields(path: str | Path) -> ActivityFields:
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        raise _err(f"file not found: {path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise _err(f"{Path(path).name} is not valid TOML: {exc}") from None
    return fields_from_dict(data)


def load_activity_fields_from_config(config_path: str | Path,
                                     root: str | Path) -> ActivityFields:
    """The dictionary named by [activities] activity_fields_file (relative
    paths are relative to the project root); no setting means an empty
    dictionary (every U_ field unclassified, start date filters)."""
    with open(config_path, "rb") as fh:
        section = tomllib.load(fh).get("activities", {})
    value = str(section.get("activity_fields_file") or "").strip()
    if not value:
        return ActivityFields()
    path = Path(value)
    return load_activity_fields(path if path.is_absolute() else Path(root) / path)
