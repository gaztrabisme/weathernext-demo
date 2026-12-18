import numpy as np
import pytest
import wn_helpers as h

BBOX = (108.0, 16.0, 110.0, 18.0)  # step 2 -> grid points (16|18, 108|110)
ALL = ["pressure_msl", "wind_speed_10m", "wind_direction_10m", "precipitation_6h",
       "temperature_2m"]
GRID = [(16.0, 108.0), (16.0, 110.0), (18.0, 108.0), (18.0, 110.0)]
U, V, SPD, KELVIN = 3.0, -4.0, 5.0, 300.15


def cells():
    """Two 0.1-degree cells per grid point, with different pressure (Pa)."""
    out = []
    for gi, (la, lo) in enumerate(GRID):
        base = 100000.0 + 100.0 * gi
        out.append((la, lo, base, U, V, SPD, KELVIN))
        out.append((la + 0.1, lo + 0.1, base + 1000.0, U, V, SPD, KELVIN))
    return out


def expected_pa(gi):
    return 100000.0 + 100.0 * gi + 500.0


@pytest.fixture
def fake():
    return h.FakeBQClient(h.bq_rows(cells(), hours=range(13)))


def make(fake, max_bytes=10_000_000_000):
    from wndemo.sources.bigquery_wn3 import BigQueryWN3

    return BigQueryWN3(project="proj", dataset="ds", client=fake, max_bytes=max_bytes)


def test_dry_run_over_max_bytes_raises_before_real_query(fake):
    fake.dry_bytes = 2_000
    src = make(fake, max_bytes=1_000)
    with pytest.raises(h.sym("QueryTooLarge")):
        src.fetch_grid(h.INIT, BBOX, 2.0, ALL)
    assert fake.dry_sql and fake.real_sql == []


def test_dry_run_within_limit_runs_dry_first_then_real(fake):
    fake.dry_bytes = 1_000
    make(fake, max_bytes=1_000).fetch_grid(h.INIT, BBOX, 2.0, ALL)  # == max is allowed
    assert fake.order[0] == "dry" and "real" in fake.order


def test_sql_has_required_clauses(fake):
    make(fake).fetch_grid(h.INIT, BBOX, 2.0, ALL)
    for sql in (fake.dry_sql[0], fake.real_sql[0]):
        s = h.norm_sql(sql)
        assert "init_time = @init" in s
        assert "ST_INTERSECTS(geography" in s
        assert "MOD(hours, 6) = 0" in s
        assert "UNNEST" in s.upper()
        assert "proj.ds.weathernext_3_0_0_0p1deg" in s.replace("`", "")


def test_result_is_contract_valid_and_flagged_unverified(fake):
    from wndemo.contract import validate

    src = make(fake)
    ds = src.fetch_grid(h.INIT, BBOX, 2.0, ALL)
    validate(ds)
    assert bool(ds.attrs["source_units_verified"]) is False
    assert ds.attrs["backend"] == src.name
    assert h.parse_utc(ds.attrs["init_time"]) == h.INIT
    assert list(ds.lat.values) == [16.0, 18.0] and list(ds.lon.values) == [108.0, 110.0]
    assert set(ds.lead_hours.values) >= {6, 12}
    assert all(int(x) % 6 == 0 for x in ds.lead_hours.values)


def test_pressure_pa_to_hpa_and_cells_averaged_onto_grid(fake):
    ds = make(fake).fetch_grid(h.INIT, BBOX, 2.0, ALL)
    for gi, (la, lo) in enumerate(GRID):
        cell = ds.sel(lead_hours=6, lat=la, lon=lo)
        np.testing.assert_allclose(cell["pressure_msl_mean"], expected_pa(gi) / 100.0, rtol=1e-6)
        np.testing.assert_allclose(cell["pressure_msl_p10"], (expected_pa(gi) - 100.0) / 100.0,
                                   rtol=1e-6)
        np.testing.assert_allclose(cell["pressure_msl_p90"], (expected_pa(gi) + 100.0) / 100.0,
                                   rtol=1e-6)


def test_kelvin_to_celsius_and_speed_unchanged(fake):
    ds = make(fake).fetch_grid(h.INIT, BBOX, 2.0, ALL)
    cell = ds.sel(lead_hours=12, lat=16.0, lon=108.0)
    np.testing.assert_allclose(cell["temperature_2m_mean"], KELVIN - 273.15, atol=1e-4)
    np.testing.assert_allclose(cell["temperature_2m_p10"], KELVIN - 1.0 - 273.15, atol=1e-4)
    np.testing.assert_allclose(cell["wind_speed_10m_mean"], SPD, rtol=1e-6)


def test_precipitation_is_sum_of_six_hourly_means_in_mm(fake):
    ds = make(fake).fetch_grid(h.INIT, BBOX, 2.0, ALL)
    p = ds["precipitation_6h_mean"].sel(lat=16.0, lon=108.0)
    # hourly means are 0.0001 * hour (metres); lead 6 = hours 1..6, lead 12 = hours 7..12
    np.testing.assert_allclose(p.sel(lead_hours=6), 0.0001 * sum(range(1, 7)) * 1000, rtol=1e-6)
    np.testing.assert_allclose(p.sel(lead_hours=12), 0.0001 * sum(range(7, 13)) * 1000, rtol=1e-6)


def test_direction_from_mean_uv(fake):
    ds = make(fake).fetch_grid(h.INIT, BBOX, 2.0, ALL)
    want = float(np.degrees(np.arctan2(-U, -V)) % 360.0)  # wind from the north-west
    got = float(ds["wind_direction_10m_mean"].sel(lead_hours=6, lat=18.0, lon=110.0))
    assert h.circ_diff(got, want) < 0.01
    assert "wind_direction_10m_p10" not in ds


def test_fetch_point_returns_1x1_grid(fake):
    from wndemo.contract import validate

    ds = make(fake).fetch_point(h.INIT, 16.0, 108.0, ["pressure_msl"])
    validate(ds)
    assert ds.sizes["lat"] == 1 and ds.sizes["lon"] == 1


def test_status_without_client_or_credentials_is_unavailable_and_never_raises(monkeypatch):
    from wndemo.sources.bigquery_wn3 import BigQueryWN3

    for var in ("GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", "/nonexistent-home")
    monkeypatch.setenv("CLOUDSDK_CONFIG", "/nonexistent-gcloud-config")
    src = BigQueryWN3(project="proj", dataset="ds", max_bytes=1000)  # must not raise
    st = src.status()
    assert st["available"] is False
    assert "gcloud auth application-default login" in st["reason"]
