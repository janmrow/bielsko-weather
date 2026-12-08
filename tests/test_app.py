from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import FastAPI

from app.main import create_app
from app.storage import ObservationStore
from app.weather import REFRESH_INTERVAL, Observation, WeatherService

BASE_TIME = datetime(2026, 12, 8, 17, 5, tzinfo=UTC)


class FrozenClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


class FakeFetch:
    def __init__(self, *results: Any) -> None:
        self._results = list(results)
        self.calls = 0

    async def __call__(self) -> Any:
        self.calls += 1
        result = self._results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


def synop_payload() -> dict[str, Any]:
    return {
        "id_stacji": "12600",
        "stacja": "Bielsko Biała",
        "data_pomiaru": "2026-12-08",
        "godzina_pomiaru": "16",
        "temperatura": "0.6",
        "predkosc_wiatru": "3",
        "kierunek_wiatru": "250",
        "wilgotnosc_wzgledna": "93.0",
        "suma_opadu": "0.01",
        "cisnienie": "1023.2",
    }


async def request_many(app: FastAPI, *paths: str) -> list[httpx.Response]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return [await client.get(path) for path in paths]


def test_index_and_api_use_the_same_cached_observation() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload())
    app = create_app(WeatherService(fetch_json=fetch, clock=clock))

    page, api = asyncio.run(request_many(app, "/", "/api/weather/current"))

    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert 'lang="pl"' in page.text
    assert "<script" not in page.text.lower()
    assert "0,6°C" in page.text
    assert "Bielsko-Biała" in page.text
    assert "Aktualne" in page.text
    assert "8 grudnia 2026, 17:00" in page.text
    assert "Pobrano" in page.text
    assert "Państwowy Instytut Badawczy" in page.text

    assert api.status_code == 200
    assert api.headers["cache-control"] == "no-store"
    payload = api.json()
    assert payload["station"] == {"id": "12600", "name": "Bielsko-Biała"}
    assert payload["source"] == {
        "name": "IMGW-PIB",
        "url": "https://danepubliczne.imgw.pl/api/data/synop/id/12600",
    }
    assert payload["temperature_c"] == 0.6
    assert payload["relative_humidity_pct"] == 93.0
    assert payload["wind_speed_kmh"] == 10.8
    assert payload["wind_direction_deg"] == 250.0
    assert payload["wind_direction_compass"] == "WSW"
    assert payload["pressure_hpa"] == 1023.2
    assert payload["precipitation_mm"] == 0.01
    assert payload["observed_at"] == "2026-12-08T17:00:00+01:00"
    assert payload["fetched_at"] == "2026-12-08T17:05:00Z"
    assert payload["timezone"] == "Europe/Warsaw"
    assert payload["status"] == "fresh"
    assert payload["units"]["wind_speed_kmh"] == "km/h"
    assert fetch.calls == 1


def test_unavailable_page_is_honest_and_hides_internal_errors() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(RuntimeError("secret upstream detail"))
    app = create_app(WeatherService(fetch_json=fetch, clock=clock))

    page, api = asyncio.run(request_many(app, "/", "/api/weather/current"))

    assert page.status_code == 200
    assert "Niedostępne" in page.text
    assert "Brak poprawnego pomiaru" in page.text
    assert "—" in page.text
    assert "0,0°C" not in page.text
    assert "secret upstream detail" not in page.text
    assert "Traceback" not in page.text

    payload = api.json()
    assert payload["status"] == "unavailable"
    assert payload["temperature_c"] is None
    assert payload["observed_at"] is None
    assert payload["fetched_at"] is None


def test_stale_page_keeps_the_last_valid_measurement() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload(), RuntimeError("network down"))
    app = create_app(WeatherService(fetch_json=fetch, clock=clock))

    async def scenario() -> tuple[httpx.Response, httpx.Response, httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            fresh = await client.get("/api/weather/current")
            clock.advance(REFRESH_INTERVAL)
            page = await client.get("/")
            api = await client.get("/api/weather/current")
            return fresh, page, api

    fresh, page, api = asyncio.run(scenario())

    assert fresh.json()["status"] == "fresh"
    assert "0,6°C" in page.text
    assert "Nieaktualne" in page.text
    assert "Ostatnie udane pobranie" in page.text

    payload = api.json()
    assert payload["status"] == "stale"
    assert payload["temperature_c"] == 0.6
    assert payload["observed_at"] == "2026-12-08T17:00:00+01:00"
    assert payload["fetched_at"] == "2026-12-08T17:05:00Z"


def test_api_docs_and_schema_are_not_exposed() -> None:
    app = create_app(WeatherService(fetch_json=FakeFetch(synop_payload())))

    docs, schema = asyncio.run(request_many(app, "/docs", "/openapi.json"))

    assert docs.status_code == 404
    assert schema.status_code == 404


def test_static_assets_are_served() -> None:
    app = create_app(WeatherService(fetch_json=FakeFetch(synop_payload())))

    css, icon = asyncio.run(request_many(app, "/static/styles.css", "/static/favicon.svg"))

    assert css.status_code == 200
    assert css.headers["content-type"].startswith("text/css")
    assert icon.status_code == 200
    assert icon.headers["content-type"].startswith("image/svg+xml")


def test_history_api_is_bounded_and_chronological(tmp_path) -> None:
    store = ObservationStore(tmp_path / "weather.sqlite3")
    start = BASE_TIME - timedelta(hours=24)
    for observed_at, temperature in (
        (start - timedelta(minutes=1), 99.0),
        (start, -4.0),
        (start + timedelta(hours=2), -3.0),
        (BASE_TIME, -2.0),
    ):
        store.save(
            Observation(
                temperature_c=temperature,
                observed_at=observed_at,
                fetched_at=observed_at + timedelta(minutes=5),
                relative_humidity_pct=80.0,
            )
        )

    app = create_app(
        WeatherService(
            store=store,
            fetch_json=FakeFetch(RuntimeError("not used")),
            clock=FrozenClock(BASE_TIME),
        )
    )
    response = asyncio.run(request_many(app, "/api/weather/history"))[0]

    payload = response.json()
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert payload["window"]["hours"] == 24
    assert payload["coverage"]["observed_observations"] == 3
    assert [item["temperature_c"] for item in payload["observations"]] == [-4.0, -3.0, -2.0]
