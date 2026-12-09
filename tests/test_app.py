from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import FastAPI

from app.forecast import ForecastService
from app.main import create_app
from app.storage import ObservationStore
from app.weather import REFRESH_INTERVAL, Observation, WeatherService

BASE_TIME = datetime(2026, 12, 8, 17, 5, tzinfo=UTC)


class FrozenClock:
    def __init__(self, now: datetime) -> None:
        self.now = now
        self.monotonic_value = 0.0

    def __call__(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.monotonic_value

    def advance(self, delta: timedelta) -> None:
        self.now += delta
        self.monotonic_value += delta.total_seconds()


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


def offline_forecast(clock: FrozenClock) -> ForecastService:
    return ForecastService(fetch_json=FakeFetch(RuntimeError("forecast offline")), clock=clock)


async def warm(app: FastAPI) -> None:
    """Run one collector-style refresh before exercising read-only handlers."""
    for name in ("weather", "forecast"):
        service = getattr(app.state, name, None)
        refresh = getattr(service, "refresh", None)
        if refresh is not None:
            await refresh()


async def request_many(app: FastAPI, *paths: str) -> list[httpx.Response]:
    await warm(app)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return [await client.get(path) for path in paths]


async def request_many_raw(app: FastAPI, *paths: str) -> list[httpx.Response]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return [await client.get(path) for path in paths]


def test_index_and_api_use_the_same_cached_observation() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload())
    app = create_app(WeatherService(fetch_json=fetch, clock=clock), offline_forecast(clock))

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
    app = create_app(WeatherService(fetch_json=fetch, clock=clock), offline_forecast(clock))

    page, api = asyncio.run(request_many(app, "/", "/api/weather/current"))

    assert page.status_code == 200
    assert "Niedostępne" in page.text
    assert "Brak poprawnego pomiaru" in page.text
    assert "—" in page.text
    assert "Brak danych" in page.text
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
    app = create_app(WeatherService(fetch_json=fetch, clock=clock), offline_forecast(clock))

    async def scenario() -> tuple[httpx.Response, httpx.Response, httpx.Response]:
        await warm(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            fresh = await client.get("/api/weather/current")
            clock.advance(REFRESH_INTERVAL)
            await warm(app)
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
    app = create_app(
        WeatherService(fetch_json=FakeFetch(synop_payload())),
        offline_forecast(FrozenClock(BASE_TIME)),
    )

    docs, schema = asyncio.run(request_many(app, "/docs", "/openapi.json"))

    assert docs.status_code == 404
    assert schema.status_code == 404


def test_static_assets_are_served() -> None:
    app = create_app(
        WeatherService(fetch_json=FakeFetch(synop_payload())),
        offline_forecast(FrozenClock(BASE_TIME)),
    )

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
        ),
        offline_forecast(FrozenClock(BASE_TIME)),
    )
    response = asyncio.run(request_many(app, "/api/weather/history"))[0]

    payload = response.json()
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert payload["window"]["hours"] == 24
    assert payload["coverage"]["observed_observations"] == 3
    assert [item["temperature_c"] for item in payload["observations"]] == [-4.0, -3.0, -2.0]


