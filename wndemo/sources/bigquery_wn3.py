"""WeatherNext 3 BigQuery forecast source (documented, access-gated)."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import numpy as np
import xarray as xr

from ..budget import QueryTooLarge
from ..contract import STATS, allowed_stats, validate
from .base import UpstreamError

TABLE_SUFFIX = "weathernext_3_0_0_0p1deg"
LATEST_INIT_TTL_SECONDS = 600.0
WINDOW_HOURS = 6
POINT_BUFFER_DEG = 0.06
POINT_STEP_DEG = 0.01

FIELD_TABLE_VARS = {
    "pressure_msl": ("mean_sea_level_pressure",),
    "wind_speed_10m": ("wind_speed_10m",),
    "wind_direction_10m": ("u_component_of_wind_10m", "v_component_of_wind_10m"),
    "precipitation_6h": ("total_precipitation_1hr",),
    "temperature_2m": ("temperature_2m",),
}


class _FallbackJobConfig:
    """Minimal job_config used with injected clients when BigQuery is not installed."""

    def __init__(
        self,
        dry_run: bool,
        query_parameters: list | None = None,
        max_bytes: int | None = None,
    ):
        self.dry_run = dry_run
        self.query_parameters = query_parameters or []
        self.maximum_bytes_billed = max_bytes


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _iso_z(dt: datetime) -> str:
    return _ensure_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, Mapping):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, TypeError, IndexError):
        pass
    return getattr(row, key, default)


class BigQueryWN3:
    """WeatherNext 3 through BigQuery; never raises during import or startup."""

    name = "bigquery_wn3"

    def __init__(
        self,
        project: str,
        dataset: str,
        client: Any = None,
        max_bytes: int = 10_000_000_000,
    ):
        self.project = project
        self.dataset = dataset
        self._client = client
        self.max_bytes = max_bytes
        self._client_error: str | None = None
        self._client_lock = threading.Lock()
        self._latest_lock = threading.Lock()
        self._latest_cache: tuple[float, datetime] | None = None

    @property
    def table(self) -> str:
        return f"`{self.project}.{self.dataset}.{TABLE_SUFFIX}`"

    def _require_client(self) -> Any:
        if self._client is not None:
            return self._client
        with self._client_lock:
            if self._client is not None:
                return self._client
            if self._client_error is not None:
                raise RuntimeError(self._client_error)
            try:
                from google.cloud import bigquery
            except Exception as exc:
                self._client_error = (
                    "google-cloud-bigquery is not installed: run `uv sync --extra wn3` "
                    f"and `gcloud auth application-default login` ({exc})"
                )
                raise RuntimeError(self._client_error) from exc
            try:
                import google.auth

                credentials, default_project = google.auth.default()
            except Exception as exc:
                self._client_error = (
                    "no Google Cloud credentials: run `gcloud auth application-default login` "
                    f"({exc})"
                )
                raise RuntimeError(self._client_error) from exc
            try:
                self._client = bigquery.Client(
                    project=self.project or default_project, credentials=credentials
                )
            except Exception as exc:
                self._client_error = (
                    "could not create BigQuery client: run `gcloud auth application-default "
                    f"login` ({exc})"
                )
                raise RuntimeError(self._client_error) from exc
            return self._client

    def status(self) -> dict:
        if not str(self.project or "").strip() or not str(self.dataset or "").strip():
            return {
                "available": False,
                "reason": "BigQuery project/dataset not configured (set WN_BQ_PROJECT and "
                "WN_BQ_DATASET)",
            }
        if self._client is not None:
            return {"available": True, "reason": ""}
        if self._client_error is not None:
            return {"available": False, "reason": self._client_error}
        try:
            self._require_client()
            return {"available": True, "reason": ""}
        except Exception as exc:  # noqa: BLE001
            reason = str(exc)
            if "gcloud auth application-default login" not in reason:
                reason = (
                    "no Google Cloud credentials: run `gcloud auth application-default login` "
                    f"({reason})"
                )
            return {"available": False, "reason": reason}

    def _simple_job_config(self, dry_run: bool = False) -> Any:
        try:
            from google.cloud import bigquery

            config = bigquery.QueryJobConfig(dry_run=dry_run)
            if not dry_run:
                config.maximum_bytes_billed = int(self.max_bytes)
            return config
        except Exception:  # noqa: BLE001
            return _FallbackJobConfig(
                dry_run=dry_run,
                max_bytes=None if dry_run else int(self.max_bytes),
            )

    def latest_init(self) -> datetime:
        with self._latest_lock:
            now = time.monotonic()
            if self._latest_cache is not None:
                cached_at, cached_value = self._latest_cache
                if now - cached_at < LATEST_INIT_TTL_SECONDS:
                    return cached_value
        client = self._require_client()
        sql = (
            f"SELECT MAX(init_time) AS init_time FROM {self.table} "
            "WHERE init_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 3 DAY)"
        )
        try:
            job = client.query(sql, job_config=self._simple_job_config(False))
            rows = list(job.result())
        except Exception as exc:
            raise UpstreamError(f"BigQuery request failed: {exc}") from exc
        if not rows:
            raise UpstreamError("no WeatherNext 3 runs in the last 3 days")
        value = _row_get(rows[0], "init_time")
        if value is None:
            raise UpstreamError("no WeatherNext 3 runs in the last 3 days")
        if isinstance(value, datetime):
            init = _ensure_utc(value)
        else:
            try:
                init = _ensure_utc(datetime.fromisoformat(str(value)))
            except ValueError as exc:
                raise UpstreamError(
                    f"invalid WeatherNext 3 init_time: {value!r}"
                ) from exc
        with self._latest_lock:
            self._latest_cache = (time.monotonic(), init)
        return init

    def latest_init_cached(self) -> datetime | None:
        with self._latest_lock:
            return self._latest_cache[1] if self._latest_cache is not None else None

    # --------------------------------------------------------------- querying
    def _job_config(
        self,
        dry_run: bool,
        init: datetime,
        bbox: tuple[float, ...],
        step_deg: float,
        max_bytes: int | None = None,
    ) -> Any:
        lon_min, lat_min, lon_max, lat_max = bbox
        wkt = (
            f"POLYGON(({lon_min} {lat_min}, {lon_max} {lat_min}, "
            f"{lon_max} {lat_max}, {lon_min} {lat_max}, {lon_min} {lat_min}))"
        )
        cap = None if dry_run else (self.max_bytes if max_bytes is None else max_bytes)
        try:
            from google.cloud import bigquery

            config = bigquery.QueryJobConfig(dry_run=dry_run)
            config.query_parameters = [
                bigquery.ScalarQueryParameter("init", "TIMESTAMP", init),
                bigquery.ScalarQueryParameter("bbox", "STRING", wkt),
                bigquery.ScalarQueryParameter("step", "FLOAT64", float(step_deg)),
                bigquery.ScalarQueryParameter("lat_min", "FLOAT64", float(lat_min)),
                bigquery.ScalarQueryParameter("lon_min", "FLOAT64", float(lon_min)),
            ]
            if cap is not None:
                config.maximum_bytes_billed = int(cap)
            return config
        except Exception:  # noqa: BLE001
            return _FallbackJobConfig(
                dry_run=dry_run,
                query_parameters=[
                    {"name": "init", "type": "TIMESTAMP", "value": init},
                    {"name": "bbox", "type": "STRING", "value": wkt},
                    {"name": "step", "type": "FLOAT64", "value": float(step_deg)},
                    {"name": "lat_min", "type": "FLOAT64", "value": float(lat_min)},
                    {"name": "lon_min", "type": "FLOAT64", "value": float(lon_min)},
                ],
                max_bytes=int(cap) if cap is not None else None,
            )

    def _build_sql(self, fields: list[str]) -> str:
        other_columns: list[str] = []
        precip = False
        seen: set[str] = set()
        for field in fields:
            if field == "wind_direction_10m":
                names = ["u_component_of_wind_10m_mean", "v_component_of_wind_10m_mean"]
            elif field == "precipitation_6h":
                precip = True
                continue
            else:
                table_var = FIELD_TABLE_VARS[field][0]
                names = [f"{table_var}_{stat}" for stat in STATS]
            for name in names:
                if name not in seen:
                    seen.add(name)
                    other_columns.append(name)

        expanded_columns = [
            "ST_X(ST_CENTROID(geography)) AS lon",
            "ST_Y(ST_CENTROID(geography)) AS lat",
            "f.hours AS hours",
        ]
        expanded_columns.extend(f"f.{name} AS {name}" for name in other_columns)
        if precip:
            for stat in STATS:
                expanded_columns.append(
                    f"f.total_precipitation_1hr_{stat} AS precip_{stat}"
                )

        base_select = ", ".join(expanded_columns)
        expanded_where = (
            f"FROM {self.table}, UNNEST(forecast) AS f "
            "WHERE init_time = @init "
            "AND ST_INTERSECTS(geography, ST_GEOGFROMTEXT(@bbox))"
        )
        out_columns = list(other_columns)
        if precip:
            out_columns.extend(f"total_precipitation_6hr_{stat}" for stat in STATS)

        ctes = [f"expanded AS (SELECT {base_select} {expanded_where})"]
        source_cte = "expanded"
        if precip:
            window_select = list(other_columns)
            for stat in STATS:
                window_select.append(
                    f"SUM(precip_{stat}) OVER (PARTITION BY lat, lon ORDER BY hours "
                    f"ROWS BETWEEN {WINDOW_HOURS - 1} PRECEDING AND CURRENT ROW) "
                    f"AS total_precipitation_6hr_{stat}"
                )
            ctes.append(
                "six_hour AS (SELECT lon, lat, hours, "
                + ", ".join(window_select)
                + " FROM expanded)"
            )
            source_cte = "six_hour"
        pass_columns = ", ".join(["hours", *out_columns])
        grid_select = (
            "SELECT (@lat_min + ROUND((lat - @lat_min) / @step) * @step) AS grid_lat, "
            "(@lon_min + ROUND((lon - @lon_min) / @step) * @step) AS grid_lon, "
            + pass_columns
            + f" FROM {source_cte}"
        )
        ctes.append(f"binned AS ({grid_select})")
        averages = ", ".join(f"AVG({name}) AS {name}" for name in out_columns)
        if averages:
            averages = ", " + averages
        return (
            "WITH "
            + ",\n".join(ctes)
            + " SELECT grid_lat AS lat, grid_lon AS lon, hours"
            + averages
            + " FROM binned WHERE MOD(hours, 6) = 0"
            + " GROUP BY grid_lat, grid_lon, hours"
            + " ORDER BY lat, lon, hours"
        )

    @staticmethod
    def _column_values(rows: list[Any], name: str) -> np.ndarray:
        values = np.full(len(rows), np.nan, dtype=float)
        for index, row in enumerate(rows):
            raw = _row_get(row, name)
            if raw is None:
                continue
            try:
                values[index] = float(raw)
            except (TypeError, ValueError):
                continue
        return values

    def _bin_mean(
        self,
        values: np.ndarray,
        mask: np.ndarray,
        lead_idx: np.ndarray,
        valid_lead: np.ndarray,
        i_idx: np.ndarray,
        j_idx: np.ndarray,
        n_leads: int,
        n_lat: int,
        n_lon: int,
    ) -> np.ndarray:
        out = np.full((n_leads, n_lat, n_lon), np.nan, dtype=float)
        valid = mask & valid_lead & np.isfinite(values)
        if not np.any(valid):
            return out
        sums = np.zeros((n_leads, n_lat, n_lon), dtype=float)
        counts = np.zeros((n_leads, n_lat, n_lon), dtype=float)
        np.add.at(
            sums,
            (lead_idx[valid], i_idx[valid], j_idx[valid]),
            values[valid],
        )
        np.add.at(
            counts,
            (lead_idx[valid], i_idx[valid], j_idx[valid]),
            1.0,
        )
        present = counts > 0
        out[present] = sums[present] / counts[present]
        return out

    def _hourly_precip_array(
        self,
        rows: list[Any],
        column: str,
        rlat: np.ndarray,
        rlon: np.ndarray,
        hour_ints: np.ndarray,
        leads: list[int],
        lat_min: float,
        lon_min: float,
        step_deg: float,
        n_lat: int,
        n_lon: int,
    ) -> np.ndarray:
        n_rows = len(rows)
        values = self._column_values(rows, column)
        cell_lookup: dict[tuple[float, float], int] = {}
        cell_lats: list[float] = []
        cell_lons: list[float] = []
        cell_ids = np.zeros(n_rows, dtype=int)
        for idx in range(n_rows):
            key = (round(float(rlat[idx]), 7), round(float(rlon[idx]), 7))
            cell_id = cell_lookup.get(key)
            if cell_id is None:
                cell_id = len(cell_lats)
                cell_lookup[key] = cell_id
                cell_lats.append(key[0])
                cell_lons.append(key[1])
            cell_ids[idx] = cell_id

        out = np.full((len(leads), n_lat, n_lon), np.nan, dtype=float)
        if not cell_lats or not leads:
            return out
        min_hour = min(0, int(hour_ints.min()))
        max_hour = int(hour_ints.max())
        cell_values = np.full(
            (len(cell_lats), max_hour - min_hour + 1), np.nan, dtype=float
        )
        for idx in range(n_rows):
            hour = int(hour_ints[idx])
            value = values[idx]
            if np.isfinite(value):
                cell_values[cell_ids[idx], hour - min_hour] = value

        cell_lat_arr = np.asarray(cell_lats, dtype=float)
        cell_lon_arr = np.asarray(cell_lons, dtype=float)
        ci = np.clip(
            np.rint((cell_lat_arr - lat_min) / step_deg).astype(int), 0, n_lat - 1
        )
        cj = np.clip(
            np.rint((cell_lon_arr - lon_min) / step_deg).astype(int), 0, n_lon - 1
        )
        for li, lead in enumerate(leads):
            low = max(min_hour, int(lead) - (WINDOW_HOURS - 1))
            high = min(max_hour, int(lead))
            if high < low:
                continue
            window = cell_values[:, low - min_hour : high - min_hour + 1]
            found = np.any(np.isfinite(window), axis=1)
            if not np.any(found):
                continue
            sums = np.nansum(window, axis=1) * 1000.0
            grid_sums = np.zeros((n_lat, n_lon), dtype=float)
            counts = np.zeros((n_lat, n_lon), dtype=float)
            np.add.at(grid_sums, (ci[found], cj[found]), sums[found])
            np.add.at(counts, (ci[found], cj[found]), 1.0)
            present = counts > 0
            layer = np.full((n_lat, n_lon), np.nan, dtype=float)
            layer[present] = grid_sums[present] / counts[present]
            out[li] = layer
        return out

    def _fetch_grid_impl(
        self,
        init: datetime,
        bbox: tuple[float, float, float, float],
        step_deg: float,
        fields: list[str],
        filter_bbox: bool = False,
    ) -> xr.Dataset:
        fields = list(dict.fromkeys(fields))
        init = _ensure_utc(init)
        bbox = tuple(float(x) for x in bbox)
        step_deg = float(step_deg)
        lon_min, lat_min, lon_max, lat_max = bbox
        sql = self._build_sql(fields)
        client = self._require_client()

        try:
            dry_job = client.query(
                sql, job_config=self._job_config(True, init, bbox, step_deg)
            )
            processed = getattr(dry_job, "total_bytes_processed", None)
        except Exception as exc:
            raise UpstreamError(f"BigQuery request failed: {exc}") from exc
        if processed is None:
            raise QueryTooLarge(
                "BigQuery dry run reported no bytes processed; refusing to run the query"
            )
        processed = int(processed)
        if processed > self.max_bytes:
            raise QueryTooLarge(
                f"dry run would process {processed} bytes, above limit {self.max_bytes}"
            )
        try:
            real_job = client.query(
                sql,
                job_config=self._job_config(
                    False, init, bbox, step_deg, max_bytes=self.max_bytes
                ),
            )
            rows = list(real_job.result())
        except Exception as exc:
            raise UpstreamError(f"BigQuery request failed: {exc}") from exc

        lats = np.arange(lat_min, lat_max + 1e-9, step_deg)
        lons = np.arange(lon_min, lon_max + 1e-9, step_deg)
        n_lat, n_lon = len(lats), len(lons)

        selected_rows: list[Any] = []
        raw_lats: list[float] = []
        raw_lons: list[float] = []
        raw_hours: list[float] = []
        for row in rows:
            raw_lat = _row_get(row, "lat")
            raw_lon = _row_get(row, "lon")
            if raw_lat is None or raw_lon is None:
                geo = str(_row_get(row, "geography", ""))
                if geo.startswith("POINT(") and geo.endswith(")"):
                    parts = geo[6:-1].split()
                    if len(parts) == 2:
                        raw_lon, raw_lat = float(parts[0]), float(parts[1])
            if raw_lat is None or raw_lon is None:
                continue
            raw_hour = _row_get(row, "hours")
            if raw_hour is None:
                continue
            flat = float(raw_lat)
            flon = float(raw_lon)
            if filter_bbox and not (
                lat_min - 1e-9 <= flat <= lat_max + 1e-9
                and lon_min - 1e-9 <= flon <= lon_max + 1e-9
            ):
                continue
            selected_rows.append(row)
            raw_lats.append(flat)
            raw_lons.append(flon)
            raw_hours.append(float(raw_hour))

        n_rows = len(selected_rows)
        if n_rows:
            rlat = np.asarray(raw_lats, dtype=float)
            rlon = np.asarray(raw_lons, dtype=float)
            hours_arr = np.asarray(raw_hours, dtype=float)
            hour_ints = np.rint(hours_arr).astype(int)
            leads = sorted(
                {
                    int(hour)
                    for hour in hour_ints
                    if hour >= 0 and hour % 6 == 0
                }
            )
        else:
            rlat = np.array([], dtype=float)
            rlon = np.array([], dtype=float)
            hour_ints = np.array([], dtype=int)
            leads = []

        arrays: dict[tuple[str, str], np.ndarray] = {}
        for field in fields:
            for stat in allowed_stats(field):
                arrays[(field, stat)] = np.full(
                    (len(leads), n_lat, n_lon), np.nan, dtype=float
                )

        if n_rows and leads:
            i_idx = np.clip(
                np.rint((rlat - lat_min) / step_deg).astype(int), 0, n_lat - 1
            )
            j_idx = np.clip(
                np.rint((rlon - lon_min) / step_deg).astype(int), 0, n_lon - 1
            )
            leads_arr = np.asarray(leads, dtype=int)
            lead_idx = np.searchsorted(leads_arr, hour_ints)
            safe_lead_idx = np.clip(lead_idx, 0, len(leads_arr) - 1)
            valid_lead = (
                (hour_ints >= 0)
                & (hour_ints % 6 == 0)
                & (lead_idx < len(leads_arr))
                & (leads_arr[safe_lead_idx] == hour_ints)
            )
            all_rows = np.ones(n_rows, dtype=bool)

            for field in fields:
                if field == "wind_direction_10m":
                    u = self._column_values(
                        selected_rows, "u_component_of_wind_10m_mean"
                    )
                    v = self._column_values(
                        selected_rows, "v_component_of_wind_10m_mean"
                    )
                    pair = np.isfinite(u) & np.isfinite(v)
                    mean_u = self._bin_mean(
                        u,
                        pair,
                        lead_idx,
                        valid_lead,
                        i_idx,
                        j_idx,
                        len(leads),
                        n_lat,
                        n_lon,
                    )
                    mean_v = self._bin_mean(
                        v,
                        pair,
                        lead_idx,
                        valid_lead,
                        i_idx,
                        j_idx,
                        len(leads),
                        n_lat,
                        n_lon,
                    )
                    direction = np.full_like(mean_u, np.nan)
                    ok = np.isfinite(mean_u) & np.isfinite(mean_v)
                    direction[ok] = (
                        np.degrees(np.arctan2(-mean_u[ok], -mean_v[ok])) % 360.0
                    )
                    arrays[(field, "mean")] = direction
                elif field == "precipitation_6h":
                    for stat in STATS:
                        six_col = f"total_precipitation_6hr_{stat}"
                        has_six_hour = any(
                            _row_get(row, six_col) is not None
                            for row in selected_rows
                        )
                        if has_six_hour:
                            values = self._column_values(selected_rows, six_col) * 1000.0
                            arrays[(field, stat)] = self._bin_mean(
                                values,
                                all_rows,
                                lead_idx,
                                valid_lead,
                                i_idx,
                                j_idx,
                                len(leads),
                                n_lat,
                                n_lon,
                            )
                        else:
                            arrays[(field, stat)] = self._hourly_precip_array(
                                selected_rows,
                                f"total_precipitation_1hr_{stat}",
                                rlat,
                                rlon,
                                hour_ints,
                                leads,
                                lat_min,
                                lon_min,
                                step_deg,
                                n_lat,
                                n_lon,
                            )
                else:
                    table_var = FIELD_TABLE_VARS[field][0]
                    for stat in STATS:
                        values = self._column_values(
                            selected_rows, f"{table_var}_{stat}"
                        )
                        if field == "pressure_msl":
                            values = values / 100.0
                        elif field == "temperature_2m":
                            values = values - 273.15
                        arrays[(field, stat)] = self._bin_mean(
                            values,
                            all_rows,
                            lead_idx,
                            valid_lead,
                            i_idx,
                            j_idx,
                            len(leads),
                            n_lat,
                            n_lon,
                        )

        ds = xr.Dataset(
            coords={
                "lat": lats,
                "lon": lons,
                "lead_hours": np.asarray(leads, dtype=int),
            }
        )
        for field in fields:
            for stat in allowed_stats(field):
                ds[f"{field}_{stat}"] = (
                    ("lead_hours", "lat", "lon"),
                    arrays[(field, stat)],
                )
        ds.attrs["init_time"] = _iso_z(init)
        ds.attrs["backend"] = self.name
        ds.attrs["source_units_verified"] = False
        if "precipitation_6h" in fields:
            ds.attrs["precipitation_percentiles_approx"] = 1
        return validate(ds)

    def fetch_grid(
        self,
        init: datetime,
        bbox: tuple[float, float, float, float],
        step_deg: float,
        fields: list[str],
    ) -> xr.Dataset:
        return self._fetch_grid_impl(init, bbox, step_deg, fields)

    def fetch_point(
        self, init: datetime, lat: float, lon: float, fields: list[str]
    ) -> xr.Dataset:
        lat = float(lat)
        lon = float(lon)
        bbox = (
            lon - POINT_BUFFER_DEG,
            lat - POINT_BUFFER_DEG,
            lon + POINT_BUFFER_DEG,
            lat + POINT_BUFFER_DEG,
        )
        ds = self._fetch_grid_impl(
            init, bbox, POINT_STEP_DEG, list(fields), filter_bbox=True
        )
        n_lat = int(ds.sizes.get("lat", 1))
        n_lon = int(ds.sizes.get("lon", 1))
        if n_lat > 1 or n_lon > 1:
            valid = np.zeros((n_lat, n_lon), dtype=bool)
            for name in ds.data_vars:
                values = ds[name].values
                if values.ndim == 3:
                    valid |= np.any(np.isfinite(values), axis=0)
                elif values.ndim == 4:
                    valid |= np.any(np.isfinite(values), axis=(0, 1))
            lat_values = np.asarray(ds["lat"].values, dtype=float)
            lon_values = np.asarray(ds["lon"].values, dtype=float)
            lat_grid, lon_grid = np.meshgrid(lat_values, lon_values, indexing="ij")
            dist = (lat_grid - lat) ** 2 + (lon_grid - lon) ** 2
            if np.any(valid):
                dist = np.where(valid, dist, np.inf)
            flat_index = int(np.argmin(dist))
            i_index, j_index = np.unravel_index(flat_index, dist.shape)
            ds = ds.isel(lat=[int(i_index)], lon=[int(j_index)])
        return validate(ds)
