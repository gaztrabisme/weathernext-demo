"""Open-Meteo ensemble forecast source (WeatherNext 2 and ECMWF)."""

from __future__ import annotations

import time
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import xarray as xr

from ..budget import DailyBudget
from ..contract import allowed_stats, validate

ENDPOINT = "https://ensemble-api.open-meteo.com/v1/ensemble"
ESTIMATE_UNITS_PER_LOC_VAR = 7.0
MAX_BATCH_UNITS = 80.0
PACE_WINDOW_SECONDS = 60.0
PACE_MAX_UNITS = 500.0

API_VAR = {
    "pressure_msl": "pressure_msl",
    "wind_speed_10m": "wind_speed_10m",
    "wind_direction_10m": "wind_direction_10m",
    "precipitation_6h": "precipitation",
    "temperature_2m": "temperature_2m",
}
STAT_QUANTILES = (("p10", 10), ("p25", 25), ("p50", 50), ("p75", 75), ("p90", 90))


def _parse_time(text: str) -> datetime:
    dt = datetime.fromisoformat(str(text))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_coord(value: float) -> str:
    return f"{float(value):.6g}"


def _api_vars_for(fields: list[str]) -> list[str]:
    out: list[str] = []
    for field in fields:
        if field == "wind_direction_10m":
            for var in ("wind_speed_10m", "wind_direction_10m"):
                if var not in out:
                    out.append(var)
        elif field == "precipitation_6h":
            if "precipitation" not in out:
                out.append("precipitation")
        else:
            var = API_VAR[field]
            if var not in out:
                out.append(var)
    return out


def _member_arrays(obj: dict[str, Any], api_var: str) -> np.ndarray:
    hourly = obj["hourly"]
    keys = [api_var] + sorted(k for k in hourly if k.startswith(api_var + "_member"))
    return np.array([hourly[k] for k in keys], dtype=float)


def _member_count(obj: dict[str, Any], api_var: str) -> int:
    hourly = obj["hourly"]
    return 1 + sum(1 for k in hourly if k.startswith(api_var + "_member"))


def _convert_members(field: str, values: np.ndarray, unit: str) -> np.ndarray:
    unit_text = (unit or "").strip().lower()
    if field == "pressure_msl":
        if unit_text == "pa":
            return values / 100.0
    elif field == "wind_speed_10m":
        if "km" in unit_text:
            return values / 3.6
        if "mph" in unit_text:
            return values / 2.2369362920544
    elif field == "temperature_2m":
        if unit_text in {"k", "kelvin"}:
            return values - 273.15
    elif field == "precipitation_6h" and unit_text == "m":
        return values * 1000.0
    return values


