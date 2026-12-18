# Round-3 review of demo/weathernext (reviewer: Qwen)

Scope: re-review of the round-2 fixes in commit `ec2acfc` vs `fefb9bf`
(`git diff fefb9bf ec2acfc -- demo/weathernext/wndemo`: `api.py` +47,
`sources/bigquery_wn3.py` +19/−6, `sources/openmeteo.py` +16/−4,
`static/index.html` −1; no test files touched). Read-only: I edited no code and
did not run the server. I re-ran the suite
(`.venv/bin/python -m pytest -q`): **112 passed, 1 deselected** (the live-marked
test). The N-R2-1 numeric check below was done with a standalone numpy-only
script run under `python -I` outside the repo; it is not part of the tree.
Paths are relative to `demo/weathernext/`. The other reviewer's in-progress
`reviews/review-claude-r3.md` (untracked) existed during this review; I did not
consult it, so this report is independent.

Items reviewed: my round-2 N-R2-1 (blocker), N-R2-2 (should-fix), N-R2-10 and
N-R2-11 (nits); Claude's round-2 S1 and S2 (should-fix).

## Item status

| Item | r2 severity | Status | Evidence |
|---|---|---|---|
| N-R2-1 SQL bins absolute, Python bins relative | blocker | **Fixed** | `bigquery_wn3.py:306-307` now bins as `@lat_min + ROUND((lat − @lat_min)/@step) * @step`; `@lat_min`/`@lon_min` are passed in both the real job config (`:229-230`) and the fallback (`:242-243`), unpacked once at `:215`. Numeric verification below. |
| N-R2-2 NULL `MAX(init_time)` → ValueError → opaque 500 | should-fix | **Fixed** | `bigquery_wn3.py:184-188`: empty rows **or** NULL value → `UpstreamError("no WeatherNext 3 runs in the last 3 days")`; `:194-197` wraps unparseable values. Every `latest_init` call site is guarded: `resolve_run` no-run branch → 503 with reason (`api.py:173-181`), run-specified branch degrades to the cached-runs 404 (`:185-199`), `ensure_latest_for_fetch` → 503 (`:208-216`), prefetch caught into `prefetch_errors` shown by `/health` (`:324-332`, `:420-422`), `/health` caught (`:412-419`), `/runs` caught with a warning (`:440-445`). `UpstreamError`→502 handler remains as backstop (`api.py:373-377`). No opaque 500 path remains. |
| S1 older run filled with the current forecast | should-fix | **Fixed for the paths S1 named; one call site still open — see N-R3-1** | New guard `ensure_latest_for_fetch` (`api.py:202-224`): Open-Meteo sources only, `init != latest_init()` and data not cached → 404 naming both runs; `latest_init` failure → 503. Wired at all four `load_grid`/`load_point` fetch sites (`:235`, `:249`, `:278`, `:288`). Cache-hit early returns (`:232-233`, `:274-275`) happen **before** the guards, so fully-cached runs never bill a `latest_init` call and never get a spurious 404. The S1 scenarios (06Z grid merged with 12Z field; point cached under 06Z key from 12Z data) are eliminated. The gap is `/tracks` refinement, which fetches through `tracker.refine` and bypasses the guard: N-R3-1 below. |
| S2 lead hours counted from `times[0]`, not the run init | should-fix | **Fixed** | `openmeteo.py:394` normalises `run_init`; `:430` `result_init = run_init` (was `times[0]`); `:431-436` only `t >= result_init` enters `time_to_index` and the lead loop; leads are `t − run_init` with `rounded % 6 == 0` (`:437-444`); exact-time lookup with a `-1` sentinel (`:445-447`), sentinel skipped at every consumer (`:449-450`, `:486-487`, `:506-507`). Precip windows are now `(target−6h, target] ∩ [result_init, ∞)` (`:451-458`) with an `[index]` fallback. For Claude's ECMWF-06Z example, lead 0 is now the 06Z timestamp only; the 00Z–06Z archive hours are excluded instead of being mislabelled. `_parse_time` returns tz-aware UTC (`:39-43`), so the comparisons are safe. If **all** served times precede `run_init`, `leads` is empty: `validate` accepts empty leads (`contract.py:45-75`), `_is_empty_dataset` keeps it out of the cache and `/download` 404s — graceful. Claude's related nit is also addressed: `META_MODEL_ALIASES = {"ecmwf_ifs025": "ecmwf_ifs025_ensemble"}` (`openmeteo.py:20`) is applied to the meta URL only (`:271`); forecast calls still use `self.model` (`:252`). |
| N-R2-10 `/download` 500 on missing cache file | nit | **Fixed** | `api.py:598-605`: after `load_grid`, `not path.is_file()` → 404 "grid for run … is not cached (the source returned no data)". The empty-dataset case works because `load_grid` returns without saving (`:256-257`), so `is_file()` is false. |
| N-R2-11 dead `#attributionWn3` element | nit | **Fixed** | The `<span id="attributionWn3" hidden>` is removed (diff, `index.html` −1); grep finds no `attributionWn3` reference anywhere in `wndemo/` (only in review docs). |

