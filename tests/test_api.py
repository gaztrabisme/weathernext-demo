import threading
from datetime import timedelta

import numpy as np
import pytest
import wn_helpers as h
import xarray as xr
from fastapi.testclient import TestClient

RUN_A = "2026-12-18T00:00:00Z"
LATS = h.grid_axis(5.0, 25.0, 2.0)  # default WN_BBOX 100,5,125,25 at WN_GRID_STEP 2
LONS = h.grid_axis(100.0, 125.0, 2.0)
LEADS = list(h.FakeSource.LEADS)
UNAVAIL = "no credentials: run gcloud auth application-default login"


def exc(cls_name):
    cls = h.sym(cls_name)
    try:
        return cls("test")
    except TypeError:
        return cls()


@pytest.fixture
def fake():
    return h.FakeSource("fake")


@pytest.fixture
def make_client(make_settings):
    def factory(sources, env=None, **kw):
        from wndemo.api import create_app

        env = dict(env or {})
        env.setdefault("WN_BACKENDS", ",".join(sources))
        settings = make_settings(**env)
        return TestClient(create_app(settings, sources=sources), **kw)

    return factory


@pytest.fixture
def client(make_client, fake):
    return make_client({"fake": fake})


def expected_field(field, stat, lead, lats=LATS, lons=LONS):
    la, lo = np.meshgrid(lats, lons, indexing="ij")
    return h.field_value(field, la, lo, lead) + h.STAT_OFFSET[stat]


# ---------------------------------------------------------------- health / config


def test_health_is_200_even_with_unavailable_backend(make_client, fake):
    bad = h.FakeSource("bad", available=False, reason=UNAVAIL)
    c = make_client({"fake": fake, "bad": bad}, env={"WN_DAILY_CALL_BUDGET": 1234})
    r = c.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["default"] == "fake"
    assert set(body["backends"]) == {"fake", "bad"}
    assert body["backends"]["fake"]["available"] is True
    assert body["backends"]["bad"]["available"] is False
    assert "gcloud auth application-default login" in body["backends"]["bad"]["reason"]
    for b in body["backends"].values():
        assert {"available", "reason", "latest_run"} <= set(b)
    assert {"date", "used", "limit"} <= set(body["budget"])
    assert body["budget"]["limit"] == 1234
    assert h.parse_utc(body["backends"]["fake"]["latest_run"]) == h.INIT


def test_default_model_is_first_listed_backend(make_client):
    a, b = h.FakeSource("alpha"), h.FakeSource("beta")
    c = make_client({"beta": b, "alpha": a})  # WN_BACKENDS=beta,alpha
    assert c.get("/health").json()["default"] == "beta"
    c.get("/field", params={"field": "pressure_msl", "stat": "mean", "lead": 0})
    assert len(b.grid_calls) == 1 and len(a.grid_calls) == 0


def test_default_backends_when_env_unset(make_settings):
    from wndemo.api import create_app

    c = TestClient(create_app(make_settings()))  # no sources injected, network is blocked
    r = c.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["default"] == "openmeteo_wn2"
    assert list(body["backends"]) == ["openmeteo_wn2", "openmeteo_ecmwf_ens"]


def test_wn_backends_env_order_sets_default(make_settings):
    from wndemo.api import create_app

    s = make_settings(WN_BACKENDS="openmeteo_ecmwf_ens,openmeteo_wn2")
    body = TestClient(create_app(s)).get("/health").json()
    assert body["default"] == "openmeteo_ecmwf_ens"


def test_startup_prefetches_default_backend_grid_in_background(make_client, fake):
    other = h.FakeSource("other")
    c = make_client({"fake": fake, "other": other})
    with c:
        done = threading.Event()
        for _ in range(100):
            if fake.grid_calls:
                break
            done.wait(0.05)
        assert fake.grid_calls, "default backend grid was not prefetched"
        assert list(fake.grid_calls[0][1]) == [100.0, 5.0, 125.0, 25.0]
        assert fake.grid_calls[0][2] == 2.0
        assert list(fake.grid_calls[0][3]) == ["pressure_msl", "wind_speed_10m",
                                               "wind_direction_10m"]
        done.wait(0.2)
        assert other.grid_calls == []


def test_failed_prefetch_never_crashes_the_service(make_client):
    bad = h.FakeSource("fake", raises=RuntimeError("boom"))
    c = make_client({"fake": bad})
    with c:
        threading.Event().wait(0.3)
        assert c.get("/health").status_code == 200


# ---------------------------------------------------------------- runs / field / point


