"""FastAPI service for the WeatherNext internal demo."""

from __future__ import annotations

import copy
import logging
import math
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
import numpy as np
import xarray as xr
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import cache, tracker
from .budget import BudgetExceeded, DailyBudget, QueryTooLarge
from .config import Settings
from .contract import FIELDS, UNITS, allowed_stats, validate
from .sources.base import UpstreamError
from .sources.bigquery_wn3 import BigQueryWN3
from .sources.openmeteo import OpenMeteoEnsemble

LOGGER = logging.getLogger("wndemo")
STATIC_DIR = Path(__file__).parent / "static"
REFINE_ESTIMATE_UNITS = 600.0
MAX_REFINE_CALLS = 3

try:
    from google.api_core.exceptions import GoogleAPICallError as _GoogleAPICallError
except Exception:  # noqa: BLE001
    _GoogleAPICallError = None


def _sanitize_json(value):
    if isinstance(value, dict):
        return {key: _sanitize_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json(item) for item in value]
    if isinstance(value, (float, np.floating)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.bool_):
        return bool(value)
    return value


class SafeJSONResponse(JSONResponse):
    """JSON response that converts NaN and infinity to null."""

    def render(self, content) -> bytes:
        return super().render(_sanitize_json(content))


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _iso_z(value: datetime) -> str:
    return _ensure_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_run(text: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"invalid run timestamp: {text}") from exc
    return _ensure_utc(parsed)


def _fields_in_dataset(ds) -> list[str]:
    present = []
    for field in FIELDS:
        prefix = field + "_"
        if any(str(name).startswith(prefix) for name in ds.data_vars):
            present.append(field)
    return present


def _has_field(ds, field: str) -> bool:
    prefix = field + "_"
    return any(str(name).startswith(prefix) for name in ds.data_vars)


def _is_empty_dataset(ds) -> bool:
    return (
        int(ds.sizes.get("lead_hours", 0)) == 0
        or int(ds.sizes.get("lat", 0)) == 0
        or int(ds.sizes.get("lon", 0)) == 0
        or len(ds.data_vars) == 0
    )


