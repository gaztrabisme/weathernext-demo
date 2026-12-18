"""Persistent daily request-unit budget."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path


class BudgetExceeded(Exception):
    """Raised when a request would exceed the configured daily budget."""


class QueryTooLarge(Exception):
    """Raised when a BigQuery dry run exceeds the configured bytes limit."""


class DailyBudget:
    """Tracks request units used per UTC day and persists them as JSON."""

    def __init__(self, limit: float, path: str | Path):
        self.limit = limit
        self.path = Path(path)
        self._lock = threading.RLock()
        self._date = self._today()
        self._used = 0.0
        self._load()

    @staticmethod
    def _today() -> str:
        return datetime.now(UTC).date().isoformat()

    def _load(self) -> None:
        today = self._today()
        if not self.path.exists():
            self._date = today
            self._used = 0.0
            return
        try:
            data = json.loads(self.path.read_text())
            date = str(data.get("date_utc", ""))
            used = float(data.get("used", 0.0))
        except (OSError, ValueError, TypeError):
            self._date = today
            self._used = 0.0
            return
        if date != today:
            self._date = today
            self._used = 0.0
        else:
            self._date = today
            self._used = used

    def _refresh(self) -> None:
        today = self._today()
        if self._date != today:
            self._date = today
            self._used = 0.0

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"date_utc": self._date, "used": self._used}
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.",
            suffix=".tmp",
            dir=str(self.path.parent),
        )
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(json.dumps(payload))
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @property
    def date(self) -> str:
        with self._lock:
            self._refresh()
            return self._date

    @property
    def used(self) -> float:
        with self._lock:
            self._refresh()
            return self._used

    def reserve(self, units: float) -> None:
        """Check that `units` fit in today's budget without spending them."""
        with self._lock:
            self._refresh()
            if self._used + units > self.limit:
                remaining = max(self.limit - self._used, 0)
                raise BudgetExceeded(
                    f"daily Open-Meteo free budget reached "
                    f"(used {self._used:g} of {self.limit:g}, requested {units:g}, "
                    f"remaining {remaining:g})"
                )

    def record(self, units: float) -> None:
        """Record the actual cost of a request."""
        with self._lock:
            self._refresh()
            self._used += float(units)
            self._save()

    def snapshot(self) -> dict:
        with self._lock:
            self._refresh()
            return {"date": self._date, "used": self._used, "limit": self.limit}
