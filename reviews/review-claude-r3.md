# Round-3 review (Claude), diff fefb9bf..ec2acfc

| Item | Status | Notes |
|---|---|---|
| S1 stale-run label for Open-Meteo fetches | Fixed | `ensure_latest_for_fetch` (api.py ~202) runs before every Open-Meteo fetch in `load_grid` (both branches) and `load_point` (both branches). Both sides go through `_ensure_utc`, and the run string goes through `_parse_run` (also UTC), so a tz or format mismatch cannot refuse a legitimate latest-run request. A requested run equal to `latest_init()` is accepted. |
| S2 lead hours counted from times[0] | Fixed for the meta path | `result_init = run_init`, steps before `run_init` are dropped, and leads are relative to the meta run time. Lead 0 and the precipitation window are correct whenever `run_init >= times[0]`. See N1 and N2 for the other cases. |
| N-R2-1 BigQuery binning | Fixed | SQL now uses `lat_min + ROUND((lat - lat_min)/step)*step`, matching the Python `rint((x - min)/step)` binning. The new params are bound in both the client and the dry-run/cost config. `_build_sql` is used only by the grid path, so no query is left without the new params. |
| N-R2-2 NULL MAX(init_time) | Fixed | NULL, empty rows and unparsable values now raise `UpstreamError`, which maps to 502. |
| N-R2-10 download of an uncached run | Fixed | `/download` returns 404 with a reason if the file is missing after `load_grid`. |
| N-R2-11 attribution span | Fixed | The unused `attributionWn3` span was removed. I did not check the JS for a remaining reference to it (grep over `wndemo` and `tests` found none). |
| resolve_run 503 path | Correct | It re-raises Budget/QueryTooLarge (429/413) and wraps other exceptions in 503. See N3 (nit). |

## New findings

N1 (should-fix, edge but realistic) - sources/openmeteo.py ~430-460: Open-Meteo hourly data starts at today 00:00 GMT (`forecast_days=15`, no `past_days`), not at the run init. Between 00:00 and about 08:00 GMT the latest ECMWF run is yesterday's 18Z (or 12Z). Then `times[0] > run_init`, so lead 0 is absent and the first lead is 6 (or 12). The precipitation window for that first lead holds only the hours present (`t >= times[0]`), for example the single 00:00 step instead of six hourly steps. `precipitation_6h` is therefore understated for the first lead. The coordinator saw 06Z with leads [0,6,12,18], which is the common case; this case is not covered. Suggested fix: either request `past_days=1` so hourly data covers the run start, or mark the first-lead precipitation NaN when the window is incomplete (`len(window) < 6`).

N2 (should-fix, fallback path only) - sources/openmeteo.py `_billed_latest_init` (~287): when the meta fetch fails, `latest_init` falls back to `times[0]`, which is today 00:00 and not the run init. That value becomes `init`/`run_init`, so leads are labelled from 00:00 (the original S2 offset, 6 h wrong for a 06Z run), and the cache file is stored under that label. The fallback makes the label inconsistent with the primary path. It would be safer for the fallback to raise (503) rather than guess, or to log and label the dataset as approximate.

N3 (nit) - api.py ~173-181 and ~206-214: the 503 wrapper also catches `UpstreamError`, which previously returned 502 from its handler. That is an inconsistent status for the same failure (BigQuery latest-init failure is now 503, a fetch failure 502). Re-raise `UpstreamError` and `httpx.HTTPError` unchanged if 502 is intended.

N4 (nit) - `latest_init` is cached for 600 s. If a new run is published inside that window, the guard compares against the stale latest and the fetch can store the new run's data under the old label (S1 window narrowed from "always" to "at most 10 min at a run boundary"). Acceptable for a demo; could be cut to about 60 s or bypassed on the fetch path.

No blocker found. Locked tests were not rerun by me (coordinator reports 113 passing).

VERDICT: REVISE
