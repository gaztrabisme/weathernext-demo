import numpy as np
import pytest
import wn_helpers as h

ALL = ["pressure_msl", "wind_speed_10m", "wind_direction_10m", "precipitation_6h", "temperature_2m"]


def valid(leads=(0, 6, 12), fields=None, **kw):
    return h.build_dataset([10.0, 12.0, 14.0], [105.0, 107.0], list(leads),
                           fields or ALL, **kw)


def contract():
    from wndemo import contract as c

    return c


def test_validate_accepts_valid_dataset_and_returns_it():
    ds = valid()
    assert contract().validate(ds) is ds


def test_validate_accepts_leads_starting_at_six_and_members():
    ds = valid(leads=(6, 12, 18), n_members=3)
    assert contract().validate(ds) is ds


def test_validate_accepts_direction_with_mean_only():
    ds = valid(fields=["wind_direction_10m"])
    assert set(ds.data_vars) == {"wind_direction_10m_mean"}
    contract().validate(ds)


@pytest.mark.parametrize("attr", ["init_time", "backend"])
def test_validate_rejects_missing_attr(attr):
    ds = valid()
    del ds.attrs[attr]
    with pytest.raises(contract().ContractError) as ei:
        contract().validate(ds)
    assert attr in str(ei.value)


def test_validate_rejects_wrong_dim_order():
    ds = valid()
    ds["pressure_msl_mean"] = ds["pressure_msl_mean"].transpose("lat", "lon", "lead_hours")
    with pytest.raises(contract().ContractError) as ei:
        contract().validate(ds)
    msg = str(ei.value).lower()
    assert "pressure_msl_mean" in msg or "dim" in msg


def test_validate_rejects_unknown_field():
    ds = valid()
    ds["humidity_mean"] = ds["pressure_msl_mean"].copy()
    with pytest.raises(contract().ContractError) as ei:
        contract().validate(ds)
    assert "humidity" in str(ei.value)


def test_validate_rejects_missing_stat():
    ds = valid().drop_vars("pressure_msl_p90")
    with pytest.raises(contract().ContractError) as ei:
        contract().validate(ds)
    assert "p90" in str(ei.value)


def test_validate_rejects_descending_lat():
    ds = valid().isel(lat=slice(None, None, -1))
    assert float(ds.lat[0]) > float(ds.lat[-1])
    with pytest.raises(contract().ContractError) as ei:
        contract().validate(ds)
    assert "lat" in str(ei.value).lower()


def test_validate_rejects_descending_lon():
    ds = valid().isel(lon=slice(None, None, -1))
    with pytest.raises(contract().ContractError):
        contract().validate(ds)


def test_validate_rejects_lead_not_multiple_of_six():
    ds = valid(leads=(0, 6, 9, 18))
    with pytest.raises(contract().ContractError) as ei:
        contract().validate(ds)
    assert "lead" in str(ei.value).lower()


def test_contract_error_is_an_exception_subclass():
    assert issubclass(contract().ContractError, Exception)
    assert np.all(valid().lead_hours.values % 6 == 0)
