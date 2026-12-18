"""Data contract for forecast datasets."""

from __future__ import annotations

import numpy as np
import xarray as xr

STATS = ("mean", "p10", "p25", "p50", "p75", "p90")

UNITS = {
    "pressure_msl": "hPa",
    "wind_speed_10m": "m/s",
    "wind_direction_10m": "degrees",
    "precipitation_6h": "mm",
    "temperature_2m": "°C",
}

FIELDS = tuple(UNITS)

REQUIRED_ATTRS = ("init_time", "backend", "source_units_verified")
STAT_DIMS = ("lead_hours", "lat", "lon")
MEMBER_DIMS = ("member", "lead_hours", "lat", "lon")


class ContractError(Exception):
    """Raised when a dataset does not satisfy the forecast contract."""


def allowed_stats(field: str) -> tuple[str, ...]:
    if field == "wind_direction_10m":
        return ("mean",)
    return STATS


def _var_parts(var: str) -> tuple[str, str]:
    if var.endswith("_members"):
        return var[: -len("_members")], "members"
    for stat in STATS:
        suffix = "_" + stat
        if var.endswith(suffix):
            return var[: -len(suffix)], stat
    return var, ""


def validate(ds: xr.Dataset) -> xr.Dataset:
    """Check a forecast dataset against the contract and return it."""
    if not isinstance(ds, xr.Dataset):
        raise ContractError("expected an xarray.Dataset")

    for attr in REQUIRED_ATTRS:
        if attr not in ds.attrs:
            raise ContractError(f"missing required attribute {attr!r}")

    for coord in ("lat", "lon", "lead_hours"):
        if coord not in ds.coords and coord not in ds.dims:
            raise ContractError(f"missing required coordinate {coord!r}")

    lat = np.asarray(ds["lat"].values, dtype=float)
    lon = np.asarray(ds["lon"].values, dtype=float)
    leads = np.asarray(ds["lead_hours"].values)
    if lat.ndim != 1 or lat.size > 1 and np.any(np.diff(lat) <= 0):
        raise ContractError("lat coordinate must be ascending")
    if lon.ndim != 1 or lon.size > 1 and np.any(np.diff(lon) <= 0):
        raise ContractError("lon coordinate must be ascending")
    if leads.ndim != 1 or np.any(np.mod(leads, 6) != 0):
        raise ContractError("lead_hours must be multiples of 6")

    fields_present: set[str] = set()
    stats_present: dict[str, set[str]] = {}

    for var in ds.data_vars:
        base, kind = _var_parts(str(var))
        if base not in UNITS or kind == "":
            raise ContractError(f"unknown field or variable {var!r}")
        fields_present.add(base)
        if kind == "members":
            if tuple(ds[var].dims) != MEMBER_DIMS:
                raise ContractError(
                    f"variable {var!r} has dims {ds[var].dims}, expected {MEMBER_DIMS}"
                )
            continue
        if kind not in allowed_stats(base):
            raise ContractError(f"unknown stat {kind!r} for field {base!r} in {var!r}")
        if tuple(ds[var].dims) != STAT_DIMS:
            raise ContractError(
                f"variable {var!r} has dims {ds[var].dims}, expected {STAT_DIMS}"
            )
        stats_present.setdefault(base, set()).add(kind)

    for field in sorted(fields_present):
        for stat in allowed_stats(field):
            if stat not in stats_present.get(field, set()):
                raise ContractError(f"missing stat {stat!r} for field {field!r}")

    return ds
