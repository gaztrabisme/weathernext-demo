# Review of demo/weathernext (reviewer: Claude)

Scope: SPEC.md, wndemo/**/*.py, static/index.html, app.js, app.css (wind arrow only), README, Dockerfile, compose.yaml, .env.example, plus the recorded fixtures for data facts. Tests were not reviewed. I did not run the server. Findings marked "verified" were checked against the fixtures or the installed Starlette source. The rest are from reading the code, and each says so where it matters.

Paths are relative to `demo/weathernext/`.

## Blockers

### B1. Nothing prevents the same grid being fetched several times at once, which can burn the whole daily budget
- `wndemo/api.py:123-140` (`load_grid`), `:152-164` (`prefetch_default`), `:166-170`, `static/app.js:126`
- `load_grid` is check-then-fetch-then-write, with no lock per cache key. On a cold start the lifespan prefetch thread begins the default grid. The page then calls `/runs`, and `loadRuns()` fires `loadField()` and `loadTracks()` in parallel (`app.js:126`). Both hit `load_grid` for the same run before the file exists, so three fetches of the same grid run at once.
- Size of one grid: 13x11 = 143 points x 3 API vars (pressure, speed, direction) x about 6.9 = about 2,950 units. Three in parallel is about 8,850 units against a 9,000 budget. The `reserve` check runs per batch against `used`, which only grows as batches finish, so all three get through until the limit hits. All three then die mid-grid with 429. Nothing is cached, and the day's quota is gone.
- The same thing happens when the user picks a field that is not cached. `precipitation_6h` with stat "spread" sends two parallel `/field` calls (p90 and p10), each of which refetches the whole grid (see S1).
- Fix: keep a `dict[str, threading.Lock]` keyed by cache path in `create_app`. Take the lock, re-check `path.is_file()`, then fetch. Make the prefetch use the same function. Concurrent requests then wait for the first fetch and read its cache file.

### B2. `/tracks` refinement can spend thousands of units, takes tens of minutes, and is never cached
- `wndemo/api.py:309-345`, `wndemo/tracker.py:157-198`, `REFINE_ESTIMATE_UNITS = 600` at `api.py:25`
- The loop calls `tracker.refine` for every point of every mean track. Each call does `fetch_grid` on a 9x9 patch (half_width 1.0, step 0.25) = 81 points x 1 var x about 6.9 = about 556 units. It is 8 HTTP batches, because 80 // 7 = 11 locations fit in one batch, and each batch returns all 15 days. Only one lead's pressure is then used.
- `budget_allows(source, 600)` only checks that 600 units remain. A mean track of 20-40 points therefore costs 11k-22k units, so one `/tracks` call drains the budget down to about 600 remaining.
- The pacing limit is 500 units per minute, so each point takes at least about 1.1 minutes. A 30-point track means a request that hangs for 30+ minutes. `app.js` `fetch` has no timeout.
- Nothing is cached, so every page load, run change or model change repeats it. It also starves the grid fetches in B1.
- Fix, either of:
  - (a) Remove refinement from `/tracks` by default. Make it opt-in with `?refine=1`, limited to the first lead of each track, and cache the result under `cache/<backend>/<init>_tracks.json`.
  - (b) Bound it: at most N refine calls per request (for example 3), a per-request unit cap (for example 1,500), and a cached result per run.
- Also cache the un-refined `tracks_for` result. It runs 64 members x 61 leads of Python `find_centres` on every request.

### B3. NaN in any returned grid or series makes `/field` and `/point` return 500
- `wndemo/api.py:255`, `:296`; verified: Starlette's `JSONResponse` calls `json.dumps(..., allow_nan=False)` (`starlette/responses.py:203`).
- NaN is reachable with real data:
  - `fetch_grid` fills unset cells with `np.nan` (`openmeteo.py:294`).
  - A `None` in the Open-Meteo JSON becomes NaN through `np.array(..., dtype=float)`.
  - ECMWF precipitation at step 0 is typically null. The `factor > 1` path sums the window, so the lead-0 value is NaN.
  - Any `lead_index == -1` skip leaves NaN.
  - BigQuery leaves NaN wherever a cell or hour is missing (`bigquery_wn3.py:255`).
