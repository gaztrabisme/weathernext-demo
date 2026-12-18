"""Regression tests for the round-3 review findings (see reviews/review-*-r3.md)."""

from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
import regress_helpers as rh
import wn_helpers as h
from fastapi.testclient import TestClient

BBOX = (100.0, 5.0, 125.0, 25.0)
LATS = np.arange(5.0, 25.0 + 1e-9, 2.0)
LONS = np.arange(100.0, 125.0 + 1e-9, 2.0)


def make_app(make_settings, sources, **env):
    from wndemo.api import create_app

    env.setdefault("WN_BACKENDS", ",".join(sources))
    return TestClient(create_app(make_settings(**env), sources=sources))


# ------------------------------------------------ 1. BigQuery relative binning


class CapturingBQClient(h.FakeBQClient):
    def __init__(self, rows):
        super().__init__(rows)
        self.configs = []

    def query(self, sql, job_config=None, **kwargs):
        self.configs.append(job_config)
        return super().query(sql, job_config=job_config, **kwargs)


def _params(config) -> dict:
    out = {}
    for p in config.query_parameters:
        if isinstance(p, dict):
            out[p["name"]] = p["value"]
        else:
            out[p.name] = p.value
    return out


def _node_pa(i, j):
    return 100000.0 + 100.0 * (i * len(LONS) + j)


def test_bigquery_relative_binning_sql_params_and_no_empty_rows():
    from wndemo.sources.bigquery_wn3 import BigQueryWN3

    cells = [
        (float(la), float(lo), _node_pa(i, j), 3.0, -4.0, 5.0, 300.15)
        for i, la in enumerate(LATS)
        for j, lo in enumerate(LONS)
    ]
    fake = CapturingBQClient(h.bq_rows(cells, hours=(0, 6, 12)))
    src = BigQueryWN3(project="proj", dataset="ds", client=fake, max_bytes=10_000_000_000)
    ds = src.fetch_grid(h.INIT, BBOX, 2.0, ["pressure_msl"])

    for sql in (fake.dry_sql[0], fake.real_sql[0]):
        s = h.norm_sql(sql)
        assert "@lat_min + ROUND((lat - @lat_min) / @step) * @step" in s
        assert "@lon_min + ROUND((lon - @lon_min) / @step) * @step" in s
    for cfg in fake.configs:
        params = _params(cfg)
        assert params["lat_min"] == 5.0 and params["lon_min"] == 100.0
        assert params["step"] == 2.0

    assert list(ds.lat.values) == list(LATS) and list(ds.lon.values) == list(LONS)
    p = ds["pressure_msl_mean"].sel(lead_hours=6)
    assert np.isfinite(p.values).all()
    for i in range(len(LATS)):  # no all-NaN latitude row, interior included
        assert np.isfinite(p.values[i]).any()
    for i, la in enumerate(LATS):
        for j, lo in enumerate(LONS):
            np.testing.assert_allclose(
                float(p.sel(lat=la, lon=lo)), _node_pa(i, j) / 100.0, rtol=1e-6
            )


# ------------------------------------------------ 2. leads relative to the run


def test_openmeteo_leads_are_relative_to_run_init_not_series_start(tmp_path):
    init = datetime(2026, 12, 18, 6, 0, tzinfo=UTC)
    start = init - timedelta(hours=6)
    n = 31  # 00Z .. 06Z next day
    k = np.arange(n, dtype=float)
    p = np.stack([1000.0 + k + 0.5 * m for m in range(3)])
    obj = rh.series_object(start, n, {"pressure_msl": p}, {"pressure_msl": "hPa"})
    src, _ = rh.make_source(tmp_path, obj, meta=init)
    ds = src.fetch_point(init, 16.0, 108.0, ["pressure_msl"])

    leads = [int(x) for x in ds.lead_hours.values]
    assert leads == [0, 6, 12, 18, 24]
    assert min(leads) >= 0
    assert h.parse_utc(ds.attrs["init_time"]) == init
    for lead in leads:
        idx = 6 + lead  # series index of init + lead
        got = float(ds["pressure_msl_mean"].sel(lead_hours=lead).values.ravel()[0])
        np.testing.assert_allclose(got, np.mean(p[:, idx]), rtol=1e-6)


# ------------------------------------------------ 3. first-lead precipitation


def _partial_window_source(tmp_path, meta=None):
    init = datetime(2026, 12, 17, 18, 0, tzinfo=UTC)
    start = datetime(2026, 12, 18, 0, 0, tzinfo=UTC)
    n = 31
    pr = np.ones((3, n))  # 1 mm per hour for every member
    obj = rh.series_object(start, n, {"precipitation": pr}, {"precipitation": "mm"})
    src, world = rh.make_source(tmp_path, obj, meta=meta or init)
    return src, world, init


def test_first_lead_precipitation_with_incomplete_window_is_nan(tmp_path):
    src, _, init = _partial_window_source(tmp_path)
    ds = src.fetch_point(init, 16.0, 108.0, ["precipitation_6h"])
    assert int(ds.lead_hours.values[0]) == 6  # series starts 6 h after the run
    for stat in ("mean", "p10", "p90"):
        first = float(ds[f"precipitation_6h_{stat}"].sel(lead_hours=6).values.ravel()[0])
        assert np.isnan(first), f"{stat} for the partial first window must be NaN, got {first}"
    for lead in (12, 18, 24):  # complete windows keep their sums
        got = float(ds["precipitation_6h_mean"].sel(lead_hours=lead).values.ravel()[0])
        assert got == pytest.approx(6.0)


