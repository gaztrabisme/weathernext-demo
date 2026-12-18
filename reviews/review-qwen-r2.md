# WeatherNext demo — round 2 review (Qwen)

Scope: `demo/weathernext/` at commit `dc8c7b9`, diffed against `a6e17a9`
(my round-1 review: `reviews/review-qwen.md`; other reviewer: `reviews/review-claude.md`).
Read-only review; no files touched except this one.

**Verification performed.** I re-ran the locked test suite from the project venv
(`PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q -p no:cacheprovider`):
**112 passed, 1 deselected** (the `live`-marked test, per `pyproject.toml`
`addopts = "-m 'not live'"`), and `ruff check` over the package: **All checks
passed**. The diff touches no file under `tests/` (12 files: Dockerfile, README,
compose.yaml, api.py, budget.py, cache.py, base.py, bigquery_wn3.py,
openmeteo.py, app.css, app.js, index.html), so the builder's "tests unchanged"
claim holds. However, as detailed below, the suite structurally cannot catch the
two most serious new findings (N-R2-1, N-R2-2): the BQ fixtures bypass the SQL
binning and contain no `latest_init` stale-table case.

Statuses: **fixed / partly fixed / not fixed**, with citations to current code.

---

## 1. Round-1 items

### B1 (blocker) — `MOD(hours, 6) = 0` starved the 6-hour precipitation sum — **fixed**

The new `six_hour` CTE (`wndemo/sources/bigquery_wn3.py:279-292`) computes, per
`hours` row, `SUM(precip_{stat}) OVER (PARTITION BY lat, lon ORDER BY hours ROWS
BETWEEN 5 PRECEDING AND CURRENT ROW) AS total_precipitation_6hr_{stat}` over the
hourly `expanded` rows, and the outer query keeps only
`WHERE MOD(hours, 6) = 0` (`bigquery_wn3.py:309`) — i.e. the filter is applied
*after* the rolling sum, exactly the proposed fix. The backward-looking window
matches the Python fallback's time-based window (`bigquery_wn3.py:411-416`) and
Open-Meteo's `(target−6h, target]` convention (`wndemo/sources/openmeteo.py:444-450`).
The percentiles of the sum are an approximation, honestly flagged with
`precipitation_percentiles_approx=1` (`bigquery_wn3.py:661-662`, restored on load
in `wndemo/cache.py:133-136`).

Residual test gap (nit, see N-R2-12): the locked BQ fixtures emit only
`total_precipitation_1hr_*` columns (`tests/wn_helpers.py:388-389`), so
`has_six_hour` is false (`bigquery_wn3.py:592-595`) and the tests exercise the
`_hourly_precip_array` fallback, never the SQL window columns. The window path is
verified by inspection only.

### S1 (should-fix) — degenerate zero-area polygon in `fetch_point` → 500 — **fixed**

`fetch_point` now builds a non-degenerate ±0.06° buffer box around the point
(`bigquery_wn3.py:674-687`, `POINT_BUFFER_DEG` at `:21`), queries with
`POINT_STEP_DEG=0.01` and `filter_bbox=True` (`:686`, filter at `:498-502`), and
selects the nearest node with finite data, falling back to the geometric nearest
node when everything is NaN, returning nulls instead of crashing (`:688-707`).
The API also validates finiteness and bbox membership up front (`api.py:458-468`).

### S2 (should-fix) — `latest_init` unguarded full scans per request — **fixed, but the fix introduced a regression (N-R2-2)**

- BigQuery: TTL cache checked under `_latest_lock` before any query
  (`bigquery_wn3.py:167-173`, TTL 600 s at `:19`); the `MAX(init_time)` query is
  now cost-capped via `maximum_bytes_billed` (`:158-159`) and windowed to 3 days
  (`:175-178`); `latest_init_cached` is a pure cache read (`:195-197`) used by
  `/health` (`api.py:374-378`), which never bills.
