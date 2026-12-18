"""WeatherNext 3 BigQuery forecast source (documented, access-gated)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import numpy as np
import xarray as xr

from ..budget import QueryTooLarge
from ..contract import STATS, allowed_stats, validate

TABLE_SUFFIX = "weathernext_3_0_0_0p1deg"

FIELD_TABLE_VARS = {
    "pressure_msl": ("mean_sea_level_pressure",),
    "wind_speed_10m": ("wind_speed_10m",),
    "wind_direction_10m": ("u_component_of_wind_10m", "v_component_of_wind_10m"),
    "precipitation_6h": ("total_precipitation_1hr",),
    "temperature_2m": ("temperature_2m",),
}


class _FallbackJobConfig:
    """Minimal job_config used with injected clients when BigQuery is not installed."""

    def __init__(self, dry_run: bool, query_parameters: list | None = None):
        self.dry_run = dry_run
        self.query_parameters = query_parameters or []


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

    @property
    def table(self) -> str:
        return f"`{self.project}.{self.dataset}.{TABLE_SUFFIX}`"

    def _require_client(self) -> Any:
        if self._client is not None:
            return self._client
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
        if self._client is not None:
            return {"available": True, "reason": ""}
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

    def latest_init(self) -> datetime:
        client = self._require_client()
        sql = f"SELECT MAX(init_time) AS init_time FROM {self.table}"
        job = client.query(sql)
        rows = list(job.result())
        if not rows:
            raise RuntimeError("WeatherNext 3 table returned no init_time")
        value = _row_get(rows[0], "init_time")
        if isinstance(value, datetime):
            return _ensure_utc(value)
        return _ensure_utc(datetime.fromisoformat(str(value)))

    # --------------------------------------------------------------- querying
    def _job_config(self, dry_run: bool, init: datetime, bbox: tuple[float, ...]) -> Any:
        lon_min, lat_min, lon_max, lat_max = bbox
        wkt = (
            f"POLYGON(({lon_min} {lat_min}, {lon_max} {lat_min}, "
            f"{lon_max} {lat_max}, {lon_min} {lat_max}, {lon_min} {lat_min}))"
        )
        try:
            from google.cloud import bigquery

            config = bigquery.QueryJobConfig(dry_run=dry_run)
            config.query_parameters = [
                bigquery.ScalarQueryParameter("init", "TIMESTAMP", init),
                bigquery.ScalarQueryParameter("bbox", "STRING", wkt),
            ]
            return config
        except Exception:  # noqa: BLE001
            return _FallbackJobConfig(
                dry_run=dry_run,
                query_parameters=[
                    {"name": "init", "type": "TIMESTAMP", "value": init},
                    {"name": "bbox", "type": "STRING", "value": wkt},
                ],
            )

    def _build_sql(self, fields: list[str]) -> str:
        columns = [
            "ST_X(ST_CENTROID(geography)) AS lon",
            "ST_Y(ST_CENTROID(geography)) AS lat",
            "init_time",
            "hours",
            "time",
            "geography",
        ]
        seen: set[str] = set()
        for field in fields:
            if field == "wind_direction_10m":
                names = ["u_component_of_wind_10m_mean", "v_component_of_wind_10m_mean"]
            else:
                table_var = FIELD_TABLE_VARS[field][0]
                names = [f"{table_var}_{stat}" for stat in STATS]
            for name in names:
                if name not in seen:
                    seen.add(name)
                    columns.append(name)
        select_list = ", ".join(columns)
        return (
            f"SELECT {select_list} "
            f"FROM {self.table}, UNNEST(forecast) "
            "WHERE init_time = @init "
            "AND ST_INTERSECTS(geography, ST_GEOGFROMTEXT(@bbox)) "
            "AND MOD(hours, 6) = 0 "
            "ORDER BY lat, lon, hours"
        )

    def fetch_grid(
        self,
        init: datetime,
        bbox: tuple[float, float, float, float],
        step_deg: float,
        fields: list[str],
    ) -> xr.Dataset:
        fields = list(dict.fromkeys(fields))
        init = _ensure_utc(init)
        bbox = tuple(float(x) for x in bbox)
        lon_min, lat_min, lon_max, lat_max = bbox
        sql = self._build_sql(fields)
        client = self._require_client()

        dry_job = client.query(sql, job_config=self._job_config(True, init, bbox))
        processed = getattr(dry_job, "total_bytes_processed", 0) or 0
        if processed > self.max_bytes:
            raise QueryTooLarge(
                f"dry run would process {processed} bytes, above limit {self.max_bytes}"
            )
        real_job = client.query(sql, job_config=self._job_config(False, init, bbox))
        rows = list(real_job.result())

        lats = np.arange(lat_min, lat_max + 1e-9, float(step_deg))
        lons = np.arange(lon_min, lon_max + 1e-9, float(step_deg))
        n_lat, n_lon = len(lats), len(lons)

        cells: dict[tuple[float, float], dict[int, Any]] = {}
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
            raw_hours = _row_get(row, "hours")
            if raw_hours is None:
                continue
            cell_key = (round(float(raw_lat), 7), round(float(raw_lon), 7))
            hours = round(float(raw_hours))
            cells.setdefault(cell_key, {})[hours] = row

        leads = sorted(
            {
                hour
                for cell_rows in cells.values()
                for hour in cell_rows
                if hour >= 0 and hour % 6 == 0
            }
        )

        groups: dict[tuple[int, int], list[dict[int, Any]]] = {}
        for (cell_lat, cell_lon), cell_rows in cells.items():
            i = int(np.argmin(np.abs(lats - cell_lat)))
            j = int(np.argmin(np.abs(lons - cell_lon)))
            groups.setdefault((i, j), []).append(cell_rows)

        arrays: dict[tuple[str, str], np.ndarray] = {}
        for field in fields:
            for stat in allowed_stats(field):
                arrays[(field, stat)] = np.full((len(leads), n_lat, n_lon), np.nan)

        for (i, j), cell_list in groups.items():
            for li, lead in enumerate(leads):
                for field in fields:
                    if field == "wind_direction_10m":
                        us = []
                        vs = []
                        for cell_rows in cell_list:
                            row = cell_rows.get(lead)
                            if row is None:
                                continue
                            u = _row_get(row, "u_component_of_wind_10m_mean")
                            v = _row_get(row, "v_component_of_wind_10m_mean")
                            if u is not None and v is not None:
                                us.append(float(u))
                                vs.append(float(v))
                        if us:
                            mean_u = float(np.mean(us))
                            mean_v = float(np.mean(vs))
                            arrays[(field, "mean")][li, i, j] = float(
                                np.degrees(np.arctan2(-mean_u, -mean_v)) % 360.0
                            )
                    elif field == "precipitation_6h":
                        for stat in STATS:
                            converted = []
                            for cell_rows in cell_list:
                                total = 0.0
                                found = False
                                for hour in range(lead - 5, lead + 1):
                                    row = cell_rows.get(hour)
                                    if row is None:
                                        continue
                                    value = _row_get(
                                        row, f"total_precipitation_1hr_{stat}"
                                    )
                                    if value is not None:
                                        total += float(value)
                                        found = True
                                if found:
                                    converted.append(total * 1000.0)
                            if converted:
                                arrays[(field, stat)][li, i, j] = float(
                                    np.mean(converted)
                                )
                    else:
                        table_var = FIELD_TABLE_VARS[field][0]
                        for stat in STATS:
                            converted = []
                            for cell_rows in cell_list:
                                row = cell_rows.get(lead)
                                if row is None:
                                    continue
                                value = _row_get(row, f"{table_var}_{stat}")
                                if value is None:
                                    continue
                                value = float(value)
                                if field == "pressure_msl":
                                    value /= 100.0
                                elif field == "temperature_2m":
                                    value -= 273.15
                                converted.append(value)
                            if converted:
                                arrays[(field, stat)][li, i, j] = float(
                                    np.mean(converted)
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
        return validate(ds)

    def fetch_point(
        self, init: datetime, lat: float, lon: float, fields: list[str]
    ) -> xr.Dataset:
        return self.fetch_grid(
            init,
            (float(lon), float(lat), float(lon), float(lat)),
            0.1,
            list(fields),
        )
