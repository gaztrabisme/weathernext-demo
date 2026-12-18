"""Configuration loaded from WN_* environment variables and an optional .env file."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_BACKENDS = ("openmeteo_wn2", "openmeteo_ecmwf_ens")
DEFAULT_GRID_FIELDS = ("pressure_msl", "wind_speed_10m", "wind_direction_10m")


def _parse_number(text: str) -> int | float:
    try:
        return int(text)
    except ValueError:
        return float(text)


def _parse_list(text: str | None, default: tuple[str, ...]) -> list[str]:
    if text is None:
        return list(default)
    items = [part.strip() for part in text.split(",") if part.strip()]
    return items or list(default)


def _parse_bbox(text: str | None) -> tuple[float, float, float, float]:
    if not text:
        return (100.0, 5.0, 125.0, 25.0)
    parts = [float(part) for part in text.split(",")]
    if len(parts) != 4:
        raise ValueError("WN_BBOX must be lon_min,lat_min,lon_max,lat_max")
    return (parts[0], parts[1], parts[2], parts[3])


@dataclass
class Settings:
    backends: list[str]
    port: int
    host: str
    bbox: tuple[float, float, float, float]
    grid_step: float
    grid_fields: list[str]
    daily_call_budget: int | float
    cache_dir: Path
    bq_project: str = ""
    bq_dataset: str = ""
    bq_max_bytes: int = 10_000_000_000

    @classmethod
    def from_env(cls) -> Settings:
        load_dotenv(override=False)
        import os

        def get(name: str, default: str | None = None) -> str | None:
            return os.environ.get(name, default)

        backends = _parse_list(get("WN_BACKENDS"), DEFAULT_BACKENDS)
        grid_fields = _parse_list(get("WN_GRID_FIELDS"), DEFAULT_GRID_FIELDS)
        port_text = get("WN_PORT") or "8080"
        step_text = get("WN_GRID_STEP") or "2.0"
        budget_text = get("WN_DAILY_CALL_BUDGET") or "9000"
        max_bytes_text = get("WN_BQ_MAX_BYTES") or "10000000000"
        cache_text = get("WN_CACHE_DIR") or "./cache"
        return cls(
            backends=backends,
            port=int(port_text),
            host=get("WN_HOST") or "127.0.0.1",
            bbox=_parse_bbox(get("WN_BBOX")),
            grid_step=float(step_text),
            grid_fields=grid_fields,
            daily_call_budget=_parse_number(budget_text),
            cache_dir=Path(cache_text),
            bq_project=get("WN_BQ_PROJECT") or "",
            bq_dataset=get("WN_BQ_DATASET") or "",
            bq_max_bytes=int(max_bytes_text),
        )


def load_settings() -> Settings:
    """Load settings from the current environment (with optional .env defaults)."""
    return Settings.from_env()
