"""Run the WeatherNext demo service with uvicorn."""

from __future__ import annotations

import argparse

import uvicorn

from .api import create_app
from .config import load_settings


def main() -> None:
    settings = load_settings()
    parser = argparse.ArgumentParser(description="WeatherNext internal demo")
    parser.add_argument("--host", default=settings.host or "127.0.0.1")
    parser.add_argument("--port", type=int, default=settings.port)
    args = parser.parse_args()
    app = create_app(settings)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