## N-R2-1 numeric verification (default bbox 100,5,125,25, step 2)

Method: I replicated both sides in float64 — the SQL expression with
BigQuery `ROUND` semantics (nearest, halves away from zero) and the Python side
exactly as coded: nodes `np.arange(lat_min, lat_max + 1e-9, step)`
(`bigquery_wn3.py:485-486`), re-bin
`np.clip(np.rint((c − lat_min)/step).astype(int), 0, n−1)` (`:546-551`) into
the preallocated `(leads, n_lat, n_lon)` node grid (`:541-543`). Results:

- **Nodes.** lat: `[5, 7, 9, 11, 13, 15, 17, 19, 21, 23, 25]` (n=11);
  lon: `[100, 102, …, 124]` (n=13).
- **Centres land on nodes, exactly.** For any native lat in the bbox,
  `k' = ROUND((lat−5)/2) ∈ [0, 10]`, so the centre is `5 + 2k'` — a node by
  construction. Simulated with 0.25° and 0.1° native grids (81/101 and
  201/251 points per axis, including natives placed exactly on bin boundaries
  such as 6.0, 24.9, 100.5): **every centre was bitwise equal to a node
  double** (5.0+2k′ and 100.0+2k′ are exactly representable). The re-bin is the
  exact inverse: `centre − lat_min = 2k′` exactly, `/2 = k′` exactly,
  `np.rint(k′) = k′` — no half-integer ambiguity, so the old banker's-rounding
  collapse cannot recur.
- **No all-NaN interior rows.** Every one of the 11×13 nodes received ≥4
  contributing natives at 0.25° spacing and ≥10 at 0.1° spacing (boundary
  natives assign to one side or the other by ROUND-half-away, e.g. lat 6.0 →
  k′=1 → node 7; lat 24.9 → k′=10 → node 25; both stay on-node).
- **Old scheme reproduced for contrast.** With the pre-fix absolute
  `ROUND(lat/@step)*@step`, the default bbox yields empty (all-NaN) nodes
  `[7, 11, 15, 19, 23]` and occupied nodes `[5, 9, 13, 17, 21, 25]`, each
  averaging two adjacent cells — exactly the round-2 finding. The fix removes
  it.
- **Generality.** A non-aligned bbox (100.7, 5.3, 124.3, 25.4) passes the same
  checks. The `fetch_point` buffer path (origin `lat−0.06`, step 0.01,
  `bigquery_wn3.py:685-718`) passes for 207 origins (200 random) with 0.1°
  natives plus exact boundaries: every native is assigned to a nearest node.
  A 90,000-case sweep (3,000 random origins × steps 0.01–3.0 × offsets
  including exact bin boundaries) confirms `np.rint((centre − origin)/step)`
  always recovers the intended integer.
- **Two benign edge behaviours** (no action needed; noted so nobody "fixes"
  them into a regression):
  1. A native exactly at `lat_max` can map one node past the end when
     `lat_max` sits more than half a step beyond the last node; the `clip` at
     `:546-548` snaps it to the last node (a tie at the buffer edge only;
     cannot occur for the default bbox, where 25.0 **is** a node).
  2. numpy 2.x `np.arange` does not compute `start + i·step`, so for a
     decimal-unrepresentable origin an SQL centre can differ from the node
     value by 1 ulp (e.g. origin 4.94, step 0.01: centre 4.970000000000001 vs
     node 4.97). This is harmless **because** the centre value is only ever an
     input to `rint` → index, never compared for equality, and the sweep above
     proves index recovery. Do not add bitwise centre==node assertions.
- The pinned SQL substrings in `tests/test_bigquery.py:51-59` are unaffected by
  the change; the suite stays green. `fetch_point` rides the same relative
  path and is fixed by the same change.

Residual: the SQL binning path is still not exercised end-to-end by the tests
(see N-R3-2).

## New findings

### N-R3-1. should-fix. `/tracks?refine=true` on a stale cached run still fills an older run with the current forecast (S1 class, unguarded call site)

