# Review r4 (Claude) of commit eea66d2

Scope: diff 9462ef4..eea66d2 (wndemo/api.py, wndemo/sources/openmeteo.py), tests_regress/. Read-only; no server, no network. I read the code and the regression tests; I did not rerun the suites (coordinator reports 112 + 12 pass).

## Item table

| Item | Status | Evidence |
|---|---|---|
| N1 partial first-lead precipitation window is NaN | Fixed for the stated case | openmeteo.py:457-476 (window kept only if len >= steps_per_window), :527-529 (`continue` leaves the NaN fill). Regression tests test_regress.py:119 and :131 (NaN in dataset, null in API). |
| N2 failed meta.json fetch gives 503, not a guessed run | Fixed | openmeteo.py:275-283 raise UpstreamError on httpx.HTTPError; latest_init does not catch it (the billed fallback is only reached when meta is None); api.py:173-181 and :208-216 map it to 503. /health catches it (api.py:418). Tests test_regress.py:163, :174. |
| N-R3-1 /tracks?refine=true on a stale run fetched current data | Fixed | api.py:550 guard sits before any billed call and after the unrefined base is loaded. Test test_regress.py:205. |
| Accepted gap: meta 200 without run-time field falls back to times[0] | Agree it is a nit | Not raised further. |

## New findings

1. **should-fix: openmeteo.py:466-476 (steps_per_window from the global minimum step) can mark complete windows NaN when the series changes step.** `native_step` is the minimum delta over the whole 15-day series. The ECMWF IFS ensemble is 3-hourly to about 144 h and 6-hourly after (this was flagged in review-claude.md:150 as expected behaviour; the recorded fixture covers only 2 days, so it does not exercise it). With native_step 3, steps_per_window is 2, but every window beyond 144 h holds one 6-hourly step, so it is NaN. Before this commit those windows were correct (one 6 h sum). Result: ECMWF precipitation_6h would silently be missing for leads 150 h and later, which is half of a 15-day baseline. I could not verify the live step layout offline. Fix: judge completeness locally. A window is complete when the steps it contains cover exactly 6 h, that is `(times[last] - times[first-1])` equals 6 h, where `first-1` is the preceding timestamp (or init, if the first index is the run start). The 144 h boundary needs a test; I cannot confirm it from the fixtures.
2. **nit: lead 0 is not "always NaN" and the two sources differ.** Lead 0 window is (init-6h, init], clipped by `t >= result_init` to the single step at init. WN2 native 6-hourly: steps_per_window 1, window length 1, so it is kept and returns whatever the API holds at init (previously the same). ECMWF 3-hourly (steps 2) and hourly series (steps 6): length 1, so NaN. NaN is the right answer physically (no accumulation window is fully inside the run), and acceptable for the UI, but WN2 lead 0 stays a sum of one value that really is the previous 6 h. Suggest NaN for lead 0 for every source, for consistency.
3. **nit: openmeteo.py:325 stale-cache path.** The previous code could fall back to the expired cached latest run when the billed lookup failed. A meta failure now always raises, even with an expired cache entry. This is the intended N2 behaviour; only noting it.
4. **nit: api.py:550 refine on a stale run with no cached refined file now returns 404** instead of the unrefined tracks. The regression test accepts 404/409/200, so this is allowed. Fine; mention in the README if you care.

## Window logic checks

- WN2 6-hourly native: native_step 6, steps 1; every window one element, kept. Lead 0 kept (see 2).
- ECMWF 3-hourly (the 2-day fixture): steps 2; leads >= 6 have two elements, kept; lead 0 NaN. Correct. Beyond 144 h: see 1.
- Missing step: the minimum delta is unchanged by a gap, so the window is one short and becomes NaN. Correct. Only an entirely 6-hourly series with a gap would mis-infer, and a 6-hourly gap gives an empty window (index may also be -1), which is skipped.
- Refine guard on the latest run: latest_init is cached for the TTL and equals the run, so the guard passes; it cannot refuse the latest run unless meta changes between resolve_run and the guard (then a 404 is the right answer).
- /health: latest_init_cached can now raise from _meta_init, but the caller catches it.

## Round-4 addendum

Finding 1 is withdrawn as a should-fix. The coordinator supplied live evidence (not re-checked by me, no network): a native-resolution ECMWF call returned 120 timestamps with a uniform 3 h step, including after 144 h, and the running server on eea66d2 returns non-null precipitation_6h for all 34 leads after 144 h (only lead 0 null; WN2 has no nulls). My premise (6-hourly tail) was an expectation from memory and is false for this endpoint, so the global-minimum step is correct for both sources. I downgrade it to a nit: the inference would mis-mark windows if a provider ever mixed step lengths, so a local completeness check remains a cheap hardening. Findings 2-4 stay nits. No open blocker or should-fix.

VERDICT: APPROVE