def static_forecast_snapshot(
    *,
    status: str = "fresh",
    with_data: bool = True,
    hourly_count: int = 24,
    daily_count: int = 5,
):
    from app.forecast import DailyForecast, ForecastSnapshot, HourlyForecast, condition_for

    hourly = (
        tuple(
            HourlyForecast(
                valid_at=BASE_TIME.replace(minute=0, second=0, microsecond=0)
                + timedelta(hours=index + 1),
                temperature_c=1.0 + index * 0.1,
                precipitation_probability_pct=40.0,
                weather_code=3,
                condition=condition_for(3),
            )
            for index in range(hourly_count)
        )
        if with_data
        else ()
    )
    daily = (
        tuple(
            DailyForecast(
                date=BASE_TIME.date() + timedelta(days=index),
                temperature_min_c=-2.0 + index,
                temperature_max_c=3.0 + index,
                weather_code=3,
                condition=condition_for(3),
                precipitation_probability_max_pct=80.0,
                sunrise=datetime(2026, 12, 8, 6, 30, tzinfo=UTC) + timedelta(days=index),
                sunset=datetime(2026, 12, 8, 14, 45, tzinfo=UTC) + timedelta(days=index),
                daylight_duration_minutes=495,
            )
            for index in range(daily_count)
        )
        if with_data
        else ()
    )
    return ForecastSnapshot(
        status=status,  # type: ignore[arg-type]
        hourly=hourly,
        daily=daily,
        retrieved_at=BASE_TIME if with_data else None,
        stale_after=BASE_TIME + timedelta(hours=2) if with_data else None,
        captured_at=BASE_TIME,
    )


class StaticForecastService:
    def __init__(self, snapshot) -> None:
        self._snapshot = snapshot

    async def snapshot(self):
        return self._snapshot


def test_dashboard_renders_observations_history_forecast_and_sun(tmp_path) -> None:
    store = ObservationStore(tmp_path / "weather.sqlite3")
    for hours_ago in (2, 3, 4):
        observed_at = BASE_TIME - timedelta(hours=hours_ago)
        store.save(
            Observation(
                temperature_c=-1.0 - hours_ago,
                observed_at=observed_at,
                fetched_at=observed_at + timedelta(minutes=5),
                relative_humidity_pct=85.0,
                pressure_hpa=1020.0,
            )
        )

    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(store=store, fetch_json=FakeFetch(synop_payload()), clock=clock),
        StaticForecastService(static_forecast_snapshot()),
    )
    page = asyncio.run(request_many(app, "/"))[0]

    assert page.status_code == 200
    assert 'lang="pl"' in page.text
    assert "Bielsko-Biała" in page.text
    assert "Aktualne" in page.text
    assert "Historia pomiarów" in page.text
    assert "Prognoza 5-dniowa" in page.text
    assert "Najbliższe 24 godziny" in page.text
    assert "Słońce" in page.text
    assert "Prognoza modelowa · Open-Meteo · nie jest pomiarem" in page.text
    assert "Open-Meteo" in page.text
    assert "IMGW-PIB" in page.text
    assert "Państwowy Instytut Badawczy" in page.text
    assert "Bez kont, reklam, analityki i śledzenia" in page.text
    assert "/?metric=humidity" in page.text
    assert "/?metric=pressure" in page.text
    assert 'aria-labelledby="history-chart-title history-chart-desc"' in page.text
    assert "Dane wykresu" in page.text
    assert "<script" not in page.text.lower()


def test_metric_query_selects_the_requested_history_chart(tmp_path) -> None:
    store = ObservationStore(tmp_path / "weather.sqlite3")
    observed_at = BASE_TIME - timedelta(hours=1)
    store.save(
        Observation(
            temperature_c=0.6,
            observed_at=observed_at,
            fetched_at=observed_at + timedelta(minutes=5),
            relative_humidity_pct=93.0,
            pressure_hpa=1023.2,
        )
    )
    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(store=store, fetch_json=FakeFetch(synop_payload()), clock=clock),
        StaticForecastService(static_forecast_snapshot()),
    )

    humidity, pressure = asyncio.run(request_many(app, "/?metric=humidity", "/?metric=pressure"))

    assert "Wilgotność" in humidity.text
    assert 'aria-current="page"' in humidity.text
    assert "Wykres: Wilgotność" in humidity.text
    assert "Wykres: Ciśnienie" in pressure.text


def test_invalid_metric_is_rejected_in_polish() -> None:
    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(fetch_json=FakeFetch(synop_payload()), clock=clock),
        StaticForecastService(static_forecast_snapshot()),
    )

    response = asyncio.run(request_many(app, "/?metric=wind"))[0]

    assert response.status_code == 400
    assert response.headers["cache-control"] == "no-store"
    assert "Nieprawidłowy parametr wykresu" in response.text
    assert "temperatura, wilgotność i ciśnienie" in response.text


