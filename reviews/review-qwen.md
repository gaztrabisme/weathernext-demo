# Code review — demo/weathernext (internal WeatherNext demo)

Reviewer: Qwen (read-only review)
Scope: `SPEC.md`, `wndemo/sources/openmeteo.py`, `wndemo/sources/bigquery_wn3.py`,
`wndemo/budget.py`, `wndemo/cache.py`, `wndemo/tracker.py`, `wndemo/api.py`,
`wndemo/contract.py`, `wndemo/static/app.js` (plus `config.py`, `sources/base.py` for context).
The locked tests were not reviewed; they were only consulted to confirm that the proposed SQL
fix preserves the substrings the tests pin (`ST_INTERSECTS(geography`, `MOD(hours, 6) = 0`,
`UNNEST`).

Method notes: numerical paths were checked against the recorded fixtures (WN2: 6-hourly steps,
64 members; ECMWF ENS: 3-hourly steps, 51 members). Two runtime assumptions were verified against
the installed dependencies: starlette's `JSONResponse` serializes with `allow_nan=False`
(`starlette/responses.py:203`), and google-cloud-bigquery 3.47.2 populates
`total_bytes_processed` on a `QueryJobConfig(dry_run=True)` job, so the dry-run guard mechanism
in `fetch_grid` works with the real client.

## Checked and clean (no defect found)

- **Unit conversions** — `openmeteo.py:75-90` (Pa→hPa `/100`, km/h→m/s `/3.6`, K→°C `−273.15`,
  m→mm `×1000`, direction left in degrees) and `bigquery_wn3.py:295, 312-315` (Pa→hPa, K→°C,
  m→mm) are all correct and match the contract table.
- **Meteorological wind direction (FROM convention)** — `openmeteo.py:319-322` and
  `bigquery_wn3.py:275-277` both compute the circular mean correctly:
  `u = −spd·sin(deg)`, `v = −spd·cos(deg)`, mean dir `= degrees(arctan2(−ū, −v̄)) mod 360`.
  Member directions are stored per-member and the mean is a proper vector mean.
- **Great-circle distances and tracker logic** — haversine (`tracker.py:29-35`) is correct;
  the ring-mean depth criterion (0.8–1.2× ring, edge exclusion), 3×3 local-min test, greedy
  nearest-neighbour track linking with the lead-gap reset and the <2-point drop
  (`tracker.py:42-154`) are sound and deterministic.
- **Ensemble statistics** — mean and percentiles include the control member
  (`openmeteo.py:337-343`); `contract.py` STATS/`allowed_stats` are consistent
  (direction → mean-only).
- **Path safety of cache file names built from request parameters (focus area 4)** — no
  traversal is possible. `lat`/`lon` are coerced to `float` by FastAPI/pydantic before
  `point_path` (`api.py:272-273`; `cache.py:22-23, 34-38`) and float text cannot contain `/`;
  `run` is parsed to a `datetime` and rendered through `strftime` tokens (`cache.py:18-19`);
  backend names come from config, not from requests. (Naming-precision nits N4 below.)
- **Sync network calls vs. the event loop (focus area 3, partial)** — every endpoint is a sync
  `def`, so FastAPI runs it in the anyio threadpool; a slow upstream call does not block the
  event loop directly. (Resource-exhaustion nit N6 below.)
- **Budget reserve/record semantics** and the 429/413 exception handlers (`api.py:175-187`)
  behave as the SPEC describes.
- **ECMWF step detection** — the `factor` derivation from the native step
  (`openmeteo.py:280-287`) is correct for the 3-hourly ECMWF fixture.

## Findings

### BLOCKER

**B1. WeatherNext 3 SQL: `MOD(hours, 6) = 0` starves the 6-hour precipitation sum.**
`wndemo/sources/bigquery_wn3.py:187` vs. `wndemo/sources/bigquery_wn3.py:278-299` (loop at `:284`).

- **Defect.** The SQL keeps only rows whose `hours` is a multiple of 6. The Python side then
  computes `precipitation_6h` per cell as `sum(total_precipitation_1hr_{stat})` over
  `range(lead - 5, lead + 1)` — six consecutive hourly rows. With the MOD filter, only the row at
  `lead` exists, so `found` is set once and the "6-hour" accumulation is a single 1-hour value at
  every lead, for the mean and for all percentiles alike.