- `tracker.py:171` (`ds = source.fetch_grid(init, bbox, step_deg, ["pressure_msl"])`),
  called from `api.py:570` inside `/tracks`.
- The S1 fix added `ensure_latest_for_fetch` and wired it into the four
  `load_grid`/`load_point` fetch sites, but `tracker.refine` is a **fifth**
  direct source-fetch call site and bypasses the guard. Sequence for
  `run=<stale-but-cached>&refine=true` on an Open-Meteo backend (both defaults,
  `config.py:10`): `resolve_run` accepts the stale run because its grid is
  cached (`api.py:183-184`); `load_grid` returns the cached grid with no
  guard needed (`:232-233`); the unrefined tracks are computed from the correct
  cached grid (`:546-547`); then `tracker.refine` fetches **live** with the
  stale `init`, Open-Meteo ignores `init` and returns the current run
  (`openmeteo.py:543` even stamps the requested `init` into attrs), refined
  centres are computed from the current run's pressure field, and the
  collection is cached under the **stale run's** refined key (`api.py:539`,
  saved `:588-589`). Every later request for that run is served from that cache
  (`:541-543`) — silently and persistently mislabelled.
- Why should-fix rather than nit: it is the same failure class S1 named (wrong
  run's data labelled as the requested run), with the aggravating twist that it
  is cached, so it is not transient; `refine=true` is a documented API parameter
  (`README.md:68-71`); and the fix is one line. Mitigations, for fairness: it
  is opt-in (the UI never sends `refine` — no reference in `app.js`), capped at
  `MAX_REFINE_CALLS = 3` billed calls per request (`api.py:31`, `:566`),
  budget-gated (`:567`), and affects only the refinement overlay, not the base
  tracks or grid. To be clear, this is not newly introduced code — the refine
  call site predates `ec2acfc`; the new guard mechanism simply does not cover
  it, so the S1 class remains open.
- Fix (either): call `ensure_latest_for_fetch(name, source, init, "track
  refinement")` once before the refine loop in `/tracks` (next to `:548`), or
  take Claude's r2 alternative and have `OpenMeteoEnsemble` raise when the run
  it actually serves differs from the requested `init` — that would close this
  site and any future one.

### N-R3-2. nit. No regression tests were added with the fixes

The diff touches no test file, so three new code paths ship untested:

1. **Relative SQL binning** (N-R2-1): `FakeBQClient` ignores `job_config` and
   returns raw pre-binning fixture rows (`tests/wn_helpers.py:347-354`), so the
   `binned`/`six_hour`/window CTEs and the new centre expression are never
   exercised — the r2 N-R2-12 gap persists. The pinned-substring test
   (`tests/test_bigquery.py:51-59`) does not include the binning expression, so
   a revert to absolute binning would still pass the suite. Suggest: pin
   `"ROUND((lat - @lat_min)"` (and the lon twin) in
   `test_sql_has_required_clauses`, and add a fake-client mode that returns
   pre-binned centres to cover the re-bin path.
2. **S2 run-relative leads**: every Open-Meteo fixture uses `INIT == times[0]`
   (`tests/wn_helpers.py:19`, `:123`), which makes all the new
   `t >= result_init` filters no-ops; no test covers `init != times[0]` (the
   ECMWF-06Z mislabelling case itself). Suggest one fixture whose series starts
   6 h before `INIT`, asserting pre-init hours are excluded, leads are
   `t − INIT`, and precip windows shift.
3. **`ensure_latest_for_fetch`**: no test for the stale-run 404 or the
   `latest_init`-failure 503 branches (`api.py:202-224`).

### Sweep for other new defects

Nothing else found. Checked and cleared: parameter names/scope in both job-config
paths; the SQL remains valid GoogleSQL (plain expression SELECT, unchanged
`GROUP BY`/`ORDER BY` on aliases, `bigquery_wn3.py:305-323`); the
`OpenMeteoEnsemble` import behind the `isinstance` guard exists (`api.py:26`);
guards run under per-path RLocks but `latest_init` takes only leaf locks — no
new lock-ordering hazard; `/download` and unrefined `/tracks` paths behave for
stale cached runs; empty-leads datasets validate and are handled gracefully;
`_parse_time` tz-awareness makes the new comparisons safe. Pre-existing nits are
unchanged and not re-litigated here (dead `geography` fallback at
`bigquery_wn3.py:496-501`, direction mean×3 at `/point`, no negative cache for
`latest_init`, cache key ignoring bbox/step).

VERDICT: REVISE