def test_first_lead_precipitation_is_null_in_the_api(tmp_path, make_settings):
    src, _, init = _partial_window_source(tmp_path)
    c = make_app(make_settings, {rh.WN2: src})
    r = c.get("/point", params={"run": rh.iso(init), "lat": 16, "lon": 108,
                                "field": "precipitation_6h"})
    assert r.status_code == 200, r.text
    body = r.json()
    i6 = body["lead_hours"].index(6)
    assert body["mean"][i6] is None
    i12 = body["lead_hours"].index(12)
    assert body["mean"][i12] == pytest.approx(6.0)


# ------------------------------------------------ 4. meta fallback


def _latest_series_payload(start):
    n = 40
    ones = np.ones((3, n))
    series = {
        "pressure_msl": 1000.0 * ones,
        "wind_speed_10m": 5.0 * ones,
        "wind_direction_10m": 90.0 * ones,
        "precipitation": ones,
        "temperature_2m": 25.0 * ones,
    }
    units = {"pressure_msl": "hPa", "wind_speed_10m": "m/s", "wind_direction_10m": "°",
             "precipitation": "mm", "temperature_2m": "°C"}
    return rh.series_object(start, n, series, units)


@pytest.mark.parametrize("meta_mode", ["http500", "connect"])
def test_latest_init_raises_when_meta_fails_instead_of_guessing(tmp_path, meta_mode):
    start = datetime(2026, 12, 18, 0, 0, tzinfo=UTC)  # today 00Z, not the run init
    src, _ = rh.make_source(tmp_path, _latest_series_payload(start), meta=meta_mode)
    try:
        got = src.latest_init()
    except Exception:  # noqa: BLE001
        return
    pytest.fail(f"latest_init guessed {got} from the first timestamp of the series")


@pytest.mark.parametrize("meta_mode", ["http500", "connect"])
def test_field_without_run_is_503_when_meta_fails(tmp_path, make_settings, meta_mode):
    start = datetime(2026, 12, 18, 0, 0, tzinfo=UTC)
    src, _ = rh.make_source(tmp_path, _latest_series_payload(start), meta=meta_mode)
    c = make_app(make_settings, {rh.WN2: src}, WN_BBOX="108,16,110,18", WN_GRID_STEP="2")
    r = c.get("/field", params={"field": "pressure_msl"})
    assert r.status_code == 503, f"got {r.status_code}: {r.text[:200]}"
    assert r.json().get("detail")


# ------------------------------------------------ 5. refinement on a stale run


def _cache_older_grid(make_settings_dir, name=rh.WN2, fields=("pressure_msl",)):
    from wndemo import cache

    ds = h.build_dataset(LATS, LONS, h.FakeSource.LEADS, list(fields), init=rh.OLDER,
                         backend=name)
    cache.save_dataset(ds, cache.grid_path(make_settings_dir, name, rh.OLDER))


def _stale_world(tmp_path, make_settings, fields=("pressure_msl",)):
    n = 40
    p = np.full((3, n), 1000.0)
    obj = rh.series_object(rh.NEWER, n, {"pressure_msl": p}, {"pressure_msl": "hPa"})
    src, world = rh.make_source(tmp_path, obj, meta=rh.NEWER)
    c = make_app(make_settings, {rh.WN2: src})
    cache_dir = tmp_path / "cache"
    _cache_older_grid(cache_dir, fields=fields)
    return c, world, cache_dir


def test_refine_on_stale_run_makes_no_billed_call_and_caches_nothing_current(
    tmp_path, make_settings
):
    from wndemo import cache

    c, world, cache_dir = _stale_world(tmp_path, make_settings)
    run = rh.iso(rh.OLDER)

    base = c.get("/tracks", params={"run": run})
    assert base.status_code == 200, base.text
    assert base.json()["features"], "precondition: the cached older grid must yield tracks"
    assert world.forecast_requests == []

    r = c.get("/tracks", params={"run": run, "refine": "true"})
    assert world.forecast_requests == [], "billed Open-Meteo call made for a stale run"
    if r.status_code in (404, 409):
        assert r.json().get("detail")
    else:
        assert r.status_code == 200, r.text
        assert r.json() == base.json()  # unrefined tracks, refinement skipped
    refined = cache.tracks_path(cache_dir, rh.WN2, rh.OLDER, refined=True)
    if refined.is_file():
        assert cache.load_json(refined) == base.json()


# ------------------------------------------------ 6. stale-run guard


def test_point_for_older_run_without_cached_point_is_404_and_no_forecast_call(
    tmp_path, make_settings
):
    c, world, _ = _stale_world(tmp_path, make_settings)
    r = c.get("/point", params={"run": rh.iso(rh.OLDER), "lat": 16, "lon": 108})
    assert r.status_code == 404, r.text
    assert r.json().get("detail")
    assert world.forecast_requests == []


def test_field_missing_from_older_cached_grid_is_404_and_no_forecast_call(
    tmp_path, make_settings
):
    c, world, _ = _stale_world(tmp_path, make_settings)
    r = c.get("/field", params={"run": rh.iso(rh.OLDER), "field": "temperature_2m"})
    assert r.status_code == 404, r.text
    assert world.forecast_requests == []


def test_field_without_run_is_503_with_reason_when_latest_init_raises(tmp_path, make_settings):
    class Broken(h.FakeSource):
        def latest_init(self):
            raise RuntimeError("upstream latest lookup exploded")

    c = make_app(make_settings, {"fake": Broken("fake")})
    r = c.get("/field")
    assert r.status_code == 503, r.text
    assert "upstream latest lookup exploded" in r.json()["detail"]
