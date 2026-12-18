import numpy as np
import pytest
import wn_helpers as h

BBOX = (108.0, 16.0, 110.0, 16.0)  # two grid points at step 2: (16,108) and (16,110)
F3 = ["pressure_msl", "wind_speed_10m", "wind_direction_10m"]

CASES = {
    "wn2": {"file": "openmeteo_wn2_3pt.json", "model": "google_weathernext2_ensemble",
            "name": "openmeteo_wn2", "n_members": 64},
    "ecmwf": {"file": "openmeteo_ecmwf_3pt.json", "model": "ecmwf_ifs025",
              "name": "openmeteo_ecmwf_ens", "n_members": 51},
}


@pytest.fixture(params=["wn2", "ecmwf"])
def case(request, tmp_path):
    c = {**CASES[request.param]}
    c["key"] = request.param
    c["payload"] = h.load_fixture(c["file"])
    c["src"], c["mock"], c["budget_path"] = h.make_om(
        tmp_path, c["payload"], model=c["model"], name=c["name"])
    return c


@pytest.fixture
def grid(case):
    return case["src"].fetch_grid(h.INIT, BBOX, 2.0, F3)


def obj_for(case, lat, lon):
    for o in case["payload"]:
        if o["latitude"] == lat and o["longitude"] == lon:
            return o
    raise KeyError((lat, lon))


def expected_members(case, lat, lon, var, lead):
    hourly = obj_for(case, lat, lon)["hourly"]
    i = h.time_index(hourly["time"], h.INIT, lead)
    return h.members(hourly, var)[:, i]


def test_contract_valid_and_attrs(case, grid):
    from wndemo.contract import validate

    assert validate(grid) is grid
    assert grid.attrs["backend"] == case["name"] == case["src"].name
    assert bool(grid.attrs["source_units_verified"]) is True
    assert h.parse_utc(grid.attrs["init_time"]) == h.INIT  # first hourly.time


def test_coords_and_leads(grid):
    np.testing.assert_allclose(grid.lat.values, [16.0])
    np.testing.assert_allclose(grid.lon.values, [108.0, 110.0])
    # both models end up 6-hourly; fixtures span 2026-12-18T00 .. 2026-12-19T18/21
    assert list(grid.lead_hours.values) == list(range(0, 43, 6))
    assert grid["pressure_msl_mean"].dims == ("lead_hours", "lat", "lon")


def test_request_goes_to_ensemble_endpoint_with_model(case, grid):
    req = case["mock"].requests[0]
    assert req["host"] == "ensemble-api.open-meteo.com"
    assert req["path"] == "/v1/ensemble"
    assert req["params"]["models"] == case["model"]
    if case["key"] == "wn2":
        assert req["params"]["temporal_resolution"] == "native"


@pytest.mark.parametrize("lead", [12, 30])
@pytest.mark.parametrize("lon", [108.0, 110.0])
def test_pressure_stats_equal_numpy_over_all_members(case, grid, lead, lon):
    m = expected_members(case, 16.0, lon, "pressure_msl", lead)
    assert len(m) == case["n_members"]
    cell = grid.sel(lead_hours=lead, lat=16.0, lon=lon)
    np.testing.assert_allclose(cell["pressure_msl_mean"], np.mean(m), rtol=1e-5)
    for stat, q in (("p10", 10), ("p25", 25), ("p50", 50), ("p75", 75), ("p90", 90)):
        np.testing.assert_allclose(cell[f"pressure_msl_{stat}"], np.percentile(m, q), rtol=1e-5)


@pytest.mark.parametrize("lead", [12, 30])
def test_wind_speed_converted_from_kmh_to_ms(case, grid, lead):
    m = expected_members(case, 16.0, 110.0, "wind_speed_10m", lead) / 3.6
    cell = grid.sel(lead_hours=lead, lat=16.0, lon=110.0)
    np.testing.assert_allclose(cell["wind_speed_10m_mean"], np.mean(m), rtol=1e-5)
    np.testing.assert_allclose(cell["wind_speed_10m_p10"], np.percentile(m, 10), rtol=1e-5)
    np.testing.assert_allclose(cell["wind_speed_10m_p90"], np.percentile(m, 90), rtol=1e-5)