- Open-Meteo: free `meta.json` lookup first (`openmeteo.py:269-283`,
  `META_URL_TEMPLATE` at `:19`), billed forecast call only as fallback
  (`:285-290`), TTL cache (`:293-314`), never-billed `latest_init_cached`
  (`:316-329`) for `/health`; `/runs` catches `latest_init` failures
  (`api.py:403-408`).
- The per-request unbounded scans are gone. **However**, the 3-day window
  introduced a new failure mode on a legitimately stale table — see N-R2-2
  (should-fix) below.

### S3 (should-fix) — full result materialization; unused columns — **fixed, but the fix introduced a blocker (N-R2-1)**

The SQL now selects only the needed columns (`bigquery_wn3.py:255-265` — no
`geography`, no `time`), bins onto the grid inside SQL with
`ROUND(lat / @step) * @step` (`:294-300`) and averages with
`GROUP BY grid_lat, grid_lon, hours` (`:304-312`), cutting returned rows by
roughly 350–385× at the default 2° step. The dead `geography` fallback remains at
`:485-490` (nit, N-R2-4). **However**, the SQL bins onto *absolute* multiples of
the step while Python re-bins onto *bbox-relative* nodes — with the documented
default configuration this silently corrupts the grid. See N-R2-1 (blocker).

### S4 (should-fix) — non-atomic writes, fixed temp names — **fixed**

`DailyBudget._save` uses `mkstemp` + `os.replace` with cleanup on failure
(`wndemo/budget.py:63-80`); `cache._atomic_write` does the same for all cache
files (`wndemo/cache.py:81-100`); `save_dataset` writes through a `.nc`-suffixed
temp so xarray's engine inference works (`:103-122`); `save_json` uses
`allow_nan=False` (`:141-147`).

### S5 (should-fix) — no single-flight; `_pace` IndexError race — **fixed**

Per-cache-path `RLock` single-flight with a guarded registry
(`api.py:143-153`); `load_grid` and `load_point` check-then-fetch inside the lock
(`api.py:196-215`, `:236-251`); `/tracks` likewise (`api.py:503-508`). The racy
`_pace` list is gone; the limiter's deques are only mutated under its lock
(`openmeteo.py:165-192`). Nit: `cache_locks` grows without bound, one `RLock` per
distinct point path (N-R2-5).

### S6 (should-fix) — per-source pacing allowed combined >600 units/min — **fixed**

A module-level `SharedRateLimiter` singleton (`openmeteo.py:206`, 500 units/min +
4,500/hr at `:24-25`) is shared by every `OpenMeteoEnsemble` instance
(`:223-224`); reservation happens before send and the actual
`X-RateLimit-Cost` is settled after (`:232-248`); the lock is released before
sleeping (`:183-186`). Nit: `self._window = self._limiter._minute` (`:224`)
aliases a private attribute (harmless; unused by tests).

### S7 (should-fix) — Open-Meteo ignored the requested init; caching mislabelled — **fixed**

`resolve_run` now gates a requested run: cached grid file → accept
(`api.py:175-176`); equals latest → accept (`:177-184`); otherwise 404 naming the
cached runs (`:185-192`). Datasets are labelled with the *requested* init
(`openmeteo.py:535`; `bigquery_wn3.py:658`). Residual nit: the requested init is
never reconciled with `result_init = times[0]` from the response
(`openmeteo.py:426-427`) — if upstream returns a different run, the label lies
(N-R2-8).

### S8 (should-fix) — `/tracks` refinement uncached, ~567 units/point — **fixed**

Refinement is opt-in (`api.py:498`), capped at `MAX_REFINE_CALLS = 3`
(`:31`, enforced at `:529`), each call budget-gated via `reserve` before spending
(`:530`, `:257-265`), and refined/unrefined collections are cached separately per
backend/run (`:502-508`, `:267-281`, save at `:550-552`;
`cache.tracks_path` at `wndemo/cache.py:44-48`). Nit: empty collections are never
saved (`api.py:279-280`, `:551-552`) — repeated requests for storm-free runs
recompute (cheap, local; N-R2-6).

