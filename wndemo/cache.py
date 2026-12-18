"""NetCDF dataset cache."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import xarray as xr


def _to_utc(init: datetime) -> datetime:
    if init.tzinfo is None:
        init = init.replace(tzinfo=UTC)
    return init.astimezone(UTC)


def init_token(init: datetime) -> str:
    return _to_utc(init).strftime("%Y%m%dT%HZ")


def _coord_text(value: float) -> str:
    return f"{float(value):g}"


def cache_dir_for(cache_dir: str | Path, backend: str) -> Path:
    return Path(cache_dir) / backend


def grid_path(cache_dir: str | Path, backend: str, init: datetime) -> Path:
    return cache_dir_for(cache_dir, backend) / f"{init_token(init)}_grid.nc"


def point_path(
    cache_dir: str | Path, backend: str, init: datetime, lat: float, lon: float
) -> Path:
    kind = f"pt_{_coord_text(lat)}_{_coord_text(lon)}"
    return cache_dir_for(cache_dir, backend) / f"{init_token(init)}_{kind}.nc"


def list_cached_runs(cache_dir: str | Path, backend: str) -> list[datetime]:
    directory = cache_dir_for(cache_dir, backend)
    if not directory.is_dir():
        return []
    runs: set[datetime] = set()
    for path in directory.glob("*.nc"):
        token = path.stem.split("_", 1)[0]
        try:
            runs.add(datetime.strptime(token, "%Y%m%dT%HZ").replace(tzinfo=UTC))
        except ValueError:
            continue
    return sorted(runs)


def _normalise_attrs(attrs: dict) -> dict:
    out = {}
    for key, value in attrs.items():
        if isinstance(value, (bool, np.bool_)):
            out[key] = int(bool(value))
        elif isinstance(value, (np.integer, np.floating)):
            out[key] = value.item()
        elif isinstance(value, (str, int, float)):
            out[key] = value
        elif value is None:
            out[key] = ""
        else:
            out[key] = str(value)
    return out


def save_dataset(ds: xr.Dataset, path: str | Path) -> Path:
    """Write an xarray Dataset to NetCDF3 using scipy."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    out = ds.copy(deep=False)
    out.attrs = _normalise_attrs(dict(ds.attrs))
    tmp = path.with_name(path.name + ".tmp")
    # scipy reads/writes NetCDF3; the .nc suffix is required by xarray's engine inference.
    out.to_netcdf(tmp, engine="scipy")
    tmp.replace(path)
    return path


def load_dataset(path: str | Path) -> xr.Dataset:
    """Read a cached NetCDF3 dataset, restoring boolean attrs."""
    path = Path(path)
    with xr.open_dataset(path, engine="scipy") as opened:
        ds = opened.load()
    attrs = dict(ds.attrs)
    if "source_units_verified" in attrs:
        attrs["source_units_verified"] = bool(attrs["source_units_verified"])
    ds.attrs = attrs
    return ds