@pytest.mark.parametrize("lead", [12, 30])
def test_wind_direction_is_vector_circular_mean_only_mean_stat(case, grid, lead):
    hourly = obj_for(case, 16.0, 108.0)["hourly"]
    i = h.time_index(hourly["time"], h.INIT, lead)
    spd = h.members(hourly, "wind_speed_10m")[:, i]
    deg = h.members(hourly, "wind_direction_10m")[:, i]
    want = h.direction_from_uv(spd, deg)
    got = float(grid["wind_direction_10m_mean"].sel(lead_hours=lead, lat=16.0, lon=108.0))
    assert h.circ_diff(got, want) < 0.05
    assert "wind_direction_10m_p10" not in grid


def test_members_variable_has_all_members_including_control(case, grid):
    mem = grid["pressure_msl_members"]
    assert mem.dims == ("member", "lead_hours", "lat", "lon")
    assert mem.sizes["member"] == case["n_members"]
    want = np.sort(expected_members(case, 16.0, 108.0, "pressure_msl", 18))
    got = np.sort(mem.sel(lead_hours=18, lat=16.0, lon=108.0).values)
    np.testing.assert_allclose(got, want, rtol=1e-5)


def test_fetch_point_is_a_1x1_grid(case):
    from wndemo.contract import validate

    ds = case["src"].fetch_point(h.INIT, 16.0, 110.0, F3)
    validate(ds)
    assert ds.sizes["lat"] == 1 and ds.sizes["lon"] == 1
    assert float(ds.lat[0]) == 16.0 and float(ds.lon[0]) == 110.0
    m = expected_members(case, 16.0, 110.0, "pressure_msl", 6)
    np.testing.assert_allclose(
        ds["pressure_msl_mean"].sel(lead_hours=6).values.ravel(), np.mean(m), rtol=1e-5)


# ------------------------------------------------------------ synthetic payloads


def test_circular_mean_near_north_wraps_correctly(tmp_path):
    times = h.times_every(6, 3)
    deg = np.array([[350.0] * 3, [350.0] * 3, [350.0] * 3, [10.0] * 3])  # control + 3 members
    spd = np.full((4, 3), 36.0)
    obj = h.synth_object(16.0, 108.0, times, {"wind_direction_10m": deg, "wind_speed_10m": spd},
                         {"wind_direction_10m": "°", "wind_speed_10m": "km/h"})
    src, _, _ = h.make_om(tmp_path, obj)
    ds = src.fetch_point(h.INIT, 16.0, 108.0, ["wind_direction_10m"])
    want = h.direction_from_uv(np.full(4, 10.0), deg[:, 0])
    got = float(ds["wind_direction_10m_mean"].sel(lead_hours=6).values.ravel()[0])
    assert 350 < want < 360 or want < 1  # the true mean is just west of north, not 265
    assert h.circ_diff(got, want) < 0.05


def test_circular_mean_symmetric_around_north_is_zero(tmp_path):
    times = h.times_every(6, 3)
    deg = np.array([[350.0] * 3, [10.0] * 3, [350.0] * 3, [10.0] * 3])
    spd = np.full((4, 3), 36.0)
    obj = h.synth_object(16.0, 108.0, times, {"wind_direction_10m": deg, "wind_speed_10m": spd},
                         {"wind_direction_10m": "°", "wind_speed_10m": "km/h"})
    src, _, _ = h.make_om(tmp_path, obj)
    ds = src.fetch_point(h.INIT, 16.0, 108.0, ["wind_direction_10m"])
    got = float(ds["wind_direction_10m_mean"].sel(lead_hours=12).values.ravel()[0])
    assert h.circ_diff(got, 0.0) < 0.05


