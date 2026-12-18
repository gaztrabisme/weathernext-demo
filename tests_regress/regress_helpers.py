"""Helpers for the regression tests: an Open-Meteo world with a meta endpoint."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import numpy as np
import wn_helpers as h

OLDER = datetime(2026, 12, 18, 0, 0, tzinfo=UTC)
NEWER = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
WN2 = "openmeteo_wn2"


def hourly_times(start: datetime, n: int) -> list[str]:
    return [(start + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(n)]


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class World:
    """httpx handler: forecast endpoint (via OpenMeteoMock) plus meta.json.

    meta: a datetime (meta.json reports this run), "http500" or "connect" (meta fails).
    """

    def __init__(self, payload, meta):
        self.mock = h.OpenMeteoMock(payload)
        self.meta = meta
        self.meta_requests = 0

    @property
    def forecast_requests(self) -> list[dict]:
        return self.mock.requests

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("meta.json"):
            self.meta_requests += 1
            if self.meta == "connect":
                raise httpx.ConnectError("meta unreachable", request=request)
            if self.meta == "http500":
                return httpx.Response(500, json={"error": "boom"})
            return httpx.Response(
                200, json={"last_run_initialisation_time": self.meta.timestamp()}
            )
        return self.mock(request)


def make_source(tmp_path, payload, meta, model="google_weathernext2_ensemble", name=WN2):
    from wndemo.budget import DailyBudget
    from wndemo.sources.openmeteo import OpenMeteoEnsemble

    world = World(payload, meta)
    src = OpenMeteoEnsemble(
        model=model,
        name=name,
        client=httpx.Client(transport=httpx.MockTransport(world)),
        budget=DailyBudget(limit=100000, path=tmp_path / "om_budget.json"),
    )
    return src, world


def series_object(start: datetime, n: int, series: dict[str, np.ndarray], units: dict[str, str]):
    return h.synth_object(16.0, 108.0, hourly_times(start, n), series, units)
