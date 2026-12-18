import numpy as np
import pytest
import wn_helpers as h
import xarray as xr

LAT = np.arange(0.0, 30.5, 1.0)
LON = np.arange(100.0, 130.5, 1.0)


def field(clat, clon, depth=20.0, sigma=1.5, base=1010.0):
    la, lo = np.meshgrid(LAT, LON, indexing="ij")
    p = base - depth * np.exp(-((la - clat) ** 2 + (lo - clon) ** 2) / (2 * sigma**2))
    return xr.DataArray(p, dims=("lat", "lon"), coords={"lat": LAT, "lon": LON})


def tracker():
    from wndemo import tracker as t

    return t


def test_find_centres_single_gaussian_low():
    da = field(15.3, 112.4)
    cs = tracker().find_centres(da)
    assert len(cs) == 1
    c = cs[0]
    assert abs(c.lat - 15.3) <= 1.0 and abs(c.lon - 112.4) <= 1.0
    assert c.lat in LAT and c.lon in LON
    assert c.p_min == pytest.approx(float(da.min()), abs=1e-6)
    # depth = mean of ring 0.8-1.2 x 500 km minus p_min, computed independently
    ring = []
    for la in LAT:
        for lo in LON:
            d = h.haversine_km(c.lat, c.lon, la, lo)
            if 400.0 <= d <= 600.0:
                ring.append(float(da.sel(lat=la, lon=lo)))
    want = float(np.mean(ring)) - c.p_min
    assert c.depth == pytest.approx(want, abs=0.2)
    assert 17.0 < c.depth < 20.5


def test_find_centres_ignores_shallow_dip():
    assert tracker().find_centres(field(15.0, 112.0, depth=1.0)) == []


def test_min_depth_parameter_is_respected():
    da = field(15.0, 112.0, depth=1.0)
    assert len(tracker().find_centres(da, min_depth_hpa=0.5)) == 1


def test_find_centres_ignores_minima_on_the_grid_edge():
    assert tracker().find_centres(field(0.0, 115.0)) == []
    assert tracker().find_centres(field(15.0, 130.0)) == []


def test_find_centres_finds_two_separate_lows():
    a = field(10.0, 105.0)
    b = field(22.0, 122.0)
    both = a + b - 1010.0
    cs = tracker().find_centres(both)
    assert len(cs) == 2


def C(lat, lon, p=990.0, depth=10.0):
    return tracker().Centre(lat=lat, lon=lon, p_min=p, depth=depth)


def pts(track):
    out = []
    for p in track.points:
        if isinstance(p, dict):
            out.append((p["lead_hours"], p["lat"], p["lon"]))
        else:
            out.append((p.lead_hours, p.lat, p.lon))
    return out


def test_link_tracks_links_200km_per_6h_into_one_track():
    step = 200.0 / 111.19
    by = {6 * i: [C(10.0 + step * i, 110.0)] for i in range(4)}
    tracks = tracker().link_tracks(by)
    assert len(tracks) == 1
    assert [p[0] for p in pts(tracks[0])] == [0, 6, 12, 18]


def test_link_tracks_splits_when_jump_exceeds_max_step():
    by = {0: [C(10.0, 110.0)], 6: [C(11.8, 110.0)], 12: [C(18.0, 110.0)], 18: [C(19.8, 110.0)]}
    tracks = tracker().link_tracks(by)  # default max_step_km=400; 6.2 deg ~ 690 km
    assert sorted(len(t.points) for t in tracks) == [2, 2]


def test_link_tracks_max_step_km_is_configurable():
    by = {0: [C(10.0, 110.0)], 6: [C(11.8, 110.0)], 12: [C(18.0, 110.0)], 18: [C(19.8, 110.0)]}
    tracks = tracker().link_tracks(by, max_step_km=1000)
    assert [len(t.points) for t in tracks] == [4]


def test_link_tracks_drops_single_point_tracks():
    by = {0: [C(10.0, 110.0)], 6: [C(11.8, 110.0), C(25.0, 125.0)]}
    tracks = tracker().link_tracks(by)
    assert len(tracks) == 1 and len(tracks[0].points) == 2
    assert all(len(t.points) >= 2 for t in tracks)


def contract_ds(members=0):
    leads = [0, 6, 12, 18]
    fn = lambda lat, lon, lead: 1010.0 - 20.0 * np.exp(
        -((lat - (10.0 + lead / 6.0)) ** 2 + (lon - 112.0) ** 2) / (2 * 1.5**2))
    return h.build_dataset(LAT, LON, leads, ["pressure_msl"], pressure_fn=fn, n_members=members)


def test_tracks_for_geojson_feature_collection_mean_only():
    fc = tracker().tracks_for(contract_ds())
    assert fc["type"] == "FeatureCollection"
    feats = fc["features"]
    assert len(feats) == 1
    f = feats[0]
    assert f["geometry"]["type"] == "LineString"
    assert f["properties"]["kind"] == "mean"
    assert f["properties"]["member"] is None
    points = f["properties"]["points"]
    assert [p["lead_hours"] for p in points] == [0, 6, 12, 18]
    assert set(points[0]) >= {"lead_hours", "lat", "lon", "p_min"}
    coords = f["geometry"]["coordinates"]
    assert len(coords) == 4
    for (lon, lat), p, lead in zip(coords, points, [0, 6, 12, 18], strict=True):
        assert (lon, lat) == (p["lon"], p["lat"])  # GeoJSON order is lon, lat
        assert abs(lat - (10.0 + lead / 6.0)) <= 1.0 and abs(lon - 112.0) <= 1.0
        assert p["p_min"] == pytest.approx(990.0, abs=0.6)


def test_tracks_for_adds_one_track_set_per_member():
    fc = tracker().tracks_for(contract_ds(members=3))
    kinds = [f["properties"]["kind"] for f in fc["features"]]
    assert kinds.count("mean") == 1 and kinds.count("member") == 3
    members = [f["properties"]["member"] for f in fc["features"] if f["properties"]["kind"]
               == "member"]
    assert all(isinstance(m, int) for m in members) and len(set(members)) == 3
    assert all(f["geometry"]["type"] == "LineString" for f in fc["features"])


def test_refine_returns_centre_from_a_fine_patch():
    t = tracker()
    seen = {}

    class Src(h.FakeSource):
        def fetch_grid(self, init, bbox, step_deg, fields):
            seen.update(bbox=tuple(bbox), step=step_deg, fields=list(fields))
            return super().fetch_grid(init, bbox, step_deg, fields)

    fn = lambda lat, lon, lead: 1010.0 - 20.0 * np.exp(
        -((lat - 15.3) ** 2 + (lon - 112.3) ** 2) / (2 * 1.5**2))
    src = Src(pressure_fn=fn)
    c = t.refine(src, h.INIT, C(15.0, 112.0))
    assert seen["fields"] == ["pressure_msl"]
    assert seen["step"] == pytest.approx(0.25)
    assert seen["bbox"] == pytest.approx((111.0, 14.0, 113.0, 16.0))  # lon_min, lat_min, ...
    assert abs(c.lat - 15.3) <= 0.13 and abs(c.lon - 112.3) <= 0.13