def test_member_count_is_read_from_response_not_hardcoded(tmp_path):
    times = h.times_every(6, 4)
    p = np.arange(5 * 4, dtype=float).reshape(5, 4) + 1000
    obj = h.synth_object(16.0, 108.0, times, {"pressure_msl": p}, {"pressure_msl": "hPa"})
    src, _, _ = h.make_om(tmp_path, obj)
    ds = src.fetch_point(h.INIT, 16.0, 108.0, ["pressure_msl"])
    assert ds["pressure_msl_members"].sizes["member"] == 5
    np.testing.assert_allclose(ds["pressure_msl_p90"].sel(lead_hours=6).values.ravel(),
                               np.percentile(p[:, 1], 90), rtol=1e-6)


def test_ecmwf_precipitation_summed_over_pairs_of_3h_steps(tmp_path):
    n = 16
    times = h.times_every(3, n)
    k = np.arange(n, dtype=float)
    pr = np.stack([(m + 1) * 0.1 * (k + 1) for m in range(4)])  # 3-hourly amounts
    obj = h.synth_object(16.0, 108.0, times, {"precipitation": pr}, {"precipitation": "mm"})
    src, _, _ = h.make_om(tmp_path, obj, model="ecmwf_ifs025", name="openmeteo_ecmwf_ens")
    ds = src.fetch_point(h.INIT, 16.0, 108.0, ["precipitation_6h"])
    from wndemo.contract import validate

    validate(ds)
    assert list(ds.lead_hours.values)[:3] in ([0, 6, 12], [6, 12, 18])
    for lead in (6, 12, 24):
        i = lead // 3  # step at `lead`; the previous 3 h step is i - 1 (Open-Meteo: preceding sum)
        six = pr[:, i] + pr[:, i - 1]
        got = ds["precipitation_6h_mean"].sel(lead_hours=lead).values.ravel()[0]
        np.testing.assert_allclose(got, np.mean(six), rtol=1e-5)
        got90 = ds["precipitation_6h_p90"].sel(lead_hours=lead).values.ravel()[0]
        np.testing.assert_allclose(got90, np.percentile(six, 90), rtol=1e-5)


def test_wn2_precipitation_and_temperature_pass_through_in_native_units(tmp_path):
    times = h.times_every(6, 4)
    pr = np.stack([np.array([0.0, 1.0, 2.0, 3.0]) + m for m in range(3)])
    tc = np.stack([np.array([20.0, 21.0, 22.0, 23.0]) + m for m in range(3)])
    obj = h.synth_object(16.0, 108.0, times, {"precipitation": pr, "temperature_2m": tc},
                         {"precipitation": "mm", "temperature_2m": "°C"})
    src, _, _ = h.make_om(tmp_path, obj)
    ds = src.fetch_point(h.INIT, 16.0, 108.0, ["precipitation_6h", "temperature_2m"])
    got = ds["precipitation_6h_mean"].sel(lead_hours=12).values.ravel()[0]
    np.testing.assert_allclose(got, np.mean(pr[:, 2]), rtol=1e-5)
    got = ds["temperature_2m_mean"].sel(lead_hours=18).values.ravel()[0]
    np.testing.assert_allclose(got, np.mean(tc[:, 3]), rtol=1e-5)


def test_latest_init_uses_one_cheap_call(tmp_path):
    payload = h.load_fixture("openmeteo_wn2_latest.json")
    src, mock, bpath = h.make_om(tmp_path, payload, cost=h.fixture_cost(
        "openmeteo_wn2_latest.headers"))
    got = src.latest_init()
    assert h.parse_utc(got.isoformat()) == h.INIT
    assert len(mock.requests) == 1
    req = mock.requests[0]
    assert req["n_loc"] == 1 and len(req["vars"]) == 1
    import json

    assert json.loads(bpath.read_text())["used"] == pytest.approx(6.4)