### N1 (nit) — ECMWF lead-0 truncation — **partly addressed**

The backward-looking `(target−6h, target]` window is now uniform across sources
and consistent with the BigQuery fallback (`openmeteo.py:444-450`;
`bigquery_wn3.py:411-416`), which is the right resolution. Lead 0 still sums only
the single timestamp ending at init (inherent to a backward convention; the SQL
window has the same edge). Not documented in the README. No action required.

### N2 (nit) — NaN → 500 — **fixed**

`_sanitize_json` (`api.py:39-51`) + `SafeJSONResponse` as the default response
class (`:54-58`, `:306`); NaN-aware statistics (`openmeteo.py:99-108`);
BigQuery maps SQL `NULL` → NaN (`bigquery_wn3.py:314-325`) and masks non-finite
values in binning (`:339-341`); the frontend is null-aware throughout the diff
(`colourFor`, grid-rect skip, chart band/line segmentation in `app.js`).

### N3 (nit) — `/point` direction returns the mean three times — **not fixed**

`series()` still falls back from `{field}_{stat}` to `{field}_mean` when the
percentile variables are absent (`api.py:473-480`), and the direction dataset
only has `mean` (`openmeteo.py:491`; `bigquery_wn3.py:588`), so `p10` and `p90`
equal `mean` in the response. The frontend now disables non-mean stats for
direction (`updateStatAvailability`, `app.js:84-97`, called at `:596`, `:616`),
which mitigates the UI, but the API contract remains misleading. Suggested fix:
return `null`s for a missing stat instead of falling back to the mean.

### N4 (nit) — coordinate `:g` precision / no validation — **partly fixed**

Validation added (`api.py:458-468`). `_coord_text` is still `:g`
(`wndemo/cache.py:25-26`), so point-cache filenames keep 6 significant digits;
two clicks within ~1e-6 relative can collide in the cache filename. Cosmetic for
a demo; noted for completeness.

### N5 (nit) — `/tracks` heavy — **mitigated**

By the S8 fix (caching, opt-in, cap, budget gate).

### N6 (nit) — compare overlay could plot two different runs — **fixed**

The secondary `/point` request now resolves a run for the second model:
`runsFor(model)` fetches/caches its `/runs` list (`app.js:466-475`),
`pickCompareRun(runs, target)` picks the target run or the latest cached run at
or before it (`:477-490`), the `run` parameter is sent explicitly (`:505-516`),
and the label reports `model @ run` for both series (`:526-529`). Click
coordinates are wrapped for antimeridian views (`:25`, `:497`).

### N7 (nit) — strict-zip crash when 1 < len(objects) < len(chunk) — **partly fixed**

`openmeteo.py:415-420` now handles the mismatch: a single returned object is
broadcast across the chunk, and an over-long list is truncated. Two residuals:
(a) the broadcast silently duplicates one object's data across all points in the
chunk — wrong-but-plausible output if upstream ever changes shape (N-R2-7);
(b) for `2 ≤ len(objects) < len(chunk)` the slice is a no-op, so
`zip(..., strict=True)` (`:422`) still raises `ValueError` → generic 500. Both
are upstream-anomaly paths; nit-grade, but (a) is arguably worse than the crash
it replaced.

### N8 (nit) — wind arrows pointed upwind — **fixed**

`const downwind = (deg + 180) % 360;` and the ↑ glyph is rotated by `downwind`
(`app.js:302-306`), so arrows now point where the wind blows *to*, per
meteorological convention.

---

## 2. Focus areas requested

### 2.1 Deadlocks / lock ordering — **none found**

The lock graph is acyclic:

