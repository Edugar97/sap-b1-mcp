"""Plant availability ("available to promise") from a weekly snapshot.

The real availability is computed outside the Service Layer, so it is
exported to a CSV snapshot. Nothing here talks
to SAP. Three providers implement the same interface:

- ``CsvSnapshotProvider`` reads the exported CSV. Column names, the snapshot
  date and the stage -> item mapping come from the ``[availability]`` section
  of config.toml; no real column name is written in this code.
- ``SampleSnapshotProvider`` (src/simulator/snapshot.py, provider "sample")
  generates invented rows with the columns of an export, relative to today,
  and maps them with the same column configuration.
- ``SimulatedProvider`` invents simple deterministic weekly numbers.

Each week row carries, for every sales stage, the projection, the contracted
quantity and the accumulated (running) balance, which may be negative.

Available to promise (ATP) for a stage, a target week and a quantity: what can
still be promised in that week is the MINIMUM accumulated balance from that
week to the end of the horizon (promising more would make some later week go
short), floored at zero.
"""
from __future__ import annotations

import csv
import random
import tomllib
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

STAGES = ("lab", "greenhouse", "nursery")
FIGURES = ("projection", "contracted", "accumulated")
DEFAULT_MAX_AGE_DAYS = 7
MAX_WEEKS_AHEAD = 104


class AvailabilityError(Exception):
    """Bad configuration, unreadable snapshot or invalid request."""


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class StageFigures:
    projection: float
    contracted: float
    accumulated: float


@dataclass(frozen=True)
class WeekRow:
    year: int
    week: int
    stages: dict[str, StageFigures]

    @property
    def key(self) -> tuple[int, int]:
        return (self.year, self.week)


@dataclass(frozen=True)
class Snapshot:
    weeks: list[WeekRow]          # sorted by (year, week)
    snapshot_date: date
    source: str


def today() -> date:
    """Today's date (a function so tests can freeze it)."""
    return date.today()


def current_iso_week(day: date | None = None) -> tuple[int, int]:
    iso = (day or today()).isocalendar()
    return iso.year, iso.week


def week_label(year: int, week: int) -> str:
    return f"{year}-W{week:02d}"


def _num(value: float) -> int | float:
    """Show whole numbers as int."""
    return int(value) if float(value).is_integer() else round(value, 4)


# --------------------------------------------------------------------------- #
# Providers
# --------------------------------------------------------------------------- #
class AvailabilityProvider(ABC):
    """Source of weekly availability figures."""

    @abstractmethod
    def load(self) -> Snapshot:
        """Return the whole snapshot, weeks sorted ascending."""


def _parse_number(text: str | None, column: str, line: int) -> float:
    raw = (text or "").strip()
    if raw == "":
        return 0.0
    for candidate in (raw, raw.replace(",", "")):
        try:
            return float(candidate)
        except ValueError:
            continue
    raise AvailabilityError(f"Line {line}: column {column!r} is not a number")


class CsvSnapshotProvider(AvailabilityProvider):
    """Reads the exported availability CSV.

    Args:
        path: CSV file.
        columns: logical name -> CSV header. Logical names are ``year``,
            ``week`` and ``<stage>_<figure>`` for every stage in ``STAGES`` and
            figure in ``FIGURES`` (e.g. ``nursery_accumulated``).
        snapshot_date: date the data was exported; ``None`` uses the file's
            modification date.
    """

    def __init__(self, path: str | Path, columns: dict[str, str], *,
                 snapshot_date: date | None = None, encoding: str = "utf-8-sig",
                 delimiter: str = ",") -> None:
        required = ["year", "week"] + [f"{s}_{f}" for s in STAGES for f in FIGURES]
        missing = [k for k in required if not columns.get(k)]
        if missing:
            raise AvailabilityError(
                f"[availability.columns] is missing: {', '.join(missing)}")
        self.path = Path(path)
        self.columns = dict(columns)
        self.snapshot_date = snapshot_date
        self.encoding = encoding
        self.delimiter = delimiter

    def load(self) -> Snapshot:
        if not self.path.is_file():
            raise AvailabilityError(f"Availability snapshot not found: {self.path}")
        with open(self.path, encoding=self.encoding, newline="") as fh:
            reader = csv.DictReader(fh, delimiter=self.delimiter)
            weeks = parse_week_records(reader, reader.fieldnames or [], self.columns)
        if not weeks:
            raise AvailabilityError(f"Availability snapshot is empty: {self.path}")
        taken = self.snapshot_date or datetime.fromtimestamp(self.path.stat().st_mtime).date()
        return Snapshot(weeks, taken, f"csv:{self.path.name}")


