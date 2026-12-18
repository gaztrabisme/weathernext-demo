"""Forecast source protocol and shared source errors."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

import xarray as xr

from ..budget import BudgetExceeded, QueryTooLarge


class UpstreamError(Exception):
    """Raised when an upstream forecast provider fails."""


__all__ = ["BudgetExceeded", "ForecastSource", "QueryTooLarge", "UpstreamError"]


@runtime_checkable
class ForecastSource(Protocol):
    name: str

    def status(self) -> dict: ...

    def latest_init(self) -> datetime: ...

    def fetch_grid(
        self,
        init: datetime,
        bbox: tuple[float, float, float, float],
        step_deg: float,
        fields: list[str],
    ) -> xr.Dataset: ...

    def fetch_point(
        self,
        init: datetime,
        lat: float,
        lon: float,
        fields: list[str],
    ) -> xr.Dataset: ...