- **Failure scenario.** WN3 is enabled by config alone (`WN_BACKENDS=...,bigquery_wn3`, which the
  SPEC promises works with no code change). A user clicks Precipitation (or requests
  `GET /field?model=bigquery_wn3&field=precipitation_6h`): every lead reports roughly one-sixth of
  the true 6-hour accumulation, silently. The offline tests cannot catch this — they assert SQL
  substrings, not semantics, and no fixture exercises the real table.
- **Severity.** blocker (for the WeatherNext 3 path: the module ships "ready to enable" but is
  silently wrong for precipitation the moment it is enabled).
- **Fix (concrete, keeps the clause).** Compute the six-hour sums with a window function over the
  full hourly rows and apply `MOD(hours, 6) = 0` in the outermost query. Aliasing the windowed sums
  back to the original `total_precipitation_1hr_{stat}` column names lets the existing Python
  (`bigquery_wn3.py:278-299`) work unchanged — its range loop then finds exactly the row at
  `lead`, whose precip columns already hold the six-hour sums (×1000 → mm still applies).

```sql
-- Emitted only when precipitation_6h is in fields; other fields' stat columns pass through
-- unchanged at every level. Table/parameter names as in _build_sql.
WITH expanded AS (
  SELECT
    ST_X(ST_CENTROID(geography)) AS lon,
    ST_Y(ST_CENTROID(geography)) AS lat,
    init_time,
    f.hours AS hours,
    f.total_precipitation_1hr_mean AS precip_mean,
    f.total_precipitation_1hr_p10  AS precip_p10,
    f.total_precipitation_1hr_p25  AS precip_p25,
    f.total_precipitation_1hr_p50  AS precip_p50,
    f.total_precipitation_1hr_p75  AS precip_p75,
    f.total_precipitation_1hr_p90  AS precip_p90
    -- , <other requested fields' stat columns>
  FROM `proj.dataset.weathernext_3_0_0_0p1deg`, UNNEST(forecast) AS f
  WHERE init_time = @init
    AND ST_INTERSECTS(geography, ST_GEOGFROMTEXT(@bbox))
),
six_hour AS (
  SELECT
    lon, lat, init_time, hours,
    SUM(precip_mean) OVER w AS total_precipitation_1hr_mean,
    SUM(precip_p10)  OVER w AS total_precipitation_1hr_p10,
    SUM(precip_p25)  OVER w AS total_precipitation_1hr_p25,
    SUM(precip_p50)  OVER w AS total_precipitation_1hr_p50,
    SUM(precip_p75)  OVER w AS total_precipitation_1hr_p75,
    SUM(precip_p90)  OVER w AS total_precipitation_1hr_p90
    -- , <other requested fields' stat columns>
  FROM expanded
  WINDOW w AS (
    PARTITION BY lat, lon
    ORDER BY hours
    ROWS BETWEEN 5 PRECEDING AND CURRENT ROW
  )
)
SELECT lon, lat, init_time, hours,
       total_precipitation_1hr_mean, total_precipitation_1hr_p10,
       total_precipitation_1hr_p25, total_precipitation_1hr_p50,
       total_precipitation_1hr_p75, total_precipitation_1hr_p90
       -- , <other requested fields' stat columns>
FROM six_hour
WHERE MOD(hours, 6) = 0
ORDER BY lat, lon, hours
```

  Notes on the fix:
  - The clause is preserved verbatim (and so are the test-pinned substrings `ST_INTERSECTS(geography`,
    `MOD(hours, 6) = 0`, `UNNEST`).
  - `ROWS BETWEEN 5 PRECEDING AND CURRENT ROW` with `ORDER BY hours` yields exactly
    `hours ∈ [lead−5, lead]` because hours are consecutive integers per cell (per the SPEC). Use
    `RANGE BETWEEN 5 PRECEDING AND CURRENT ROW` instead if gaps in `hours` are ever possible.
  - The first retained lead (0 or 1) truncates to the rows available, matching the current Python
    truncation semantics (`found` logic).
  - Dry-run bytes are unaffected: `MOD` on a non-clustered column does not reduce the scan anyway,
    and the window stage needs all hourly rows.
  - Approximation to document: summing per-hour `p10…p90` is not the percentile of the 6-hour total
    (percentiles are not additive); the mean is exact. This matches the SPEC's
    "sum of the six 1-hour means" design, but the p-stat columns should be labelled approximate.
  - Minor hygiene while touching `_build_sql`: alias the UNNEST (`AS f`, as above) and qualify
    column references; drop the unused `geography` and `time` columns (see S4).

