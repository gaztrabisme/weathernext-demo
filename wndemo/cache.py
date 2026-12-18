"""NetCDF dataset and GeoJSON cache."""

from __future__ import annotations

import json
import os
import tempfile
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


def tracks_path(
    cache_dir: str | Path, backend: str, init: datetime, refined: bool = False
) -> Path:
    suffix = "tracks_refined.json" if refined else "tracks.json"
    return cache_dir_for(cache_dir, backend) / f"{init_token(init)}_{suffix}"


def list_cached_runs(cache_dir: str | Path, backend: str) -> list[datetime]:
    directory = cache_dir_for(cache_dir, backend)
    if not directory.is_dir():
        return []
    runs: set[datetime] = set()
    for path in directory.glob("*_grid.nc"):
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


def _atomic_write(path: Path, writer) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        writer(tmp)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return path


def save_dataset(ds: xr.Dataset, path: str | Path) -> Path:
    """Write an xarray Dataset to NetCDF3 atomically."""
    path = Path(path)
    out = ds.copy(deep=False)
    out.attrs = _normalise_attrs(dict(ds.attrs))

    def _write(tmp: Path) -> None:
        # scipy reads/writes NetCDF3; a .nc suffix is required by xarray's engine inference.
        target = tmp.with_name(tmp.name + ".nc")
        try:
            out.to_netcdf(target, engine="scipy")
            os.replace(target, tmp)
        finally:
            if target.exists():
                try:
                    target.unlink()
                except OSError:
                    pass

    return _atomic_write(path, _write)


def load_dataset(path: str | Path) -> xr.Dataset:
    """Read a cached NetCDF3 dataset, restoring boolean attrs."""
    path = Path(path)
    with xr.open_dataset(path, engine="scipy") as opened:
        ds = opened.load()
    attrs = dict(ds.attrs)
    if "source_units_verified" in attrs:
        attrs["source_units_verified"] = bool(attrs["source_units_verified"])
    if "precipitation_percentiles_approx" in attrs:
        attrs["precipitation_percentiles_approx"] = int(
            attrs["precipitation_percentiles_approx"]
        )
    ds.attrs = attrs
    return ds


def save_json(data: dict, path: str | Path) -> Path:
    path = Path(path)

    def _write(tmp: Path) -> None:
        tmp.write_text(json.dumps(data, allow_nan=False))

    return _atomic_write(path, _write)


def load_json(path: str | Path) -> dict:
    return json.loads(Path(path).read_text())
