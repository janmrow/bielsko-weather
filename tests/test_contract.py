from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from app import weather
from app.forecast import ForecastService
from app.main import create_app
from app.storage import ObservationStore
from app.weather import (
    FRESHNESS_THRESHOLD,
    MAX_RESPONSE_BYTES,
    REFRESH_INTERVAL,
    SOURCE_URL,
    WeatherService,
)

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
    }


def offline_forecast(clock: FrozenClock) -> ForecastService:
    return ForecastService(
        fetch_json=FakeFetch(RuntimeError("forecast offline")),
        clock=clock,
        monotonic=clock.monotonic,
    )


async def warm(app: Any) -> None:
    for name in ("weather", "forecast"):
        service = getattr(app.state, name, None)
        refresh = getattr(service, "refresh", None)
        if refresh is not None:
            await refresh()


async def fetch_page(app: Any, path: str) -> httpx.Response:
    await warm(app)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(path)


def test_fetch_uses_fixed_endpoint_with_bounded_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: dict[str, Any] = {}

    async def fake_fetch(url: str, **kwargs: Any) -> dict[str, Any]:
        recorded["url"] = url
        recorded.update(kwargs)
        return {"id_stacji": "12600"}

    monkeypatch.setattr(weather, "fetch_json", fake_fetch)
    asyncio.run(weather.fetch_imgw_synop())

    assert recorded["url"] == SOURCE_URL
    assert "?" not in recorded["url"]
    assert recorded["max_bytes"] == MAX_RESPONSE_BYTES
    assert 0 < recorded["timeout_seconds"] <= 10
    assert recorded["total_timeout_seconds"] >= recorded["timeout_seconds"]


def test_oversized_response_leaves_the_service_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.http import UpstreamResponseTooLarge

    async def oversized(url: str, **kwargs: Any) -> dict[str, Any]:
        raise UpstreamResponseTooLarge("too large")

    monkeypatch.setattr(weather, "fetch_json", oversized)
    clock = FrozenClock(BASE_TIME)
    service = WeatherService(clock=clock, monotonic=clock.monotonic)

    snapshot = asyncio.run(service.get_current())

    assert snapshot.status == "unavailable"
    assert snapshot.temperature_c is None


def test_both_routes_read_one_cache_without_refreshing_under_concurrency() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload())
    app = create_app(
        WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic),
        offline_forecast(clock),
    )

    async def scenario() -> tuple[httpx.Response, httpx.Response]:
        await warm(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await asyncio.gather(client.get("/"), client.get("/api/weather/current"))

    page, api = asyncio.run(scenario())

    assert fetch.calls == 1
    assert "0,6°C" in page.text
    assert api.json()["temperature_c"] == 0.6
    assert api.json()["status"] == "fresh"


def test_read_handlers_never_trigger_upstream_refresh() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload())
    app = create_app(
        WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic),
        offline_forecast(clock),
    )

    async def scenario() -> tuple[httpx.Response, httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            first = await client.get("/api/weather/current")
            second = await client.get("/")
            return first, second

    first, second = asyncio.run(scenario())

    assert fetch.calls == 0
    assert first.json()["status"] == "unavailable"
    assert "Niedostępne" in second.text


@pytest.mark.parametrize(
    ("now", "date", "hour", "expected_iso", "expected_display"),
    [
        (
            datetime(2026, 12, 8, 17, 5, tzinfo=UTC),
            "2026-12-08",
            "16",
            "2026-12-08T17:00:00+01:00",
            "8 grudnia 2026, 17:00",
        ),
        (
            datetime(2026, 7, 1, 13, 0, tzinfo=UTC),
            "2026-07-01",
            "12",
            "2026-07-01T14:00:00+02:00",
            "1 lipca 2026, 14:00",
        ),
    ],
)
def test_page_renders_warsaw_time_with_dst_offset(
    now: datetime,
    date: str,
    hour: str,
    expected_iso: str,
    expected_display: str,
) -> None:
    clock = FrozenClock(now)
    fetch = FakeFetch(synop_payload(date=date, hour=hour))
    app = create_app(
        WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic),
        offline_forecast(clock),
    )

    page = asyncio.run(fetch_page(app, "/"))

    assert f'<time datetime="{expected_iso}">' in page.text
    assert expected_display in page.text