def test_runs_lists_latest_and_cached_runs(client, fake):
    r = client.get("/runs")
    assert r.status_code == 200
    body = r.json()
    assert body["model"] == "fake"
    assert [h.parse_utc(x) for x in body["runs"]] == [h.INIT]
    client.get("/field", params={"field": "pressure_msl", "stat": "mean", "lead": 0})
    fake.latest = h.INIT + timedelta(hours=12)
    runs = {h.parse_utc(x) for x in client.get("/runs", params={"model": "fake"}).json()["runs"]}
    assert runs == {h.INIT, h.INIT + timedelta(hours=12)}


@pytest.mark.parametrize("stat", ["mean", "p10", "p90"])
def test_field_shape_values_and_units(client, stat):
    r = client.get("/field", params={"model": "fake", "field": "pressure_msl", "stat": stat,
                                     "lead": 12})
    assert r.status_code == 200
    b = r.json()
    assert (b["model"], b["field"], b["stat"], b["lead_hours"]) == ("fake", "pressure_msl",
                                                                    stat, 12)
    assert b["units"] == "hPa"
    assert h.parse_utc(b["run"]) == h.INIT  # run defaults to latest
    np.testing.assert_allclose(b["lat"], LATS)
    np.testing.assert_allclose(b["lon"], LONS)
    vals = np.array(b["values"], dtype=float)
    assert vals.shape == (len(LATS), len(LONS))
    np.testing.assert_allclose(vals, expected_field("pressure_msl", stat, 12), rtol=1e-5)


def test_field_wind_speed_units_and_explicit_run(client):
    r = client.get("/field", params={"field": "wind_speed_10m", "stat": "mean", "lead": 6,
                                     "run": RUN_A})
    assert r.status_code == 200
    assert r.json()["units"] == "m/s"
    assert h.parse_utc(r.json()["run"]) == h.INIT


def test_field_outside_grid_fields_is_fetched_on_request(client, fake):
    r = client.get("/field", params={"field": "temperature_2m", "stat": "mean", "lead": 0})
    assert r.status_code == 200
    assert r.json()["units"] == "°C"
    assert any("temperature_2m" in call[3] for call in fake.grid_calls)
    np.testing.assert_allclose(np.array(r.json()["values"]),
                               expected_field("temperature_2m", "mean", 0), rtol=1e-5)


def test_point_series(client):
    r = client.get("/point", params={"model": "fake", "lat": 15.0, "lon": 112.0,
                                     "field": "pressure_msl"})
    assert r.status_code == 200
    b = r.json()
    assert (b["model"], b["field"], b["units"]) == ("fake", "pressure_msl", "hPa")
    assert h.parse_utc(b["run"]) == h.INIT
    assert b["lead_hours"] == LEADS
    for key, stat in (("mean", "mean"), ("p10", "p10"), ("p90", "p90")):
        assert len(b[key]) == len(LEADS)
        want = [float(h.field_value("pressure_msl", 15.0, 112.0, ld)) + h.STAT_OFFSET[stat]
                for ld in LEADS]
        np.testing.assert_allclose(b[key], want, rtol=1e-5)


# ---------------------------------------------------------------- tracks / download


def test_tracks_geojson(client):
    r = client.get("/tracks")
    assert r.status_code == 200
    fc = r.json()
    assert fc["type"] == "FeatureCollection"
    assert len(fc["features"]) == 1
    f = fc["features"][0]
    assert f["geometry"]["type"] == "LineString"
    assert f["properties"]["kind"] == "mean" and f["properties"]["member"] is None
    pts = f["properties"]["points"]
    assert len(pts) >= 2
    assert all(p["lead_hours"] % 6 == 0 for p in pts)
    assert set(pts[0]) >= {"lead_hours", "lat", "lon", "p_min"}
    assert abs(pts[0]["lat"] - 15.0) <= 1.5 and abs(pts[0]["lon"] - 112.0) <= 1.5
    assert pts[-1]["lon"] > pts[0]["lon"]  # the low moves east
    assert len(f["geometry"]["coordinates"]) == len(pts)


