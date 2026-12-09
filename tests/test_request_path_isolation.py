from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from app.air_quality import AirQualityService
from app.forecast import ForecastService
from app.gios import AirQualityIndex, SensorSeries
from app.main import _lifespan, create_app
from app.storage import AirQualityStore, ObservationStore
from app.weather import WeatherService

BASE_TIME = datetime(2026, 12, 8, 19, 30, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = BASE_TIME

    def __call__(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return 0.0


async def get(app: Any, path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(path)


def test_blocked_upstream_refreshes_do_not_block_read_requests(tmp_path: Path) -> None:
    weather_started = asyncio.Event()
    forecast_started = asyncio.Event()
    air_started = asyncio.Event()
    release = asyncio.Event()

    async def blocked_weather() -> dict[str, Any]:
        weather_started.set()
        await release.wait()
        raise RuntimeError("released")

    async def blocked_forecast() -> dict[str, Any]:
        forecast_started.set()
        await release.wait()
        raise RuntimeError("released")

    async def blocked_sensor(station: Any, sensor: Any, now: datetime) -> SensorSeries:
        air_started.set()
        await release.wait()
        raise RuntimeError("released")

    async def blocked_index(station: Any, now: datetime) -> AirQualityIndex:
        await release.wait()
        raise RuntimeError("released")

    clock = Clock()
    app = create_app(
        WeatherService(
            store=ObservationStore(tmp_path / "weather.sqlite3"),
            fetch_json=blocked_weather,
            clock=clock,
            monotonic=clock.monotonic,
        ),
        ForecastService(
            fetch_json=blocked_forecast,
            clock=clock,
            monotonic=clock.monotonic,
        ),
        AirQualityService(
            store=AirQualityStore(tmp_path / "air.sqlite3"),
            sensor_fetcher=blocked_sensor,
            index_fetcher=blocked_index,
            clock=clock,
            monotonic=clock.monotonic,
        ),
    )

    async def scenario() -> dict[str, tuple[int, float]]:
        results: dict[str, tuple[int, float]] = {}
        async with _lifespan(app):
            await asyncio.wait_for(weather_started.wait(), timeout=1.0)
            await asyncio.wait_for(forecast_started.wait(), timeout=1.0)
            await asyncio.wait_for(air_started.wait(), timeout=1.0)
            for path in (
                "/",
                "/api/weather/current",
                "/api/weather/history",
                "/api/weather/forecast",
                "/api/air-quality/current",
                "/api/air-quality/history?pollutant=pm10",
                "/healthz",
                "/readyz",
            ):
                started = time.monotonic()
                response = await asyncio.wait_for(get(app, path), timeout=1.0)
                results[path] = (response.status_code, time.monotonic() - started)
            release.set()
        return results

    results = asyncio.run(scenario())

    for path, (status, elapsed) in results.items():
        assert status == 200, path
        assert elapsed < 1.0, (path, elapsed)
    assert results["/api/weather/current"][0] == 200