- Failure scenario: select Precipitation on ECMWF at +0 h, or any grid with one null. The response is `ValueError: Out of range float values are not JSON compliant`, so the page shows "Field error: HTTP 500".
- Fix: in the API, convert with `np.where(np.isfinite(a), a, None)` before `.tolist()`. In `app.js`, `loadField` already treats null as missing (`v !== null && isFinite(v)`), but `isFinite(null)` is true. Add `value === null` checks in `colourFor`, the tooltip and the arrows. Also use `np.nanpercentile` and `np.nanmean` over members in `openmeteo.py` so one null member does not blank the cell.

### B4. BigQuery: `fetch_point` builds a zero-area polygon, which BigQuery rejects
- `wndemo/sources/bigquery_wn3.py:340-348` and `:137-141`
- `fetch_point` passes bbox `(lon, lat, lon, lat)`. `_job_config` builds `POLYGON((x y, x y, x y, x y, x y))`. `ST_GEOGFROMTEXT` rejects it as a degenerate or duplicate-vertex polygon, so every click on the map fails once WN3 is enabled (500 from a BadRequest).
- Fix: in `fetch_point`, buffer by about 0.06 degrees. Then keep the cell nearest to (lat, lon) instead of averaging up to four cells: group by distance, or use `ORDER BY ST_DISTANCE(geography, ST_GEOGPOINT(@lon, @lat)) LIMIT 1` over the cells.

### B5. BigQuery precipitation is wrong (known issue). Concrete fix.
- `bigquery_wn3.py:187` (`AND MOD(hours, 6) = 0`) against `:278-299`.
- The Python sums `range(lead-5, lead+1)`, but SQL has already thrown away every row except hour = lead. So `total` is a single hour of precipitation, not six, and `precipitation_6h` is about 6x too low. This happens silently and `source_units_verified` is False, so it passes as plausible.
- Minimal fix: in `_build_sql`, drop the MOD filter when `"precipitation_6h" in fields`, and use `AND hours BETWEEN 0 AND 360` instead. The Python windowing and `leads` (filtered by `hour % 6 == 0`) then work unchanged, but 6x more rows come back.
- Better fix, doing the aggregation in SQL (also fixes the row-count problem in S6):
  ```sql
  SELECT
    ROUND(ST_Y(t.geography)/@step)*@step AS lat,
    ROUND(ST_X(t.geography)/@step)*@step AS lon,
    DIV(f.hours + 5, 6) * 6 AS lead,                      -- 1..6 -> 6, 0 -> 0
    COUNT(DISTINCT ST_ASTEXT(t.geography)) AS ncell,
    AVG(IF(MOD(f.hours,6)=0, f.mean_sea_level_pressure_mean, NULL)) AS mean_sea_level_pressure_mean,
    -- ... same pattern for each instantaneous column/stat ...
    SUM(f.total_precipitation_1hr_mean) / COUNT(DISTINCT ST_ASTEXT(t.geography)) AS total_precipitation_6h_mean
  FROM `p.d.weathernext_3_0_0_0p1deg` t, UNNEST(t.forecast) f
  WHERE t.init_time = @init
    AND ST_INTERSECTS(t.geography, ST_GEOGFROMTEXT(@bbox))
    AND f.hours BETWEEN 0 AND 360
  GROUP BY lat, lon, lead
  ```
  This is the cell-mean of the 6-hour sum, which is what the Python intends.
- Statistical caveat to document or fix: summing hourly `_p10/_p25/_p50/_p75/_p90` over six hours does not give the 6-hour-sum percentile. Only the `_mean` sum is exact. Either label the percentiles an approximation, or expose only `mean` for BigQuery precipitation.

## Should-fix

### S1. A new field refetches the whole grid, and run labels can be wrong
- `wndemo/api.py:127-134`
- When the cached grid lacks a requested field, `load_grid` refetches all existing fields plus the new one. For precipitation that is 4 API vars = about 3,900 units, of which 2,950 are re-buys. It then overwrites the cache.
- Fix: fetch only `[extra_field]`, `xr.merge`, validate and save.