- **Cache-path RLocks** nest only in the order refined-tracks → grid →
  unrefined-tracks (`/tracks`: `api.py:503` → `:509` → `:510`→`:269`). When
  `refine=false`, the unrefined lock is re-entered on the same path
  (`:503` → `:510`→`:269`) — safe because these are `RLock`s. `load_grid`/
  `load_point` acquire only their own path lock; nothing acquires a path lock
  while holding a different one in the opposite direction.
- **`cache_locks_guard`** is held only for dict get/set (`api.py:148-153`) and
  never while waiting on a path lock.
- **`DailyBudget._lock` (RLock) and the limiter `_lock`** are never held
  simultaneously: `_request` runs reserve → acquire → HTTP → record → settle
  sequentially (`openmeteo.py:232-248`); `acquire` releases the limiter lock
  before sleeping (`:183-186`); `record` does its file I/O under the budget lock
  alone (`budget.py:106-111`). With no thread ever holding both, no ordering
  constraint between them exists.
- **BigQuery `_latest_lock` / `_client_lock`**: `latest_init` releases
  `_latest_lock` before calling `_require_client` (`bigquery_wn3.py:168-174`),
  and `status()` calls `_require_client` without `_latest_lock` (`:142`). The
  query/result calls run with no locks held (concurrency nit N-R2-9, not a
  deadlock).

The limiter's test early-return (`openmeteo.py:187-192`) prevents spin loops when
`time.sleep` is stubbed; conftest stubs `sleep` and blocks sockets for the suite.

### 2.2 BigQuery Standard SQL validity — **syntactically valid; one semantic blocker (N-R2-1)**

The CTE chain `expanded` → `six_hour` → `binned` → final SELECT
(`bigquery_wn3.py:267-312`) is valid Standard SQL: named parameters
`@init` (TIMESTAMP), `@bbox` (STRING → `ST_GEOGFROMTEXT`), `@step` (FLOAT64) are
consistently typed (`:218-222`); `UNNEST(forecast) AS f` with
`FROM {table}, UNNEST(...)` is legal; the window
`SUM(precip_{stat}) OVER (PARTITION BY lat, lon ORDER BY hours ROWS BETWEEN 5
PRECEDING AND CURRENT ROW)` is well-formed; the outer
`SELECT grid_lat AS lat, grid_lon AS lon, hours, AVG(...) ... WHERE MOD(hours, 6)
= 0 GROUP BY grid_lat, grid_lon, hours ORDER BY lat, lon, hours` is legal
(non-aggregate `hours` is in the GROUP BY; ORDER BY may use output aliases). All
substrings pinned by `tests/test_bigquery.py:51-59` are present. The `ROWS`
window assumes one row per consecutive hour per cell (true per SPEC; gap-tolerance
nit N-R2-3). The **semantic** defect is not syntax: the binning origin in
`binned` does not match the Python grid (N-R2-1).

### 2.3 ECMWF precipitation pairing by timestamps — **correct**

For each 6-hour lead, the window is `(target−6h, target]`
(`openmeteo.py:441-450`): ECMWF's 3-hourly steps contribute exactly two
timestamps, summed per member (`:500-502`) — pinned by
`tests/test_openmeteo.py:163-181` (lead L = `pr[:, L/3] + pr[:, L/3−1]`);
WN2 native hourly contributes six values; WN2 6-hourly timestamps contribute one
(`:184-195`). The convention matches the BigQuery fallback's time-based window
(`bigquery_wn3.py:411-416`, `low = max(min_hour, lead−5)`, `high = lead`) and the
SQL window CTE, all backward-looking and consistent across sources. Lead 0 sums a
single timestamp (N1, inherent). Units: `m` → `mm` ×1000 on both paths
(`openmeteo.py:94-95`; `bigquery_wn3.py:420`, `:597`).

### 2.4 NaN handling in the statistics — **sound end-to-end, one asymmetry (N-R2-13)**

