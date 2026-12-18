"""Shared test helpers. Imports of wndemo happen only inside functions."""

from __future__ import annotations

import copy
import importlib
import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import numpy as np
import xarray as xr

FIXTURES = Path(__file__).parent / "fixtures"
WORKSPACE = Path(__file__).resolve().parent.parent

INIT = datetime(2026, 12, 18, 0, 0, tzinfo=UTC)
STATS = ("mean", "p10", "p25", "p50", "p75", "p90")
UNITS = {
    "pressure_msl": "hPa",
    "wind_speed_10m": "m/s",
    "precipitation_6h": "mm",
    "temperature_2m": "°C",
}

_SYMBOL_MODULES = (
    "wndemo.budget",
    "wndemo.sources.base",
    "wndemo.sources.openmeteo",
    "wndemo.sources.bigquery_wn3",
    "wndemo.sources",
    "wndemo.contract",
    "wndemo.tracker",
    "wndemo.cache",
    "wndemo.api",
    "wndemo",
)


def sym(name: str):
    """Find a public symbol (exception class etc.) in the wndemo modules."""
    for modname in _SYMBOL_MODULES:
        try:
            mod = importlib.import_module(modname)
        except ImportError:
            continue
        if hasattr(mod, name):
            return getattr(mod, name)
    raise AssertionError(f"{name} not found in any of {_SYMBOL_MODULES}")


def load_settings():
    """Build Settings from the current environment (see report: ambiguity A1)."""
    for modname in ("wndemo.config", "wndemo.settings", "wndemo.api"):
        try:
            mod = importlib.import_module(modname)
        except ImportError:
            continue
        for fn in ("load_settings", "get_settings", "from_env"):
            if callable(getattr(mod, fn, None)):
                return getattr(mod, fn)()
        cls = getattr(mod, "Settings", None)
        if cls is not None:
            if callable(getattr(cls, "from_env", None)):
                return cls.from_env()
            return cls()
    raise AssertionError("no Settings loader found in wndemo.config/settings/api")


def parse_utc(text: str) -> datetime:
    d = datetime.fromisoformat(text)
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    return d.astimezone(UTC)


# ---------------------------------------------------------------- fixtures


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text())


def fixture_cost(name: str) -> float:
    for line in (FIXTURES / name).read_text().splitlines():
        if line.lower().startswith("x-ratelimit-cost"):
            return float(line.split(":", 1)[1])
    raise AssertionError("no cost header")


def members(hourly: dict, var: str) -> np.ndarray:
    """(member, time) float array: control first, then _memberNN in order."""
    keys = [var] + sorted(k for k in hourly if k.startswith(var + "_member"))
    return np.array([hourly[k] for k in keys], dtype=float)


def time_index(times: list[str], init: datetime, lead: int) -> int:
    return times.index((init + timedelta(hours=lead)).strftime("%Y-%m-%dT%H:%M"))


def synth_object(lat, lon, times, series: dict[str, np.ndarray], units: dict[str, str]):
    """Open-Meteo style object. series[var] has shape (n_members, n_times)."""
    hourly = {"time": list(times)}
    hunits = {"time": "iso8601"}
    for var, arr in series.items():
        for m in range(arr.shape[0]):
            key = var if m == 0 else f"{var}_member{m:02d}"
            hourly[key] = [float(x) for x in arr[m]]
            hunits[key] = units.get(var, "")
    return {
        "latitude": lat,
        "longitude": lon,
        "utc_offset_seconds": 0,
        "timezone": "GMT",
        "hourly_units": hunits,
        "hourly": hourly,
    }


def times_every(hours: int, n: int) -> list[str]:
    return [(INIT + timedelta(hours=hours * i)).strftime("%Y-%m-%dT%H:%M") for i in range(n)]


class OpenMeteoMock:
    """httpx.MockTransport handler that mimics ensemble-api.open-meteo.com."""

    def __init__(self, payload, cost: float = 9.0):
        self.payload = payload if isinstance(payload, list) else [payload]
        self.cost = cost
        self.requests: list[dict] = []

    def _pick(self, lat: float, lon: float) -> dict:
        for obj in self.payload:
            if abs(obj["latitude"] - lat) < 1e-6 and abs(obj["longitude"] - lon) < 1e-6:
                return copy.deepcopy(obj)
        obj = copy.deepcopy(self.payload[0])
        obj["latitude"], obj["longitude"] = lat, lon
        return obj

    def __call__(self, request: httpx.Request) -> httpx.Response:
        p = request.url.params
        lats = [float(x) for x in p["latitude"].split(",")]
        lons = [float(x) for x in p["longitude"].split(",")]
        want = [v for v in p.get("hourly", "").split(",") if v]
        self.requests.append(
            {
                "host": request.url.host,
                "path": request.url.path,
                "params": dict(p),
                "n_loc": len(lats),
                "vars": want,
            }
        )
        out = []
        for la, lo in zip(lats, lons, strict=True):
            obj = self._pick(la, lo)
            if want:
                keep = lambda k: k == "time" or any(
                    k == v or k.startswith(v + "_member") for v in want
                )
                obj["hourly"] = {k: v for k, v in obj["hourly"].items() if keep(k)}
                obj["hourly_units"] = {k: v for k, v in obj["hourly_units"].items() if keep(k)}
            out.append(obj)
        body = out[0] if len(out) == 1 else out
        return httpx.Response(200, json=body, headers={"X-RateLimit-Cost": str(self.cost)})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


