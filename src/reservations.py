"""Demo reservations: a LOCAL CSV file, never SAP.

When a customer accepts a quotation preview during a demo, its quantity is
written here so that later availability checks see less stock. A reservation
in week X reduces the accumulated balance from X to the end of the horizon.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from src.availability import AvailabilityError, Snapshot, WeekRow

FIELDS = ("timestamp", "card_code", "stage", "year", "week", "quantity",
          "quotation_preview_id")


@dataclass(frozen=True)
class Reservation:
    timestamp: str
    card_code: str
    stage: str
    year: int
    week: int
    quantity: float
    quotation_preview_id: str

    @property
    def key(self) -> tuple[int, int]:
        return (self.year, self.week)


class ReservationStore:
    """Append-only CSV of demo reservations."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> list[Reservation]:
        if not self.path.is_file():
            return []
        with open(self.path, encoding="utf-8", newline="") as fh:
            out = []
            for line, rec in enumerate(csv.DictReader(fh), start=2):
                try:
                    out.append(Reservation(
                        rec["timestamp"], rec["card_code"], rec["stage"],
                        int(rec["year"]), int(rec["week"]), float(rec["quantity"]),
                        rec["quotation_preview_id"]))
                except (KeyError, TypeError, ValueError):
                    raise AvailabilityError(
                        f"Demo reservations file {self.path.name}: bad line {line}") from None
            return out

    def add(self, card_code: str, stage: str, year: int, week: int, quantity: float,
            quotation_preview_id: str) -> Reservation:
        reservation = Reservation(datetime.now().isoformat(timespec="seconds"), card_code,
                                  stage, int(year), int(week), float(quantity),
                                  quotation_preview_id)
        new_file = not self.path.is_file()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            if new_file:
                writer.writerow(FIELDS)
            row = [getattr(reservation, f) for f in FIELDS]
            qty = reservation.quantity
            row[FIELDS.index("quantity")] = int(qty) if qty.is_integer() else qty
            writer.writerow(row)
        return reservation

    def reset(self) -> int:
        """Empty the file (header only). Returns how many reservations were removed."""
        removed = len(self.load())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "w", encoding="utf-8", newline="") as fh:
            csv.writer(fh).writerow(FIELDS)
        return removed


def apply_reservations(snapshot: Snapshot, reservations: list[Reservation]) -> Snapshot:
    """Effective availability: each reservation in week X is subtracted from the
    accumulated balance of its stage from X to the end of the horizon."""
    if not reservations:
        return snapshot
    rows: list[WeekRow] = []
    for row in snapshot.weeks:
        stages = dict(row.stages)
        for stage, figures in row.stages.items():
            reserved = sum(r.quantity for r in reservations
                           if r.stage == stage and r.key <= row.key)
            if reserved:
                stages[stage] = replace(figures, accumulated=figures.accumulated - reserved)
        rows.append(WeekRow(row.year, row.week, stages))
    return Snapshot(rows, snapshot.snapshot_date, snapshot.source)