### S2. The "init time" is not a model run
- `wndemo/sources/openmeteo.py:168-173`, `:265-266`
- Verified from fixtures: the `openmeteo_wn2_latest` response was received at "Date: Fri, 18 Dec 2026 14:12:33 GMT", yet `hourly.time[0]` is `2026-12-18T00:00`. Open-Meteo always starts the hourly series at 00:00 of the current day (no `past_days`); it does not report the run time.
- So `latest_init` is "today 00Z" regardless of which model run is behind the data. Consequences:
  - A grid fetched at 03:00 is cached as `...T00Z`, and later 06Z/12Z runs are never picked up that day (a run already cached is never refetched).
  - Shortly after 00:00, the data is still the previous run's, labelled with the new date.
  - Every lead is mislabelled by the offset between midnight and the real run.
  - The page's "Run (UTC)" selector and the attribution claim a real run.
- Fix:
  - Use Open-Meteo's model metadata for the true run time (`.../data/<domain>/static/meta.json` with `last_run_initialisation_time`; check the exact domain names for the ensemble API, I have not verified them against the live service). Zero cost.
  - Cache `latest_init` for 10-30 minutes (see S3).
  - Key the cache on the real run.
  - If the metadata is not usable, at least label the data as "valid from 00Z, run unknown".

### S3. `latest_init` is a billed network call in every `/health`, `/runs`, and run-less call
- `wndemo/api.py:118-121`, `:189-220`, `:222-232`; `openmeteo.py:168-173`
- Each call costs one request (about 6.4-7 units, 1 loc x 1 var). `/health` calls it for every available backend, and `/runs` calls it again. The page load makes about 3-4 such calls (about 25 units). The calls also queue behind `_pace`, so `/health` can be slow. For BigQuery, `latest_init` runs `SELECT MAX(init_time)` on every `/health`.
- Fix: memoise per source with a TTL (for example 15 minutes) and a lock. On failure, keep the last good value.

### S4. Rate-limit pacing, budget and window are not thread-safe, and the hourly limit is untracked
- `wndemo/sources/openmeteo.py:107`, `:113-146`; `wndemo/budget.py:76-91`
- Race conditions, all reachable with the three or more concurrent fetch threads from B1:
  - `_pace` does `sum(... for _ in self._window)` while another thread does `self._window.append`. "deque mutated during iteration" `RuntimeError` is possible.
  - `DailyBudget.record` does `self._used += cost` without a lock. Updates can be lost, and `_save` uses one fixed tmp name (`budget.json.tmp`). Two threads can both write the tmp file, one `replace` succeeds, and the second raises `FileNotFoundError`. That happens after Open-Meteo has charged for the request, so the data is thrown away. The same fixed-tmp collision applies to `cache.save_dataset` (`cache.py:77`) when two writers save the same grid.
  - The window is per `OpenMeteoEnsemble` instance, but both backends share one endpoint and one 600/min quota. WN2 + ECMWF threads can each run at 500/min, so about 1,000/min is possible.
  - The window records cost only after the response, so in-flight requests are invisible to other threads.
  - The 5,000/hour limit is not tracked at all. WN2 grid + ECMWF grid is about 5,900 units, so a model switch within the hour risks an upstream 429 mid-grid.
- Fix:
  - Put one module-level `RateLimiter` (a lock, plus a reserve-on-send window and an hourly window) shared by both sources and the budget.
  - Add `threading.Lock` to `DailyBudget`. Make `reserve` reserve in-flight units and `record` settle them.
  - Write temp files as `path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")`.
  - Honour `Retry-After` on 429 with a bounded retry.