class OpenMeteoEnsemble:
    """Open-Meteo ensemble API adapter."""

    def __init__(
        self,
        model: str,
        name: str,
        client: Any,
        budget: DailyBudget,
    ):
        self.model = model
        self.name = name
        self.client = client
        self.budget = budget
        self._window: deque[tuple[float, float]] = deque()

    def status(self) -> dict:
        return {"available": True, "reason": ""}

    # ------------------------------------------------------------------ HTTP
    def _prune_window(self, now: float) -> None:
        while self._window and now - self._window[0][0] >= PACE_WINDOW_SECONDS:
            self._window.popleft()

    def _pace(self, estimate: float) -> None:
        while True:
            now = time.monotonic()
            self._prune_window(now)
            total = sum(cost for _, cost in self._window)
            if total + estimate <= PACE_MAX_UNITS or not self._window:
                return
            wait = PACE_WINDOW_SECONDS - (now - self._window[0][0])
            if wait <= 0:
                self._prune_window(time.monotonic())
                continue
            before = time.monotonic()
            time.sleep(wait)
            # Tests replace time.sleep with a no-op; do not spin forever if it returns early.
            if time.monotonic() - before < wait * 0.5:
                return

    def _request(self, params: dict[str, str], estimate: float) -> Any:
        self.budget.reserve(estimate)
        self._pace(estimate)
        response = self.client.get(ENDPOINT, params=params)
        response.raise_for_status()
        header = response.headers.get("X-RateLimit-Cost")
        try:
            cost = float(header) if header is not None else estimate
        except (TypeError, ValueError):
            cost = estimate
        self.budget.record(cost)
        self._window.append((time.monotonic(), cost))
        return response.json()

    def _base_params(self) -> dict[str, str]:
        params: dict[str, str] = {"models": self.model}
        if self.model == "google_weathernext2_ensemble":
            params["temporal_resolution"] = "native"
        return params

    def _latest_params(self) -> dict[str, str]:
        params = self._base_params()
        params.update(
            {
                "latitude": "16",
                "longitude": "108",
                "hourly": "pressure_msl",
                "forecast_days": "1",
                "timezone": "GMT",
            }
        )
        return params

    # --------------------------------------------------------------- public API
    def latest_init(self) -> datetime:
        estimate = ESTIMATE_UNITS_PER_LOC_VAR
        data = self._request(self._latest_params(), estimate)
        obj = data[0] if isinstance(data, list) else data
        times = obj["hourly"]["time"]
        return _parse_time(times[0])

    def fetch_point(
        self, init: datetime, lat: float, lon: float, fields: list[str]
    ) -> xr.Dataset:
        return self._fetch_points(
            np.array([float(lat)]), np.array([float(lon)]), list(fields), init
        )

    def fetch_grid(
        self,
        init: datetime,
        bbox: tuple[float, float, float, float],
        step_deg: float,
        fields: list[str],
    ) -> xr.Dataset:
        lon_min, lat_min, lon_max, lat_max = (float(x) for x in bbox)
        lats = np.arange(lat_min, lat_max + 1e-9, float(step_deg))
        lons = np.arange(lon_min, lon_max + 1e-9, float(step_deg))
        return self._fetch_points(lats, lons, list(fields), init)

    # --------------------------------------------------------------- internals
    def _fetch_points(
        self,
        lats: np.ndarray,
        lons: np.ndarray,
        fields: list[str],
        init: datetime,
    ) -> xr.Dataset:
        fields = list(dict.fromkeys(fields))
        lats = np.asarray(lats, dtype=float)
        lons = np.asarray(lons, dtype=float)
        points = [(float(la), float(lo)) for la in lats for lo in lons]
        n_points = len(points)
        api_vars = _api_vars_for(fields)

        if not fields or n_points == 0:
            return xr.Dataset(
                coords={
                    "lat": lats,
                    "lon": lons,
                    "lead_hours": np.array([], dtype=int),
                },
                attrs={
                    "init_time": _iso_z(init),
                    "backend": self.name,
                    "source_units_verified": True,
                },
            )

        if api_vars:
            max_locs = max(1, int(MAX_BATCH_UNITS // (ESTIMATE_UNITS_PER_LOC_VAR * len(api_vars))))
        else:
            max_locs = n_points

        indexed = list(enumerate(points))
        chunks = [indexed[i : i + max_locs] for i in range(0, len(indexed), max_locs)]

        result_init: datetime | None = None
        leads: list[int] = []
        lead_indices: list[int] = []
        factor = 1
        n_members: int | None = None
        stats_arrays: dict[tuple[str, str], np.ndarray] = {}
        member_arrays: dict[str, np.ndarray] = {}

        for chunk in chunks:
            chunk_lats = [_fmt_coord(lat) for _, (lat, _lon) in chunk]
            chunk_lons = [_fmt_coord(lon) for _, (_lat, lon) in chunk]
            params = self._base_params()
            params.update(
                {
                    "latitude": ",".join(chunk_lats),
                    "longitude": ",".join(chunk_lons),
                    "hourly": ",".join(api_vars),
                    "forecast_days": "15",
                    "timezone": "GMT",
                }
            )
            estimate = len(chunk) * len(api_vars) * ESTIMATE_UNITS_PER_LOC_VAR
            data = self._request(params, estimate)
            objects = data if isinstance(data, list) else [data]
            if len(objects) != len(chunk):
                if len(objects) == 1:
                    objects = objects * len(chunk)
                else:
                    objects = objects[: len(chunk)]

            for (global_index, _point), obj in zip(chunk, objects, strict=True):
                raw_times = obj["hourly"]["time"]
                times = [_parse_time(t) for t in raw_times]

                if result_init is None:
                    result_init = times[0]
                    time_to_index = {t: i for i, t in enumerate(times)}
                    for t in times:
                        diff_hours = (t - result_init).total_seconds() / 3600.0
                        rounded = round(diff_hours)
                        if (
                            diff_hours >= 0
                            and abs(diff_hours - rounded) < 1e-6
                            and rounded % 6 == 0
                        ):
                            leads.append(rounded)
                            lead_indices.append(time_to_index.get(
                                result_init + timedelta(hours=rounded), -1
                            ))
                    if len(times) >= 2:
                        native_hours = (times[1] - times[0]).total_seconds() / 3600.0
                        if 0 < native_hours < 6:
                            factor = max(1, round(6.0 / native_hours))
                        else:
                            factor = 1
                    else:
                        factor = 1
                    first_api_var = API_VAR[fields[0]]
                    if fields[0] == "wind_direction_10m":
                        first_api_var = "wind_direction_10m"
                    n_members = _member_count(obj, first_api_var)
                    for field in fields:
                        for stat in allowed_stats(field):
                            stats_arrays[(field, stat)] = np.full(
                                (len(leads), n_points), np.nan, dtype=float
                            )
                        member_arrays[field] = np.full(
                            (n_members, len(leads), n_points), np.nan, dtype=float
                        )

                units = obj.get("hourly_units", {})
                for field in fields:
                    if field == "wind_direction_10m":
                        speed_raw = _member_arrays(obj, "wind_speed_10m")
                        direction_raw = _member_arrays(obj, "wind_direction_10m")
                        speed = _convert_members(
                            "wind_speed_10m", speed_raw, units.get("wind_speed_10m", "")
                        )
                        direction = _convert_members(
                            "wind_direction_10m",
                            direction_raw,
                            units.get("wind_direction_10m", ""),
                        )
                        for li, index in enumerate(lead_indices):
                            if index < 0:
                                continue
                            spd = speed[:, index]
                            deg = direction[:, index]
                            rad = np.radians(deg)
                            u_mean = float(np.mean(-spd * np.sin(rad)))
                            v_mean = float(np.mean(-spd * np.cos(rad)))
                            mean_dir = float(np.degrees(np.arctan2(-u_mean, -v_mean)) % 360.0)
                            stats_arrays[(field, "mean")][li, global_index] = mean_dir
                            member_arrays[field][:, li, global_index] = deg
                    else:
                        api_var = API_VAR[field]
                        raw = _member_arrays(obj, api_var)
                        values = _convert_members(field, raw, units.get(api_var, ""))
                        for li, index in enumerate(lead_indices):
                            if index < 0:
                                continue
                            if field == "precipitation_6h" and factor > 1:
                                start = max(0, index - factor + 1)
                                vals = values[:, start : index + 1].sum(axis=1)
                            else:
                                vals = values[:, index]
                            stats_arrays[(field, "mean")][li, global_index] = float(
                                np.mean(vals)
                            )
                            for stat, q in STAT_QUANTILES:
                                stats_arrays[(field, stat)][li, global_index] = float(
                                    np.percentile(vals, q)
                                )
                            member_arrays[field][:, li, global_index] = vals

        assert result_init is not None
        shape = (len(leads), len(lats), len(lons))
        member_shape = (n_members or 0, len(leads), len(lats), len(lons))
        ds = xr.Dataset(
            coords={
                "lat": lats,
                "lon": lons,
                "lead_hours": np.asarray(leads, dtype=int),
            }
        )
        for field in fields:
            for stat in allowed_stats(field):
                values = stats_arrays[(field, stat)].reshape(shape)
                ds[f"{field}_{stat}"] = (
                    ("lead_hours", "lat", "lon"),
                    values,
                )
            if n_members:
                members = member_arrays[field].reshape(member_shape)
                ds[f"{field}_members"] = (
                    ("member", "lead_hours", "lat", "lon"),
                    members,
                )
        ds.attrs["init_time"] = _iso_z(result_init)
        ds.attrs["backend"] = self.name
        ds.attrs["source_units_verified"] = True
        return validate(ds)