`_nanmean`/`_nanpercentile` return NaN when nothing is finite
(`openmeteo.py:99-108`); the direction mean is a finite-guarded vector mean
(`:483-491`); BigQuery maps `NULL` → NaN (`bigquery_wn3.py:314-325`), masks
non-finite in `_bin_mean` (`:339-341`), and the fallback uses `nansum` with an
explicit `found` mask so all-NaN windows stay NaN (`:416-428`); the API sanitizes
(`api.py:39-58`) and the frontend skips/segments nulls. The one asymmetry:
per-member Open-Meteo precipitation uses `.sum(axis=1)`
(`openmeteo.py:502`), where one NaN hour NaNs the member (excluded from the
member-mean), while the BigQuery fallback uses `nansum` (NaN hour treated as 0,
member kept, sum understated). Both are defensible for missing data; they
should be unified or documented (N-R2-13).

---

## 3. New findings introduced by the fixes

### N-R2-1 (blocker) — SQL bins onto absolute step multiples; Python bins onto bbox-relative nodes → silently wrong BQ grids under the default configuration

`_build_sql` emits `ROUND(lat / @step) * @step AS grid_lat` (`bigquery_wn3.py:295-296`),
so every returned `lat`/`lon` is an **absolute multiple of the step** (for the
default step 2.0: …, 4, 6, 8, …). But `_fetch_grid_impl` builds its coordinates as
`np.arange(lat_min, lat_max + ε, step)` (`:474-476`) and re-bins the returned
rows onto those nodes with `np.rint((rlat − lat_min) / step)` clipped
(`:534-540`). The two grids coincide only when `lat_min`/`lon_min` are multiples
of the step. **The documented defaults are not**: `.env.example` sets
`WN_BBOX=100,5,125,25` and `WN_GRID_STEP` defaults to `2.0`
(`wndemo/config.py:62`), so latitude nodes are 5, 7, …, 25 (odd) while SQL centres
are even. I verified this numerically (simulating the exact code path): with
native 0.25° points, `np.rint((g − 5)/2)` is a half-integer for every even `g`,
and banker's rounding maps it to an even node index —

- nodes **7, 11, 15, 19, 23 receive no data at all → entirely NaN rows**;
- nodes 5, 9, 13, 17, 21 each average **two** adjacent SQL cells (a 4°-wide blur
  presented as 2° cells); node 25 gets cells 24 and 26.

Longitude is unaffected with the defaults (`lon_min=100` is a multiple of 2). The
result is silent: no exception, `validate()` passes, the map renders NaN rows and
spatially smeared values. This affects every field (the `binned` CTE is added
unconditionally, `:300`), not just precipitation, and it also degrades
`fetch_point` (buffer origins like `lat − 0.06` are generally not multiples of
0.01, so point queries are off by up to half a 0.01° cell — sub-cell, graceful,
but the same root cause).

Why the suite misses it: the BQ fixtures use an **aligned** bbox
(`BBOX = (108.0, 16.0, 110.0, 18.0)`, step 2 — `tests/test_bigquery.py:5`) and
feed **raw pre-binning** coordinates through `FakeBQClient`
(`tests/wn_helpers.py:357-390`), so the SQL `binned` CTE never executes in tests
and the relative/absolute interaction is never exercised. This is a regression
introduced by the S3 fix: round-1 code binned raw points in Python only, which
was consistent.

**Fix.** Make the SQL bin relative to the bbox origin so centres coincide with the
Python nodes for any bbox: add `@lat_min`/`@lon_min` FLOAT64 query parameters
(passed in `_job_config` from `settings.bbox`, `bigquery_wn3.py:200-235`) and bin
with `(@lat_min + ROUND((lat - @lat_min) / @step) * @step) AS grid_lat` (same for
lon). Add a regression test that feeds `FakeBQClient` rows carrying *SQL-style
binned* coordinates (e.g. lat 6.0/8.0 under `lat_min=5`, step 2) and asserts no
interior all-NaN row and correct node placement; also pin the relative-binning
substring in `test_sql_has_required_clauses`.

### N-R2-2 (should-fix) — BigQuery `latest_init` on a stale table raises an uncaught `ValueError` → opaque 500 on every run-less request (regression vs round 1)