def make_om(tmp_path, payload, model="google_weathernext2_ensemble", name="openmeteo_wn2",
            cost=9.0, limit=10000, budget_file="budget.json"):
    from wndemo.budget import DailyBudget
    from wndemo.sources.openmeteo import OpenMeteoEnsemble

    mock = OpenMeteoMock(payload, cost=cost)
    budget = DailyBudget(limit=limit, path=tmp_path / budget_file)
    src = OpenMeteoEnsemble(model=model, name=name, client=mock.client(), budget=budget)
    return src, mock, tmp_path / budget_file


# ---------------------------------------------------------------- datasets


def pressure_low(lat, lon, lead, centre=(15.0, 112.0), depth=20.0, sigma=3.0, move=2.0):
    """Gaussian low moving east by `move` degrees per 6 h. lat/lon broadcast."""
    clat = centre[0]
    clon = centre[1] + move * lead / 6.0
    d2 = (lat - clat) ** 2 + (lon - clon) ** 2
    return 1010.0 - depth * np.exp(-d2 / (2 * sigma**2))


def field_value(field, lat, lon, lead, pressure_fn=pressure_low):
    if field == "pressure_msl":
        return pressure_fn(lat, lon, lead)
    if field == "wind_speed_10m":
        return 10.0 + 0.1 * lat + 0.01 * lon + 0.01 * lead
    if field == "wind_direction_10m":
        return 270.0 + 0.0 * lat
    if field == "precipitation_6h":
        return 1.0 + 0.01 * lat + 0.0 * lon
    if field == "temperature_2m":
        return 25.0 + 0.1 * lat - 0.01 * lead + 0.0 * lon
    raise KeyError(field)


STAT_OFFSET = {"mean": 0.0, "p10": -2.0, "p25": -1.0, "p50": 0.0, "p75": 1.0, "p90": 2.0}


def build_dataset(lat, lon, leads, fields, init=INIT, backend="fake", pressure_fn=pressure_low,
                  n_members=0, verified=True):
    lat = np.asarray(lat, dtype=float)
    lon = np.asarray(lon, dtype=float)
    leads = np.asarray(leads, dtype=int)
    L, LA, LO = np.meshgrid(leads, lat, lon, indexing="ij")
    ds = xr.Dataset(coords={"lat": lat, "lon": lon, "lead_hours": leads})
    for f in fields:
        base = field_value(f, LA, LO, L, pressure_fn)
        stats = ("mean",) if f == "wind_direction_10m" else STATS
        for s in stats:
            ds[f"{f}_{s}"] = (("lead_hours", "lat", "lon"), base + STAT_OFFSET[s])
        if f == "pressure_msl" and n_members:
            mem = np.stack([base + 0.5 * m for m in range(n_members)])
            ds["pressure_msl_members"] = (("member", "lead_hours", "lat", "lon"), mem)
    ds.attrs["init_time"] = init.strftime("%Y-%m-%dT%H:%M:%SZ")
    ds.attrs["backend"] = backend
    ds.attrs["source_units_verified"] = verified
    return ds


def grid_axis(lo, hi, step):
    return np.arange(lo, hi + 1e-9, step)


