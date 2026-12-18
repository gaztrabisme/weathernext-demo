# Round-4 review of demo/weathernext (reviewer: Qwen)

Scope: re-review of the round-3 fixes in commit `eea66d2` vs `9462ef4`
(`git diff 9462ef4 eea66d2 -- demo/weathernext/wndemo`: `api.py` +1,
`sources/openmeteo.py` +26/−3; no test files touched — the regression
tests were staged in `9462ef4`). Read-only: I edited no code and did not
run the server. I re-ran both suites
(`.venv/bin/python -m pytest -q`): locked **112 passed, 1 deselected**
(the live-marked test); `tests_regress` **12 passed**. The
precipitation-window check below drove the real `OpenMeteoEnsemble.fetch_point`
through `httpx.MockTransport` from a scratch script placed at the worktree
root (the sandbox blocks /tmp writes), run, and deleted immediately — it is
not part of the tree. Paths are relative to `demo/weathernext/`.

Items reviewed: my round-3 N-R3-1 (should-fix); Claude's round-3 N1 and N2
(should-fix). The coordinator-accepted residual (meta.json 200 without the
run-time field → `times[0]` fallback) is addressed only as nit N-R4-1, per
instructions.

## Item status

| Item | r3 severity | Status | Evidence |
|---|---|---|---|
| N-R3-1 `/tracks?refine=true` on a stale run fetched current data | should-fix | **Fixed** | The one-line guard I suggested in r3 is implemented verbatim: `api.py:550` `ensure_latest_for_fetch(name, source, init, "track refinement")`, placed after the cache-hit early return (`:541-545`) and `if not refine: return base` (`:548-549`), before the refine loop (`:554-587`, `tracker.refine` at `:571`). A stale cached run with `refine=true` now 404s (`:217-224`) before any billed call, so nothing mislabelled can be cached under the stale refined key (`:589-590` is unreachable on that path). Non-Open-Meteo sources pass through (`:206-207`), so BigQuery refinement is unaffected. Cached refined tracks still return before the guard — no extra meta call and no spurious 404 for a fully-cached response. All five fetch/refine sites are now guarded: `api.py:235`, `:249`, `:278`, `:288` (r2 S1) plus `:550`; `tracker.py:171` is reachable only from `api.py:571`. Regression test `test_refine_on_stale_run_makes_no_billed_call_and_caches_nothing_current` asserts `world.forecast_requests == []`. No spurious refusal of a legitimate latest-run request — see the dedicated section below. |
| N1 a partial first-lead precipitation window must be NaN | should-fix | **Fixed** | `openmeteo.py:457-463` infers `native_step = min(positive timestamp deltas)` (1.0 fallback for a degenerate series) and `steps_per_window = max(1, round(6.0/native_step))`; `:464-476` builds each lead's window `(target−6h, target] ∩ [result_init, ∞)` and records `None` when `len(window) < steps_per_window`; the consumer (`:526-530`) skips `None`, leaving mean/p10/p90/members NaN (arrays pre-filled at `:483-488`), which `contract.validate` accepts (it has no NaN check) and `_sanitize_json` renders as `null` in the API. Claude's scenario (init 18Z, series from 00Z, hourly) now yields NaN for lead 6 and 6.0 for leads 12/18/24, pinned by `test_first_lead_precipitation_with_incomplete_window_is_nan` and `test_first_lead_precipitation_is_null_in_the_api`. No complete window is wrongly marked NaN on WN2, ECMWF, or gapped series — seven-scenario numeric check below. |
| N2 a meta.json fetch failure must not guess the run time from `times[0]` | should-fix | **Fixed** | `openmeteo.py:278-281`: `httpx.HTTPError` — which covers `ConnectError`, `TimeoutException`, and the `HTTPStatusError` raised by `raise_for_status` — now becomes `UpstreamError`. `latest_init` (`:304-325`) does not catch it, so it propagates to every call site, all guarded: `resolve_run` no-run branch → 503 with reason (`api.py:174-181`); run-specified branch → degrades to the cached-runs 404 (`:186-199`); `ensure_latest_for_fetch` → 503 (`:209-216`); startup prefetch → `prefetch_errors` (`:328-332`); `/health` → `latest_run = None` (`:411-419` — `latest_init_cached` can now also raise, and it is caught there); `/runs` → logs a warning and proceeds (`:441-445`). The `times[0]` guess (`_billed_latest_init`, `:296-301`) is now reached only when meta returns 200 without a usable run field (see N-R4-1). Regression tests pin both failure modes ("http500", "connect") at source and API level (4 tests). |

## Can the window logic wrongly mark a complete window NaN?

Method: the scratch script drove the real `fetch_point` (mock transport;
meta reports the init) over seven scenarios and compared **every** lead
against first-principles expectations: a lead's 6-hour window requires the
native steps whose coverage end falls in `(T−6h, T]` and is `>= init`; the
window is complete only if every required step is present in the series;
the expected value is the sum of the present samples, else NaN. **All seven
scenarios pass:**