### SHOULD-FIX

**S1. WeatherNext 3 `fetch_point` builds a degenerate zero-area polygon → `/point` 500s.**
`wndemo/sources/bigquery_wn3.py:340-348` (bbox at `:345`), `:137-142` (WKT), `api.py:291-296`.

- **Defect.** `fetch_point` passes `(lon, lat, lon, lat)`, so `_job_config` builds
  `POLYGON((x y, x y, x y, x y, x y))` — zero area. `ST_GEOGFROMTEXT` of a zero-area polygon
  yields NULL, `ST_INTERSECTS(geography, NULL)` is NULL, and no rows match. Even if it parsed, an
  exact point only intersects a cell whose geometry contains that exact point; 0.1° cell centres
  sit on their own offsets, so an arbitrary click matches no cell.
- **Failure scenario.** WN3 enabled; user clicks the map → `/point` → empty dataset (no leads, no
  data vars) → `series()` falls back to `<field>_mean`, which also does not exist → `KeyError` at
  `api.py:295` → 500. (Or the query errors outright → also 500.)
- **Severity.** should-fix (gated backend, but part of the promised protocol).
- **Fix.** Query a half-cell box instead: `bbox = (lon - 0.05, lat - 0.05, lon + 0.05, lat + 0.05)`
  for 0.1° cells — no SQL change needed since it goes through `fetch_grid`, and `/point` reads
  `isel(lat=0, lon=0)` so the single-node coordinate label offset is harmless. Alternatively add a
  distance parameter and use `ST_DWITHIN(geography, ST_GEOGPOINT(@lon, @lat), 50)`.

**S2. `latest_init` runs a full unguarded BigQuery job on every run-less request and on `/health`.**
`wndemo/sources/bigquery_wn3.py:124-134` (SQL at `:126`); call sites `api.py:121, 203, 227`.

- **Defect.** `SELECT MAX(init_time) FROM <table>` is a full-column scan of the whole table, has
  no dry-run/byte guard (the guard exists only in `fetch_grid`, `:205-210`), and is never cached.
  It is invoked by `/health` once per backend per request (`api.py:203`), by `/runs`
  (`api.py:227`), and by every `/field`, `/point`, `/tracks`, `/download` request that omits
  `run` (`api.py:121`). For the Open-Meteo backends the same pattern means a real API request
  (plus latency and ~7 reserved units) per `/health` poll, per `/runs`, and per run-less request.
- **Failure scenario.** A dashboard polls `/health` every 30 s: each poll costs two Open-Meteo
  requests (and, if WN3 is enabled, two BigQuery jobs scanning the `init_time` column of every
  row). On a large table the unguarded MAX job could itself process gigabytes per call.
- **Severity.** should-fix.
- **Fix.** Cache `latest_init` per source with a short TTL (e.g. 15 min) and reuse it in
  `resolve_run`/`/health`/`/runs`; for BigQuery, route the MAX query through the same dry-run
  guard (or a `LIMIT`-free but guarded estimate) before running it.

**S3. The entire BigQuery result set is materialized in memory; `geography`/`time` are selected but unused.**
`wndemo/sources/bigquery_wn3.py:161-169` (columns), `:211-212` (`list(real_job.result())`).

- **Defect.** With the default bbox (100,5,125,25 at 0.1° cells, `config.py:30`) the query
  returns ~50,000 cells × ~61 retained leads ≈ 3M rows, each a `Row` with ~20 fields including a
  `GEOGRAPHY` object, all held in a Python list before xarray assembly. The 10 GB guard
  (`WN_BQ_MAX_BYTES`) caps bytes *scanned*, not result size. The `geography` column exists only
  for a fallback (`:222-227`) that can never fire — `ST_X`/`ST_Y` of a valid point is never NULL —
  and `time` is selected but never read by the Python.