def parse_week_records(records: Any, headers: list[str],
                       columns: dict[str, str]) -> list[WeekRow]:
    """Map CSV-like records (dicts keyed by header) to sorted week rows using
    the configured ``columns`` (logical name -> header)."""
    headers = [str(h).strip() for h in headers]
    absent = sorted({c for c in columns.values() if c not in headers})
    if absent:
        raise AvailabilityError(f"Configured column(s) not found in the CSV header: {absent}")
    rows: dict[tuple[int, int], WeekRow] = {}
    for line, raw in enumerate(records, start=2):
        rec = {str(k).strip(): v for k, v in raw.items() if k is not None}
        if not any(str(v or "").strip() for v in rec.values() if not isinstance(v, list)):
            continue  # blank line
        c = columns
        year = int(_parse_number(_text(rec.get(c["year"])), c["year"], line))
        week = int(_parse_number(_text(rec.get(c["week"])), c["week"], line))
        if not 1 <= week <= 53:
            raise AvailabilityError(f"Line {line}: week {week} out of range")
        stages = {
            s: StageFigures(*(
                _parse_number(_text(rec.get(c[f"{s}_{f}"])), c[f"{s}_{f}"], line)
                for f in FIGURES))
            for s in STAGES
        }
        if (year, week) in rows:
            raise AvailabilityError(f"Line {line}: week {week_label(year, week)} appears twice")
        rows[(year, week)] = WeekRow(year, week, stages)
    return [rows[k] for k in sorted(rows)]


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


class SimulatedProvider(AvailabilityProvider):
    """Invented, deterministic numbers for public demos (never real data)."""

    def __init__(self, weeks: int = 26, seed: int = 42, start: date | None = None) -> None:
        self.weeks = max(1, int(weeks))
        self.seed = seed
        self.start = start

    def load(self) -> Snapshot:
        start = self.start or today()
        rng = random.Random(self.seed)
        year, week = current_iso_week(start)
        monday = date.fromisocalendar(year, week, 1)
        balance = {s: rng.randint(-2000, 20000) for s in STAGES}
        rows = []
        for i in range(self.weeks):
            iso = (monday + timedelta(weeks=i)).isocalendar()
            stages = {}
            for s in STAGES:
                projection = rng.randint(0, 12) * 1000
                contracted = rng.randint(0, 14) * 1000
                balance[s] += projection - contracted
                stages[s] = StageFigures(projection, contracted, balance[s])
            rows.append(WeekRow(iso.year, iso.week, stages))
        return Snapshot(rows, start, "simulated (invented numbers, demo only)")


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class AvailabilitySettings:
    provider: str = "simulated"
    csv_path: Path | None = None
    snapshot_date: date | None = None
    max_age_days: int = DEFAULT_MAX_AGE_DAYS
    encoding: str = "utf-8-sig"
    delimiter: str = ","
    columns: dict[str, str] = field(default_factory=dict)
    items: dict[str, str] = field(default_factory=dict)   # stage -> item code
    price_list: int | None = None   # no longer used: prices come from [pricing]
    simulated_weeks: int = 26
    customer_mode: bool = False
    reservations_path: Path | None = None                  # local demo reservations
    max_checks_per_customer_per_day: int = 5               # 0: no limit
    usage_path: Path | None = None                         # local per-day check counts
    sample_weeks_before: int = 20                          # provider "sample" only
    sample_weeks_after: int = 80


