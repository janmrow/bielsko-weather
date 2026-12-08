"""Focused coverage for milestone-2 behaviours that were not covered elsewhere.

Every test uses an injected clock, a temporary database and fake HTTP payloads.
No test performs a real network call, sleeps or depends on the current weather.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app.forecast import FORECAST_REFRESH_INTERVAL, ForecastService
from app.main import _lifespan, create_app
from app.storage import ObservationStore
from app.weather import REFRESH_INTERVAL, Observation, WeatherService

BASE_TIME = datetime(2026, 12, 8, 17, 5, tzinfo=UTC)
BASE_HOUR = BASE_TIME.replace(minute=0, second=0, microsecond=0)
WARSAW = ZoneInfo("Europe/Warsaw")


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
        if not self._results:
            raise RuntimeError("no more canned results")
        result = self._results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


def synop_payload(
    *,
    temperature: Any = "0.6",
    date: Any = "2026-12-08",
    hour: Any = "16",
) -> dict[str, Any]:
    return {
        "id_stacji": "12600",
        "stacja": "Bielsko Biała",
        "data_pomiaru": date,
        "godzina_pomiaru": hour,
        "temperatura": temperature,
        "predkosc_wiatru": "3",
        "kierunek_wiatru": "250",
        "wilgotnosc_wzgledna": "93.0",
        "suma_opadu": "0.01",
        "cisnienie": "1023.2",
    }


def forecast_payload(
    *,
    hourly_count: int = 25,
    daily_count: int = 5,
    hourly_start: datetime = BASE_HOUR,
) -> dict[str, Any]:
    hourly_times = [hourly_start + timedelta(hours=index) for index in range(hourly_count)]
    first_local_date = BASE_TIME.astimezone(WARSAW).date()
    daily_times = [
        dt.datetime.combine(first_local_date + timedelta(days=index), dt.time.min, tzinfo=WARSAW)
        for index in range(daily_count)
    ]
    epoch = lambda value: int(value.timestamp())  # noqa: E731
    return {
        "timezone": "Europe/Warsaw",
        "hourly_units": {
            "time": "unixtime",
            "temperature_2m": "°C",
            "precipitation_probability": "%",
            "weather_code": "wmo code",
        },
        "hourly": {
            "time": [epoch(value) for value in hourly_times],
            "temperature_2m": [1.0] * hourly_count,
            "precipitation_probability": [10.0] * hourly_count,
            "weather_code": [3] * hourly_count,
        },
        "daily_units": {
            "time": "unixtime",
            "temperature_2m_max": "°C",
            "temperature_2m_min": "°C",
            "weather_code": "wmo code",
            "precipitation_probability_max": "%",
            "sunrise": "unixtime",
            "sunset": "unixtime",
        },
        "daily": {
            "time": [epoch(value) for value in daily_times],
            "temperature_2m_max": [3.0] * daily_count,
            "temperature_2m_min": [-2.0] * daily_count,
            "weather_code": [61] * daily_count,
            "precipitation_probability_max": [80.0] * daily_count,
            "sunrise": [epoch(dt.datetime(2026, 12, 8, 5, 30, tzinfo=UTC))] * daily_count,
            "sunset": [epoch(dt.datetime(2026, 12, 8, 15, 45, tzinfo=UTC))] * daily_count,
        },
    }


async def warm(app: Any) -> None:
    collector = getattr(app.state, "collector", None)
    if collector is not None and collector.is_running:
        return
    for name in ("weather", "forecast"):
        service = getattr(app.state, name, None)
        refresh = getattr(service, "refresh", None)
        if refresh is not None:
            await refresh()


async def get(app: Any, path: str) -> httpx.Response:
    await warm(app)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(path)


def offline_forecast(clock: FrozenClock) -> ForecastService:
    return ForecastService(
        fetch_json=FakeFetch(RuntimeError("forecast offline")),
        clock=clock,
        monotonic=clock.monotonic,
    )


def test_background_collection_and_request_refresh_share_one_upstream_budget() -> None:
    """The collector and a page request must not double the IMGW request rate."""
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload(), synop_payload(temperature="1.2", hour="17"))
    service = WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

    async def scenario() -> tuple[int, int, int]:
        # Background collector style refresh first.
        await service.refresh_if_due()
        after_collector = fetch.calls
        # A visitor request must reuse the cached observation.
        snapshot = await service.get_current()
        assert snapshot.temperature_c == 0.6
        after_request = fetch.calls
        clock.advance(REFRESH_INTERVAL)
        # Only once the shared budget is exhausted a new upstream call happens.
        await service.get_current()
        return after_collector, after_request, fetch.calls

    after_collector, after_request, total = asyncio.run(scenario())

    assert after_collector == 1
    assert after_request == 1
    assert total == 2


def test_lifespan_collects_in_background_and_serves_from_the_same_cache(
    tmp_path: Path,
) -> None:
    """The lifespan collector fetches once and the request reuses that observation."""
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload())
    app = create_app(
        WeatherService(
            store=ObservationStore(tmp_path / "weather.sqlite3"),
            fetch_json=fetch,
            clock=clock,
        ),
        offline_forecast(clock),
    )

    async def scenario() -> tuple[int, dict[str, Any], Any]:
        async with _lifespan(app):
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            response = await get(app, "/api/weather/current")
            tasks = app.state.collector.tasks
            assert tasks
            assert not any(task.done() for task in tasks)
            return fetch.calls, response.json(), tasks

    calls, payload, tasks = asyncio.run(scenario())

    assert calls == 1
    assert payload["temperature_c"] == 0.6
    assert payload["status"] == "fresh"
    assert all(task.done() for task in tasks)
    assert app.state.collector.tasks == ()


def test_forecast_collection_and_request_refresh_share_one_upstream_budget() -> None:
    """The forecast cache has its own budget, shared by the collector and requests."""
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(forecast_payload(), forecast_payload())
    service = ForecastService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

    async def scenario() -> tuple[int, int, int]:
        await service.refresh_if_due()
        after_collector = fetch.calls
        await service.get_forecast()
        after_request = fetch.calls
        clock.advance(FORECAST_REFRESH_INTERVAL)
        await service.get_forecast()
        return after_collector, after_request, fetch.calls

    after_collector, after_request, total = asyncio.run(scenario())

    assert after_collector == 1
    assert after_request == 1
    assert total == 2


def test_restart_restores_current_observation_and_history_through_the_app(tmp_path: Path) -> None:
    """A second process over the same database sees the observation and the history."""
    path = tmp_path / "weather.sqlite3"
    first_clock = FrozenClock(BASE_TIME)
    restart_clock = FrozenClock(BASE_TIME + timedelta(minutes=1))

    first = create_app(
        WeatherService(
            store=ObservationStore(path),
            fetch_json=FakeFetch(synop_payload()),
            clock=first_clock,
            monotonic=first_clock.monotonic,
        ),
        offline_forecast(FrozenClock(BASE_TIME)),
    )
    asyncio.run(get(first, "/api/weather/current"))

    restarted = create_app(
        WeatherService(
            store=ObservationStore(path),
            fetch_json=FakeFetch(RuntimeError("network down")),
            clock=restart_clock,
            monotonic=restart_clock.monotonic,
        ),
        offline_forecast(FrozenClock(BASE_TIME + timedelta(minutes=1))),
    )

    async def scenario() -> tuple[httpx.Response, httpx.Response, httpx.Response]:
        current = await get(restarted, "/api/weather/current")
        history = await get(restarted, "/api/weather/history")
        page = await get(restarted, "/")
        return current, history, page

    current, history, page = asyncio.run(scenario())

    current_payload = current.json()
    assert current_payload["temperature_c"] == 0.6
    assert current_payload["observed_at"] == "2026-12-08T17:00:00+01:00"
    assert current_payload["status"] == "stale"

    history_payload = history.json()
    assert history_payload["coverage"]["observed_observations"] == 1
    assert history_payload["observations"][0]["temperature_c"] == 0.6

    assert "0,6°C" in page.text


def test_history_window_boundary_is_inclusive_at_microsecond_precision(tmp_path: Path) -> None:
    """The 24 hour window keeps the exact edge and drops anything older."""
    store = ObservationStore(tmp_path / "weather.sqlite3")
    end = BASE_TIME.replace(microsecond=123456)
    start = end - timedelta(hours=24)

    def save(observed_at: datetime) -> None:
        store.save(
            Observation(
                temperature_c=1.0,
                observed_at=observed_at,
                fetched_at=observed_at + timedelta(minutes=5),
            )
        )

    save(start - timedelta(microseconds=1))
    save(start)
    save(end)
    save(end + timedelta(microseconds=1))

    history = store.history(start, end)

    assert [item.observed_at for item in history] == [start, end]


def test_history_api_keeps_the_exact_24_hour_edge(tmp_path: Path) -> None:
    """The API window is exactly 24 hours and inclusive on both ends."""
    store = ObservationStore(tmp_path / "weather.sqlite3")
    edge = BASE_TIME - timedelta(hours=24)

    for observed_at in (edge - timedelta(microseconds=1), edge, BASE_TIME):
        store.save(
            Observation(
                temperature_c=2.0,
                observed_at=observed_at,
                fetched_at=observed_at + timedelta(minutes=5),
            )
        )

    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(
            store=store,
            fetch_json=FakeFetch(RuntimeError("not used")),
            clock=clock,
            monotonic=clock.monotonic,
        ),
        offline_forecast(clock),
    )

    payload = asyncio.run(get(app, "/api/weather/history")).json()

    assert payload["window"] == {
        "start": "2026-12-07T17:05:00Z",
        "end": "2026-12-08T17:05:00Z",
        "hours": 24,
    }
    assert len(payload["observations"]) == 2
    assert payload["observations"][0]["observed_at"] == "2026-12-07T18:05:00+01:00"


def test_dashboard_renders_24_hours_five_days_and_the_trend() -> None:
    """The rendered page carries the hourly strip, the trend and five range bars."""
    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(
            fetch_json=FakeFetch(synop_payload()), clock=clock, monotonic=clock.monotonic
        ),
        ForecastService(
            fetch_json=FakeFetch(forecast_payload()), clock=clock, monotonic=clock.monotonic
        ),
    )

    page = asyncio.run(get(app, "/"))

    assert page.status_code == 200
    assert page.text.count('<li class="hour"') == 24
    assert page.text.count('<li class="day"') == 5
    assert page.text.count('class="range-fill"') == 5
    assert 'class="hourly-strip"' in page.text
    assert 'class="trend-chart"' in page.text
    assert 'class="daily-list"' in page.text


def test_dashboard_renders_zero_measurements_as_zero_and_not_as_missing() -> None:
    """A measured zero must not look like a missing measurement."""
    payload = synop_payload()
    payload.update(
        {
            "wilgotnosc_wzgledna": "0",
            "predkosc_wiatru": "0",
            "kierunek_wiatru": "0",
            "cisnienie": "1000",
            "suma_opadu": "0",
        }
    )
    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(fetch_json=FakeFetch(payload), clock=clock, monotonic=clock.monotonic),
        offline_forecast(clock),
    )

    page = asyncio.run(get(app, "/"))

    assert 'class="widget-value">—</span>' not in page.text
    assert "0%" in page.text
    assert "0,0 km/h" in page.text
    assert "1000,0 hPa" in page.text
    assert "0,0 mm" in page.text
    assert "cisza" in page.text
    assert "N · 0°" not in page.text


def test_forecast_api_contract_through_the_app_route() -> None:
    """The forecast endpoint exposes UTC hours, local days and the attribution."""
    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(
            fetch_json=FakeFetch(synop_payload()), clock=clock, monotonic=clock.monotonic
        ),
        ForecastService(
            fetch_json=FakeFetch(forecast_payload()), clock=clock, monotonic=clock.monotonic
        ),
    )

    response = asyncio.run(get(app, "/api/weather/forecast"))
    payload = response.json()

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert payload["status"] == "fresh"
    assert payload["location"] == {
        "name": "Bielsko-Biała",
        "latitude": 49.8224,
        "longitude": 19.0435,
        "timezone": "Europe/Warsaw",
    }
    assert payload["source"]["name"] == "Open-Meteo"
    assert payload["source"]["license"] == "CC BY 4.0"
    assert "model_initialization_time" not in payload
    assert len(payload["hourly"]) == 24
    assert len(payload["daily"]) == 5
    assert all(item["valid_at"].endswith("Z") for item in payload["hourly"])
    assert [item["date"] for item in payload["daily"]] == [
        "2026-12-08",
        "2026-12-09",
        "2026-12-10",
        "2026-12-11",
        "2026-12-12",
    ]
    assert payload["stale_after"] == "2026-12-08T19:05:00Z"


def test_static_assets_are_self_contained() -> None:
    """The browser must only load same-origin resources."""
    static_dir = Path(__file__).resolve().parent.parent / "app" / "static"
    css = (static_dir / "styles.css").read_text(encoding="utf-8")

    assert "@import" not in css
    assert "url(http" not in css
    assert "//fonts." not in css
    assert not re.search(r"https?://[^\s)\"']+\.(?:woff2?|ttf|otf|css|js)", css)

    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(
            fetch_json=FakeFetch(synop_payload()), clock=clock, monotonic=clock.monotonic
        ),
        offline_forecast(clock),
    )
    page = asyncio.run(get(app, "/"))

    assert "<script" not in page.text.lower()
    assert 'src="http' not in page.text
    assert "<image" not in page.text
