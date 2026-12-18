# WeatherNext internal demo: specification

Audience: an AI team evaluating WeatherNext, run on their own laptop.

## Goal
One command (`uv run wndemo`) starts a local web service on port 8080. It shows ensemble weather forecasts over Vietnam and the South China Sea from several backends, finds low-pressure (storm) centres, and serves the same data over HTTP. Backends can be swapped by configuration: WeatherNext 2 through Open-Meteo works now; WeatherNext 3 through BigQuery is switched on when Google grants access, with no code change.

## Measured constraints (18 Dec 2026)
- Open-Meteo `https://ensemble-api.open-meteo.com/v1/ensemble`, `models=google_weathernext2_ensemble`, `temporal_resolution=native`.
  - Returns 6-hourly steps; a JSON list (one object per location) when several comma-separated `latitude`/`longitude` values are sent.
  - Each object has `hourly.time` plus `<var>` (control) and `<var>_member01` … `<var>_member63` (64 members in all), with units in `hourly_units`.
- Each response header `X-RateLimit-Cost` gives the request's weight. Measured: about 6.86 units per location per variable for 15 days (1 loc × 5 vars × 15 d = 34.3; 10 loc × 1 var × 15 d = 68.6).
  - Free-tier limits: 10,000 units a day, 5,000 an hour, 600 a minute.
  - So a dense grid is impossible on the free tier: the design is a **coarse grid plus refinement around lows**.
- Open-Meteo units: `pressure_msl` hPa, `wind_speed_10m` km/h, `wind_direction_10m` degrees, `precipitation` mm (6-hour sum in native mode), `temperature_2m` °C.
- ECMWF baseline: the same endpoint with `models=ecmwf_ifs025` (ensemble). Measured 18 Dec: 51 members (control + `_member01`…`_member50`) and 3-hourly native steps; the adapter keeps 6-hourly steps and sums precipitation over each pair of 3-hour steps. Member count and step length are read from the response, not hard-coded.
- Recorded fixtures (real responses, 18 Dec 00Z, 3 points × 3 variables × 2 days) are in `tests/fixtures/`, with their headers.
- WeatherNext 3 BigQuery (documented, not yet accessible): table `<project>.<dataset>.weathernext_3_0_0_0p1deg`.
  - Columns: `init_time` TIMESTAMP, `geography` GEOGRAPHY (cell centre), `forecast` REPEATED RECORD with `time`, `hours` (1-hourly lead), and per variable `<var>_mean`, `_p10`, `_p25`, `_p50`, `_p75`, `_p90`.
  - Variables used: `mean_sea_level_pressure`, `u_component_of_wind_10m`, `v_component_of_wind_10m`, `wind_speed_10m`, `total_precipitation_1hr`, `temperature_2m`.
  - Units are assumed SI (Pa, m/s, m, K) and must be converted. This assumption is flagged in the code as unverified until access.

## Data contract (`wndemo/contract.py`)
A forecast for one backend and one run is an `xarray.Dataset`:
- Coordinates: `lat` (ascending, degrees N), `lon` (ascending, degrees E), `lead_hours` (int, multiples of 6, starting at 0 or 6).
- Attributes: `init_time` (ISO-8601 UTC string), `backend` (str), `source_units_verified` (bool).
- Fields (canonical names and units):

  | field | unit |
  |---|---|
  | `pressure_msl` | hPa |
  | `wind_speed_10m` | m/s |
  | `wind_direction_10m` | degrees, direction the wind comes from |
  | `precipitation_6h` | mm |
  | `temperature_2m` | °C |

- For each field present, data variables `<field>_<stat>` with dims (`lead_hours`, `lat`, `lon`), for stat in `mean`, `p10`, `p25`, `p50`, `p75`, `p90`.
  - Exception: `wind_direction_10m` has `mean` only, a circular mean computed from member u/v vectors, or from mean u/v for WN3.
