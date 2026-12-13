"""Sample availability snapshot for simulated mode: INVENTED numbers.

The weeks are generated relative to the current date every time the snapshot
is loaded (by default from 20 weeks before the current week to 80 weeks
after it), so the demo never expires. The numbers depend only on a fixed seed and
on the position of the week in that window, so the result relative to today
is always the same.

Rows use the same columns as an availability export (generic English
headers) and go through the same ``[availability.columns]`` mapping as a real
CSV file.
"""
from __future__ import annotations

import random
from datetime import date, timedelta
from typing import Any

from src import availability as av

SEED = 20260101
WEEKS_BEFORE = 20
WEEKS_AFTER = 80
HEADERS = [
    "year", "week",
    "lab_projection", "lab_contracted", "lab_cumulative",
    "greenhouse_gross_projection", "greenhouse_discount", "greenhouse_projection",
    "greenhouse_contracted", "greenhouse_cumulative",
    "nursery_gross_projection", "nursery_discount", "nursery_projection",
    "nursery_contracted", "nursery_cumulative",
]
# Weeks after the current week with a large invented nursery contract, so that
# some requests do not fit.
LARGE_NURSERY_CONTRACTS = {20: 95000, 21: 95000, 54: 95000}


def generate_rows(first_monday: date, weeks: int, current_index: int = WEEKS_BEFORE,
                  seed: int = SEED) -> list[dict[str, Any]]:
    """``weeks`` consecutive rows starting on the ISO week of ``first_monday``;
    row ``current_index`` is the current week. Values depend only on ``seed``
    and the row index, never on the date."""
    rng = random.Random(f"{seed}-snapshot")
    cumulative = {"lab": 140000.0, "greenhouse": 90000.0, "nursery": 60000.0}
    rows = []
    for i in range(weeks):
        iso = (first_monday + timedelta(weeks=i)).isocalendar()
        row: dict[str, Any] = {"year": iso.year, "week": iso.week}
        lab_proj = round(rng.uniform(52000, 78000), 2)
        lab_contr = int(rng.uniform(0.7, 1.1) * lab_proj)
        cumulative["lab"] += lab_proj - lab_contr
        row.update(lab_projection=lab_proj, lab_contracted=lab_contr,
                   lab_cumulative=round(cumulative["lab"], 2))
        for stage, low, high, loss, factor in (
                ("greenhouse", 38000, 61000, (0.06, 0.12), 0.6),
                ("nursery", 26000, 47000, (0.04, 0.09), 0.55)):
            gross = round(rng.uniform(low, high), 2)
            discount = round(gross * rng.uniform(*loss), 2)
            proj = round(gross - discount, 2)
            contr = int(rng.uniform(factor, 1.12) * proj)
            if stage == "nursery":
                contr += LARGE_NURSERY_CONTRACTS.get(i - current_index, 0)
            cumulative[stage] += proj - contr
            row.update({f"{stage}_gross_projection": gross, f"{stage}_discount": discount,
                        f"{stage}_projection": proj, f"{stage}_contracted": contr,
                        f"{stage}_cumulative": round(cumulative[stage], 2)})
        rows.append(row)
    return rows


def window_start(day: date, weeks_before: int = WEEKS_BEFORE) -> date:
    """Monday of the ISO week ``weeks_before`` weeks before the week of ``day``."""
    year, week, _ = day.isocalendar()
    return date.fromisocalendar(year, week, 1) - timedelta(weeks=weeks_before)


class SampleSnapshotProvider(av.AvailabilityProvider):
    """Generates the sample snapshot relative to today on every load."""

    def __init__(self, columns: dict[str, str], weeks_before: int = WEEKS_BEFORE,
                 weeks_after: int = WEEKS_AFTER, seed: int = SEED) -> None:
        self.columns = dict(columns)
        self.weeks_before = max(0, int(weeks_before))
        self.weeks_after = max(1, int(weeks_after))
        self.seed = seed

    def load(self) -> av.Snapshot:
        day = av.today()
        rows = generate_rows(window_start(day, self.weeks_before),
                             self.weeks_before + 1 + self.weeks_after,
                             current_index=self.weeks_before, seed=self.seed)
        weeks = av.parse_week_records(rows, HEADERS, self.columns)
        return av.Snapshot(weeks, day, "sample (invented numbers, weeks relative to today)")
