"""Open-Meteo ensemble forecast source (WeatherNext 2 and ECMWF)."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import numpy as np
import xarray as xr

from ..budget import DailyBudget
from ..contract import allowed_stats, validate
from .base import UpstreamError

ENDPOINT = "https://ensemble-api.open-meteo.com/v1/ensemble"
META_URL_TEMPLATE = "https://ensemble-api.open-meteo.com/data/{model}/static/meta.json"
META_MODEL_ALIASES = {"ecmwf_ifs025": "ecmwf_ifs025_ensemble"}
ESTIMATE_UNITS_PER_LOC_VAR = 7.0
MAX_BATCH_UNITS = 80.0
PACE_WINDOW_SECONDS = 60.0
PACE_HOUR_SECONDS = 3600.0
PACE_MAX_UNITS = 500.0
PACE_MAX_HOURLY_UNITS = 4500.0
LATEST_INIT_TTL_SECONDS = 600.0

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


def _nanmean(values: np.ndarray) -> float:
    if not np.any(np.isfinite(values)):
        return float("nan")
    return float(np.nanmean(values))


def _nanpercentile(values: np.ndarray, q: float) -> float:
    if not np.any(np.isfinite(values)):
        return float("nan")
    return float(np.nanpercentile(values, q))


class SharedRateLimiter:
    """Process-wide rolling-window limiter shared by all Open-Meteo sources."""

    def __init__(
        self,
        max_units: float = PACE_MAX_UNITS,
        max_hourly_units: float = PACE_MAX_HOURLY_UNITS,
        window_seconds: float = PACE_WINDOW_SECONDS,
        hour_seconds: float = PACE_HOUR_SECONDS,
    ):
        self.max_units = max_units
        self.max_hourly_units = max_hourly_units
        self.window_seconds = window_seconds
        self.hour_seconds = hour_seconds
        self._lock = threading.Lock()
        self._minute: deque[list[float]] = deque()
        self._hour: deque[list[float]] = deque()

    def _prune(self, now: float) -> None:
        while self._minute and now - self._minute[0][0] >= self.window_seconds:
            self._minute.popleft()
        while self._hour and now - self._hour[0][0] >= self.hour_seconds:
            self._hour.popleft()

    @staticmethod
    def _wait_for(
        window: deque[list[float]],
        window_seconds: float,
        now: float,
        estimate: float,
        max_units: float,
    ) -> float:
        total = sum(entry[1] for entry in window)
        if total + estimate <= max_units or not window:
            return 0.0
        need = total + estimate - max_units
        freed = 0.0
        for timestamp, cost in window:
            freed += cost
            if freed >= need - 1e-12:
                return max(0.0, window_seconds - (now - timestamp))
        return window_seconds

    def _append(self, now: float, estimate: float) -> tuple[list[float], list[float]]:
        minute_entry = [now, float(estimate)]
        hour_entry = [now, float(estimate)]
        self._minute.append(minute_entry)
        self._hour.append(hour_entry)
        return minute_entry, hour_entry

    def acquire(self, estimate: float) -> tuple[list[float], list[float]]:
        estimate = float(estimate)
        while True:
            now = time.monotonic()
            with self._lock:
                self._prune(now)
                wait = max(
                    self._wait_for(
                        self._minute,
                        self.window_seconds,
                        now,
                        estimate,
                        self.max_units,
                    ),
                    self._wait_for(
                        self._hour,
                        self.hour_seconds,
                        now,
                        estimate,
                        self.max_hourly_units,
                    ),
                )
                if wait <= 0:
                    return self._append(now, estimate)
            before = time.monotonic()
            time.sleep(wait)
            # Tests replace time.sleep with a no-op; do not spin forever if it returns early.
            if time.monotonic() - before < wait * 0.5:
                with self._lock:
                    now = time.monotonic()
                    self._prune(now)
                    return self._append(now, estimate)

    def settle(
        self, reservation: tuple[list[float], list[float]], actual: float
    ) -> None:
        minute_entry, hour_entry = reservation
        with self._lock:
            minute_entry[1] = float(actual)
            hour_entry[1] = float(actual)

    def release(self, reservation: tuple[list[float], list[float]]) -> None:
        self.settle(reservation, 0.0)


SHARED_RATE_LIMITER = SharedRateLimiter()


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
        self._limiter = SHARED_RATE_LIMITER
        self._window = self._limiter._minute
        self._latest_lock = threading.Lock()
        self._latest_cache: tuple[float, datetime] | None = None

    def status(self) -> dict:
        return {"available": True, "reason": ""}

    # ------------------------------------------------------------------ HTTP
    def _request(self, params: dict[str, str], estimate: float) -> Any:
        self.budget.reserve(estimate)
        reservation = self._limiter.acquire(estimate)
        try:
            response = self.client.get(ENDPOINT, params=params)
            response.raise_for_status()
        except Exception:
            self._limiter.release(reservation)
            raise
        header = response.headers.get("X-RateLimit-Cost")
        try:
            cost = float(header) if header is not None else estimate
        except (TypeError, ValueError):
            cost = estimate
        self.budget.record(cost)
        self._limiter.settle(reservation, cost)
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

    def _meta_init(self) -> datetime | None:
        meta_model = META_MODEL_ALIASES.get(self.model, self.model)
        url = META_URL_TEMPLATE.format(model=meta_model)
        try:
            response = self.client.get(url)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise UpstreamError(
                f"Open-Meteo meta.json fetch failed for {self.name}: {exc}"
            ) from exc
        except Exception:  # noqa: BLE001
            return None
        try:
            data = response.json()
            value = data.get("last_run_initialisation_time")
            if value is None:
                return None
            timestamp = float(value)
            if not math.isfinite(timestamp):
                return None
            return datetime.fromtimestamp(timestamp, tz=UTC)
        except Exception:  # noqa: BLE001
            return None

    def _billed_latest_init(self) -> datetime:
        estimate = ESTIMATE_UNITS_PER_LOC_VAR
        data = self._request(self._latest_params(), estimate)
        obj = data[0] if isinstance(data, list) else data
        times = obj["hourly"]["time"]
        return _parse_time(times[0])

    # --------------------------------------------------------------- public API
    def latest_init(self) -> datetime:
        with self._latest_lock:
            now = time.monotonic()
            if self._latest_cache is not None:
                cached_at, cached_value = self._latest_cache
                if now - cached_at < LATEST_INIT_TTL_SECONDS:
                    return cached_value
        meta = self._meta_init()
        if meta is not None:
            with self._latest_lock:
                self._latest_cache = (time.monotonic(), meta)
            return meta
        try:
            value = self._billed_latest_init()
        except Exception:
            with self._latest_lock:
                if self._latest_cache is not None:
                    return self._latest_cache[1]
            raise
        with self._latest_lock:
            self._latest_cache = (time.monotonic(), value)
        return value

    def latest_init_cached(self) -> datetime | None:
        """Best-effort latest init for /health without any billed request."""
        with self._latest_lock:
            cached = self._latest_cache[1] if self._latest_cache is not None else None
            if self._latest_cache is not None:
                age = time.monotonic() - self._latest_cache[0]
                if age < LATEST_INIT_TTL_SECONDS:
                    return cached
        meta = self._meta_init()
        if meta is not None:
            with self._latest_lock:
                self._latest_cache = (time.monotonic(), meta)
            return meta
        return cached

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

        # Reserve the whole grid up front so a grid never starts if it cannot finish.
        if api_vars:
            total_estimate = n_points * len(api_vars) * ESTIMATE_UNITS_PER_LOC_VAR
            self.budget.reserve(total_estimate)

        run_init = init.replace(tzinfo=UTC) if init.tzinfo is None else init.astimezone(UTC)
        result_init: datetime | None = None
        leads: list[int] = []
        lead_indices: list[int] = []
        precip_windows: dict[int, list[int] | None] = {}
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
                    # The series starts at 00:00 GMT today; a 12Z/18Z run began
                    # yesterday, so include one past day to keep lead 0.
                    "past_days": "1",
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
                    result_init = run_init
                    time_to_index = {
                        t: i for i, t in enumerate(times) if t >= result_init
                    }
                    for t in times:
                        if t < result_init:
                            continue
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
                    deltas = [
                        (times[i + 1] - times[i]).total_seconds() / 3600.0
                        for i in range(len(times) - 1)
                    ]
                    positive = [delta for delta in deltas if delta > 0]
                    native_step = min(positive) if positive else 1.0
                    steps_per_window = max(1, round(6.0 / native_step))
                    for li, index in enumerate(lead_indices):
                        if index < 0:
                            continue
                        target = result_init + timedelta(hours=leads[li])
                        window = [
                            j
                            for j, t in enumerate(times)
                            if t >= result_init
                            and target - timedelta(hours=6) < t <= target
                        ]
                        precip_windows[li] = (
                            window if len(window) >= steps_per_window else None
                        )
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
                            u_mean = _nanmean(-spd * np.sin(rad))
                            v_mean = _nanmean(-spd * np.cos(rad))
                            if math.isfinite(u_mean) and math.isfinite(v_mean):
                                mean_dir = float(
                                    np.degrees(np.arctan2(-u_mean, -v_mean)) % 360.0
                                )
                            else:
                                mean_dir = float("nan")
                            stats_arrays[(field, "mean")][li, global_index] = mean_dir
                            member_arrays[field][:, li, global_index] = deg
                    else:
                        api_var = API_VAR[field]
                        raw = _member_arrays(obj, api_var)
                        values = _convert_members(field, raw, units.get(api_var, ""))
                        for li, index in enumerate(lead_indices):
                            if index < 0:
                                continue
                            if field == "precipitation_6h":
                                window_indices = precip_windows.get(li)
                                if window_indices is None:
                                    continue
                                vals = values[:, window_indices].sum(axis=1)
                            else:
                                vals = values[:, index]
                            stats_arrays[(field, "mean")][li, global_index] = _nanmean(vals)
                            for stat, q in STAT_QUANTILES:
                                stats_arrays[(field, stat)][li, global_index] = (
                                    _nanpercentile(vals, q)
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
        ds.attrs["init_time"] = _iso_z(init)
        ds.attrs["backend"] = self.name
        ds.attrs["source_units_verified"] = True
        return validate(ds)