### S5. A batch that fails mid-grid discards all previous batches
- `wndemo/sources/openmeteo.py:239-253`
- A 143-point grid is 48 requests (3 locations per request, because 80 // 21 = 3). If request 40 fails (429, timeout, `BudgetExceeded`), about 2,400 units of fetched data are dropped. The next try pays again.
- It also takes 6+ minutes at the self-imposed 500/min.
- Fix:
  - Pre-reserve the whole grid up front (`budget.reserve(total_estimate)`), so `BudgetExceeded` fires before spending anything.
  - Increase `MAX_BATCH_UNITS`, or size the batch by locations: the 600/min limit is on units per minute, and a larger batch spends the same units, so 3-per-request is just request-count overhead.
  - Consider persisting partial per-chunk results.
  - Map `httpx.HTTPStatusError` and `httpx.TransportError` to 502/503, not 500 (see S7).

### S6. BigQuery volume and cost guards
- `bigquery_wn3.py:182-189`, `:205-212`, `:218-319`
- `list(real_job.result())` holds every 0.1° cell x every 6-hour step as Python row objects. For the Vietnam/SCS bbox that is about 250 x 200 = 50,000 cells x 61 leads, about 3M rows. Then the nested loops run `groups x leads x fields x stats x cells` with `_row_get` calls (tens of millions). That means GBs of RAM and minutes of CPU in a request thread. Aggregating to the grid node in SQL (see B5) reduces it to 143 x 61 rows.
- `ORDER BY lat, lon, hours` sorts that whole result for no benefit. Drop it.
- The SELECT returns the raw `geography`, `init_time` and `time` columns that are never used.
- The cost guard is only the dry run. Real jobs have no `maximum_bytes_billed`, and `getattr(dry_job, "total_bytes_processed", 0) or 0` fails open if the attribute is missing. Set `QueryJobConfig(maximum_bytes_billed=self.max_bytes)` on the real job, and treat a missing dry-run value as an error.
- Billing is by scanned column bytes, and the `ST_INTERSECTS`/`MOD` predicates do not reduce it unless the table is clustered or partitioned that way. Every map click (`fetch_point`) can scan as much as a grid, and clicks go to new cache keys. Prefer serving WN3 points from the cached grid or members, or cap total BigQuery bytes per day.

### S7. BigQuery and Open-Meteo errors are not mapped, and credential status is expensive
- `bigquery_wn3.py:109-122`, `api.py:102-116`
- `status()` calls `_require_client()` on every request while the client is None. `google.auth.default()` on a machine with no ADC probes the GCE metadata server (multi-second timeouts) every time. So `/health`, `/runs` and `select_source` can each stall seconds when the WN3 backend is configured but credentials are missing. Cache the failure for 60 s or more.
- `status()` reports available when ADC exists but `WN_BQ_PROJECT` or `WN_BQ_DATASET` is empty. `self.table` then renders as `` `.dataset.weathernext_...` ``, which is a SQL error, surfacing later as 500. Return unavailable with a reason when either is empty.
- Credentials present but without access to the table gives `Forbidden`/`NotFound` -> 500. Map `google.api_core.exceptions.GoogleAPICallError` to 502/403 with the message.
- `httpx.HTTPStatusError` (429 from upstream, 400 for bad coordinates) and timeouts are unhandled in request paths -> plain-text 500. `app.js` shows "HTTP 500". Add `@app.exception_handler(httpx.HTTPError)`, returning 502 (429 -> 429 with `Retry-After`).

### S8. Slider range exceeds available leads, and wind arrows point the wrong way
- `static/index.html:50`, `static/app.js:404-405`
- The slider is `max="360"` and playback cycles `(lead + 6) % 366`, but Open-Meteo `forecast_days=15` at 6-hourly steps gives leads 0..354. Lead 360 returns 400 "lead_hours 360 unavailable", shown as "Field error" on every play loop and when the slider is at its right end. Fix: set the slider max from the leads in the first `/field` response (or expose `leads` in `/health` or `/runs`). Use `max=354`, or request `forecast_days=16`.
- `app.js:233`: `rotate(' + deg + 'deg)` on an up arrow "↑" where `deg` is the direction the wind comes from (the contract convention). The arrow therefore points toward the source, the opposite of flow, which is the usual convention. Rotate by `deg + 180`, or label the arrows "from".

### S9. Run selection accepts runs the backend cannot serve
- `wndemo/api.py:118-121`, `wndemo/cache.py:41-52`, `openmeteo.py:182-192`
- `OpenMeteoEnsemble.fetch_*` ignore `init`. They always return the current forecast and label the dataset with that response's own `init_time`. The API stores the file under the requested run and returns `run` as the requested label.
- Any `run=` the client sends (or any run listed by `/runs` because only a `pt_*.nc` point file exists for it) makes the server buy the current forecast and cache it under the wrong run. `list_cached_runs` globs all `*.nc`, so point-only runs appear in the page's run selector. For BigQuery, a run with no rows gives an empty dataset (zero leads) that is cached permanently, and the API then returns 400 for every lead.
- Fix: for Open-Meteo, refuse with 400/404 when `requested != latest`, unless the grid is cached. In `list_cached_runs`, list only runs having a `_grid.nc`. In BigQuery, raise on zero rows.

### S10. Unvalidated `/point` coordinates, and map longitude not wrapped
- `wndemo/api.py:268-276`, `static/app.js:358-362`
- `lat` and `lon` are plain `float` (`nan`, `inf`, `lat=500`, `lon=472` all pass). `event.latlng.lng` in Leaflet is not wrapped, so panning past the antimeridian or a world copy sends lon values like 472. Upstream returns 400, which becomes a 500 (S7). The `nan` and `inf` cases also create odd cache filenames.
- Each unique valid coordinate creates a new cache file and spends units. A loop over coordinates could drain the budget (small, but unbounded).
- Fix: `lat: float = Query(..., ge=-90, le=90)`, `lon: float = Query(..., ge=-180, le=360)` (reject NaN with `allow_inf_nan=False`). In JS, `map.wrapLatLng(event.latlng)`. Consider snapping points to the 0.25° model grid for the cache key.

### S11. ECMWF precipitation step handling assumes constant 3-hour steps
- `wndemo/sources/openmeteo.py:280-287`, `:332-334`
- `factor` comes from `times[1] - times[0]` only. The recorded fixture is 2 days only. The ECMWF ensemble is normally 3-hourly to about 144 h and 6-hourly after, in which case each step beyond that is already a 6 h sum, and the code sums two of them: 12 h of precipitation labelled 6 h. This is not verifiable offline. I did not call the live API.
- Fix: compute the step per index (`dt = times[index] - times[index-1]`) and sum only the steps whose end time lies in `(lead-6, lead]`. Add a live test around the 144 h boundary.

### S12. Back end and front end gaps
- `app.js:110-113`: `state.model = health.default` even when that backend is unavailable (for example WN3 listed first without credentials), which is a disabled `<option>`. The page then dies with "Startup error: <reason>". Choose the first available backend.
- `app.js:362-371`: the second model's `/point` call has no `run`, so it overlays the second model's latest, not the same run. The x scale uses only `primary.lead_hours`.
- Stat radios p10 and p90 with the wind direction field return 400 "unknown stat" (direction has only `mean`). Disable these radios when direction is selected.
- Playback: `setInterval` (900 ms) fires `loadField` with no abort, so out-of-order responses can overwrite a newer frame, and slow frames pile up. Track a request counter and ignore stale replies, or wait for the previous frame before advancing. For spread frames, each tick is 2 + 2 requests.
- `api.py:175-180`: the error text is only prefixed. Fine, but `BudgetExceeded` raised inside `/runs` is re-raised (OK).
- Attribution in `index.html:62` is static. When the selected model is `bigquery_wn3`, the footer still cites "WeatherNext via Open-Meteo (CC BY 4.0)", which is wrong for WN3 (different licence and terms). Also `source_units_verified=False` is never surfaced by `/field` or the page. Return it, and show a "units unverified" badge for WN3.
- `compose.yaml:4`: `"8080:8080"` publishes on all host interfaces, so on a laptop the API is reachable from the LAN. The API is unauthenticated, spends the Open-Meteo quota and (with WN3) BigQuery bytes. Use `"127.0.0.1:8080:8080"`.
- The Docker image does not install the `wn3` extra (`uv sync --frozen --no-dev`), and no ADC is mounted, so `bigquery_wn3` can never become available in the container as documented. Add `--extra wn3` (or a build arg) and document mounting `~/.config/gcloud` read-only.

## Nits (each hides a small bug)

- `api.py:123-140` and `config.py`: the grid cache path ignores bbox, step and field set. Changing `WN_BBOX` or `WN_GRID_STEP` silently serves stale grids of the old shape. Put a short hash of `(bbox, step)` into the file name, or validate on load.
- `openmeteo.py:255-259`: a mismatched number of response objects is "fixed" by duplicating or truncating (`objects * len(chunk)`). That hides upstream faults as data. Raise instead.
- `openmeteo.py:291`: `n_members` comes from the first field only; a different member count for another variable would raise a shape error. Check all fields.
- `openmeteo.py:128-132`: the early-return guard in `_pace` ("if sleep returned early, stop waiting") defeats pacing if `time.sleep` is interrupted. Fine for tests, but loop on `time.monotonic()` rather than trusting one sleep.
- `tracker.py:241-274`: `tracks_for` raises `KeyError` (500) if `pressure_msl` is not in `WN_GRID_FIELDS`. Return an empty collection, or 400.
- `api.py:347-358`: `/download` reads the whole file into memory (`read_bytes`), and does not block the loop because it is a sync handler, so only a size note. Use `FileResponse`.
- `api.py:62-65`, `budget.py`: two uvicorn workers or two processes sharing `cache/budget.json` would race. Fine for a single-process demo, but README should say "single process".
- `bindTooltip(...)` in `app.js:191` and `:264,:275` takes HTML strings. Current inputs are server-validated field names, units and `Number()`-ed values, so there is no exploitable XSS today. Option labels and errors use `textContent`. If a backend name or field name ever comes from config, escape it.
- `httpx.Client(trust_env=False)` (`api.py:69`) ignores `HTTP(S)_PROXY`, which breaks the demo behind a proxy.
- Binding: default 127.0.0.1 in `config.py`, `__main__.py`, `.env.example`. Docker sets 0.0.0.0 inside the container only. This is fine, apart from the compose port publish above. Cache paths are built from validated model names, parsed datetimes, and floats, so no path traversal is possible. Credentials are not read or stored; ADC is the only mechanism. `.env` and `*.nc` are gitignored.

## What I checked and found correct

- Member keys: `<var>` plus `<var>_memberNN` sorted lexically (zero-padded) gives control + 63 members for WN2 and control + 50 for ECMWF, matching the fixtures. A list response for several locations and a single object are both handled.
- Wind direction: u = -s sin(theta), v = -s cos(theta), mean = atan2(-u, -v) mod 360 is the correct "from" convention. The km/h to m/s conversion is right.
- Grid/axes: `lat` and `lon` ascend. `points` are ordered lat-major, matching `reshape((lead, lat, lon))`, and the Open-Meteo list order matches the request order.
- The 6-hourly native WN2 leads, and the "first object defines the time axis" assumption, hold for the fixtures.
- Error mapping for 400/503/429/413 follows the SPEC for the covered cases. Handlers are sync `def`, so network calls run in the threadpool and do not block the event loop (but see the thread-pool exhaustion note below).

Thread-pool note: a minutes-long `/field` or `/tracks` call occupies one of Starlette's about 40 worker threads. A page left polling (play mode) plus the two-model case can exhaust the pool, and then `/health` also hangs. Single-flight (B1) and bounded refinement (B2) remove the main causes.

## Summary table

| ID | Severity | Where |
|---|---|---|
| B1 | blocker | api.py:123-164, app.js:126 (duplicate concurrent grid fetches) |
| B2 | blocker | api.py:309-345, tracker.py:157 (refinement cost, no cache) |
| B3 | blocker | api.py:255,296 (NaN -> 500) |
| B4 | blocker (WN3) | bigquery_wn3.py:137,340 (degenerate polygon) |
| B5 | blocker (WN3) | bigquery_wn3.py:187 (precipitation 6x low) |
| S1-S12 | should-fix | see above |

VERDICT: REVISE