- Optionally `<field>_members`, dims (`member`, `lead_hours`, `lat`, `lon`), when the backend has members.
- `validate(ds)` raises `ContractError` naming the first problem: missing attrs, wrong dims or order, unknown field, a missing stat, non-ascending coords, or lead not a multiple of 6. It returns `ds` when valid.
- Percentiles use `numpy.percentile` (linear) over all members, control included. The mean is the arithmetic member mean.

## Backends (`wndemo/sources/`)
`base.py` defines the protocol `ForecastSource`, with:
- `name: str`
- `status() -> dict`: `{"available": bool, "reason": str}`
- `latest_init() -> datetime`
- `fetch_grid(init, bbox, step_deg, fields) -> Dataset`
- `fetch_point(init, lat, lon, fields) -> Dataset` (a 1×1 grid)

All HTTP goes through an injectable `httpx.Client`, and BigQuery through an injectable client object, so tests run offline.

1. **`openmeteo.py`**: `OpenMeteoEnsemble(model, name, client, budget)`.
   - Registered names: `openmeteo_wn2` (model `google_weathernext2_ensemble`) and `openmeteo_ecmwf_ens` (model `ecmwf_ifs025`).
   - Builds the grid points from bbox and step, and sends batches whose estimated weight (locations × variables × 7.0, a conservative constant) stays ≤ 80 units each.
   - Before each request it asks the budget to reserve the estimate, and refuses with `BudgetExceeded` if over. After the request it records the real `X-RateLimit-Cost` header.
   - Paces itself to stay under 500 units per rolling minute.
   - Converts units, computes the statistics, and sets `source_units_verified=True`.
   - The run time is the first `hourly.time` value; `latest_init` is found with one cheap 1-location, 1-variable, 1-day call.
2. **`bigquery_wn3.py`**: `BigQueryWN3(project, dataset, client=None, max_bytes)`.
   - Without a client it lazily imports `google.cloud.bigquery`. If the import fails or default credentials are missing, `status()` is `available: False` with a reason naming `gcloud auth application-default login`. It never raises at import or at startup.
   - The query filters `init_time = @init` and `ST_INTERSECTS(geography, <bbox polygon>)`, unnests `forecast`, and keeps `MOD(hours, 6) = 0`.
   - A dry run runs first, and `QueryTooLarge` is raised if `total_bytes_processed > max_bytes`.
   - Cells (0.1°) are averaged onto the requested `step_deg` grid.
   - Units are converted (Pa→hPa, K→°C; precipitation: sum of the six 1-hour means, m→mm).
   - Direction comes from mean u/v; statistics come straight from the columns.
   - Sets `source_units_verified=False`.
3. **`budget.py`**: `DailyBudget(limit, path)`.
   - Persists `{date_utc, used}` as JSON.
   - `reserve(units)` raises `BudgetExceeded` when `used + units > limit`; `record(units)` adds actual usage.
   - Resets when the UTC date changes.

## Cache (`wndemo/cache.py`)
Datasets are stored as NetCDF at `<cache_dir>/<backend>/<init:%Y%m%dT%HZ>_<kind>.nc`, where kind is `grid` or `pt_<lat>_<lon>`. A run already in cache is never refetched.

## Storm centres (`wndemo/tracker.py`)
- `find_centres(mslp: DataArray[lat, lon], min_depth_hpa=2.0, ring_km=500) -> list[Centre]`. `Centre` has `lat`, `lon`, `p_min`, `depth`.
  - A centre is a grid-point local minimum (3×3) whose pressure is at least `min_depth_hpa` below the mean of the points between 0.8 and 1.2 × `ring_km` away.
  - Points on the grid edge are excluded.
- `link_tracks(centres_by_lead: dict[int, list[Centre]], max_step_km=400) -> list[Track]`.
  - Greedy nearest-neighbour linking from one 6-hour lead to the next, using great-circle distance.
  - A track ends when no centre lies within `max_step_km`.
  - Tracks shorter than 2 points are dropped.
