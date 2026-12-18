# Round-2 review of demo/weathernext (reviewer: Claude)

Scope: commit dc8c7b9 against a6e17a9, checked against the round-1 reviews (review-claude.md, review-qwen.md). Read-only. I did not run the server or the tests. Paths are relative to `demo/weathernext/`. One live check: I fetched the three Open-Meteo `meta.json` files (details under S2).

## Round-1 blockers

| Item | Status | Evidence |
|---|---|---|
| Claude B1 duplicate grid fetches | Fixed | `api.py:143-153` per-path RLock; `load_grid` takes it at `:196` and re-checks `path.is_file()` inside; prefetch uses the same `load_grid` (`:292`). Whole-grid pre-reserve at `openmeteo.py:387-390`. |
| Claude B2 `/tracks` refinement cost | Fixed | Refine is opt-in (`api.py:498`), capped at `MAX_REFINE_CALLS = 3` (`:31`, `:529`), cached separately (`cache.tracks_path(..., refined=)`), and un-refined tracks are cached (`:267-281`). |
| Claude B3 NaN gives 500 | Fixed | `SafeJSONResponse` and `_sanitize_json` (`api.py:39-58`, set as default response class at `:306`); tracks are sanitized before `cache.save_json` (`allow_nan=False`). `openmeteo.py:99-108` uses NaN-safe mean and percentile. `app.js` null checks at `:100`, `:200`, `:253`, `:301`. |
| Claude B4 BigQuery zero-area polygon | Fixed | `bigquery_wn3.py:690-698` buffers by 0.06 deg, queries at 0.01 deg, and keeps the nearest valid node. |
| Claude B5 / Qwen B1 BigQuery precipitation | Fixed | `_build_sql` (`bigquery_wn3.py:240-308`) uses the `expanded` then `six_hour` window SUM, then `binned`, then the final `MOD(hours, 6) = 0 GROUP BY`. Details below. |

BigQuery SQL validity, read as BigQuery GoogleSQL, not run:
- `expanded`: `FROM table, UNNEST(forecast) AS f` with `f.col AS col`. Valid.
- `six_hour`: `SUM(precip_x) OVER (PARTITION BY lat, lon ORDER BY hours ROWS BETWEEN 5 PRECEDING AND CURRENT ROW)` in its own CTE. Valid. FLOAT64 is allowed as a partition and group key.
- `binned`: `ROUND(lat / @step) * @step AS grid_lat`. Valid.
- Final select: `GROUP BY grid_lat, grid_lon, hours`, `AVG(col) AS col` (same name as the input column is fine), and `ORDER BY lat, lon, hours` on select aliases. Valid.
- Precipitation-only fields give `other_columns = []`. `pass_columns` is still non-empty and `averages` is built correctly. Valid.
- The percentile columns are summed hourly percentiles. The code sets `precipitation_percentiles_approx` (`bigquery_wn3.py:668`), which covers the caveat.
- Not verifiable here: the existence of the `total_precipitation_1hr_*` and `u/v_component_*` stat columns. This is the same as round 1.

## Round-1 should-fix items

| Item | Status | Evidence |
|---|---|---|
| Claude S1 / refetch of whole grid | Fixed | `load_grid` fetches only `[extra_field]` and merges (`api.py:202-215`). |
| Claude S2 init is not a model run | Partly fixed, see S2 below | Meta `last_run_initialisation_time` is used (`openmeteo.py:269-283`). Lead hours are still counted from `times[0]`. |
| Claude S3 / Qwen S2 `latest_init` billed on every call | Fixed | 10-minute TTL (`openmeteo.py:293-314`, `bigquery_wn3.py:176-198`). `/health` uses `latest_init_cached`, which never bills. The BQ MAX query is now bounded to 3 days. |
| Claude S4 / Qwen S4, S6 thread safety and hourly limit | Fixed | One module-level `SharedRateLimiter` (`openmeteo.py:111-206`) with reserve-on-send, a 500/min window, a 4500/h window, and settle/release. `DailyBudget` is lock-guarded. `mkstemp` temp names in `budget.py:66` and `cache.py:_atomic_write`. No Retry-After handling (nit). |
| Claude S5 mid-grid loss | Mostly fixed | The whole grid is pre-reserved. Partial batches are still discarded on a mid-grid failure (acceptable). A 429 now maps to 502 through `httpx` handlers. |
| Claude S6 BQ volume and cost | Mostly fixed | Aggregation is in SQL, so rows are about 143 x 61. `maximum_bytes_billed` is set on the real job. A missing dry-run byte count raises `QueryTooLarge`. `geography` and `time` are no longer selected. No per-day BQ byte cap (nit). |
| Claude S7 / Qwen S1 error mapping, credential status | Fixed with a nit | Handlers for `httpx`, `UpstreamError` and Google errors (`api.py:324-359`). `status()` checks that project and dataset are set and caches the client error. The cached error is permanent for the process, so credentials added later need a restart (nit). |
| Claude S8 slider range, arrows | Fixed | `updateLeadRange` (`app.js:212-225`) uses the response `leads`. Arrows use `deg + 180` (`:302`). |
| Claude S9 / Qwen S7 run selection | Partly fixed, see S1 below | `resolve_run` returns 404 for an uncached run that is not the latest (`api.py:171-192`). `list_cached_runs` lists only `_grid.nc`. |
| Claude S10 / Qwen N4 point validation | Fixed | Finite and in-bbox checks (`api.py:458-468`). `map.wrapLatLng` at `app.js:497`. |
| Claude S11 ECMWF steps | Fixed | The precipitation window is time-based, `(target-6h, target]` (`openmeteo.py:445-450`). |
| Claude S12 front end and back end gaps | Fixed except stale replies | First available backend (`app.js:140-147`), p10/p90 disabled for direction (`:84-97`), attribution and units badge, compose bound to 127.0.0.1, Dockerfile `--extra wn3`. Playback waits for each frame (`:564`). Slider drags can still return out of order (nit). |
| Qwen S3 materialised rows | Fixed | See Claude S6. |
| Qwen S5 single-flight | Fixed | See Claude B1. |
| Qwen S8 refinement not cached | Fixed | See Claude B2. |