def test_dashboard_works_when_forecast_is_unavailable(tmp_path) -> None:
    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(fetch_json=FakeFetch(synop_payload()), clock=clock),
        StaticForecastService(static_forecast_snapshot(status="unavailable", with_data=False)),
    )

    page = asyncio.run(request_many(app, "/"))[0]

    assert page.status_code == 200
    assert "0,6°C" in page.text
    assert "Prognoza niedostępna" in page.text
    assert "Spróbuj ponownie później" in page.text


def test_dashboard_works_when_imgw_is_unavailable(tmp_path) -> None:
    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(fetch_json=FakeFetch(RuntimeError("secret upstream detail")), clock=clock),
        StaticForecastService(static_forecast_snapshot()),
    )

    page = asyncio.run(request_many(app, "/"))[0]

    assert page.status_code == 200
    assert "Niedostępne" in page.text
    assert "Brak poprawnego pomiaru" in page.text
    assert "secret upstream detail" not in page.text
    assert "Prognoza aktualna" in page.text
    assert "1,0°C" in page.text


def test_dashboard_shows_history_collection_state_on_new_install(tmp_path) -> None:
    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(fetch_json=FakeFetch(RuntimeError("network down")), clock=clock),
        StaticForecastService(static_forecast_snapshot()),
    )

    page = asyncio.run(request_many(app, "/"))[0]

    assert "Historia jest jeszcze zbierana" in page.text
    assert "Zbieranie odbywa się automatycznie" in page.text


def test_dashboard_does_not_render_missing_optional_values_as_zero(tmp_path) -> None:
    payload = synop_payload()
    for field in (
        "wilgotnosc_wzgledna",
        "predkosc_wiatru",
        "kierunek_wiatru",
        "suma_opadu",
        "cisnienie",
    ):
        payload.pop(field)

    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(fetch_json=FakeFetch(payload), clock=clock),
        StaticForecastService(static_forecast_snapshot(status="unavailable", with_data=False)),
    )

    page = asyncio.run(request_many(app, "/"))[0]

    assert page.text.count('class="widget-value">—</span>') == 4
    assert "0,0 mm" not in page.text
    assert "Brak danych" in page.text


def test_both_providers_unavailable_does_not_claim_data_is_available(tmp_path) -> None:
    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(fetch_json=FakeFetch(RuntimeError("upstream down")), clock=clock),
        StaticForecastService(static_forecast_snapshot(status="unavailable", with_data=False)),
    )

    page = asyncio.run(request_many(app, "/"))[0]

    assert "Niedostępne" in page.text
    assert "Prognoza niedostępna" in page.text
    assert "Brak danych" in page.text
    assert "Pomiary IMGW pozostają dostępne" not in page.text
    assert "Pozostałe sekcje pozostają dostępne" not in page.text


def test_dashboard_renders_partial_forecast_coverage_in_polish(tmp_path) -> None:
    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(fetch_json=FakeFetch(synop_payload()), clock=clock),
        StaticForecastService(static_forecast_snapshot(hourly_count=20, daily_count=3)),
    )

    page = asyncio.run(request_many(app, "/"))[0]

    assert page.status_code == 200
    assert "Prognoza częściowa" in page.text
    assert "20 z 24 godzin" in page.text
    assert "3 z 5 dni" in page.text
    assert "Pełne pokrycie 24 godzin i 5 dni." not in page.text


def test_dashboard_renders_a_stale_forecast(tmp_path) -> None:
    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(fetch_json=FakeFetch(synop_payload()), clock=clock),
        StaticForecastService(static_forecast_snapshot(status="stale")),
    )

    page = asyncio.run(request_many(app, "/"))[0]

    assert "Prognoza może być nieaktualna" in page.text
    assert "Ostatnia poprawna prognoza" in page.text
    assert "Nieaktualna" in page.text


