"""FastAPI service for the WeatherNext internal demo."""

from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import cache, tracker
from .budget import BudgetExceeded, DailyBudget, QueryTooLarge
from .config import Settings
from .contract import FIELDS, UNITS, allowed_stats, validate
from .sources.bigquery_wn3 import BigQueryWN3
from .sources.openmeteo import OpenMeteoEnsemble

LOGGER = logging.getLogger("wndemo")
STATIC_DIR = Path(__file__).parent / "static"
REFINE_ESTIMATE_UNITS = 600.0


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

    def resolve_run(source, run: str | None) -> datetime:
        if run:
            return _parse_run(run)
        return _ensure_utc(source.latest_init())

    def load_grid(name: str, source, init: datetime, extra_field: str | None = None):
        path = cache.grid_path(cache_dir, name, init)
        if path.is_file():
            ds = validate(cache.load_dataset(path))
            if extra_field is None or _has_field(ds, extra_field):
                return ds
            fields = _fields_in_dataset(ds)
            if extra_field not in fields:
                fields.append(extra_field)
            fetched = validate(source.fetch_grid(init, settings.bbox, settings.grid_step, fields))
            cache.save_dataset(fetched, path)
            return fetched
        fields = list(settings.grid_fields)
        if extra_field and extra_field not in fields:
            fields.append(extra_field)
        fetched = validate(source.fetch_grid(init, settings.bbox, settings.grid_step, fields))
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

    app = FastAPI(title="WeatherNext internal demo", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.exception_handler(BudgetExceeded)
    async def budget_exceeded_handler(_request, exc: BudgetExceeded):
        message = str(exc) or "limit exceeded"
        if not message.startswith("daily Open-Meteo free budget reached"):
            message = f"daily Open-Meteo free budget reached: {message}"
        return JSONResponse(status_code=429, content={"detail": message})

    @app.exception_handler(QueryTooLarge)
    async def query_too_large_handler(_request, exc: QueryTooLarge):
        return JSONResponse(
            status_code=413,
            content={"detail": str(exc) or "BigQuery query would be too large"},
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
                try:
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
        init = resolve_run(source, run)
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
            "units": UNITS[field],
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
        init = resolve_run(source, run)
        path = cache.point_path(cache_dir, name, init, lat, lon)
        if path.is_file():
            ds = validate(cache.load_dataset(path))
            if not _has_field(ds, field):
                ds = validate(source.fetch_point(init, lat, lon, [field]))
                cache.save_dataset(ds, path)
        else:
            ds = validate(source.fetch_point(init, lat, lon, [field]))
            cache.save_dataset(ds, path)
        leads = [int(v) for v in ds["lead_hours"].values]

        def series(stat: str) -> list[float]:
            var = f"{field}_{stat}"
            if var not in ds.data_vars:
                var = f"{field}_mean"
            values = ds[var].isel(lat=0, lon=0).values
            return [float(v) for v in values]

        return {
            "model": name,
            "run": _iso_z(init),
            "field": field,
            "units": UNITS[field],
            "lead_hours": leads,
            "mean": series("mean"),
            "p10": series("p10"),
            "p90": series("p90"),
        }

    @app.get("/tracks")
    def tracks(model: str | None = None, run: str | None = None) -> dict:
        name, source = select_source(model)
        init = resolve_run(source, run)
        ds = load_grid(name, source, init)
        collection = tracker.tracks_for(ds)
        for feature in collection["features"]:
            if feature["properties"].get("kind") != "mean":
                continue
            refined_points = []
            for point_data in feature["properties"]["points"]:
                centre = tracker.Centre(
                    lat=float(point_data["lat"]),
                    lon=float(point_data["lon"]),
                    p_min=float(point_data["p_min"]),
                    depth=0.0,
                    lead_hours=int(point_data["lead_hours"]),
                )
                refined = centre
                try:
                    if budget_allows(source, REFINE_ESTIMATE_UNITS):
                        refined = tracker.refine(source, init, centre)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.info("refinement skipped: %s", exc)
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
        return collection

    @app.get("/download")
    def download(model: str | None = None, run: str | None = None) -> Response:
        name, source = select_source(model)
        init = resolve_run(source, run)
        load_grid(name, source, init)
        path = cache.grid_path(cache_dir, name, init)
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