## Remaining items

### S1. should-fix. A cached older run can still be filled with the current forecast
- `api.py:171-176`, `:194-225`, `:227-255`; `openmeteo.py:338-348`, `:535`.
- `resolve_run` accepts any run that has a cached grid. The Open-Meteo sources ignore `init` and always return the current forecast (the adapter writes the requested `init` into `ds.attrs` at `openmeteo.py:535`).
- Example: the 06Z grid is cached. At 13:00 the 12Z run is out and `/runs` offers both. The user selects 06Z and picks Precipitation, or clicks the map. `load_grid` (extra field) and `load_point` fetch the current (12Z) forecast and merge it into the 06Z file, or cache a point under the 06Z key. The data is mislabelled and the grid file mixes two runs. This is the Claude S9 and Qwen S7 scenario, now only through cached runs.
- Fix: in `load_grid` (extra-field path) and `load_point`, if `init` differs from `source.latest_init()` and the data is not already cached, raise 404 or 400. Alternatively have the source raise when the run it received differs from `init`.

### S2. should-fix. Lead hours are counted from `times[0]` (00:00 today), not from the run time
- `openmeteo.py:426-440` (`result_init = times[0]`; leads are `t - result_init`), against `latest_init` now returning the real run time (`:269-283`).
- I fetched the meta files on 2026-12-18 at about 15:35Z:
  - `ecmwf_ifs025_ensemble`: `last_run_initialisation_time` = 06:00Z.
  - `google_weathernext2_ensemble`: 00:00Z.
- The hourly series still starts at 00:00 of the current day. For the ECMWF 06Z run, "lead 0" is therefore 00Z data labelled as 06Z, and every lead is 6 h too small. The same happens whenever the run is 06Z, 12Z or 18Z. The WN2 00Z case is correct by luck.
- Fix: compute `lead = t - init` where `init` is the requested or meta run time. Use only `t >= init` with `lead % 6 == 0`. Shift the precipitation windows to match. If the meta lookup fails and the billed fallback is used, `init = times[0]` stays consistent.
- Related nit: `META_URL_TEMPLATE` uses `ecmwf_ifs025`, which is the deterministic IFS domain. The ensemble domain is `ecmwf_ifs025_ensemble`. Both returned 06Z today, but they are separate datasets and their run times can differ. Map the model name to the correct meta domain.

### Nits
- `bigquery_wn3.py:176-198`: `MAX(init_time)` over an empty 3-day range returns one NULL row. `datetime.fromisoformat("None")` then raises and `/health` shows a bare failure. Check for NULL and raise a clear error.
- `api.py:555-566`: `/download` after an empty dataset (BQ zero rows, nothing cached) raises `FileNotFoundError` and returns 500. Return 404.
- `api.py:513-553`: a refined collection is cached even when every refine call failed (the exceptions are swallowed). The page then shows an unrefined track as "refined". Cache only when at least one refine succeeded, or record `refined_points`.
- `openmeteo.py:416-420`, `:454`: a mismatched number of response objects is still padded by duplication or truncated (Claude nit), and a truncation then trips `zip(strict=True)`. `n_members` still comes from the first field only.
- `openmeteo.py:293-314`, `:316-329`: `latest_init` and `latest_init_cached` have no single-flight and no negative cache. When the meta host is down, every `/health` blocks for up to the 60 s client timeout, and the billed fallback can run in several threads.
- `api.py:513`: on a hit of the hourly 4500-unit cap (for example WN2 grid then ECMWF grid), the second fetch sleeps up to an hour inside a request thread holding the grid lock. There is no deadlock (the limiter lock is only held for the bookkeeping, never across the sleep), but waiting requests occupy threadpool workers, so a slider drag during a cold grid could starve `/health`. A "rate-limited, retry in N minutes" 429 would be kinder.
- `api.py:475-476`: `/point` for `wind_direction_10m` still returns the mean three times for p10/p90 (Qwen N3).
- `cache.py:34-41`: the grid cache key still ignores bbox and step (Claude nit). `cache._coord_text` still uses `:g` (6 digits).
- `index.html`: `#attributionWn3` is never used (`app.js` swaps `#attribution` text). `app.js`: out-of-order replies on slider drag are not discarded.
- `compose` and README: no ADC mount for WN3 in the container. Check the README text.

## New-defect checks (as you asked)
- Lock ordering and deadlocks: none found. Per-path RLocks nest only as refined/unrefined tracks path, then grid path, then (released) unrefined path. The grid lock is never taken while holding a tracks lock the other way round. The limiter, budget and latest-init locks are leaf locks and are never held across network I/O or `time.sleep`. Same-thread re-entry (`/tracks` without refine takes the unrefined path lock twice) works because the locks are RLocks.
- Budget is still check-only (not in-flight): two different grids fetched at once can each pass `reserve`. The limiter's hourly cap bounds the real spend, so this is a nit.
- NaN: handled end to end (JSON response, cached tracks, JS). `values[:, window].sum` makes a NaN for a window with a null value (ECMWF lead 0). That arrives as null, which is acceptable.
- `app.js`: no regression found. Null checks cover the colour, the tooltip, the arrows and the chart.

VERDICT: REVISE