- **Failure scenario.** WN3 enabled with default settings: one `/field` request pulls multiple GB
  of Row objects into the laptop's memory → swap/OOM, or a request that takes many minutes while
  holding a threadpool worker (see N6).
- **Severity.** should-fix.
- **Fix.** Drop `geography` and `time` from the SELECT. Better, bin to grid nodes in SQL
  (`AVG` of each stat per rounded lat/lon node, after the window sums for precipitation) — that
  cuts the row count by ~385× and moves the averaging work server-side; the Python cell-binning
  (`:246-250`) then becomes a lookup. At minimum, consume the job with `result(pages=...)` or
  `to_arrow()` instead of `list()`.

**S4. Budget and cache files are written concurrently with no locking and fixed temp names.**
`wndemo/budget.py:59-64` (fixed `budget.json.tmp`, `:64` replace), `:87-91` (unsynchronised
`self._used += units`), `wndemo/cache.py:77-80` (fixed `<name>.nc.tmp`, `:80` replace).

- **Defect.** The startup prefetch thread (`api.py:152-164`) and any number of request-handler
  threads (FastAPI threadpool) call `DailyBudget.record()` (once per chunked Open-Meteo request,
  `openmeteo.py:144`) and `cache.save_dataset()` at the same time. `record()` does an
  unsynchronised read-modify-write of `_used`, and both writers use a *fixed* `.tmp` path.
- **Failure scenario.** First page load while the startup prefetch is still fetching the default
  grid (the default grid takes minutes: 143 points, 48 chunked requests paced to ≤500 units/min):
  the user's `/field` misses the cache, fetches the same grid concurrently, and both threads
  finish around the same time. Thread A renames `grid.nc.tmp` → `grid.nc`; thread B, holding an
  open file descriptor to the old inode, calls `tmp.replace(path)` → `FileNotFoundError` → 500 to
  the user (or a crash logged as a prefetch error). Interleaved writes to `budget.json.tmp` can
  likewise produce a `FileNotFoundError`, or leave a torn `budget.json` that the next `_load`
  silently resets to 0 (`budget.py:42-45`) — undercounting usage and risking real Open-Meteo 429s.
  The lost-update race on `_used` alone means the persisted budget can undercount actual spend.
- **Severity.** should-fix.
- **Fix.** Add a `threading.Lock` to `DailyBudget` guarding `_refresh`/`reserve`/`record`/`_save`
  (single uvicorn worker, so a per-process lock suffices), and write temp files with unique names
  (`tempfile.mkstemp` in the target directory, or pid+thread suffix) before the atomic
  `Path.replace` — in both `budget.py:_save` and `cache.py:save_dataset`.

**S5. No single-flight for identical concurrent fetches → duplicated spend, write races, and a `_pace` crash.**
`wndemo/api.py:123-140` (`load_grid`: check-then-fetch with no lock),
`wndemo/sources/openmeteo.py:107` (per-instance pacing window), `:117-132` (`_pace`).

- **Defect.** Two threads requesting the same uncached run both pass the `path.is_file()` check
  and both run the full multi-minute fetch. The same `OpenMeteoEnsemble` instance is shared by all
  threads, so they also share its `_window` deque: `_pace` checks `not self._window` at `:122`
  and then indexes `self._window[0][0]` at `:124` — another thread's `_prune_window` `popleft`
  (`:114-115`) can empty the deque in between → `IndexError` → 500.
- **Failure scenario.** Two users open the demo simultaneously before the prefetch finishes: the
  full default grid (~3,000 estimated units) is fetched twice — ~6,000 of the 9,000 daily budget
  burned on duplicate data — both threads write the same `.nc.tmp` (see S4), and one may die in
  `_pace` with an `IndexError`.
- **Severity.** should-fix.
- **Fix.** Keep a dict of per-`(backend, init, fields)` locks (or events); the second caller
  waits and re-checks the cache instead of refetching. This also serialises `_pace`/`_window`
  access per source, removing the `IndexError` race.