- `refine(source, init, centre, half_width_deg=1.0, step_deg=0.25)`: fetches a small `pressure_msl` patch around a coarse centre and returns the refined `Centre`.
- `tracks_for(ds) -> dict`:
  - one set of tracks from `pressure_msl_mean`;
  - when `pressure_msl_members` exists, one set per member;
  - returned as GeoJSON FeatureCollection `LineString`s with properties `kind` (`mean`|`member`), `member` (int or null) and `points` (list of `{lead_hours, lat, lon, p_min}`).

## Service (`wndemo/api.py`, FastAPI; `wndemo/__main__.py` runs uvicorn)
Configuration comes from env or `.env`:
- `WN_BACKENDS` (comma list, default `openmeteo_wn2,openmeteo_ecmwf_ens`; the first is the default model)
- `WN_PORT=8080`
- `WN_BBOX=100,5,125,25` (lon_min, lat_min, lon_max, lat_max)
- `WN_GRID_STEP=2.0`
- `WN_GRID_FIELDS=pressure_msl,wind_speed_10m,wind_direction_10m`
- `WN_DAILY_CALL_BUDGET=9000`
- `WN_CACHE_DIR=./cache`
- `WN_BQ_PROJECT`, `WN_BQ_DATASET`, `WN_BQ_MAX_BYTES=10000000000`

`create_app(settings, sources=None)` lets tests inject fake sources.

Endpoints (JSON unless stated; `model` is a backend name and defaults to the first):
- `GET /health`:
  - `{"default": str, "backends": {name: {"available", "reason", "latest_run"}}, "budget": {"date", "used", "limit"}}`;
  - always 200, even when a backend is unavailable.
- `GET /runs?model=`: `{"model", "runs": [iso, …]}`, cached runs plus the latest.
- `GET /field?model=&run=&field=&stat=&lead=`: `{"model", "run", "field", "stat", "lead_hours", "units", "lat": [...], "lon": [...], "values": [[...]]}`.
  - `run` defaults to latest.
  - The grid is fetched on demand and cached. A field not in `WN_GRID_FIELDS` is fetched on request if the budget allows.
- `GET /point?model=&run=&lat=&lon=&field=`: `{"model", "run", "field", "units", "lead_hours": [...], "mean": [...], "p10": [...], "p90": [...]}`.
- `GET /tracks?model=&run=`: GeoJSON FeatureCollection (see tracker); mean-track centres are refined when the budget allows.
- `GET /download?model=&run=`: the cached grid Dataset as NetCDF (`application/x-netcdf`), readable by `xarray.open_dataset`.
- `GET /`: the page.

Errors:
- unknown model, field or stat → 400;
- backend unavailable → 503 with its reason;
- `BudgetExceeded` → 429 with `{"detail": "daily Open-Meteo free budget reached …"}`;
- `QueryTooLarge` → 413.

Startup prefetches the default backend's latest grid in a background thread. A failure there is logged and shown in `/health`, never crashes.

## Page (`wndemo/static/index.html`, plain JS, Leaflet vendored under `static/vendor/`)
- A fixed top banner reading: "Not an official forecast. Official warnings: NCHMF (nchmf.gov.vn). / Không phải dự báo chính thức."
- Side panel with:
  - model select (from `/health`, unavailable backends disabled with their reason as tooltip);
  - run select;
  - field radios;
  - stat radios (Mean, Spread = p90 − p10, p10, p90);
  - a "Compare ECMWF ensemble" checkbox.
- Map:
  - the grid drawn as coloured cells with a legend;
  - wind arrows on the wind field;
  - tracks drawn with the mean bold and members thin and grey.
- A lead slider from 0 to 360 h with play.
- Clicking the map shows a point chart (mean line, p10–p90 band; the second model overlaid when Compare is on).
- Footer: attribution "Forecast data: Google DeepMind WeatherNext (CC BY 4.0) via Open-Meteo (CC BY 4.0); ECMWF IFS ensemble via Open-Meteo" plus the fetch time.

## Not in this build
Hindcast scoring against IBTrACS, the WN3 per-member Zarr reader, and deployment to a shared server.