def load_availability_settings(config_path: str | Path, root: str | Path) -> AvailabilitySettings:
    """Read the ``[availability]`` section; relative paths resolve against ``root``."""
    with open(config_path, "rb") as fh:
        data = tomllib.load(fh)
    section = data.get("availability")
    if section is None:
        raise AvailabilityError(
            f"No [availability] section in {config_path}: see config.example.toml")
    provider = str(section.get("provider", "simulated")).lower()
    if provider not in ("csv", "simulated", "sample"):
        raise AvailabilityError(f"Unknown availability provider {provider!r}: "
                                "use 'csv', 'sample' or 'simulated'")

    def resolve(value: str) -> Path:
        path = Path(value)
        return path if path.is_absolute() else Path(root) / path

    csv_path = resolve(section["csv_path"]) if section.get("csv_path") else None
    reservations_path = resolve(section.get("reservations_path")
                                or "data/demo_reservations.csv")
    usage_path = resolve(section.get("usage_path") or "data/demo_usage.json")
    max_checks = section.get("max_checks_per_customer_per_day", 5)
    if isinstance(max_checks, bool) or not isinstance(max_checks, int) or max_checks < 0:
        raise AvailabilityError("max_checks_per_customer_per_day must be a whole number >= 0")
    customer_mode = section.get("customer_mode", False)
    if not isinstance(customer_mode, bool):
        raise AvailabilityError("customer_mode must be true or false")

    snapshot_date = None
    raw_date = section.get("snapshot_date")
    if raw_date:
        if isinstance(raw_date, date):  # TOML native date
            snapshot_date = raw_date
        else:
            try:
                snapshot_date = date.fromisoformat(str(raw_date).strip())
            except ValueError:
                raise AvailabilityError(
                    f"snapshot_date {raw_date!r} is not a YYYY-MM-DD date") from None

    items = {str(k).lower(): str(v) for k, v in (section.get("items") or {}).items() if v}
    unknown = sorted(set(items) - set(STAGES))
    if unknown:
        raise AvailabilityError(f"[availability.items] has unknown stage(s): {unknown}")
    price_list = section.get("price_list")
    return AvailabilitySettings(
        provider=provider,
        csv_path=csv_path,
        snapshot_date=snapshot_date,
        max_age_days=int(section.get("max_age_days", DEFAULT_MAX_AGE_DAYS)),
        encoding=str(section.get("encoding", "utf-8-sig")),
        delimiter=str(section.get("delimiter", ",")),
        columns={str(k): str(v) for k, v in (section.get("columns") or {}).items()},
        items=items,
        price_list=int(price_list) if price_list else None,
        simulated_weeks=int(section.get("simulated_weeks", 26)),
        customer_mode=customer_mode,
        reservations_path=reservations_path,
        max_checks_per_customer_per_day=max_checks,
        usage_path=usage_path,
        sample_weeks_before=int(section.get("sample_weeks_before", 20)),
        sample_weeks_after=int(section.get("sample_weeks_after", 80)),
    )


def build_provider(settings: AvailabilitySettings) -> AvailabilityProvider:
    if settings.provider == "simulated":
        return SimulatedProvider(weeks=settings.simulated_weeks)
    if settings.provider == "sample":
        from src.simulator.snapshot import SampleSnapshotProvider  # demo data only
        return SampleSnapshotProvider(settings.columns,
                                      weeks_before=settings.sample_weeks_before,
                                      weeks_after=settings.sample_weeks_after)
    if settings.csv_path is None:
        raise AvailabilityError("provider = 'csv' needs csv_path in [availability]")
    return CsvSnapshotProvider(settings.csv_path, settings.columns,
                               snapshot_date=settings.snapshot_date,
                               encoding=settings.encoding, delimiter=settings.delimiter)


# --------------------------------------------------------------------------- #
# Available-to-promise logic
# --------------------------------------------------------------------------- #
def _suffix_minimum(values: list[float]) -> list[tuple[float, int]]:
    """For every index i: (min(values[i:]), index of that minimum)."""
    out: list[tuple[float, int]] = [(0.0, 0)] * len(values)
    best = (float("inf"), -1)
    for i in range(len(values) - 1, -1, -1):
        if values[i] <= best[0]:  # '<=' keeps the earliest week at a tie
            best = (values[i], i)
        out[i] = best
    return out