class FakeSource:
    """In-memory ForecastSource producing a deterministic moving Gaussian low."""

    LEADS = (0, 6, 12, 18, 24)

    def __init__(self, name="fake", available=True, reason="", latest=INIT, raises=None,
                 pressure_fn=pressure_low):
        self.name = name
        self._available = available
        self._reason = reason
        self.latest = latest
        self.raises = raises
        self.pressure_fn = pressure_fn
        self.grid_calls: list[tuple] = []
        self.point_calls: list[tuple] = []

    def status(self):
        return {"available": self._available, "reason": self._reason}

    def latest_init(self):
        if not self._available:
            raise RuntimeError("unavailable source must not be queried")
        return self.latest

    def fetch_grid(self, init, bbox, step_deg, fields):
        if not self._available:
            raise RuntimeError("unavailable source must not be queried")
        self.grid_calls.append((init, tuple(bbox), step_deg, tuple(fields)))
        if self.raises is not None:
            raise self.raises
        lon_min, lat_min, lon_max, lat_max = bbox
        return build_dataset(
            grid_axis(lat_min, lat_max, step_deg), grid_axis(lon_min, lon_max, step_deg),
            self.LEADS, list(fields), init=init, backend=self.name, pressure_fn=self.pressure_fn,
        )

    def fetch_point(self, init, lat, lon, fields):
        if not self._available:
            raise RuntimeError("unavailable source must not be queried")
        self.point_calls.append((init, lat, lon, tuple(fields)))
        if self.raises is not None:
            raise self.raises
        return build_dataset([lat], [lon], self.LEADS, list(fields), init=init,
                             backend=self.name, pressure_fn=self.pressure_fn)


# ---------------------------------------------------------------- geography


def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def circ_diff(a, b):
    return abs((a - b + 180.0) % 360.0 - 180.0)


def direction_from_uv(speed: np.ndarray, deg: np.ndarray) -> float:
    """Meteorological direction (from) of the mean u/v vector built from members."""
    rad = np.radians(deg)
    u = np.mean(-speed * np.sin(rad))
    v = np.mean(-speed * np.cos(rad))
    return float(np.degrees(np.arctan2(-u, -v)) % 360.0)


# ---------------------------------------------------------------- BigQuery fake


class Row(dict):
    """Row usable by key or attribute, like google.cloud.bigquery Row."""

    def __getattr__(self, item):
        try:
            return self[item]
        except KeyError as exc:
            raise AttributeError(item) from exc


class FakeJob:
    def __init__(self, total_bytes=0, rows=None):
        self.total_bytes_processed = total_bytes
        self._rows = rows or []

    def result(self, *args, **kwargs):
        return list(self._rows)


def _is_dry(job_config, kwargs) -> bool:
    if kwargs.get("dry_run"):
        return True
    if isinstance(job_config, dict):
        return bool(job_config.get("dry_run"))
    return bool(getattr(job_config, "dry_run", False))


class FakeBQClient:
    """Fake BigQuery client: only `query(sql, job_config=None, **kw)` is used."""

    def __init__(self, rows, dry_bytes=1_000):
        self.rows = rows
        self.dry_bytes = dry_bytes
        self.dry_sql: list[str] = []
        self.real_sql: list[str] = []
        self.order: list[str] = []

    def query(self, sql, job_config=None, **kwargs):
        if _is_dry(job_config, kwargs):
            self.dry_sql.append(sql)
            self.order.append("dry")
            return FakeJob(total_bytes=self.dry_bytes)
        self.real_sql.append(sql)
        self.order.append("real")
        return FakeJob(total_bytes=self.dry_bytes, rows=self.rows)


def bq_rows(cells, hours):
    """Flat rows (one per cell x hour): documented columns, SI units.

    cells: list of (lat, lon, pressure_pa, u, v, speed, kelvin).
    """
    rows = []
    for lat, lon, pa, u, v, spd, kel in cells:
        for h in hours:
            r = {
                "init_time": INIT,
                "geography": f"POINT({lon} {lat})",
                "lat": lat,
                "lon": lon,
                "hours": h,
                "time": INIT + timedelta(hours=h),
                "total_precipitation_1hr_mean": 0.0001 * h,
            }
            for var, val in (
                ("mean_sea_level_pressure", pa),
                ("u_component_of_wind_10m", u),
                ("v_component_of_wind_10m", v),
                ("wind_speed_10m", spd),
                ("temperature_2m", kel),
            ):
                r[f"{var}_mean"] = val
                r[f"{var}_p10"] = val - (100.0 if var == "mean_sea_level_pressure" else 1.0)
                r[f"{var}_p25"] = val - 50.0 if var == "mean_sea_level_pressure" else val - 0.5
                r[f"{var}_p50"] = val
                r[f"{var}_p75"] = val + (50.0 if var == "mean_sea_level_pressure" else 0.5)
                r[f"{var}_p90"] = val + (100.0 if var == "mean_sea_level_pressure" else 1.0)
            for s in ("p10", "p25", "p50", "p75", "p90"):
                r[f"total_precipitation_1hr_{s}"] = 0.0001 * h
            rows.append(Row(r))
    return rows


def norm_sql(sql: str) -> str:
    return " ".join(str(sql).split())