The new 3-day window (`bigquery_wn3.py:175-178`) means that when the table has no
runs in the last 3 days — a legitimate state (stale public dataset, pipeline
outage) — `SELECT MAX(init_time)` returns exactly one row whose value is `NULL`.
The `if not rows` guard (`:184-185`) is therefore near-dead for a real client,
`_row_get` yields `None` (`:186`), the `isinstance(value, datetime)` check fails
(`:187`), and `datetime.fromisoformat(str(None))` (`:190`) raises
`ValueError: Invalid isoformat string: 'None'` — outside the `try` that wraps the
query (`:179-183`), so it propagates raw. `resolve_run` calls
`source.latest_init()` **unguarded** when no `run` is given (`api.py:172-173`),
so `/field`, `/point` and `/tracks` without a run each return a generic
`500 {"detail": "internal server error"}` (`api.py:346-359`). `/health`
(`:374-382`), `/runs` (`:403-408`) and the startup prefetch (`:287-295`) are
guarded, so the failure looks like "health is fine but every request 500s". If
the stale BQ backend is the default model, the demo is effectively down.
Round-1 code (unbounded `MAX`) would have returned the old run and kept working —
this is an availability regression introduced by the S2 fix.

**Fix.** Treat a NULL `MAX` as "no recent runs": either fall back to the unbounded
`SELECT MAX(init_time) FROM {table}` (cost is already capped by
`maximum_bytes_billed`, `:158-159`) or raise a clear error that maps to 503 with a
reason ("no WeatherNext 3 runs in the last 3 days"). Additionally, guard
`resolve_run`'s no-run branch (`api.py:173`) like the given-run branch
(`:177-182`) so a `latest_init` failure degrades to 503/404-with-reason rather
than an opaque 500, and make `:184-190` handle the NULL-row case explicitly
instead of relying on the near-dead `not rows` branch.

### N-R2-3 (nit) — `ROWS` window assumes gap-free consecutive hours

`ROWS BETWEEN 5 PRECEDING AND CURRENT ROW` (`bigquery_wn3.py:283-285`) sums the
preceding five *rows*; correct only while each cell has exactly one row per
consecutive hour (true per SPEC). The Python fallback is time-based and
gap-tolerant (`:411-416`). Optional hardening: `ORDER BY hours RANGE BETWEEN 5
PRECEDING AND CURRENT ROW` is valid BigQuery for a single numeric ORDER BY column
and matches the time semantics exactly.

### N-R2-4 (nit) — dead `geography` fallback

`bigquery_wn3.py:485-490` still parses `POINT(...)` from a `geography` column the
new SQL no longer selects (`:255-265`). Harmless; remove.

### N-R2-5 (nit) — `cache_locks` grows without bound

One `RLock` per distinct cache path, never evicted (`api.py:143-153`); `/point`
creates one per (backend, run, lat, lon). Slow leak in a long-lived process.
Fix: bound the registry (e.g. hashed lock pool) or evict periodically.

### N-R2-6 (nit) — empty track collections are never cached

`if collection.get("features")` skips saving empty FeatureCollections
(`api.py:279-280`, `:551-552`), so storm-free runs recompute `tracks_for` on
every request. Cheap and local; save empties too, or accept.

### N-R2-7 (nit) — object-count mismatch: silent broadcast, and the strict-zip crash remains for short lists

`openmeteo.py:415-420`: a single returned object is broadcast across the whole
chunk (silently identical series at every point — wrong-but-plausible data if
upstream changes shape), and for `2 ≤ len(objects) < len(chunk)` the truncating
slice is a no-op so `zip(..., strict=True)` (`:422`) still raises → 500. Prefer
failing loudly (502 with a clear message) on any mismatch rather than
broadcasting.

### N-R2-8 (nit) — dataset `init_time` attr not reconciled with the response

