# WeatherNext demo

A demo for testing Google DeepMind's WeatherNext forecasts. It starts a local web service
on port 8080 that shows ensemble forecasts over Vietnam and the South China Sea
from several backends, detects low-pressure (storm) centres, and serves the same
data over HTTP and NetCDF.

> **Not an official forecast.** Official warnings: [NCHMF](https://nchmf.gov.vn).
> / Không phải dự báo chính thức.

## Screenshots

WeatherNext 2 ensemble, run 19 Dec 2026 12Z. Mean sea-level pressure at the
start of the run:

![Mean sea-level pressure, WN2 ensemble mean, lead 0 h](docs/images/pressure-mean.jpg)

10 m wind speed at +72 h, with arrows showing the mean wind direction:

![10 m wind speed and direction at +72 h](docs/images/wind-72h.jpg)

Click a point on the map for its 15-day forecast: the ensemble mean line with
the p10–p90 band.

![Point forecast chart with p10–p90 band](docs/images/point-forecast.jpg)

Map tiles © OpenStreetMap contributors. Forecast data: Google DeepMind
WeatherNext (CC BY 4.0) via Open-Meteo (CC BY 4.0).

## Quick start

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run wndemo
```

Open <http://127.0.0.1:8080>.

`wndemo` binds to `127.0.0.1:8080` by default. Override with `--host`/`--port`
or with `WN_HOST`/`WN_PORT`.

The first request (and the startup background prefetch) calls Open-Meteo. A
coarse grid is cached under `./cache`; a run already in cache is never
refetched. The daily free-tier budget is persisted in `./cache/budget.json`.

## Configuration

Settings come from `WN_*` environment variables or an optional `.env` file in
the working directory. Copy `.env.example` to `.env` and edit as needed.

| Variable | Default | Meaning |
|---|---|---|
| `WN_BACKENDS` | `openmeteo_wn2,openmeteo_ecmwf_ens` | Comma list of backends; the first is the default model |
| `WN_HOST` | `127.0.0.1` | Bind address |
| `WN_PORT` | `8080` | Listen port |
| `WN_BBOX` | `100,5,125,25` | Grid bounds: `lon_min,lat_min,lon_max,lat_max` |
| `WN_GRID_STEP` | `2.0` | Grid spacing in degrees |
| `WN_GRID_FIELDS` | `pressure_msl,wind_speed_10m,wind_direction_10m` | Fields fetched with the coarse grid |
| `WN_DAILY_CALL_BUDGET` | `9000` | Daily Open-Meteo unit budget (free tier is 10,000/day, 5,000/hour, 600/minute) |
| `WN_CACHE_DIR` | `./cache` | NetCDF cache directory |
| `WN_BQ_PROJECT` | _(empty)_ | Google Cloud project for WeatherNext 3 |
| `WN_BQ_DATASET` | _(empty)_ | BigQuery dataset containing `weathernext_3_0_0_0p1deg` |
| `WN_BQ_MAX_BYTES` | `10000000000` | Maximum bytes allowed for a BigQuery query dry run |

Backend names:

- `openmeteo_wn2` — Google DeepMind WeatherNext 2 via Open-Meteo
  (`google_weathernext2_ensemble`)
- `openmeteo_ecmwf_ens` — ECMWF IFS ensemble via Open-Meteo (`ecmwf_ifs025`)
- `bigquery_wn3` — WeatherNext 3 through BigQuery (access-gated; see below)

## HTTP API

All endpoints return JSON unless noted. `model` defaults to the first backend in
`WN_BACKENDS`; `run` defaults to the backend's latest init time (ISO-8601 UTC,
e.g. `2026-12-18T00:00:00Z`).

- `GET /health` — backend availability, latest run, budget
- `GET /runs?model=` — cached runs plus the latest run
- `GET /field?model=&run=&field=&stat=&lead=` — a grid slice (`stat` is
  `mean`, `p10`, `p25`, `p50`, `p75`, or `p90`; `lead` is hours)
- `GET /point?model=&run=&lat=&lon=&field=` — point series with `mean`, `p10`,
  `p90`
- `GET /tracks?model=&run=&refine=` — storm-centre tracks as a GeoJSON
  FeatureCollection. Refinement is opt-in with `refine=true`: at most three
  refine calls are made per request, each reserved against the budget first,
  and refined and unrefined tracks are cached separately per backend/run.
- `GET /download?model=&run=` — the cached grid dataset as NetCDF3
  (`application/x-netcdf`)
- `GET /` — the web page

Errors: unknown model/field/stat → `400`; a run that is neither cached nor the
latest → `404` naming the cached runs (point-only cache files are not listed as
runs); unavailable backend → `503` with its reason; daily budget exhausted →
`429`; BigQuery dry run too large or missing a byte count → `413`; upstream
Open-Meteo or Google Cloud errors → `502`.

### Budget and pacing behaviour

The daily budget (`WN_DAILY_CALL_BUDGET`, persisted atomically in
`cache/budget.json`) is thread-safe. A grid reserves its whole estimated cost
before the first HTTP batch, so a grid never starts if it cannot finish.
Open-Meteo pacing is shared by every Open-Meteo backend in the process: one
limiter enforces at most 500 units per rolling minute and 4,500 units per
rolling hour. Each actual `X-RateLimit-Cost` is recorded after the response.
The same daily budget applies across backends.

### curl examples

```bash
curl http://127.0.0.1:8080/health

curl 'http://127.0.0.1:8080/runs?model=openmeteo_wn2'

curl 'http://127.0.0.1:8080/field?model=openmeteo_wn2&field=pressure_msl&stat=mean&lead=12'

curl 'http://127.0.0.1:8080/point?model=openmeteo_wn2&lat=16&lon=112&field=pressure_msl'

curl 'http://127.0.0.1:8080/tracks?model=openmeteo_wn2'

curl -o forecast.nc 'http://127.0.0.1:8080/download?model=openmeteo_wn2'
```

Fields and canonical units:

| Field | Unit |
|---|---|
| `pressure_msl` | hPa |
| `wind_speed_10m` | m/s |
| `wind_direction_10m` | degrees (direction the wind comes from) |
| `precipitation_6h` | mm |
| `temperature_2m` | °C |

### xarray example

```python
import xarray as xr

ds = xr.open_dataset("forecast.nc")
print(ds)
print(ds.attrs["init_time"], ds.attrs["backend"], ds.attrs["source_units_verified"])
# Grid slice for a single lead (lead_hours, lat, lon -> lat, lon):
mslp = ds["pressure_msl_mean"].sel(lead_hours=12)
print(mslp.min(), mslp.max())
# Point series at the nearest grid point:
pt = ds["pressure_msl_mean"].sel(lat=16.0, lon=112.0, method="nearest")
print(pt.values)
```

You can also read the NetCDF directly over HTTP:

```python
import io
import requests
import xarray as xr

response = requests.get(
    "http://127.0.0.1:8080/download",
    params={"model": "openmeteo_wn2"},
    timeout=60,
)
response.raise_for_status()
ds = xr.open_dataset(io.BytesIO(response.content))
print(ds)
```

## WeatherNext 3 (BigQuery)

WeatherNext 3 is switched on by configuration once Google grants access — no
code change is needed:

```bash
uv sync --extra wn3
gcloud auth application-default login
export WN_BQ_PROJECT=your-project
export WN_BQ_DATASET=your-dataset
export WN_BACKENDS=openmeteo_wn2,openmeteo_ecmwf_ens,bigquery_wn3
uv run wndemo
```

The adapter queries
`<project>.<dataset>.weathernext_3_0_0_0p1deg`, runs a dry run first and refuses
queries above `WN_BQ_MAX_BYTES` (HTTP `413`), averages 0.1° cells onto the
configured grid, and emits only 6-hourly leads. If the optional dependency or
default credentials are missing, the backend is reported unavailable by
`/health` (with a reason pointing at `gcloud auth application-default login`)
and the service still starts.

**Units caveat:** the WeatherNext 3 table's units are assumed to be SI (Pa,
m/s, m, K) and are converted to the canonical units above. This assumption is
flagged by `source_units_verified = False` in the dataset attrs until access
allows verifying the real table units.

## Docker

```bash
docker compose up --build
```

or without Compose:

```bash
docker build -t wndemo .
docker run --rm -p 8080:8080 -v "$PWD/cache:/app/cache" wndemo
```

Inside the container the server is bound to `0.0.0.0`. `compose.yaml` maps port
8080, mounts `./cache`, and loads `.env` when present (`env_file` is optional).
The container dependencies are installed with `uv sync --frozen --no-dev`.

## Tests

```bash
uv run pytest -q                  # acceptance suite, offline (recorded fixtures)
uv run pytest -q tests_regress    # regression tests for review findings
uv run pytest -m live -q          # one real Open-Meteo call
```

## Architecture notes

- `wndemo/sources/openmeteo.py` batches requests so each batch has an estimated
  weight of at most 80 units (locations × variables × 7.0), reserves the
  estimate against the daily budget before sending, records the real
  `X-RateLimit-Cost` header afterwards, and paces requests under 500 units per
  rolling minute.
- The coarse grid plus refinement around low-pressure centres keeps Open-Meteo
  usage within the free tier.
- Storm centres are 3×3 local minima at least 2 hPa below the mean pressure of
  the ring 0.8–1.2 × 500 km around them; tracks are linked greedily between
  consecutive 6-hour leads.
- Cached datasets are NetCDF3 files written with scipy under
  `<WN_CACHE_DIR>/<backend>/<init:%Y%m%dT%H>Z_<kind>.nc`.

## Attributions and disclaimer

- **Not an official forecast.** Official warnings: **NCHMF** — <https://nchmf.gov.vn>.
  / Không phải dự báo chính thức.
- Forecast data: Google DeepMind WeatherNext (CC BY 4.0) via Open-Meteo (CC BY 4.0);
  ECMWF IFS ensemble via Open-Meteo.
- Base map tiles: © OpenStreetMap contributors.
- WeatherNext 3 data: Google DeepMind (subject to Google Cloud terms and access).