**S6. Pacing windows are per-source, but the two Open-Meteo backends share one key/IP: combined rate can exceed 600/min.**
`wndemo/sources/openmeteo.py:19-20` (`PACE_MAX_UNITS = 500` per instance), `:107`, `:117-132`;
SPEC free-tier limit 600/min (`SPEC.md:13`).

- **Defect.** Each `OpenMeteoEnsemble` paces itself to ≤500 units/min independently. With the
  default `WN_BACKENDS=openmeteo_wn2,openmeteo_ecmwf_ens` (`config.py:10`), two independent
  pacers can jointly push ~1,000 units/min through the same Open-Meteo account/IP.
- **Failure scenario.** Startup prefetch runs WN2 while a user requests an ECMWF field (or a
  `/tracks` refinement hits ECMWF): both pacers are active; combined load exceeds 600/min;
  Open-Meteo returns 429; `raise_for_status()` (`openmeteo.py:138`) turns it into a 500 and the
  reserved units were already spent.
- **Severity.** should-fix.
- **Fix.** Share one pacing window across all Open-Meteo sources (module-level or injected pacer
  keyed by host/account), sized below 600 units/min; or lower `PACE_MAX_UNITS` per source so the
  sum stays under the cap.

**S7. Open-Meteo fetches ignore the requested `init`: an uncached historical run is silently served — and cached — as the current forecast.**
`wndemo/sources/openmeteo.py:242-251` (request params carry no init/time selector), `:369`
(`ds.attrs["init_time"]` = the response's own `result_init`); `wndemo/api.py:118-121`
(`resolve_run` accepts any ISO run), `:124` (cached under the *requested* init), `:258`
(`/field` echoes the *requested* run), `:353` (`/download` filename from the requested run).

- **Defect.** The Open-Meteo ensemble API always returns the current run; the adapter records the
  true init in `ds.attrs` but nothing reconciles it with the requested `init`. `api.py` accepts
  any parseable run, caches the result under that run's token, and reports it back as that run.
- **Failure scenario.** `GET /field?model=openmeteo_wn2&run=2026-12-17T00:00:00Z` (yesterday, not
  cached — e.g. after a cache cleanup, or via direct API use): today's forecast is fetched, saved
  as `20261217T00Z_grid.nc` (whose attrs contradict the filename), listed by `/runs`, returned by
  `/field` as `"run": "2026-12-17T00:00:00Z"`, and downloadable as yesterday's run. Persistently
  mislabelled data.
- **Severity.** should-fix (data integrity; the UI only offers cached+latest runs, but the API is
  open and `/runs` can list runs whose cache files later disappear).
- **Fix.** Either reject runs that are neither cached nor equal to `latest_init()` (400/404) in
  `resolve_run`, or have the source raise when `result_init` ≠ the requested `init`. Check the
  locked tests' fake sources before landing, since they may request arbitrary runs.

**S8. `/tracks` refinement is never cached: every call re-spends ~567 units per mean-track point.**
`wndemo/api.py:25` (`REFINE_ESTIMATE_UNITS = 600`), `:309-345` (refine loop),
`wndemo/tracker.py:157-171` (`refine` → `source.fetch_grid`, no cache).

- **Defect.** Each `/tracks` request refines every mean-track point through a fresh 2°×2° patch
  fetch (81 points × 1 var ≈ 567 estimated units, gate consistent with the real cost). Refinement
  results are not cached, so the spend repeats on every call. For BigQuery sources
  `budget_allows` returns True unconditionally (`api.py:143-145`), so refinement there is an
  uncapped per-point BQ query per call.
- **Failure scenario.** A 10-point mean track costs ~5,700 recorded units per `GET /tracks`.
  `app.js` calls `/tracks` on page load (`app.js:126`) and on every run change (`app.js:419`):
  two calls exhaust most of the 9,000 daily budget; subsequent Open-Meteo requests get 429 and
  the demo is dead for the day.
- **Severity.** should-fix.
- **Fix.** Cache refinement output per `(backend, init, coarse centre)` — e.g. persist the fine
  patch or the refined centres under a sidecar cache key and reuse it; alternatively cap the
  number of refined points per track, or make refinement opt-in via a query parameter.

### NITS

**N1. ECMWF `precipitation_6h` at lead 0 is truncated to a single 3-hour value.**
`wndemo/sources/openmeteo.py:332-334`: `start = max(0, index - factor + 1)` — at lead 0 only one
3-hourly value is summed, while every other lead sums `factor` values. Under either accumulation
convention the first timestamp's window is incomplete. Decide and document the convention (e.g.
use a forward window `values[0:factor]` at lead 0) or mark lead 0 missing for this field.