| # | Scenario | Result |
|---|---|---|
| 1 | WN2 6-hourly, clean, init == times[0] | All leads complete (`steps_per_window = 1`; every lead with an exact index has its target as a single native sample). No NaN. |
| 2 | ECMWF 3-hourly, clean, init == times[0] | Leads 6–42 are the correct pair sums. Lead 0 → NaN — the only NaN, and intended (discussion below). |
| 3 | ECMWF 3-hourly with a gap (09Z missing) | Only lead 12 (window `{09Z, 12Z}`) → NaN; leads 6/18/24/… complete. `native_step` stays 3 (one enlarged delta cannot change the min). |
| 4 | WN2 6-hourly with a gap (06Z missing) | Lead 6 is absent entirely (the `-1` sentinel, pre-existing); leads 12+ complete. No false NaN. |
| 5 | WN2, series starts after init (Claude's N1 setup) | Lead 6 = the single native 6-hour sample → complete, correct value. WN2 is unaffected by the N1 scenario because each native sample already *is* a 6-hour sum. |
| 6 | ECMWF, series starts after init (exactly Claude's N1 case) | First lead (6) → NaN (window holds 1 of 2 required steps); leads 12+ are complete pair sums. The pre-fix under-reporting is eliminated. |
| 7 | ECMWF, init mid-series (the common 06Z case) | Only lead 0 → NaN; every lead ≥ 6 complete. |

**ECMWF lead 0 is always NaN** — worth stating plainly because it is a
visible behaviour change: the window `(init−6h, init]` can only contain
samples `>= init` (the `t >= result_init` filter predates this commit — it
came with S2 and was reviewed in r2/r3), so for a 3-hourly model the window
holds 1 of the 2 required steps → NaN. Pre-fix, ECMWF lead 0 reported a
3-hour sum labelled as a 6-hour value — exactly the under-reporting class
N1 named. NaN is the conservative direction Claude's finding asked for, and
the locked ECMWF test
(`tests/test_openmeteo.py::test_ecmwf_precipitation_summed_over_pairs_of_3h_steps`)
deliberately asserts only leads 6/12/24, so nothing is contradicted. WN2
lead 0 is unchanged (`steps_per_window = 1`): the sample at init genuinely
is the 6-hour sum ending at init.

Robustness of the inference itself: `min(positive deltas)` errs toward NaN
(the safe direction) if an anomalous small delta ever appears; zero deltas
(duplicate timestamps) are excluded by `delta > 0`; a gap only enlarges a
delta, never shrinks the min. A single-sample series (no deltas) falls back
to `native_step = 1.0` → `steps_per_window = 6` → precip NaN — conservative
and unreachable with `forecast_days=15`. `round(6.0/native_step)` is exact
for every step either shipped model produces (1 → 6, 3 → 2, 6 → 1); a
hypothetical non-standard step that does not divide 6 cleanly would
over-require samples (again NaN-safe, never over-permissive). No scenario
produces a false NaN on a complete window.

## Can `ensure_latest_for_fetch` in /tracks refuse a legitimate latest-run request?

No. With `run` omitted, `resolve_run` (`api.py:538` → `:172-181`) sets
`init = latest_init()`, and the guard (`:550` → `:209`) reads the same
value from the 600 s TTL cache (`openmeteo.py:306-310`) — within one
request the two comparisons cannot diverge, so the latest run is always
accepted. Explicit `run=<latest>`: the same TTL-cached value → accepted.
Stale cached run: 404 — the intended refusal, and the regression test
confirms zero billed calls. Non-Open-Meteo source: pass-through. Meta down:
503 with reason, consistent with the four pre-existing S1 guards; note that
for a *stale cached* run with meta down the request 503s rather than 404s
(staleness is undeterminable without meta) — honest and consistent with the
r2 design. Cached refined tracks bypass the guard entirely. The only
theoretical refusal window is Claude's pre-existing N4 (600 s TTL vs a run
boundary): if the cache expires between `resolve_run` and the guard *and* a
new run publishes in that instant, a request legitimate on arrival 404s.
Unchanged by this commit and equally applicable to the four existing guards;
nit-level, no action.

## New findings

No blockers and no should-fixes.

### N-R4-1. nit. A malformed-JSON 200 still reaches the `times[0]` guess (same class as the accepted residual)

`openmeteo.py:293-294`: a 200 whose body is not valid JSON (or whose run
field is non-finite, `:290-291`) returns `None` from `_meta_init`, and
`latest_init` falls through to `_billed_latest_init` → `times[0]`
(`:296-301`, `:316-317`). This is the same path as the residual the
coordinator already accepted (200 without the field), one input wider; the
N2 fix correctly narrowed the *HTTP-failure* class, which was the actual
should-fix. Not worse than a nit; no action needed beyond the accepted
residual. (Related observation: the locked tests' `OpenMeteoMock` has no
meta route — its param parser raises `KeyError('latitude')` before the
request is recorded, which lands in the new `except Exception: return None`
branch at `:282-283` and falls back to `times[0]` = `INIT`. That is why the
locked suite stays green, including `test_latest_init_uses_one_cheap_call`.)

### N-R4-2. nit. 404 wording for the refinement case

`api.py:221-222` renders "track refinement is not cached for run …", which
reads as if a refinement artefact is missing rather than "refinement cannot
be served for this run; Open-Meteo only serves the latest run (…)". The
message template is pre-existing; only the `what` string is new. Cosmetic.

## Sweep for other new defects

Nothing else found. Checked and cleared: the guard runs inside
`lock_for(path)` but `latest_init` takes only leaf locks — no new
lock-ordering hazard; `BudgetExceeded`/`QueryTooLarge` are re-raised before
the generic wrap in both `resolve_run` and the guard (429/413 preserved);
`precip_windows` is keyed by lead index and built once per point from the
first object's time grid — all objects in one response share one grid
(pre-existing pattern, same as `lead_indices`); `values[:, window_indices].sum(axis=1)`
sums over samples per member and `_nanmean` then averages members — semantics
unchanged for complete windows; NaN passes `contract.validate` and becomes
`null` via `_sanitize_json`, pinned by the API regression test;
`latest_init_cached` may now raise but its only caller catches; the diff
touches no JS/HTML and no cache keys. Pre-existing nits are unchanged and
not re-litigated here (Claude's N3 503-vs-502 and N4 TTL window; the stale
`SPEC.md:59` line "The run time is the first `hourly.time` value", which
predates the S2 fix).

VERDICT: APPROVE
