"""Low-pressure centre detection and track linking."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np
import xarray as xr

EARTH_RADIUS_KM = 6371.0


@dataclass
class Centre:
    lat: float
    lon: float
    p_min: float
    depth: float
    lead_hours: int | None = None


@dataclass
class Track:
    points: list[Centre] = field(default_factory=list)


def _haversine_km(lat1: float, lon1: float, lat2: np.ndarray, lon2: np.ndarray) -> np.ndarray:
    p1 = math.radians(lat1)
    p2 = np.radians(lat2)
    dphi = p2 - p1
    dlambda = np.radians(lon2 - lon1)
    a = np.sin(dphi / 2.0) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dlambda / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_KM * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))


def _distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    return float(_haversine_km(lat1, lon1, np.array([lat2]), np.array([lon2]))[0])


def find_centres(
    mslp: xr.DataArray,
    min_depth_hpa: float = 2.0,
    ring_km: float = 500.0,
) -> list[Centre]:
    """Find interior local minima whose depth below the surrounding ring is large enough."""
    da = mslp
    extra_dims = [d for d in da.dims if d not in ("lat", "lon")]
    if extra_dims:
        da = da.isel({d: 0 for d in extra_dims})
    da = da.transpose("lat", "lon")
    values = np.asarray(da.values, dtype=float)
    lats = np.asarray(da["lat"].values, dtype=float)
    lons = np.asarray(da["lon"].values, dtype=float)
    n_lat, n_lon = values.shape
    if n_lat < 3 or n_lon < 3:
        return []

    lon_grid, lat_grid = np.meshgrid(lons, lats)
    centres: list[Centre] = []
    for i in range(1, n_lat - 1):
        for j in range(1, n_lon - 1):
            centre_value = float(values[i, j])
            neighbours = [
                values[i - 1, j - 1],
                values[i - 1, j],
                values[i - 1, j + 1],
                values[i, j - 1],
                values[i, j + 1],
                values[i + 1, j - 1],
                values[i + 1, j],
                values[i + 1, j + 1],
            ]
            if centre_value > min(neighbours):
                continue
            dist = _haversine_km(float(lats[i]), float(lons[j]), lat_grid, lon_grid)
            ring_mask = (dist >= 0.8 * ring_km) & (dist <= 1.2 * ring_km)
            if not np.any(ring_mask):
                continue
            ring_mean = float(np.mean(values[ring_mask]))
            depth = ring_mean - centre_value
            if depth >= min_depth_hpa:
                centres.append(
                    Centre(
                        lat=float(lats[i]),
                        lon=float(lons[j]),
                        p_min=centre_value,
                        depth=depth,
                    )
                )
    return centres


def _with_lead(centre: Centre, lead: int) -> Centre:
    return Centre(
        lat=float(centre.lat),
        lon=float(centre.lon),
        p_min=float(centre.p_min),
        depth=float(centre.depth),
        lead_hours=int(lead),
    )


def link_tracks(
    centres_by_lead: dict[int, list[Centre]],
    max_step_km: float = 400.0,
) -> list[Track]:
    """Greedily link centres between consecutive 6-hour leads."""
    all_tracks: list[Track] = []
    active: list[Track] = []
    previous_lead: int | None = None

    for lead in sorted(centres_by_lead):
        centres = list(centres_by_lead[lead])
        if previous_lead is None or lead != previous_lead + 6:
            active = []

        candidates: list[tuple[float, int, int]] = []
        for ti, track in enumerate(active):
            last = track.points[-1]
            for ci, centre in enumerate(centres):
                dist = _distance_km(last.lat, last.lon, centre.lat, centre.lon)
                if dist <= max_step_km:
                    candidates.append((dist, ti, ci))
        candidates.sort(key=lambda item: item[0])

        used_tracks: set[int] = set()
        used_centres: set[int] = set()
        assigned: dict[int, int] = {}
        for _dist, ti, ci in candidates:
            if ti in used_tracks or ci in used_centres:
                continue
            used_tracks.add(ti)
            used_centres.add(ci)
            assigned[ti] = ci

        next_active: list[Track] = []
        for ti, track in enumerate(active):
            if ti in assigned:
                track.points.append(_with_lead(centres[assigned[ti]], lead))
                next_active.append(track)

        for ci, centre in enumerate(centres):
            if ci in used_centres:
                continue
            track = Track(points=[_with_lead(centre, lead)])
            all_tracks.append(track)
            next_active.append(track)

        active = next_active
        previous_lead = lead

    return [track for track in all_tracks if len(track.points) >= 2]


def refine(
    source,
    init: datetime,
    centre: Centre,
    half_width_deg: float = 1.0,
    step_deg: float = 0.25,
) -> Centre:
    """Refetch a small fine-resolution pressure patch around a coarse centre."""
    bbox = (
        float(centre.lon) - half_width_deg,
        float(centre.lat) - half_width_deg,
        float(centre.lon) + half_width_deg,
        float(centre.lat) + half_width_deg,
    )
    ds = source.fetch_grid(init, bbox, step_deg, ["pressure_msl"])
    leads = [int(v) for v in ds["lead_hours"].values]
    if not leads:
        raise ValueError("refine fetched a dataset with no lead_hours")
    if centre.lead_hours is not None and int(centre.lead_hours) in leads:
        lead = int(centre.lead_hours)
    else:
        lead = leads[0]
    field = ds["pressure_msl_mean"].sel(lead_hours=lead)
    fine = find_centres(field, min_depth_hpa=0.5, ring_km=60.0)
    if not fine:
        values = np.asarray(field.transpose("lat", "lon").values, dtype=float)
        flat_index = int(np.nanargmin(values))
        i, j = np.unravel_index(flat_index, values.shape)
        lat = float(np.asarray(field["lat"].values)[i])
        lon = float(np.asarray(field["lon"].values)[j])
        return Centre(lat=lat, lon=lon, p_min=float(values[i, j]), depth=0.0, lead_hours=lead)
    best = min(
        fine,
        key=lambda c: _distance_km(centre.lat, centre.lon, c.lat, c.lon),
    )
    return Centre(
        lat=best.lat,
        lon=best.lon,
        p_min=best.p_min,
        depth=best.depth,
        lead_hours=lead,
    )


def _features_for(
    centres_by_lead: dict[int, list[Centre]],
    kind: str,
    member: int | None,
) -> list[dict]:
    tracks = link_tracks(centres_by_lead)
    features = []
    for track in tracks:
        points = []
        coordinates = []
        for centre in track.points:
            lead = int(centre.lead_hours) if centre.lead_hours is not None else 0
            points.append(
                {
                    "lead_hours": lead,
                    "lat": float(centre.lat),
                    "lon": float(centre.lon),
                    "p_min": float(centre.p_min),
                }
            )
            coordinates.append([float(centre.lon), float(centre.lat)])
        features.append(
            {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": coordinates},
                "properties": {
                    "kind": kind,
                    "member": member,
                    "points": points,
                },
            }
        )
    return features


def _centres_by_lead(field_selector) -> dict[int, list[Centre]]:
    result: dict[int, list[Centre]] = {}
    for lead in field_selector.leads:
        da = field_selector.get(lead)
        result[int(lead)] = find_centres(da)
    return result


def tracks_for(ds: xr.Dataset) -> dict:
    """Return tracks for the mean field and, when present, each member."""

    class _Selector:
        def __init__(self, data: xr.DataArray, leads: list[int]):
            self._data = data
            self.leads = leads

        def get(self, lead: int) -> xr.DataArray:
            return self._data.sel(lead_hours=int(lead))

    leads = sorted(int(v) for v in ds["lead_hours"].values)
    mean_centres = _centres_by_lead(_Selector(ds["pressure_msl_mean"], leads))

    class _MemberSelector:
        def __init__(self, data: xr.DataArray, member: int, leads: list[int]):
            self._data = data
            self._member = member
            self.leads = leads

        def get(self, lead: int) -> xr.DataArray:
            return self._data.isel(member=self._member).sel(lead_hours=int(lead))

    features = _features_for(mean_centres, "mean", None)
    if "pressure_msl_members" in ds.data_vars:
        members_data = ds["pressure_msl_members"]
        n_members = int(members_data.sizes["member"])
        for member in range(n_members):
            member_centres = _centres_by_lead(_MemberSelector(members_data, member, leads))
            features.extend(_features_for(member_centres, "member", int(member)))
    return {"type": "FeatureCollection", "features": features}