`openmeteo.py:535` labels the dataset with the *requested* init while leads are
derived from `result_init = times[0]` (`:426-427`). If upstream serves a different
run than requested (e.g. a race with a new release), the label is wrong. Compare
and either relabel or reject.

### N-R2-9 (nit) — no single-flight on `latest_init` cold cache

Both sources release their lock before the network call (`openmeteo.py:294-314`;
`bigquery_wn3.py:168-190`), so N concurrent cold requests each fire the meta/billed
or BQ query. Duplicate cost only; an in-flight event/future would fix it.

### N-R2-10 (nit) — `/download` can 500 on a missing cache file

`load_grid` may return an empty dataset without saving (`api.py:222-223`);
`path.read_bytes()` (`:563`) then raises `FileNotFoundError` → generic 500.
Check `is_file()` and return 503/404 with a reason.

### N-R2-11 (nit) — dead `#attributionWn3` element

`index.html:68` adds `<span id="attributionWn3" hidden>` that `app.js` never
references (`updateAttribution` only rewrites `#attribution`'s textContent,
`app.js:71-77`). The attribution itself switches correctly for `bigquery_wn3`
(name contains "wn3"/"bigquery", `api.py:127`); remove the dead span or wire it.

### N-R2-12 (nit) — BQ tests never exercise the SQL window or binned-coordinate path

Fixtures emit only `total_precipitation_1hr_*` columns (`wn_helpers.py:388-389`)
so the `six_hour` CTE output path (`bigquery_wn3.py:596-608`) and the
`grid_lat`/`grid_lon` re-binning interaction are inspection-only. This is why
N-R2-1 slipped through a green suite. Add a fixture variant with 6-hour columns
and one with SQL-style binned coordinates under a misaligned bbox.

### N-R2-13 (nit) — precipitation NaN semantics differ between sources

`.sum(axis=1)` per member (`openmeteo.py:502`, NaN hour → NaN member, excluded
from the member mean) vs `nansum` in the BigQuery fallback (`:420`, NaN hour →
0, member kept, sum understated). Unify or document which semantics the demo
promises for missing hours.

### N-R2-14 (nit) — upstream 429s flatten to 502 without `Retry-After`

`api.py:327-334` maps every `httpx.HTTPStatusError` to 502. Open-Meteo/Google
rate-limit responses carry `Retry-After`; passing a 429 (or the header) through
would let clients back off correctly. Minor.

---

## 4. Summary

| Round-1 item | Status |
|---|---|
| B1 precip window | fixed (test-gap nit N-R2-12) |
| S1 point polygon | fixed |
| S2 latest_init scans | fixed — **but introduced N-R2-2** |
| S3 result materialization | fixed — **but introduced N-R2-1** |
| S4 atomic writes | fixed |
| S5 single-flight | fixed |
| S6 shared pacing | fixed |
| S7 requested init | fixed |
| S8 tracks refinement | fixed |
| N1 lead-0 truncation | partly addressed |
| N2 NaN → 500 | fixed |
| N3 direction p10/p90 | **not fixed** (UI mitigated) |
| N4 coord precision | partly fixed |
| N5 /tracks weight | mitigated |
| N6 compare overlay run | fixed |
| N7 object-count mismatch | partly fixed |
| N8 wind arrows | fixed |

New findings: **1 blocker (N-R2-1)**, **1 should-fix (N-R2-2)**, 12 nits. The
four focus areas are otherwise clean: no lock-ordering/deadlock hazards (§2.1),
the SQL is syntactically valid (§2.2), ECMWF precip pairing is correct and
test-pinned (§2.3), and NaN handling is sound end-to-end (§2.4).

The blocker (silently wrong grids from the headline BigQuery backend under the
documented default configuration) and the should-fix (opaque 500s when that
backend's table is stale) both live on the BigQuery path and both are invisible
to the current test suite. Fix N-R2-1 and N-R2-2, add the regression tests from
N-R2-12, and this is ready to approve.

VERDICT: REVISE