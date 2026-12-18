import httpx
import pytest
import wn_helpers as h


@pytest.mark.live
def test_live_wn2_two_points_one_field_passes_contract(tmp_path):
    from wndemo.budget import DailyBudget
    from wndemo.contract import validate
    from wndemo.sources.openmeteo import OpenMeteoEnsemble

    src = OpenMeteoEnsemble(
        model="google_weathernext2_ensemble", name="openmeteo_wn2",
        client=httpx.Client(timeout=60),
        budget=DailyBudget(limit=500, path=tmp_path / "budget.json"))
    init = src.latest_init()
    ds = src.fetch_grid(init, (108.0, 16.0, 110.0, 16.0), 2.0, ["pressure_msl"])
    validate(ds)
    assert ds.sizes["lat"] == 1 and ds.sizes["lon"] == 2
    assert h.parse_utc(ds.attrs["init_time"]) == h.parse_utc(init.isoformat())