**N2. NaN in responses becomes a 500, not a null.** Verified: starlette's `JSONResponse` uses
`allow_nan=False` (`starlette/responses.py:203`). A BQ grid node with no matching cell stays NaN
(`bigquery_wn3.py:255`), and `/field` (`api.py:255`) or `/point` (`api.py:295-296`) will serialize
it → `ValueError` → 500. Sanitise NaN → `None` before building the JSON (or use a custom
response), so missing cells render as gaps instead of breaking the endpoint.

**N3. `/point` for `wind_direction_10m` silently returns the mean three times.**
`wndemo/api.py:291-296`: `series()` falls back to `<field>_mean` when `p10`/`p90` are absent, and
direction is mean-only (`contract.py:29-31`). The chart band degenerates to a line; users may read
the triple as real percentiles. Return nulls for the missing stats, or document the fallback.

**N4. Cache file names from coordinates use 6 significant digits; no finite/range validation.**
`wndemo/cache.py:22-23` (`:g`), `:34-38`. Two clicks within ~1e-6 relative of each other map to
the same `pt_<lat>_<lon>.nc`, and the second silently gets the first point's series. pydantic also
accepts `nan`/`inf` as float query params, producing `pt_nan_nan.nc` files (no traversal — see
"Checked and clean"). Use higher precision (e.g. `:.6f` or `repr`) and reject non-finite or
out-of-range lat/lon with 400.

**N5. `/tracks` is CPU- and network-heavy inside one sync handler.**
`wndemo/tracker.py:244-274` runs `find_centres` for the mean plus all 64 members across 61 leads
(seconds of pure Python/numpy), and `api.py:328-330` adds per-point network refinement. A few
concurrent `/tracks` calls can exhaust the default 40-token threadpool and stall `/health` and
everything else; likewise a cache-miss `/field` holds a worker for the whole multi-minute fetch.
Single-flight (S5) and caching (S8) reduce the exposure; consider capping member tracks or
computing tracks once per run in the background.

**N6. Compare overlay can plot two different runs.** `wndemo/static/app.js:365-371`: the
secondary `/point` request omits `run`, so the server resolves the second model's *latest* run
(`api.py:121`) while the primary uses the selected run. When they differ, the overlay compares
different forecast times. Pass `run: state.run` (or surface each response's `run` field in the
chart label).

**N7. `zip(..., strict=True)` crashes if the API returns fewer objects than locations.**
`wndemo/sources/openmeteo.py:254-261`: when `1 < len(objects) < len(chunk)`, `objects[:len(chunk)]`
does not pad, so the strict zip raises `ValueError` → unhandled 500. Pad with `None` and skip, or
raise a clear source-level error.

**N8. Wind arrows point upwind.** `wndemo/static/app.js:231-238`: the `↑` glyph rotated by the
FROM-direction points where the wind comes *from* — the wind-barb convention. The data pipeline
itself is correct (see "Checked and clean"); only the arrow semantics are ambiguous to a general
audience. Document the convention in the UI, or rotate by `deg + 180` if downwind arrows are
intended.

## Summary

One blocker (B1 — the WN3 SQL's `MOD(hours, 6) = 0` makes `precipitation_6h` structurally wrong;
a concrete keeping-the-clause fix is given) and eight should-fix items, concentrated in the
WeatherNext 3 path (S1–S3), concurrency (S4–S6), run labelling (S7), and budget burn (S8). The
numerical core — unit conversions, FROM-convention direction, ensemble statistics, great-circle
distances, tracker logic — is correct, and cache file names built from request parameters are not
traversable. The offline tests pass but cannot see any of the live-path defects above.

VERDICT: REVISE