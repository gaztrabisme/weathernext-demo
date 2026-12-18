import json

import pytest
import wn_helpers as h

F3 = ["pressure_msl", "wind_speed_10m", "wind_direction_10m"]
BIG = (100.0, 10.0, 104.0, 16.0)  # step 2 -> 3 lon x 4 lat = 12 points

MODELS = [
    ("google_weathernext2_ensemble", "openmeteo_wn2", "openmeteo_wn2_3pt.json"),
    ("ecmwf_ifs025", "openmeteo_ecmwf_ens", "openmeteo_ecmwf_3pt.json"),
]


@pytest.fixture(params=MODELS, ids=["wn2", "ecmwf"])
def om(request, tmp_path):
    model, name, fx = request.param
    return h.make_om(tmp_path, h.load_fixture(fx), model=model, name=name, cost=9.0)


def test_grid_is_split_into_requests_within_80_unit_estimate(om):
    src, mock, _ = om
    ds = src.fetch_grid(h.INIT, BIG, 2.0, F3)
    assert len(mock.requests) > 1
    for r in mock.requests:
        assert r["n_loc"] * len(r["vars"]) * 7.0 <= 80.0
    sent = [
        (la, lo)
        for r in mock.requests
        for la, lo in zip(r["params"]["latitude"].split(","), r["params"]["longitude"].split(","),
                          strict=True)
    ]
    assert len(sent) == 12 and len(set(sent)) == 12  # every point exactly once
    assert ds.sizes["lat"] == 4 and ds.sizes["lon"] == 3
    assert list(ds.lat.values) == [10.0, 12.0, 14.0, 16.0]
    assert list(ds.lon.values) == [100.0, 102.0, 104.0]


def test_actual_header_cost_is_recorded_not_the_estimate(om):
    src, mock, bpath = om
    src.fetch_grid(h.INIT, BIG, 2.0, F3)
    used = json.loads(bpath.read_text())["used"]
    assert used == pytest.approx(9.0 * len(mock.requests))


def test_fixture_cost_header_is_recorded(tmp_path):
    cost = h.fixture_cost("openmeteo_wn2_3pt.headers")
    src, mock, bpath = h.make_om(tmp_path, h.load_fixture("openmeteo_wn2_3pt.json"), cost=cost)
    src.fetch_grid(h.INIT, (108.0, 16.0, 110.0, 16.0), 2.0, F3)
    assert json.loads(bpath.read_text())["used"] == pytest.approx(cost * len(mock.requests))


def test_budget_exceeded_before_any_http_call_for_grid(tmp_path):
    src, mock, _ = h.make_om(tmp_path, h.load_fixture("openmeteo_wn2_3pt.json"), limit=5)
    with pytest.raises(h.sym("BudgetExceeded")):
        src.fetch_grid(h.INIT, BIG, 2.0, F3)
    assert mock.requests == []


def test_budget_exceeded_before_any_http_call_for_point_and_latest(tmp_path):
    src, mock, _ = h.make_om(tmp_path, h.load_fixture("openmeteo_wn2_3pt.json"), limit=5)
    with pytest.raises(h.sym("BudgetExceeded")):
        src.fetch_point(h.INIT, 16.0, 108.0, F3)
    with pytest.raises(h.sym("BudgetExceeded")):
        src.latest_init()
    assert mock.requests == []


def test_budget_used_so_far_counts_against_the_limit(tmp_path):
    from datetime import UTC, datetime

    (tmp_path / "budget.json").write_text(
        json.dumps({"date_utc": datetime.now(UTC).date().isoformat(), "used": 99}))
    _, mock, _ = h.make_om(tmp_path, h.load_fixture("openmeteo_wn2_3pt.json"), limit=100)
    src, mock, _ = h.make_om(tmp_path, h.load_fixture("openmeteo_wn2_3pt.json"), limit=100)
    with pytest.raises(h.sym("BudgetExceeded")):
        src.fetch_point(h.INIT, 16.0, 108.0, ["pressure_msl"])
    assert mock.requests == []
