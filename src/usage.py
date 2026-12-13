"""Daily limit of customer availability checks: a LOCAL JSON file, never SAP.

The file holds {"YYYY-MM-DD": {"<customer key>": count}}; only the current day
is kept, older days are dropped on every write.
"""
from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path


class UsageError(ValueError):
    """Unreadable usage file."""


class DailyUsage:
    def __init__(self, path: str | Path, max_per_day: int) -> None:
        self.path = Path(path)
        self.max_per_day = int(max_per_day)

    def _load(self) -> dict[str, dict[str, int]]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            raise UsageError(f"Usage file {self.path.name} is not valid JSON") from None
        if not isinstance(data, dict):
            raise UsageError(f"Usage file {self.path.name} has an unexpected format")
        return data

    def count(self, key: str, day: date) -> int:
        return int(self._load().get(day.isoformat(), {}).get(key, 0))

    def allowed(self, key: str, day: date) -> bool:
        """True while ``key`` is under the daily limit (0 means no limit)."""
        return self.max_per_day == 0 or self.count(key, day) < self.max_per_day

    def record(self, key: str, day: date) -> int:
        """Add one check for ``key`` today and return the new count."""
        today = day.isoformat()
        counts = dict(self._load().get(today, {}))
        counts[key] = int(counts.get(key, 0)) + 1
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps({today: counts}, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)
        return counts[key]