def create_app(settings: Settings, sources: dict | None = None) -> FastAPI:
    cache_dir = Path(settings.cache_dir)
    budget = DailyBudget(
        limit=settings.daily_call_budget,
        path=cache_dir / "budget.json",
    )

    if sources is None:
        sources = {}
        shared_client = httpx.Client(timeout=60.0, trust_env=False)
        for name in settings.backends:
            if name == "openmeteo_wn2":
                sources[name] = OpenMeteoEnsemble(
                    model="google_weathernext2_ensemble",
                    name=name,
                    client=shared_client,
                    budget=budget,
                )
            elif name == "openmeteo_ecmwf_ens":
                sources[name] = OpenMeteoEnsemble(
                    model="ecmwf_ifs025",
                    name=name,
                    client=shared_client,
                    budget=budget,
                )
            elif name == "bigquery_wn3":
                sources[name] = BigQueryWN3(
                    project=settings.bq_project,
                    dataset=settings.bq_dataset,
                    max_bytes=settings.bq_max_bytes,
                )
    else:
        sources = dict(sources)

    order = [name for name in settings.backends if name in sources]
    for name in sources:
        if name not in order:
            order.append(name)
    default_model = order[0] if order else ""

    prefetch_errors: dict[str, str] = {}
    cache_locks: dict[str, threading.RLock] = {}
    cache_locks_guard = threading.Lock()

    def lock_for(path: Path) -> threading.RLock:
        key = str(path)
        with cache_locks_guard:
            lock = cache_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                cache_locks[key] = lock
            return lock

    def select_source(model: str | None) -> tuple[str, object]:
        name = model if model else default_model
        if name not in sources:
            raise HTTPException(status_code=400, detail=f"unknown model: {name}")
        source = sources[name]
        try:
            status = source.status()
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if not status.get("available", False):
            raise HTTPException(
                status_code=503,
                detail=status.get("reason") or f"backend {name} is unavailable",
            )
        return name, source

    def resolve_run(name: str, source, run: str | None) -> datetime:
        if not run:
            try:
                return _ensure_utc(source.latest_init())
            except (BudgetExceeded, QueryTooLarge):
                raise
            except Exception as exc:
                raise HTTPException(
                    status_code=503,
                    detail=f"could not determine latest run for {name}: {exc}",
                ) from exc
        init = _parse_run(run)
        if cache.grid_path(cache_dir, name, init).is_file():
            return init
        try:
            latest = _ensure_utc(source.latest_init())
        except (BudgetExceeded, QueryTooLarge):
            raise
        except Exception:  # noqa: BLE001
            latest = None
        if latest is not None and init == latest:
            return init
        cached = cache.list_cached_runs(cache_dir, name)
        cached_text = ", ".join(_iso_z(item) for item in cached) or "none"
        raise HTTPException(
            status_code=404,
            detail=(
                f"run {_iso_z(init)} is not cached; cached runs: {cached_text}"
            ),
        )

    def ensure_latest_for_fetch(
        name: str, source, init: datetime, what: str
    ) -> None:
        """Open-Meteo ignores init and always returns the current run."""
        if not isinstance(source, OpenMeteoEnsemble):
            return
        try:
            latest = _ensure_utc(source.latest_init())
        except (BudgetExceeded, QueryTooLarge):
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail=f"could not determine latest run for {name}: {exc}",
            ) from exc
        if _ensure_utc(init) != latest:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"{what} is not cached for run {_iso_z(init)}; "
                    f"Open-Meteo only serves the latest run ({_iso_z(latest)})"
                ),
            )

    def load_grid(name: str, source, init: datetime, extra_field: str | None = None):
        path = cache.grid_path(cache_dir, name, init)
        with lock_for(path):
            ds = None
            if path.is_file():
                ds = validate(cache.load_dataset(path))
                if extra_field is None or _has_field(ds, extra_field):
                    return ds
            if ds is not None:
                ensure_latest_for_fetch(name, source, init, f"field {extra_field}")
                fetched = validate(
                    source.fetch_grid(
                        init, settings.bbox, settings.grid_step, [extra_field]
                    )
                )
                if _is_empty_dataset(fetched):
                    return ds
                merged = xr.merge([ds, fetched], combine_attrs="override")
                merged.attrs = {**dict(ds.attrs), **dict(fetched.attrs)}
                validate(merged)
                if not _is_empty_dataset(merged):
                    cache.save_dataset(merged, path)
                return merged
            ensure_latest_for_fetch(name, source, init, "grid")
            fields = list(settings.grid_fields)
            if extra_field and extra_field not in fields:
                fields.append(extra_field)
            fetched = validate(
                source.fetch_grid(init, settings.bbox, settings.grid_step, fields)
            )
            if _is_empty_dataset(fetched):
                return fetched
            cache.save_dataset(fetched, path)
            return fetched

    def load_point(
        name: str,
        source,
        init: datetime,
        lat: float,
        lon: float,
        field: str,
    ):
        path = cache.point_path(cache_dir, name, init, lat, lon)
        with lock_for(path):
            ds = None
            if path.is_file():
                ds = validate(cache.load_dataset(path))
                if _has_field(ds, field):
                    return ds
            what = f"field {field} for point ({lat}, {lon})"
            if ds is not None:
                ensure_latest_for_fetch(name, source, init, what)
                fetched = validate(source.fetch_point(init, lat, lon, [field]))
                if _is_empty_dataset(fetched):
                    return ds
                merged = xr.merge([ds, fetched], combine_attrs="override")
                merged.attrs = {**dict(ds.attrs), **dict(fetched.attrs)}
                validate(merged)
                if not _is_empty_dataset(merged):
                    cache.save_dataset(merged, path)
                return merged
            ensure_latest_for_fetch(name, source, init, what)
            fetched = validate(source.fetch_point(init, lat, lon, [field]))
            if not _is_empty_dataset(fetched):
                cache.save_dataset(fetched, path)
            return fetched

    def budget_allows(source, units: float) -> bool:
        source_budget = getattr(source, "budget", None)
        if source_budget is None:
            return True
        try:
            source_budget.reserve(units)
        except BudgetExceeded:
            return False
        return True

    def load_unrefined_tracks(name: str, init: datetime, ds) -> dict:
        path = cache.tracks_path(cache_dir, name, init, refined=False)
        with lock_for(path):
            if path.is_file():
                try:
                    return cache.load_json(path)
                except (OSError, ValueError):
                    LOGGER.warning("could not read cached tracks %s", path)
            if "pressure_msl_mean" not in ds.data_vars:
                collection = {"type": "FeatureCollection", "features": []}
            else:
                collection = _sanitize_json(tracker.tracks_for(ds))
            if collection.get("features"):
                cache.save_json(collection, path)
            return collection

    def prefetch_default() -> None:
        if not default_model or default_model not in sources:
            return
        source = sources[default_model]
        try:
            status = source.status()
            if not status.get("available", False):
                return
            init = _ensure_utc(source.latest_init())
            load_grid(default_model, source, init)
        except Exception as exc:  # noqa: BLE001
            prefetch_errors[default_model] = f"startup prefetch failed: {exc}"
            LOGGER.warning("startup prefetch failed for %s: %s", default_model, exc)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        thread = threading.Thread(target=prefetch_default, daemon=True)
        thread.start()
        yield

    app = FastAPI(
        title="WeatherNext internal demo",
        lifespan=lifespan,
        default_response_class=SafeJSONResponse,
    )
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.exception_handler(BudgetExceeded)
    async def budget_exceeded_handler(_request, exc: BudgetExceeded):
        message = str(exc) or "limit exceeded"
        if not message.startswith("daily Open-Meteo free budget reached"):
            message = f"daily Open-Meteo free budget reached: {message}"
        return SafeJSONResponse(status_code=429, content={"detail": message})

    @app.exception_handler(QueryTooLarge)
    async def query_too_large_handler(_request, exc: QueryTooLarge):
        return SafeJSONResponse(
            status_code=413,
            content={"detail": str(exc) or "BigQuery query would be too large"},
        )

    def _upstream_response(detail: str) -> SafeJSONResponse:
        return SafeJSONResponse(status_code=502, content={"detail": detail[:240]})

    @app.exception_handler(httpx.HTTPStatusError)
    async def httpx_status_handler(_request, exc: httpx.HTTPStatusError):
        code = exc.response.status_code if exc.response is not None else "error"
        return _upstream_response(f"upstream HTTP {code}")

    @app.exception_handler(httpx.HTTPError)
    async def httpx_error_handler(_request, exc: httpx.HTTPError):
        return _upstream_response(f"upstream request failed: {type(exc).__name__}")

    @app.exception_handler(UpstreamError)
    async def upstream_error_handler(_request, exc: UpstreamError):
        return _upstream_response(str(exc))

    if _GoogleAPICallError is not None:

        @app.exception_handler(_GoogleAPICallError)
        async def google_error_handler(_request, exc):
            return _upstream_response(f"Google Cloud error: {type(exc).__name__}")

    @app.exception_handler(Exception)
    async def generic_error_handler(_request, exc):
        module = type(exc).__module__ or ""
        name = type(exc).__name__
        if module.startswith("google.") or name in {
            "GoogleAPICallError",
            "DefaultCredentialsError",
            "RefreshError",
        }:
            return _upstream_response(f"Google Cloud error: {name}")
        LOGGER.exception("unhandled error", exc_info=exc)
        return SafeJSONResponse(
            status_code=500, content={"detail": "internal server error"}
        )

    @app.get("/health")
    def health() -> dict:
        backends: dict[str, dict] = {}
        for name in order:
            source = sources[name]
            try:
                status = source.status()
            except Exception as exc:  # noqa: BLE001
                status = {"available": False, "reason": f"status failed: {exc}"}
            available = bool(status.get("available", False))
            reason = str(status.get("reason", ""))
            latest_run = None
            if available:
                cached_latest = getattr(source, "latest_init_cached", None)
                try:
                    if callable(cached_latest):
                        value = cached_latest()
                        latest_run = _iso_z(value) if value is not None else None
                    else:
                        latest_run = _iso_z(source.latest_init())
                except Exception:  # noqa: BLE001
                    latest_run = None
            if name in prefetch_errors:
                error = prefetch_errors[name]
                reason = f"{reason}; {error}" if reason else error
            backends[name] = {
                "available": available,
                "reason": reason,
                "latest_run": latest_run,
            }
            if name in prefetch_errors:
                backends[name]["prefetch_error"] = prefetch_errors[name]
        return {
            "default": default_model,
            "backends": backends,
            "budget": budget.snapshot(),
        }

    @app.get("/runs")
    def runs(model: str | None = None) -> dict:
        name, source = select_source(model)
        cached = set(cache.list_cached_runs(cache_dir, name))
        try:
            cached.add(_ensure_utc(source.latest_init()))
        except BudgetExceeded:
            raise
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("could not get latest init for %s: %s", name, exc)
        return {"model": name, "runs": [_iso_z(run) for run in sorted(cached)]}

    @app.get("/field")
    def field(
        model: str | None = None,
        run: str | None = None,
        field: str = "pressure_msl",
        stat: str = "mean",
        lead: int = 0,
    ) -> dict:
        name, source = select_source(model)
        if field not in UNITS:
            raise HTTPException(status_code=400, detail=f"unknown field: {field}")
        if stat not in allowed_stats(field):
            raise HTTPException(status_code=400, detail=f"unknown stat: {stat}")
        init = resolve_run(name, source, run)
        ds = load_grid(name, source, init, extra_field=field)
        var = f"{field}_{stat}"
        if var not in ds.data_vars:
            raise HTTPException(status_code=400, detail=f"field {field} stat {stat} unavailable")
        available_leads = [int(v) for v in ds["lead_hours"].values]
        if int(lead) not in available_leads:
            raise HTTPException(status_code=400, detail=f"lead_hours {lead} unavailable")
        values = ds[var].sel(lead_hours=int(lead)).values.tolist()
        return {
            "model": name,
            "run": _iso_z(init),
            "field": field,
            "stat": stat,
            "lead_hours": int(lead),
            "leads": available_leads,
            "units": UNITS[field],
            "source_units_verified": bool(ds.attrs.get("source_units_verified", False)),
            "lat": [float(v) for v in ds["lat"].values],
            "lon": [float(v) for v in ds["lon"].values],
            "values": values,
        }

    @app.get("/point")
    def point(
        model: str | None = None,
        run: str | None = None,
        lat: float = 15.0,
        lon: float = 112.0,
        field: str = "pressure_msl",
    ) -> dict:
        name, source = select_source(model)
        if field not in UNITS:
            raise HTTPException(status_code=400, detail=f"unknown field: {field}")
        if not math.isfinite(lat) or not math.isfinite(lon):
            raise HTTPException(status_code=400, detail="lat and lon must be finite numbers")
        lon_min, lat_min, lon_max, lat_max = (float(x) for x in settings.bbox)
        if not (lat_min <= lat <= lat_max and lon_min <= lon <= lon_max):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"lat/lon outside configured bbox "
                    f"(lon {lon_min}..{lon_max}, lat {lat_min}..{lat_max})"
                ),
            )
        init = resolve_run(name, source, run)
        ds = load_point(name, source, init, lat, lon, field)
        leads = [int(v) for v in ds["lead_hours"].values]

        def series(stat: str) -> list[float]:
            var = f"{field}_{stat}"
            if var not in ds.data_vars:
                var = f"{field}_mean"
            if var not in ds.data_vars:
                return [None for _ in leads]
            values = ds[var].isel(lat=0, lon=0).values
            return [float(v) for v in values]

        return {
            "model": name,
            "run": _iso_z(init),
            "field": field,
            "units": UNITS[field],
            "source_units_verified": bool(ds.attrs.get("source_units_verified", False)),
            "lead_hours": leads,
            "mean": series("mean"),
            "p10": series("p10"),
            "p90": series("p90"),
        }

    @app.get("/tracks")
    def tracks(
        model: str | None = None,
        run: str | None = None,
        refine: bool = False,
    ) -> dict:
        name, source = select_source(model)
        init = resolve_run(name, source, run)
        path = cache.tracks_path(cache_dir, name, init, refined=bool(refine))
        with lock_for(path):
            if path.is_file():
                try:
                    return cache.load_json(path)
                except (OSError, ValueError):
                    LOGGER.warning("could not read cached tracks %s", path)
            ds = load_grid(name, source, init)
            base = load_unrefined_tracks(name, init, ds)
            if not refine:
                return base
            ensure_latest_for_fetch(name, source, init, "track refinement")
            collection = copy.deepcopy(base)
            calls = 0
            budget_exhausted = False
            for feature in collection.get("features", []):
                if feature.get("properties", {}).get("kind") != "mean":
                    continue
                points = feature.get("properties", {}).get("points", [])
                refined_points = []
                for point_data in points:
                    refined = tracker.Centre(
                        lat=float(point_data["lat"]),
                        lon=float(point_data["lon"]),
                        p_min=float(point_data["p_min"]),
                        depth=0.0,
                        lead_hours=int(point_data["lead_hours"]),
                    )
                    if calls < MAX_REFINE_CALLS and not budget_exhausted:
                        if budget_allows(source, REFINE_ESTIMATE_UNITS):
                            calls += 1
                            try:
                                refined = tracker.refine(source, init, refined)
                            except Exception as exc:  # noqa: BLE001
                                LOGGER.info("refinement skipped: %s", exc)
                        else:
                            budget_exhausted = True
                    refined_points.append(
                        {
                            "lead_hours": int(point_data["lead_hours"]),
                            "lat": float(refined.lat),
                            "lon": float(refined.lon),
                            "p_min": float(refined.p_min),
                        }
                    )
                feature["properties"]["points"] = refined_points
                feature["geometry"]["coordinates"] = [
                    [p["lon"], p["lat"]] for p in refined_points
                ]
            collection = _sanitize_json(collection)
            if collection.get("features"):
                cache.save_json(collection, path)
            return collection

    @app.get("/download")
    def download(model: str | None = None, run: str | None = None) -> Response:
        name, source = select_source(model)
        init = resolve_run(name, source, run)
        load_grid(name, source, init)
        path = cache.grid_path(cache_dir, name, init)
        if not path.is_file():
            raise HTTPException(
                status_code=404,
                detail=(
                    f"grid for run {_iso_z(init)} is not cached "
                    "(the source returned no data)"
                ),
            )
        filename = f"{name}_{cache.init_token(init)}_grid.nc"
        return Response(
            content=path.read_bytes(),
            media_type="application/x-netcdf",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html")

    return app