def check_availability(snapshot: Snapshot, stage: str, year: int | None = None,
                       week: int | None = None, quantity: float | None = None,
                       weeks_ahead: int = 12, max_age_days: int = DEFAULT_MAX_AGE_DAYS,
                       on: date | None = None) -> dict[str, Any]:
    """Weekly table and available-to-promise for one stage.

    ``year`` / ``week`` default to the current ISO week (``week`` alone uses the
    current ISO year). ATP for a week is ``max(0, min(accumulated from that
    week to the end of the horizon))``. With ``quantity``, ``fits`` tells
    whether it can be promised in the requested week and
    ``first_week_that_fits`` gives the earliest week (from the requested one)
    where it can.
    """
    stage = (stage or "").strip().lower()
    if stage not in STAGES:
        raise AvailabilityError(f"Unknown stage {stage!r}: use one of {list(STAGES)}")
    day = on or today()
    if week is None and year is not None:
        raise AvailabilityError("Give `week` together with `year`")
    cur_year, cur_week = current_iso_week(day)
    target = (int(year) if year is not None else cur_year,
              int(week) if week is not None else cur_week)
    if not 1 <= target[1] <= 53:
        raise AvailabilityError(f"Week {target[1]} out of range (1-53)")
    if quantity is not None and quantity <= 0:
        raise AvailabilityError("`quantity` must be greater than zero")
    weeks_ahead = max(1, min(int(weeks_ahead), MAX_WEEKS_AHEAD))

    rows = snapshot.weeks
    first, last = rows[0].key, rows[-1].key
    if target > last:
        raise AvailabilityError(
            f"Week {week_label(*target)} is after the end of the snapshot horizon "
            f"({week_label(*last)})")
    start = next(i for i, r in enumerate(rows) if r.key >= target)

    accumulated = [r.stages[stage].accumulated for r in rows]
    suffix = _suffix_minimum(accumulated)

    warnings: list[str] = []
    age = (day - snapshot.snapshot_date).days
    if age > max_age_days:
        warnings.append(
            f"Snapshot is {age} days old (taken {snapshot.snapshot_date.isoformat()}); "
            f"figures may be outdated. Ask for a fresh export.")
    if snapshot.source.startswith("simulated"):
        warnings.append("SIMULATED DATA: invented numbers for demonstration only.")
    if rows[start].key != target:
        warnings.append(
            f"Week {week_label(*target)} is not in the snapshot; using the next "
            f"available week {week_label(*rows[start].key)}.")

    min_acc, min_idx = suffix[start]
    atp = max(0.0, min_acc)
    result: dict[str, Any] = {
        "stage": stage,
        "source": snapshot.source,
        "snapshot_date": snapshot.snapshot_date.isoformat(),
        "snapshot_age_days": age,
        "horizon": {"first_week": week_label(*first), "last_week": week_label(*last)},
        "requested_week": week_label(*target),
        "evaluated_week": week_label(*rows[start].key),
        "available_to_promise": _num(atp),
        "min_accumulated_to_horizon": _num(min_acc),
        "limiting_week": week_label(*rows[min_idx].key),
    }
    if quantity is not None:
        result["quantity"] = _num(quantity)
        result["fits"] = quantity <= atp
        fit_idx = next((i for i in range(start, len(rows))
                        if max(0.0, suffix[i][0]) >= quantity), None)
        result["first_week_that_fits"] = (
            week_label(*rows[fit_idx].key) if fit_idx is not None else None)
        if fit_idx is None:
            warnings.append(
                f"{_num(quantity)} does not fit in any week up to the end of the "
                f"horizon ({week_label(*last)}).")
    result["weeks"] = [
        {
            "week": week_label(*r.key),
            "projection": _num(r.stages[stage].projection),
            "contracted": _num(r.stages[stage].contracted),
            "accumulated": _num(r.stages[stage].accumulated),
            "available_to_promise": _num(max(0.0, suffix[i][0])),
        }
        for i, r in enumerate(rows[start:start + weeks_ahead], start=start)
    ]
    result["warnings"] = warnings
    return result


MAX_CUSTOMER_WEEKS = 104


def check_customer_request(snapshot: Snapshot, stage: str,
                           requests: list[dict[str, Any]],
                           on: date | None = None) -> dict[str, Any]:
    """Yes/no availability for a customer, with NO quantities in the result.

    ``requests`` is a list of ``{"year", "week", "quantity"}``. Each week is
    answered on its own (``available``) with the minimum-to-horizon rule.
    ``available_for_full_request`` checks all weeks together: in chronological
    order every requested quantity is subtracted from its week to the end of
    the horizon before the next week is checked.
    """
    stage = (stage or "").strip().lower()
    if stage not in STAGES:
        raise AvailabilityError(f"Unknown stage {stage!r}: use one of {list(STAGES)}")
    if not requests:
        raise AvailabilityError("Give at least one week")
    if len(requests) > MAX_CUSTOMER_WEEKS:
        raise AvailabilityError(f"At most {MAX_CUSTOMER_WEEKS} weeks per request")
    wanted: dict[tuple[int, int], float] = {}
    for req in requests:
        try:
            key = (int(req["year"]), int(req["week"]))
            qty = float(req["quantity"])
        except (KeyError, TypeError, ValueError):
            raise AvailabilityError(
                "Each week needs integer `year` and `week` and a numeric `quantity`") from None
        if not 1 <= key[1] <= 53:
            raise AvailabilityError(f"Week {key[1]} out of range (1-53)")
        if qty <= 0:
            raise AvailabilityError("Every `quantity` must be greater than zero")
        wanted[key] = wanted.get(key, 0.0) + qty  # same week twice: add up

    rows = snapshot.weeks
    accumulated = [r.stages[stage].accumulated for r in rows]
    weeks_out = []
    full = True
    for key in sorted(wanted):
        qty = wanted[key]
        start = next((i for i, r in enumerate(rows) if r.key >= key), None)
        if start is None:  # beyond the horizon: cannot be promised
            weeks_out.append({"week": week_label(*key), "available": False})
            full = False
            continue
        alone = max(0.0, min(r.stages[stage].accumulated for r in rows[start:])) >= qty
        weeks_out.append({"week": week_label(*key), "available": alone})
        if max(0.0, min(accumulated[start:])) >= qty:
            for i in range(start, len(rows)):
                accumulated[i] -= qty
        else:
            full = False
    return {"stage": stage, "weeks": weeks_out, "available_for_full_request": full}


def parse_week_label(label: str) -> tuple[int, int]:
    """'2026-W07' -> (2026, 7)."""
    year, week = label.split("-W")
    return int(year), int(week)