def test_empty_history_api_is_explicit(tmp_path) -> None:
    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(fetch_json=FakeFetch(RuntimeError("network down")), clock=clock),
        StaticForecastService(static_forecast_snapshot()),
    )

    response = asyncio.run(request_many(app, "/api/weather/history"))[0]

    payload = response.json()
    assert response.status_code == 200
    assert payload["coverage"]["status"] == "empty"
    assert payload["coverage"]["observed_observations"] == 0
    assert payload["observations"] == []
    assert payload["window"]["hours"] == 24


def test_history_storage_failure_does_not_break_dashboard(caplog) -> None:
    class BrokenHistoryStore:
        def initialize(self) -> None:
            return None

        def latest(self):
            return None

        def save(self, observation) -> None:
            return None

        def history(self, start, end):
            raise RuntimeError("secret disk detail")

    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(
            store=BrokenHistoryStore(),
            fetch_json=FakeFetch(synop_payload()),
            clock=clock,
        ),
        StaticForecastService(static_forecast_snapshot()),
    )

    page = asyncio.run(request_many(app, "/"))[0]

    assert page.status_code == 200
    assert "0,6°C" in page.text
    assert "Historia jest chwilowo niedostępna" in page.text
    assert "Historia jest jeszcze zbierana" not in page.text
    assert "secret disk detail" not in page.text
    assert "Weather storage is unavailable" in caplog.text


def test_first_dashboard_load_includes_the_new_observation_in_history(tmp_path) -> None:
    store = ObservationStore(tmp_path / "weather.sqlite3")
    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(store=store, fetch_json=FakeFetch(synop_payload()), clock=clock),
        StaticForecastService(static_forecast_snapshot()),
    )

    page = asyncio.run(request_many(app, "/"))[0]

    assert "Pokrycie: 1 z ok. 24 pomiarów" in page.text
    assert 'class="chart-dot"' in page.text
    assert "Dane wykresu" in page.text


def test_history_metric_without_valid_values_is_explained(tmp_path) -> None:
    payload = synop_payload()
    payload.pop("wilgotnosc_wzgledna")
    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(fetch_json=FakeFetch(payload), clock=clock),
        StaticForecastService(static_forecast_snapshot()),
    )

    page = asyncio.run(request_many(app, "/?metric=humidity"))[0]

    assert "Brak poprawnych pomiarów dla wybranej metryki" in page.text
    assert "Historia jest jeszcze zbierana" not in page.text
    assert "Inne metryki mogą być dostępne" in page.text


def test_dashboard_shows_retrieval_time_in_daily_and_sun_cards() -> None:
    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(fetch_json=FakeFetch(synop_payload()), clock=clock),
        StaticForecastService(static_forecast_snapshot()),
    )

    page = asyncio.run(request_many(app, "/"))[0]

    assert page.text.count("Prognoza pobrana") >= 3
    assert "Prognoza pobrana 8 grudnia 2026, 18:05" in page.text


def test_history_api_reports_storage_failure_distinctly(caplog) -> None:
    class BrokenHistoryStore:
        def initialize(self) -> None:
            return None

        def latest(self):
            return None

        def save(self, observation) -> None:
            return None

        def history(self, start, end):
            raise RuntimeError("secret disk detail")

    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(
            store=BrokenHistoryStore(),
            fetch_json=FakeFetch(synop_payload()),
            clock=clock,
            monotonic=clock.monotonic,
        ),
        StaticForecastService(static_forecast_snapshot()),
    )

    response = asyncio.run(request_many(app, "/api/weather/history"))[0]
    payload = response.json()

    assert response.status_code == 200
    assert payload["storage"]["status"] == "unavailable"
    assert payload["coverage"]["status"] == "empty"
    assert payload["coverage"]["observed_observations"] == 0
    assert payload["observations"] == []
    assert "secret disk detail" not in response.text