def test_download_returns_netcdf_readable_by_xarray(client, tmp_path):
    r = client.get("/download", params={"model": "fake"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/x-netcdf")
    path = tmp_path / "dl.nc"
    path.write_bytes(r.content)
    with xr.open_dataset(path) as ds:
        ds.load()
    assert ds.attrs["backend"] == "fake"
    assert h.parse_utc(ds.attrs["init_time"]) == h.INIT
    np.testing.assert_allclose(ds.lat.values, LATS)
    np.testing.assert_allclose(ds.lon.values, LONS)
    got = ds["pressure_msl_mean"].sel(lead_hours=12).values
    np.testing.assert_allclose(got, expected_field("pressure_msl", "mean", 12), rtol=1e-5)


# ---------------------------------------------------------------- cache


def test_second_default_request_does_not_refetch_and_file_is_written(client, fake, tmp_path):
    p = {"field": "pressure_msl", "stat": "mean", "lead": 6}
    assert client.get("/field", params=p).status_code == 200
    assert client.get("/field", params={**p, "lead": 12, "stat": "p90"}).status_code == 200
    assert len(fake.grid_calls) == 1
    assert (tmp_path / "cache" / "fake" / "20261218T00Z_grid.nc").is_file()


def test_point_is_cached_under_pt_pattern(client, fake, tmp_path):
    p = {"lat": 15.0, "lon": 112.0, "field": "pressure_msl"}
    assert client.get("/point", params=p).status_code == 200
    assert client.get("/point", params=p).status_code == 200
    assert len(fake.point_calls) == 1
    files = sorted(f.name for f in (tmp_path / "cache" / "fake").glob("*_pt_*.nc"))
    assert len(files) == 1 and files[0].startswith("20261218T00Z_pt_")


def test_real_adapter_second_request_makes_no_http_call(make_client, tmp_path):
    from wndemo.budget import DailyBudget
    from wndemo.sources.openmeteo import OpenMeteoEnsemble

    mock = h.OpenMeteoMock(h.load_fixture("openmeteo_wn2_3pt.json"))
    src = OpenMeteoEnsemble(model="google_weathernext2_ensemble", name="openmeteo_wn2",
                            client=mock.client(),
                            budget=DailyBudget(limit=10000, path=tmp_path / "b.json"))
    c = make_client({"openmeteo_wn2": src}, env={"WN_BBOX": "108,16,110,16"})
    p = {"model": "openmeteo_wn2", "field": "pressure_msl", "stat": "mean", "lead": 12,
         "run": RUN_A}
    r1 = c.get("/field", params=p)
    assert r1.status_code == 200
    n = len(mock.requests)
    assert n >= 1
    assert c.get("/field", params={**p, "stat": "p10"}).status_code == 200
    assert len(mock.requests) == n
    assert (tmp_path / "cache" / "openmeteo_wn2" / "20261218T00Z_grid.nc").is_file()


# ---------------------------------------------------------------- errors


@pytest.mark.parametrize("path,params", [
    ("/field", {"field": "pressure_msl", "stat": "mean", "lead": 0}),
    ("/point", {"lat": 15.0, "lon": 112.0, "field": "pressure_msl"}),
    ("/runs", {}),
    ("/tracks", {}),
    ("/download", {}),
])
def test_unknown_model_is_400(client, path, params):
    assert client.get(path, params={**params, "model": "nope"}).status_code == 400


def test_unknown_field_is_400(client):
    assert client.get("/field", params={"field": "humidity", "stat": "mean",
                                        "lead": 0}).status_code == 400
    assert client.get("/point", params={"lat": 15.0, "lon": 112.0,
                                        "field": "humidity"}).status_code == 400


def test_unknown_stat_is_400(client):
    assert client.get("/field", params={"field": "pressure_msl", "stat": "p99",
                                        "lead": 0}).status_code == 400


def test_unavailable_backend_is_503_with_its_reason(make_client, fake):
    bad = h.FakeSource("bad", available=False, reason=UNAVAIL)
    c = make_client({"fake": fake, "bad": bad})
    for path, params in (
        ("/field", {"field": "pressure_msl", "stat": "mean", "lead": 0}),
        ("/point", {"lat": 15.0, "lon": 112.0, "field": "pressure_msl"}),
        ("/tracks", {}),
        ("/download", {}),
    ):
        r = c.get(path, params={**params, "model": "bad"})
        assert r.status_code == 503, path
        assert "gcloud auth application-default login" in r.text
    assert c.get("/health").status_code == 200


def test_budget_exceeded_is_429(make_client):
    src = h.FakeSource("fake", raises=exc("BudgetExceeded"))
    c = make_client({"fake": src})
    r = c.get("/field", params={"field": "pressure_msl", "stat": "mean", "lead": 0})
    assert r.status_code == 429
    assert r.json()["detail"].startswith("daily Open-Meteo free budget reached")


def test_query_too_large_is_413(make_client):
    src = h.FakeSource("fake", raises=exc("QueryTooLarge"))
    c = make_client({"fake": src})
    r = c.get("/field", params={"field": "pressure_msl", "stat": "mean", "lead": 0})
    assert r.status_code == 413