def test_api_timestamps_are_timezone_aware(tmp_path) -> None:
    winter = FrozenClock(datetime(2026, 12, 8, 17, 5, tzinfo=UTC))
    payload = asyncio.run(
        WeatherService(
            store=ObservationStore(tmp_path / "winter.sqlite3"),
            fetch_json=FakeFetch(synop_payload(hour="16")),
            clock=winter,
            monotonic=winter.monotonic,
        ).get_current()
    )
    winter_api = weather.snapshot_to_api(payload)
    summer = FrozenClock(datetime(2026, 7, 1, 13, 0, tzinfo=UTC))
    payload = asyncio.run(
        WeatherService(
            store=ObservationStore(tmp_path / "summer.sqlite3"),
            fetch_json=FakeFetch(synop_payload(date="2026-07-01", hour="12")),
            clock=summer,
            monotonic=summer.monotonic,
        ).get_current()
    )
    summer_api = weather.snapshot_to_api(payload)

    winter_observed = datetime.fromisoformat(winter_api["observed_at"])
    summer_observed = datetime.fromisoformat(summer_api["observed_at"])
    winter_fetched = datetime.fromisoformat(winter_api["fetched_at"])

    assert winter_observed.tzinfo is not None
    assert winter_observed.utcoffset() == timedelta(hours=1)
    assert summer_observed.tzinfo is not None
    assert summer_observed.utcoffset() == timedelta(hours=2)
    assert winter_fetched.tzinfo is not None
    assert winter_fetched.utcoffset() == timedelta(0)
    assert winter_api["fetched_at"].endswith("Z")


def test_failure_then_older_success_keeps_the_newer_observation() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(
        synop_payload(temperature="0.6", hour="16"),
        RuntimeError("network down"),
        synop_payload(temperature="-5.0", hour="15"),
    )
    service = WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

    first = asyncio.run(service.get_current())
    clock.advance(REFRESH_INTERVAL)
    after_failure = asyncio.run(service.get_current())
    clock.advance(REFRESH_INTERVAL)
    after_older = asyncio.run(service.get_current())

    assert first.status == "fresh"
    assert after_failure.status == "stale"
    assert after_older.status == "stale"
    assert after_older.temperature_c == 0.6
    assert after_older.observed_at == datetime(2026, 12, 8, 16, tzinfo=UTC)
    assert after_older.observed_at >= datetime(2026, 12, 8, 15, tzinfo=UTC)
    assert after_older.temperature_c != -5.0
    assert fetch.calls == 3


def test_refresh_after_failure_waits_the_full_interval() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(RuntimeError("network down"), synop_payload())
    service = WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

    assert asyncio.run(service.get_current()).status == "unavailable"

    clock.advance(REFRESH_INTERVAL - timedelta(seconds=1))
    assert asyncio.run(service.get_current()).status == "unavailable"
    assert fetch.calls == 1

    clock.advance(timedelta(seconds=1))
    assert asyncio.run(service.get_current()).status == "fresh"
    assert fetch.calls == 2


def test_stale_when_observation_ages_past_the_threshold() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload(hour="16"), synop_payload(hour="16"))
    service = WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

    assert asyncio.run(service.get_current()).status == "fresh"

    clock.advance(FRESHNESS_THRESHOLD + timedelta(minutes=1))
    snapshot = asyncio.run(service.get_current())

    assert snapshot.status == "stale"
    assert snapshot.temperature_c == 0.6
    assert snapshot.observed_at == datetime(2026, 12, 8, 16, tzinfo=UTC)


def test_equal_timestamp_refresh_is_accepted() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(
        synop_payload(temperature="0.6", hour="16"), synop_payload(temperature="1.2", hour="16")
    )
    service = WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

    first = asyncio.run(service.get_current())
    clock.advance(REFRESH_INTERVAL)
    second = asyncio.run(service.get_current())

    assert second.observed_at == first.observed_at
    assert second.temperature_c == 1.2
    assert fetch.calls == 2


def test_page_has_no_client_side_javascript_or_external_assets() -> None:
    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(
            fetch_json=FakeFetch(synop_payload()), clock=clock, monotonic=clock.monotonic
        ),
        offline_forecast(clock),
    )

    page = asyncio.run(fetch_page(app, "/"))

    assert "<script" not in page.text.lower()
    assert 'src="http' not in page.text
    # Only same-origin static assets and the IMGW attribution link may be absolute.
    external = [
        href
        for href in re.findall(r'href="(https?://[^"]+)"', page.text)
        if not href.startswith("http://testserver/")
        and not href.startswith("https://powietrze.gios.gov.pl/")
        and href
        not in {
            "https://danepubliczne.imgw.pl/",
            "https://open-meteo.com/",
            "https://open-meteo.com/en/license",
        }
    ]
    assert external == []
    assert "/static/styles.css" in page.text
    assert "/static/favicon.svg" in page.text


def test_routes_serve_expected_content_types() -> None:
    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(
            fetch_json=FakeFetch(synop_payload()), clock=clock, monotonic=clock.monotonic
        ),
        offline_forecast(clock),
    )

    page = asyncio.run(fetch_page(app, "/"))
    api = asyncio.run(fetch_page(app, "/api/weather/current"))

    assert page.headers["content-type"].startswith("text/html")
    assert api.headers["content-type"].startswith("application/json")
    assert 'lang="pl"' in page.text


def test_service_can_be_reused_from_another_event_loop() -> None:
    clock = FrozenClock(BASE_TIME)

    async def fetch() -> dict[str, Any]:
        await asyncio.sleep(0)
        return synop_payload()

    service = WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

    async def contend() -> None:
        await asyncio.gather(service.get_current(), service.get_current())

    asyncio.run(contend())
    clock.advance(REFRESH_INTERVAL)
    asyncio.run(contend())
