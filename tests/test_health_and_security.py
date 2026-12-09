from __future__ import annotations

import asyncio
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


async def failing_weather() -> dict[str, Any]:
    raise RuntimeError("secret upstream detail")


async def failing_sensor(station: Any, sensor: Any, now: datetime) -> SensorSeries:
    raise RuntimeError("secret sensor detail")


async def failing_index(station: Any, now: datetime) -> AirQualityIndex:
    raise RuntimeError("secret index detail")


def make_app(tmp_path: Path) -> Any:
    clock = Clock()
    return create_app(
        WeatherService(
            store=ObservationStore(tmp_path / "weather.sqlite3"),
            fetch_json=failing_weather,
            clock=clock,
            monotonic=clock.monotonic,
        ),
        ForecastService(
            fetch_json=failing_weather,
            clock=clock,
            monotonic=clock.monotonic,
        ),
        AirQualityService(
            store=AirQualityStore(tmp_path / "air.sqlite3"),
            sensor_fetcher=failing_sensor,
            index_fetcher=failing_index,
            clock=clock,
            monotonic=clock.monotonic,
        ),
    )


async def get(app: Any, path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(path)


async def post(app: Any, path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.post(path)


def test_healthz_and_readyz_before_startup(tmp_path: Path) -> None:
    app = make_app(tmp_path)

    async def scenario() -> tuple[httpx.Response, httpx.Response]:
        return await get(app, "/healthz"), await get(app, "/readyz")

    health, ready = asyncio.run(scenario())

    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    assert health.headers["cache-control"] == "no-store"
    assert ready.status_code == 503
    assert ready.json()["status"] == "not_ready"
    assert ready.json()["checks"]["application"] == "not_started"


def test_readyz_stays_available_during_provider_outage(tmp_path: Path) -> None:
    app = make_app(tmp_path)

    async def scenario() -> tuple[httpx.Response, httpx.Response]:
        async with _lifespan(app):
            for _ in range(20):
                await asyncio.sleep(0)
            return await get(app, "/readyz"), await get(app, "/api/weather/current")

    ready, api = asyncio.run(scenario())

    assert ready.status_code == 200, ready.text
    assert ready.json()["status"] == "degraded"
    assert ready.json()["checks"]["application"] == "ok"
    assert ready.json()["checks"]["storage"] == {"weather": "ok", "air_quality": "ok"}
    assert set(ready.json()["checks"]["providers"].values()) == {"unavailable"}
    assert "secret" not in ready.text
    assert str(tmp_path) not in ready.text
    assert api.json()["status"] == "unavailable"


def test_readyz_reports_503_when_the_collector_is_stopped(tmp_path: Path) -> None:
    app = make_app(tmp_path)

    async def scenario() -> httpx.Response:
        async with _lifespan(app):
            await asyncio.sleep(0)
            await app.state.collector.stop()
            return await get(app, "/readyz")

    ready = asyncio.run(scenario())

    assert ready.status_code == 503
    assert ready.json()["status"] == "not_ready"
    assert set(ready.json()["checks"]["collector"].values()) == {"stopped"}


def test_a_successful_retrieval_is_not_the_same_signal_as_fresh_data(
    tmp_path: Path,
) -> None:
    async def old_but_valid_weather() -> dict[str, Any]:
        return {
            "id_stacji": "12600",
            "data_pomiaru": "2026-12-08",
            "godzina_pomiaru": "15",
            "temperatura": "0.6",
        }

    clock = Clock()
    app = create_app(
        WeatherService(
            store=ObservationStore(tmp_path / "weather.sqlite3"),
            fetch_json=old_but_valid_weather,
            clock=clock,
            monotonic=clock.monotonic,
        ),
        ForecastService(
            fetch_json=failing_weather,
            clock=clock,
            monotonic=clock.monotonic,
        ),
        AirQualityService(
            store=AirQualityStore(tmp_path / "air.sqlite3"),
            sensor_fetcher=failing_sensor,
            index_fetcher=failing_index,
            clock=clock,
            monotonic=clock.monotonic,
        ),
    )

    async def scenario() -> tuple[httpx.Response, httpx.Response]:
        async with _lifespan(app):
            for _ in range(20):
                await asyncio.sleep(0)
            return await get(app, "/readyz"), await get(app, "/api/weather/current")

    ready, current = asyncio.run(scenario())

    assert ready.status_code == 200
    assert ready.json()["checks"]["providers"]["imgw"] in {"ok", "degraded"}
    assert current.json()["status"] == "stale"
    assert current.json()["observed_at"] == "2026-12-08T16:00:00+01:00"


def test_degraded_storage_does_not_make_the_service_unready(tmp_path: Path) -> None:
    class BrokenStore:
        def initialize(self) -> None:
            raise RuntimeError("secret disk detail")

        def latest(self):
            raise RuntimeError("secret disk detail")

        def save(self, observation) -> None:
            raise RuntimeError("secret disk detail")

        def history(self, start, end):
            raise RuntimeError("secret disk detail")

    clock = Clock()
    app = create_app(
        WeatherService(
            store=BrokenStore(),
            fetch_json=failing_weather,
            clock=clock,
            monotonic=clock.monotonic,
        ),
        ForecastService(
            fetch_json=failing_weather,
            clock=clock,
            monotonic=clock.monotonic,
        ),
        AirQualityService(
            store=AirQualityStore(tmp_path / "air.sqlite3"),
            sensor_fetcher=failing_sensor,
            index_fetcher=failing_index,
            clock=clock,
            monotonic=clock.monotonic,
        ),
    )

    async def scenario() -> httpx.Response:
        async with _lifespan(app):
            for _ in range(20):
                await asyncio.sleep(0)
            return await get(app, "/readyz")

    ready = asyncio.run(scenario())

    assert ready.status_code == 200
    assert ready.json()["status"] == "degraded"
    assert ready.json()["checks"]["storage"]["weather"] == "unavailable"
    assert "secret" not in ready.text


def test_security_headers_are_applied_to_html_json_and_errors(tmp_path: Path) -> None:
    app = make_app(tmp_path)

    async def scenario() -> list[httpx.Response]:
        return [
            await get(app, "/"),
            await get(app, "/api/weather/current"),
            await get(app, "/?metric=invalid"),
            await get(app, "/static/styles.css"),
        ]

    responses = asyncio.run(scenario())
    for response in responses:
        assert response.headers["content-security-policy"].startswith("default-src 'none'")
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert "base-uri 'none'" in response.headers["content-security-policy"]
        assert "form-action 'none'" in response.headers["content-security-policy"]
        assert "unsafe-inline" not in response.headers["content-security-policy"]


def test_document_has_no_inline_style_or_script(tmp_path: Path) -> None:
    app = make_app(tmp_path)

    page = asyncio.run(get(app, "/")).text

    assert "<script" not in page.lower()
    assert "style=" not in page.lower()
    assert "javascript:" not in page.lower()
    assert 'src="http' not in page.lower()
    assert 'href="http://' not in page.lower()
    assert 'href="/static/styles.css"' in page
    assert 'href="/static/favicon.svg"' in page


def test_public_routes_are_read_only_and_hide_internal_errors(tmp_path: Path) -> None:
    app = make_app(tmp_path)

    async def scenario() -> tuple[httpx.Response, httpx.Response, httpx.Response]:
        return (
            await post(app, "/"),
            await get(app, "/api/weather/current"),
            await get(app, "/does-not-exist"),
        )

    posted, current, missing = asyncio.run(scenario())

    assert posted.status_code == 405
    assert current.status_code == 200
    assert missing.status_code == 404
    assert "Traceback" not in current.text
    assert "secret" not in current.text
    assert "Traceback" not in missing.text


def test_health_endpoints_do_not_contact_providers(tmp_path: Path) -> None:
    calls = 0

    async def counted_weather() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        raise RuntimeError("offline")

    clock = Clock()
    app = create_app(
        WeatherService(
            store=ObservationStore(tmp_path / "weather.sqlite3"),
            fetch_json=counted_weather,
            clock=clock,
            monotonic=clock.monotonic,
        ),
        ForecastService(
            fetch_json=failing_weather,
            clock=clock,
            monotonic=clock.monotonic,
        ),
        AirQualityService(
            store=AirQualityStore(tmp_path / "air.sqlite3"),
            sensor_fetcher=failing_sensor,
            index_fetcher=failing_index,
            clock=clock,
            monotonic=clock.monotonic,
        ),
    )

    async def scenario() -> None:
        await get(app, "/healthz")
        await get(app, "/readyz")
        assert calls == 0
        async with _lifespan(app):
            for _ in range(20):
                await asyncio.sleep(0)
            before = calls
            await get(app, "/healthz")
            await get(app, "/readyz")
            assert calls == before

    asyncio.run(scenario())


def test_dynamic_error_responses_are_not_cached(tmp_path: Path) -> None:
    app = make_app(tmp_path)

    async def scenario() -> tuple[httpx.Response, httpx.Response, httpx.Response]:
        return (
            await get(app, "/api/air-quality/history?pollutant=bogus"),
            await get(app, "/does-not-exist"),
            await post(app, "/"),
        )

    invalid, missing, method = asyncio.run(scenario())

    assert invalid.status_code == 400
    assert missing.status_code == 404
    assert method.status_code == 405
    assert invalid.headers["cache-control"] == "no-store"
    assert missing.headers["cache-control"] == "no-store"
    assert method.headers["cache-control"] == "no-store"
