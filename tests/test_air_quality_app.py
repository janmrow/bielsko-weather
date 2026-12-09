from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from app.air_quality import AirQualityService
from app.forecast import ForecastService
from app.gios import (
    STATIONS,
    UNIT,
    AirQualityIndex,
    AirQualityReading,
    SensorSeries,
)
from app.main import _lifespan, create_app
from app.storage import AirQualityStore, ObservationStore
from app.weather import WeatherService

BASE_TIME = datetime(2026, 12, 8, 19, 30, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = BASE_TIME
        self.mono = 0.0

    def __call__(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.mono

    def advance(self, delta: timedelta) -> None:
        self.now += delta
        self.mono += delta.total_seconds()


def reading(
    station_index: int,
    pollutant: str,
    now: datetime,
    *,
    value: float,
    hours_ago: int,
) -> AirQualityReading:
    station = STATIONS[station_index]
    sensor = station.sensor_for(pollutant)
    assert sensor is not None
    observed_at = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=hours_ago)
    return AirQualityReading(
        station_id=station.station_id,
        station_code=station.code,
        sensor_id=sensor.sensor_id,
        sensor_code=sensor.sensor_code,
        pollutant=pollutant,
        value=value,
        unit=UNIT,
        averaging_minutes=60,
        observed_at=observed_at,
        retrieved_at=now,
        source_timestamp=observed_at.astimezone(
            __import__("zoneinfo").ZoneInfo("Europe/Warsaw")
        ).strftime("%Y-%m-%d %H:%M:%S"),
    )


def full_series(now: datetime, station_index: int, pollutant: str) -> SensorSeries:
    values = [
        reading(station_index, pollutant, now, value=10.0 + hours, hours_ago=hours)
        for hours in range(0, 24)
    ]
    return SensorSeries(
        readings=tuple(sorted(values, key=lambda item: item.observed_at)),
        invalidations=(),
        newest_upstream_at=now.replace(minute=0, second=0, microsecond=0),
        latest_missing=False,
    )


async def sensor_fetcher(station: Any, sensor: Any, now: datetime) -> SensorSeries:
    if sensor.pollutant in {"o3", "co"}:
        # Make one channel deliberately sparse to exercise partial coverage.
        readings = (
            reading(
                STATIONS.index(station),
                sensor.pollutant,
                now,
                value=30.0,
                hours_ago=5,
            ),
        )
        return SensorSeries(readings, (), now, False)
    return full_series(now, STATIONS.index(station), sensor.pollutant)


async def index_fetcher(station: Any, now: datetime) -> AirQualityIndex:
    if station.station_id == 789:
        return AirQualityIndex(
            station_id=789,
            available=True,
            value=0,
            category="Bardzo dobry",
            calculated_at=now - timedelta(minutes=10),
            source_data_at=now - timedelta(hours=1),
            critical_pollutant_code="PYL",
            critical_pollutant_label="pył zawieszony",
            retrieved_at=now,
        )
    return AirQualityIndex(
        station_id=10158,
        available=True,
        value=1,
        category="Dobry",
        calculated_at=now - timedelta(minutes=10),
        source_data_at=now - timedelta(hours=1),
        critical_pollutant_code="PYL",
        critical_pollutant_label="pył zawieszony",
        retrieved_at=now,
    )


def make_app(tmp_path: Path, clock: Clock | None = None) -> Any:
    clock = clock or Clock()
    weather = WeatherService(
        store=ObservationStore(tmp_path / "weather.sqlite3"),
        fetch_json=lambda: _unavailable(),
        clock=clock,
        monotonic=clock.monotonic,
    )
    forecast = ForecastService(
        fetch_json=lambda: _unavailable(),
        clock=clock,
        monotonic=clock.monotonic,
    )
    air = AirQualityService(
        store=AirQualityStore(tmp_path / "air.sqlite3"),
        sensor_fetcher=sensor_fetcher,
        index_fetcher=index_fetcher,
        clock=clock,
        monotonic=clock.monotonic,
    )
    app = create_app(weather, forecast, air)
    return app


async def _unavailable() -> dict[str, Any]:
    raise RuntimeError("offline")


async def get(app: Any, path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(path)


def test_air_quality_current_api_contract(tmp_path: Path) -> None:
    clock = Clock()
    app = make_app(tmp_path, clock)
    asyncio.run(app.state.air_quality.refresh())

    response = asyncio.run(get(app, "/api/air-quality/current"))
    payload = response.json()

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert payload["status"] in {"partial", "complete"}
    assert payload["source"]["name"] == "GIOŚ"
    assert payload["timezone"] == "Europe/Warsaw"
    assert payload["units"]["concentration"] == "µg/m³"
    assert payload["freshness_threshold_minutes"] == 180
    assert [station["id"] for station in payload["stations"]] == [789, 10158]

    kossak = payload["stations"][0]
    assert kossak["type"]["label"] == "tło miejskie"
    assert kossak["elevation_m"] == 365
    assert {item["key"] for item in kossak["supported_pollutants"]} == {
        "pm10",
        "no2",
        "o3",
        "so2",
    }
    assert {item["key"] for item in kossak["unsupported_pollutants"]} == {"pm25", "co"}
    assert kossak["index"]["available"] is True
    assert kossak["index"]["category"] == "Bardzo dobry"
    assert kossak["index"]["value"] == 0
    assert kossak["index"]["critical_pollutant"]["code"] == "PYL"

    pm10 = next(item for item in kossak["measurements"] if item["pollutant"] == "pm10")
    assert pm10["value"] is not None
    assert pm10["unit"] == "µg/m³"
    assert pm10["averaging_minutes"] == 60
    assert pm10["interval"]["minutes"] == 60
    assert pm10["observed_at"].endswith("+01:00")
    assert pm10["retrieved_at"].endswith("Z")
    assert pm10["status"] == "fresh"

    partyz = payload["stations"][1]
    assert partyz["type"]["label"] == "stacja komunikacyjna"
    assert partyz["elevation_m"] == 333
    assert partyz["index"]["category"] == "Dobry"


def test_air_quality_history_api_is_bounded_and_comparable(tmp_path: Path) -> None:
    clock = Clock()
    app = make_app(tmp_path, clock)
    asyncio.run(app.state.air_quality.refresh())

    response = asyncio.run(get(app, "/api/air-quality/history?pollutant=pm10"))
    payload = response.json()

    assert response.status_code == 200
    assert payload["pollutant"]["key"] == "pm10"
    assert payload["pollutant"]["unit"] == "µg/m³"
    assert payload["window"]["hours"] == 24
    assert len(payload["stations"]) == 2
    assert all(
        station["coverage"]["observed_observations"] == 24 for station in payload["stations"]
    )
    assert all(station["coverage"]["status"] == "complete" for station in payload["stations"])
    assert all(
        item["unit"] == "µg/m³"
        for station in payload["stations"]
        for item in station["observations"]
    )


def test_air_quality_history_for_one_station_only(tmp_path: Path) -> None:
    clock = Clock()
    app = make_app(tmp_path, clock)
    asyncio.run(app.state.air_quality.refresh())

    response = asyncio.run(get(app, "/api/air-quality/history?pollutant=o3"))
    payload = response.json()

    assert [station["id"] for station in payload["stations"]] == [789]
    assert payload["stations"][0]["coverage"]["observed_observations"] == 1


def test_invalid_air_quality_selector_is_rejected(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    response = asyncio.run(get(app, "/api/air-quality/history?pollutant=magic"))

    assert response.status_code == 400
    assert "pm25" in response.json()["detail"]


def test_dashboard_renders_air_quality_cards_and_history(tmp_path: Path) -> None:
    clock = Clock()
    app = make_app(tmp_path, clock)
    asyncio.run(app.state.air_quality.refresh())

    response = asyncio.run(get(app, "/?metric=pressure&aq=no2"))
    page = response.text

    assert response.status_code == 200
    assert "Jakość powietrza w Bielsku-Białej" in page
    assert "Kossak-Szczuckiej" in page
    assert "Partyzantów" in page
    assert "tło miejskie" in page
    assert "stacja komunikacyjna" in page
    assert "Bardzo dobry" in page
    assert "Dobry" in page
    assert "µg/m³" in page
    assert "Nie mierzone na tej stacji: PM2,5, CO" in page
    assert "Wykres porównawczy" in page or "air-chart" in page
    assert "legend-sample--dashed" in page
    assert "Dane wykresu" in page
    assert "oszukana" not in page
    assert "<script" not in page.lower()
    assert 'style="' not in page
    assert "http-equiv" not in page.lower()


def test_air_quality_metric_links_preserve_the_weather_metric(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    page = asyncio.run(get(app, "/?metric=pressure&aq=no2")).text

    assert "/?metric=pressure&aq=pm10" in page
    assert "/?metric=humidity&aq=no2" in page
    assert "/?metric=pressure&aq=pm25" in page


def test_invalid_air_quality_page_parameter_is_rejected(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    response = asyncio.run(get(app, "/?metric=temperature&aq=wat"))

    assert response.status_code == 400
    assert "Nieprawidłowy parametr wykresu" in response.text
    assert "Dostepne" not in response.text


def test_air_quality_cards_show_missing_values_without_faking_zero(tmp_path: Path) -> None:
    clock = Clock()
    app = make_app(tmp_path, clock)

    # Deliberately fail every sensor and index request.
    async def failing(station: Any, selected: Any, now: datetime) -> SensorSeries:
        raise RuntimeError("offline")

    async def failing_index(station: Any, now: datetime) -> AirQualityIndex:
        raise RuntimeError("offline")

    app.state.air_quality = AirQualityService(
        store=AirQualityStore(tmp_path / "empty.sqlite3"),
        sensor_fetcher=failing,
        index_fetcher=failing_index,
        clock=clock,
        monotonic=clock.monotonic,
    )
    asyncio.run(app.state.air_quality.refresh())
    page = asyncio.run(get(app, "/")).text

    assert "Brak indeksu" in page
    assert "Brak poprawnego pomiaru" in page
    assert "0,0 µg/m³" not in page
    assert "Jak zmieniało się powietrze" in page


def test_air_quality_storage_failure_is_distinct_from_empty(tmp_path: Path) -> None:
    clock = Clock()

    class BrokenStore(AirQualityStore):
        def history(self, *args: Any, **kwargs: Any) -> list[AirQualityReading]:
            raise RuntimeError("disk unavailable")

    app = make_app(tmp_path, clock)
    app.state.air_quality = AirQualityService(
        store=BrokenStore(tmp_path / "broken.sqlite3"),
        sensor_fetcher=sensor_fetcher,
        index_fetcher=index_fetcher,
        clock=clock,
        monotonic=clock.monotonic,
    )
    asyncio.run(app.state.air_quality.refresh())

    api = asyncio.run(get(app, "/api/air-quality/history?pollutant=pm10")).json()
    page = asyncio.run(get(app, "/")).text

    assert api["storage"]["status"] == "unavailable"
    assert "Historia jakości powietrza jest chwilowo niedostępna" in page


def test_current_history_and_readyz_share_the_same_storage_health(
    tmp_path: Path,
) -> None:
    clock = Clock()

    class FlakyStore(AirQualityStore):
        fail_history = False

        def history(self, *args: Any, **kwargs: Any) -> list[AirQualityReading]:
            if self.fail_history:
                raise RuntimeError("injected read failure")
            return super().history(*args, **kwargs)

    store = FlakyStore(tmp_path / "shared.sqlite3")
    air = AirQualityService(
        store=store,
        sensor_fetcher=sensor_fetcher,
        index_fetcher=index_fetcher,
        clock=clock,
        monotonic=clock.monotonic,
    )
    app = make_app(tmp_path, clock)
    app.state.air_quality = air

    async def scenario() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
        async with _lifespan(app):
            # This test isolates storage-health propagation; the background
            # collector could otherwise refresh and reset the injected state.
            await app.state.collector.stop()
            await air.refresh()
            current_before = (await get(app, "/api/air-quality/current")).json()
            current_measurements = [
                measurement["value"]
                for station in current_before["stations"]
                for measurement in station["measurements"]
            ]

            store.fail_history = True
            failed_history = (await get(app, "/api/air-quality/history?pollutant=pm10")).json()
            current_during = (await get(app, "/api/air-quality/current")).json()
            ready_during = (await get(app, "/readyz")).json()

            assert current_before["storage"]["status"] == "ok"
            assert failed_history["storage"]["status"] == "unavailable"
            assert current_during["storage"]["status"] == "unavailable"
            assert ready_during["checks"]["storage"]["air_quality"] == "unavailable"
            assert [
                measurement["value"]
                for station in current_during["stations"]
                for measurement in station["measurements"]
            ] == current_measurements

            store.fail_history = False
            recovered_history = (await get(app, "/api/air-quality/history?pollutant=pm10")).json()
            current_after = (await get(app, "/api/air-quality/current")).json()
            ready_after = (await get(app, "/readyz")).json()
            return failed_history, current_after, recovered_history, ready_after

    failed_history, current_after, recovered_history, ready_after = asyncio.run(scenario())

    assert failed_history["storage"]["status"] == "unavailable"
    assert recovered_history["storage"]["status"] == "ok"
    assert current_after["storage"]["status"] == "ok"
    assert ready_after["checks"]["storage"]["air_quality"] == "ok"
