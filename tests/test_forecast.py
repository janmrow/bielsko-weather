from __future__ import annotations

import asyncio
import copy
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import forecast
from app.forecast import (
    FORECAST_FRESHNESS_THRESHOLD,
    FORECAST_REFRESH_INTERVAL,
    DailyForecast,
    ForecastService,
    ForecastSnapshot,
    HourlyForecast,
    condition_for,
    forecast_to_api,
)
from app.presentation import build_forecast_view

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


def epoch(value: datetime) -> int:
    return int(value.timestamp())


def forecast_payload(
    *,
    hourly_count: int = 25,
    daily_count: int = 5,
    temperature: float = 0.5,
    precipitation: list[Any] | None = None,
    weather_codes: list[Any] | None = None,
    daily_temperature_max: list[Any] | None = None,
    daily_temperature_min: list[Any] | None = None,
    units: dict[str, str] | None = None,
    hourly_start: datetime = datetime(2026, 12, 8, 17, tzinfo=UTC),
    daily_start: datetime = datetime(2026, 12, 7, 23, tzinfo=UTC),
) -> dict[str, Any]:
    hourly_times = [hourly_start + timedelta(hours=index) for index in range(hourly_count)]
    warsaw = ZoneInfo("Europe/Warsaw")
    first_local_date = daily_start.astimezone(warsaw).date()
    daily_times = [
        datetime.combine(first_local_date + timedelta(days=index), time.min, tzinfo=warsaw)
        for index in range(daily_count)
    ]

    hourly_units = {
        "time": "unixtime",
        "temperature_2m": "°C",
        "precipitation_probability": "%",
        "weather_code": "wmo code",
    }
    daily_units = {
        "time": "unixtime",
        "temperature_2m_max": "°C",
        "temperature_2m_min": "°C",
        "weather_code": "wmo code",
        "precipitation_probability_max": "%",
        "sunrise": "unixtime",
        "sunset": "unixtime",
    }
    if units:
        hourly_units.update(units)

    return {
        "latitude": 49.8,
        "longitude": 19.0,
        "timezone": "Europe/Warsaw",
        "timezone_abbreviation": "CET",
        "utc_offset_seconds": 3600,
        "hourly_units": hourly_units,
        "hourly": {
            "time": [epoch(value) for value in hourly_times],
            "temperature_2m": [temperature + index * 0.1 for index in range(hourly_count)],
            "precipitation_probability": precipitation
            if precipitation is not None
            else [10.0] * hourly_count,
            "weather_code": weather_codes if weather_codes is not None else [3] * hourly_count,
        },
        "daily_units": daily_units,
        "daily": {
            "time": [epoch(value) for value in daily_times],
            "temperature_2m_max": daily_temperature_max
            if daily_temperature_max is not None
            else [3.0] * daily_count,
            "temperature_2m_min": daily_temperature_min
            if daily_temperature_min is not None
            else [-2.0] * daily_count,
            "weather_code": [61] * daily_count,
            "precipitation_probability_max": [80.0] * daily_count,
            "sunrise": [epoch(datetime(2026, 12, 8, 6, 30, tzinfo=UTC))] * daily_count,
            "sunset": [epoch(datetime(2026, 12, 8, 14, 45, tzinfo=UTC))] * daily_count,
        },
    }


def test_valid_forecast_is_normalized_and_expired_hours_are_filtered() -> None:
    clock = FrozenClock(BASE_TIME)
    service = ForecastService(
        fetch_json=FakeFetch(forecast_payload()), clock=clock, monotonic=clock.monotonic
    )

    snapshot = asyncio.run(service.get_forecast())

    assert snapshot.status == "fresh"
    assert snapshot.retrieved_at == BASE_TIME
    assert snapshot.stale_after == BASE_TIME + FORECAST_FRESHNESS_THRESHOLD
    assert len(snapshot.hourly) == 24
    assert snapshot.hourly[0].valid_at == datetime(2026, 12, 8, 18, tzinfo=UTC)
    assert snapshot.hourly[-1].valid_at == datetime(2026, 12, 9, 17, tzinfo=UTC)
    assert snapshot.hourly[0].condition.label == "Zachmurzone"
    assert [item.date.isoformat() for item in snapshot.daily] == [
        "2026-12-08",
        "2026-12-09",
        "2026-12-10",
        "2026-12-11",
        "2026-12-12",
    ]
    assert snapshot.daily[0].daylight_duration_minutes == 495


def test_unavailable_forecast_is_honest() -> None:
    clock = FrozenClock(BASE_TIME)
    service = ForecastService(
        fetch_json=FakeFetch(RuntimeError("network down")), clock=clock, monotonic=clock.monotonic
    )

    snapshot = asyncio.run(service.get_forecast())

    assert snapshot.status == "unavailable"
    assert snapshot.hourly == ()
    assert snapshot.daily == ()
    assert snapshot.retrieved_at is None
    assert snapshot.stale_after is None


def test_forecast_refresh_is_throttled_and_shared() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(forecast_payload(temperature=1.0), forecast_payload(temperature=2.0))
    service = ForecastService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

    first = asyncio.run(service.get_forecast())
    clock.advance(FORECAST_REFRESH_INTERVAL - timedelta(seconds=1))
    second = asyncio.run(service.get_forecast())
    clock.advance(timedelta(seconds=1))
    third = asyncio.run(service.get_forecast())

    assert fetch.calls == 2
    assert second.retrieved_at == first.retrieved_at
    assert third.retrieved_at == clock.now
    assert third.hourly[0].temperature_c == 2.1


def test_failed_refresh_retains_last_forecast_and_marks_it_stale() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(forecast_payload(), RuntimeError("network down"))
    service = ForecastService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

    first = asyncio.run(service.get_forecast())
    clock.advance(FORECAST_REFRESH_INTERVAL + timedelta(hours=1))
    stale = asyncio.run(service.get_forecast())

    assert first.status == "fresh"
    assert stale.status == "stale"
    assert stale.retrieved_at == first.retrieved_at
    assert stale.hourly[-1] == first.hourly[-1]
    assert len(stale.hourly) < len(first.hourly)


def test_forecast_becomes_stale_after_two_hours_without_a_refresh() -> None:
    clock = FrozenClock(BASE_TIME)
    service = ForecastService(
        fetch_json=FakeFetch(forecast_payload()), clock=clock, monotonic=clock.monotonic
    )

    first = asyncio.run(service.get_forecast())
    clock.advance(FORECAST_FRESHNESS_THRESHOLD + timedelta(minutes=1))

    # The refresh is due and fails only because the fake has no more results.
    snapshot = asyncio.run(service.get_forecast())

    assert first.status == "fresh"
    assert snapshot.status == "stale"


def test_concurrent_forecast_requests_share_one_refresh() -> None:
    async def scenario() -> tuple[int, list[Any]]:
        clock = FrozenClock(BASE_TIME)
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def fetch() -> dict[str, Any]:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return forecast_payload()

        service = ForecastService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)
        tasks = [asyncio.create_task(service.get_forecast()) for _ in range(8)]
        await started.wait()
        release.set()
        snapshots = await asyncio.gather(*tasks)
        return calls, snapshots

    calls, snapshots = asyncio.run(scenario())

    assert calls == 1
    assert all(snapshot.status == "fresh" for snapshot in snapshots)


def test_mismatched_arrays_are_rejected_and_old_cache_is_retained() -> None:
    clock = FrozenClock(BASE_TIME)
    broken = forecast_payload()
    broken["hourly"]["temperature_2m"].pop()
    fetch = FakeFetch(forecast_payload(temperature=1.0), broken)
    service = ForecastService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

    first = asyncio.run(service.get_forecast())
    clock.advance(FORECAST_REFRESH_INTERVAL)
    second = asyncio.run(service.get_forecast())

    assert first.status == "fresh"
    assert second.status == "stale"
    assert second.hourly[0].temperature_c == first.hourly[0].temperature_c
    assert fetch.calls == 2


def test_unit_mismatch_is_rejected() -> None:
    clock = FrozenClock(BASE_TIME)
    payload = forecast_payload(units={"temperature_2m": "°F"})
    service = ForecastService(fetch_json=FakeFetch(payload), clock=clock, monotonic=clock.monotonic)

    snapshot = asyncio.run(service.get_forecast())

    assert snapshot.status == "unavailable"


def test_unknown_weather_codes_degrade_gracefully() -> None:
    clock = FrozenClock(BASE_TIME)
    service = ForecastService(
        fetch_json=FakeFetch(forecast_payload(weather_codes=[42] * 25)),
        clock=clock,
    )

    snapshot = asyncio.run(service.get_forecast())

    assert snapshot.status == "fresh"
    assert snapshot.hourly[0].condition.label == "Nieznane warunki"
    assert snapshot.hourly[0].condition.icon == "unknown"


def test_null_measurements_stay_null() -> None:
    clock = FrozenClock(BASE_TIME)
    precipitation = [10.0, None] + [10.0] * 23
    service = ForecastService(
        fetch_json=FakeFetch(forecast_payload(precipitation=precipitation)),
        clock=clock,
    )

    snapshot = asyncio.run(service.get_forecast())
    payload = forecast_to_api(snapshot)

    assert snapshot.hourly[0].precipitation_probability_pct is None
    assert payload["hourly"][0]["precipitation_probability_pct"] is None


def test_partial_daily_forecast_is_not_silently_extended() -> None:
    clock = FrozenClock(BASE_TIME)
    service = ForecastService(
        fetch_json=FakeFetch(forecast_payload(daily_count=3)),
        clock=clock,
    )

    snapshot = asyncio.run(service.get_forecast())

    assert len(snapshot.daily) == 3


def test_invalid_daily_temperature_pair_becomes_null() -> None:
    clock = FrozenClock(BASE_TIME)
    service = ForecastService(
        fetch_json=FakeFetch(
            forecast_payload(
                daily_temperature_max=[1.0] * 5,
                daily_temperature_min=[2.0] * 5,
            )
        ),
        clock=clock,
    )

    snapshot = asyncio.run(service.get_forecast())

    assert snapshot.daily[0].temperature_min_c is None
    assert snapshot.daily[0].temperature_max_c is None


def test_api_exposes_attribution_units_and_no_model_initialization_claim() -> None:
    clock = FrozenClock(BASE_TIME)
    service = ForecastService(
        fetch_json=FakeFetch(forecast_payload()), clock=clock, monotonic=clock.monotonic
    )
    snapshot = asyncio.run(service.get_forecast())

    payload = forecast_to_api(snapshot)

    assert payload["location"]["name"] == "Bielsko-Biała"
    assert payload["source"] == {
        "name": "Open-Meteo",
        "url": "https://open-meteo.com/",
        "license": "CC BY 4.0",
        "license_url": "https://open-meteo.com/en/license",
    }
    assert payload["status"] == "fresh"
    assert payload["units"]["temperature_c"] == "°C"
    assert payload["hourly"][0]["valid_at"].endswith("Z")
    assert payload["daily"][0]["date"] == "2026-12-08"
    assert "model_initialization_time" not in payload


def test_request_shape_is_fixed_and_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: dict[str, Any] = {}

    async def fake_fetch(url: str, **kwargs: Any) -> dict[str, Any]:
        recorded["url"] = url
        recorded["params"] = kwargs["params"]
        recorded["max_bytes"] = kwargs["max_bytes"]
        return {"timezone": "Europe/Warsaw"}

    monkeypatch.setattr(forecast, "fetch_json", fake_fetch)
    asyncio.run(forecast.fetch_open_meteo())

    assert recorded["url"] == forecast.API_URL
    assert recorded["params"]["latitude"] == "49.8224"
    assert recorded["params"]["longitude"] == "19.0435"
    assert recorded["params"]["timezone"] == "Europe/Warsaw"
    assert recorded["params"]["timeformat"] == "unixtime"
    assert recorded["params"]["forecast_days"] == "6"
    assert recorded["params"]["forecast_hours"] == "28"
    assert recorded["params"]["hourly"] == ("temperature_2m,precipitation_probability,weather_code")
    assert "wind_speed_unit" not in recorded["params"]
    assert recorded["max_bytes"] == forecast.MAX_RESPONSE_BYTES


def test_http_429_retry_after_defers_the_next_forecast_attempt() -> None:
    from app.http import UpstreamError

    clock = FrozenClock(BASE_TIME)
    error = UpstreamError("rate limited", status_code=429, retry_after_seconds=3600)
    fetch = FakeFetch(error, forecast_payload())
    service = ForecastService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

    first = asyncio.run(service.get_forecast())
    clock.advance(FORECAST_REFRESH_INTERVAL)
    second = asyncio.run(service.get_forecast())
    assert fetch.calls == 1
    clock.advance(FORECAST_REFRESH_INTERVAL)
    third = asyncio.run(service.get_forecast())

    assert first.status == "unavailable"
    assert second.status == "unavailable"
    assert third.status == "fresh"
    assert fetch.calls == 2


def test_http_429_without_retry_after_keeps_the_normal_interval() -> None:
    from app.http import UpstreamError

    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(
        UpstreamError("rate limited", status_code=429),
        forecast_payload(),
    )
    service = ForecastService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

    first = asyncio.run(service.get_forecast())
    clock.advance(FORECAST_REFRESH_INTERVAL - timedelta(seconds=1))
    second = asyncio.run(service.get_forecast())
    clock.advance(timedelta(seconds=1))
    third = asyncio.run(service.get_forecast())

    assert first.status == "unavailable"
    assert second.status == "unavailable"
    assert fetch.calls == 2
    assert third.status == "fresh"


def test_forecast_payload_is_not_mutated_by_normalization() -> None:
    clock = FrozenClock(BASE_TIME)
    payload = forecast_payload()
    original = copy.deepcopy(payload)
    service = ForecastService(fetch_json=FakeFetch(payload), clock=clock, monotonic=clock.monotonic)

    asyncio.run(service.get_forecast())

    assert payload == original


def request_many(app, *paths: str) -> list[httpx.Response]:
    async def scenario() -> list[httpx.Response]:
        for name in ("weather", "forecast"):
            service = getattr(app.state, name, None)
            refresh = getattr(service, "refresh", None)
            if refresh is not None:
                await refresh()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return [await client.get(path) for path in paths]

    return asyncio.run(scenario())


def test_forecast_remains_available_when_imgw_fails(tmp_path) -> None:
    from app.main import create_app
    from app.storage import ObservationStore
    from app.weather import WeatherService

    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(
            store=ObservationStore(tmp_path / "weather.sqlite3"),
            fetch_json=FakeFetch(RuntimeError("IMGW down")),
            clock=clock,
        ),
        ForecastService(
            fetch_json=FakeFetch(forecast_payload()), clock=clock, monotonic=clock.monotonic
        ),
    )

    forecast_response, current_response = request_many(
        app, "/api/weather/forecast", "/api/weather/current"
    )

    assert forecast_response.status_code == 200
    assert forecast_response.headers["cache-control"] == "no-store"
    assert forecast_response.json()["status"] == "fresh"
    assert current_response.json()["status"] == "unavailable"


def test_observations_remain_available_when_forecast_fails(tmp_path) -> None:
    from app.main import create_app
    from app.storage import ObservationStore
    from app.weather import WeatherService

    clock = FrozenClock(BASE_TIME)
    app = create_app(
        WeatherService(
            store=ObservationStore(tmp_path / "weather.sqlite3"),
            fetch_json=FakeFetch(
                {
                    "id_stacji": "12600",
                    "data_pomiaru": "2026-12-08",
                    "godzina_pomiaru": "16",
                    "temperatura": "0.6",
                }
            ),
            clock=clock,
        ),
        ForecastService(
            fetch_json=FakeFetch(RuntimeError("Open-Meteo down")),
            clock=clock,
            monotonic=clock.monotonic,
        ),
    )

    current_response, forecast_response = request_many(
        app, "/api/weather/current", "/api/weather/forecast"
    )

    assert current_response.json()["status"] == "fresh"
    assert current_response.json()["temperature_c"] == 0.6
    assert forecast_response.status_code == 200
    assert forecast_response.json()["status"] == "unavailable"
    assert forecast_response.json()["hourly"] == []
    assert forecast_response.json()["daily"] == []


def test_spring_forward_hours_are_keyed_by_utc_instants() -> None:
    clock = FrozenClock(datetime(2026, 3, 29, 0, 30, tzinfo=UTC))
    payload = forecast_payload(
        hourly_start=datetime(2026, 3, 29, 0, tzinfo=UTC),
        daily_start=datetime(2026, 3, 28, 23, tzinfo=UTC),
    )
    service = ForecastService(fetch_json=FakeFetch(payload), clock=clock, monotonic=clock.monotonic)

    snapshot = asyncio.run(service.get_forecast())

    assert snapshot.status == "fresh"
    assert snapshot.hourly[0].valid_at == datetime(2026, 3, 29, 1, tzinfo=UTC)
    assert [item.valid_at for item in snapshot.hourly] == sorted(
        item.valid_at for item in snapshot.hourly
    )
    assert [item.date.isoformat() for item in snapshot.daily] == [
        "2026-03-29",
        "2026-03-30",
        "2026-03-31",
        "2026-04-01",
        "2026-04-02",
    ]


def test_autumn_fold_hours_are_not_deduplicated_by_local_clock_label() -> None:
    from app.formatting import format_local_iso, format_time_local

    clock = FrozenClock(datetime(2026, 10, 24, 23, 30, tzinfo=UTC))
    payload = forecast_payload(
        hourly_start=datetime(2026, 10, 24, 23, tzinfo=UTC),
        daily_start=datetime(2026, 10, 24, 22, tzinfo=UTC),
    )
    service = ForecastService(fetch_json=FakeFetch(payload), clock=clock, monotonic=clock.monotonic)

    snapshot = asyncio.run(service.get_forecast())
    first, second = snapshot.hourly[0], snapshot.hourly[1]

    assert first.valid_at != second.valid_at
    assert format_time_local(first.valid_at) == "02:00"
    assert format_time_local(second.valid_at) == "02:00"
    assert format_local_iso(first.valid_at).endswith("+02:00")
    assert format_local_iso(second.valid_at).endswith("+01:00")


def test_daily_forecast_uses_local_today_not_utc_today() -> None:
    clock = FrozenClock(datetime(2026, 12, 8, 23, 30, tzinfo=UTC))
    service = ForecastService(
        fetch_json=FakeFetch(forecast_payload()), clock=clock, monotonic=clock.monotonic
    )

    snapshot = asyncio.run(service.get_forecast())

    assert [item.date.isoformat() for item in snapshot.daily] == [
        "2026-12-09",
        "2026-12-10",
        "2026-12-11",
        "2026-12-12",
    ]


def test_malformed_json_shape_is_rejected() -> None:
    clock = FrozenClock(BASE_TIME)
    service = ForecastService(
        fetch_json=FakeFetch(["not", "an", "object"]), clock=clock, monotonic=clock.monotonic
    )

    snapshot = asyncio.run(service.get_forecast())

    assert snapshot.status == "unavailable"


def test_out_of_range_weather_code_degrades_to_missing() -> None:
    clock = FrozenClock(BASE_TIME)
    service = ForecastService(
        fetch_json=FakeFetch(forecast_payload(weather_codes=[150] * 25)),
        clock=clock,
    )

    snapshot = asyncio.run(service.get_forecast())

    assert snapshot.status == "fresh"
    assert snapshot.hourly[0].weather_code is None
    assert snapshot.hourly[0].condition.label == "Brak danych"


def test_invalid_sunrise_sunset_pair_has_no_derived_daylight() -> None:
    clock = FrozenClock(BASE_TIME)
    payload = forecast_payload()
    payload["daily"]["sunrise"] = [epoch(datetime(2026, 12, 8, 15, 0, tzinfo=UTC))] * 5
    payload["daily"]["sunset"] = [epoch(datetime(2026, 12, 8, 14, 0, tzinfo=UTC))] * 5
    service = ForecastService(fetch_json=FakeFetch(payload), clock=clock, monotonic=clock.monotonic)

    snapshot = asyncio.run(service.get_forecast())

    assert snapshot.daily[0].sunrise is not None
    assert snapshot.daily[0].sunset is not None
    assert snapshot.daily[0].daylight_duration_minutes is None


def test_fully_expired_forecast_is_unavailable_but_keeps_retrieval_time() -> None:
    clock = FrozenClock(BASE_TIME)
    service = ForecastService(
        fetch_json=FakeFetch(forecast_payload()), clock=clock, monotonic=clock.monotonic
    )
    asyncio.run(service.refresh())
    clock.advance(timedelta(days=10))

    snapshot = asyncio.run(service.snapshot())

    assert snapshot.status == "unavailable"
    assert snapshot.hourly == ()
    assert snapshot.daily == ()
    assert snapshot.retrieved_at == BASE_TIME
    assert snapshot.stale_after == BASE_TIME + FORECAST_FRESHNESS_THRESHOLD


def test_partial_forecast_keeps_the_usable_half_and_reports_coverage() -> None:
    clock = FrozenClock(BASE_TIME + timedelta(hours=12))
    payload = forecast_payload(
        hourly_count=3,
        hourly_start=datetime(2026, 12, 9, 9, tzinfo=UTC),
        daily_count=1,
        daily_start=datetime(2026, 12, 7, 23, tzinfo=UTC),
    )
    service = ForecastService(fetch_json=FakeFetch(payload), clock=clock, monotonic=clock.monotonic)

    snapshot = asyncio.run(service.get_forecast())
    api = forecast_to_api(snapshot)

    assert snapshot.status == "fresh"
    assert snapshot.hourly
    assert snapshot.daily == ()
    assert api["coverage"]["has_hourly"] is True
    assert api["coverage"]["has_daily"] is False
    assert api["coverage"]["partial"] is True


def test_daily_timestamp_must_still_be_local_midnight() -> None:
    clock = FrozenClock(BASE_TIME)
    payload = forecast_payload()
    payload["daily"]["time"][0] = int(datetime(2026, 12, 8, 22, tzinfo=UTC).timestamp())
    service = ForecastService(fetch_json=FakeFetch(payload), clock=clock, monotonic=clock.monotonic)

    snapshot = asyncio.run(service.get_forecast())

    assert snapshot.status == "unavailable"


def test_sunrise_and_sunset_must_belong_to_the_represented_local_day() -> None:
    clock = FrozenClock(BASE_TIME)
    payload = forecast_payload()
    for index in range(1, 5):
        wrong_date = date(2026, 12, 8) + timedelta(days=index + 1)
        payload["daily"]["sunrise"][index] = int(
            datetime.combine(wrong_date, time(6, 30), tzinfo=UTC).timestamp()
        )
        payload["daily"]["sunset"][index] = int(
            datetime.combine(wrong_date, time(14, 45), tzinfo=UTC).timestamp()
        )
    service = ForecastService(fetch_json=FakeFetch(payload), clock=clock, monotonic=clock.monotonic)

    snapshot = asyncio.run(service.get_forecast())

    assert snapshot.daily[0].sunrise is not None
    assert snapshot.daily[0].daylight_duration_minutes == 495
    assert snapshot.daily[1].sunrise is None
    assert snapshot.daily[1].sunset is None
    assert snapshot.daily[1].daylight_duration_minutes is None


def test_six_day_request_keeps_five_local_days_through_midnight() -> None:
    clock = FrozenClock(datetime(2026, 12, 8, 23, 30, tzinfo=UTC))
    payload = forecast_payload(daily_count=6, daily_start=datetime(2026, 12, 7, 23, tzinfo=UTC))
    service = ForecastService(fetch_json=FakeFetch(payload), clock=clock, monotonic=clock.monotonic)
    asyncio.run(service.refresh())
    clock.advance(timedelta(hours=1))

    snapshot = asyncio.run(service.snapshot())

    assert [item.date.isoformat() for item in snapshot.daily] == [
        "2026-12-09",
        "2026-12-10",
        "2026-12-11",
        "2026-12-12",
        "2026-12-13",
    ]


def test_hourly_request_horizon_covers_the_cache_lifetime() -> None:
    clock = FrozenClock(BASE_TIME)
    payload = forecast_payload(hourly_count=28)
    service = ForecastService(fetch_json=FakeFetch(payload), clock=clock, monotonic=clock.monotonic)
    asyncio.run(service.refresh())
    clock.advance(FORECAST_FRESHNESS_THRESHOLD)

    snapshot = asyncio.run(service.snapshot())

    assert len(snapshot.hourly) == 24
    assert snapshot.hourly[0].valid_at > clock.now


def forecast_snapshot(payload: dict[str, Any], now: datetime = BASE_TIME) -> ForecastSnapshot:
    clock = FrozenClock(now)
    service = ForecastService(fetch_json=FakeFetch(payload), clock=clock, monotonic=clock.monotonic)
    return asyncio.run(service.get_forecast())


def test_coverage_is_complete_only_for_the_full_promised_horizon() -> None:
    snapshot = forecast_snapshot(forecast_payload())
    api = forecast_to_api(snapshot)

    assert api["coverage"] == {
        "hourly_count": 24,
        "daily_count": 5,
        "expected_hourly_count": 24,
        "expected_daily_count": 5,
        "missing_hourly_count": 0,
        "missing_daily_count": 0,
        "has_hourly": True,
        "has_daily": True,
        "complete": True,
        "partial": False,
    }


def test_one_hour_and_five_days_is_partial_not_complete() -> None:
    payload = forecast_payload(
        hourly_count=1,
        hourly_start=datetime(2026, 12, 8, 18, tzinfo=UTC),
        daily_count=5,
    )
    snapshot = forecast_snapshot(payload)
    api = forecast_to_api(snapshot)
    view = build_forecast_view(snapshot, BASE_TIME)

    assert len(snapshot.hourly) == 1
    assert len(snapshot.daily) == 5
    assert api["coverage"]["hourly_count"] == 1
    assert api["coverage"]["daily_count"] == 5
    assert api["coverage"]["missing_hourly_count"] == 23
    assert api["coverage"]["missing_daily_count"] == 0
    assert api["coverage"]["partial"] is True
    assert api["coverage"]["complete"] is False
    assert view["is_partial"] is True
    assert "1 z 24 godzin" in view["coverage_label"]
    assert "5 z 5 dni" in view["coverage_label"]


def test_twenty_four_hours_and_one_day_is_partial() -> None:
    payload = forecast_payload(
        hourly_count=24,
        hourly_start=datetime(2026, 12, 8, 18, tzinfo=UTC),
        daily_count=1,
    )
    snapshot = forecast_snapshot(payload)
    api = forecast_to_api(snapshot)

    assert len(snapshot.hourly) == 24
    assert len(snapshot.daily) == 1
    assert api["coverage"]["missing_hourly_count"] == 0
    assert api["coverage"]["missing_daily_count"] == 4
    assert api["coverage"]["partial"] is True


def test_a_missing_internal_hour_is_detected_without_using_later_hours_as_a_substitute() -> None:
    payload = forecast_payload(
        hourly_count=25,
        hourly_start=datetime(2026, 12, 8, 18, tzinfo=UTC),
    )
    for key in ("time", "temperature_2m", "precipitation_probability", "weather_code"):
        payload["hourly"][key].pop(5)

    snapshot = forecast_snapshot(payload)
    api = forecast_to_api(snapshot)

    assert len(snapshot.hourly) == 23
    assert api["coverage"]["hourly_count"] == 23
    assert api["coverage"]["missing_hourly_count"] == 1
    assert api["coverage"]["partial"] is True
    # The only replacement candidate is outside the promised horizon and must
    # not make the missing 23:00 slot appear complete.
    assert snapshot.hourly[-1].valid_at == datetime(2026, 12, 9, 17, tzinfo=UTC)
    assert all(item.valid_at != datetime(2026, 12, 8, 23, tzinfo=UTC) for item in snapshot.hourly)


def test_a_missing_internal_local_day_is_detected_without_substitution() -> None:
    payload = forecast_payload(
        daily_count=6,
        daily_start=datetime(2026, 12, 7, 23, tzinfo=UTC),
    )
    for key in (
        "time",
        "temperature_2m_max",
        "temperature_2m_min",
        "weather_code",
        "precipitation_probability_max",
        "sunrise",
        "sunset",
    ):
        payload["daily"][key].pop(2)

    snapshot = forecast_snapshot(payload)
    api = forecast_to_api(snapshot)

    assert [item.date.isoformat() for item in snapshot.daily] == [
        "2026-12-08",
        "2026-12-09",
        "2026-12-11",
        "2026-12-12",
    ]
    assert api["coverage"]["daily_count"] == 4
    assert api["coverage"]["missing_daily_count"] == 1
    assert api["coverage"]["partial"] is True
    assert all(item.date.isoformat() != "2026-12-13" for item in snapshot.daily)


def test_hourly_only_and_daily_only_are_both_partial() -> None:
    hourly_only = forecast_snapshot(
        forecast_payload(
            hourly_count=24,
            hourly_start=datetime(2026, 12, 8, 18, tzinfo=UTC),
            daily_count=1,
            daily_start=datetime(2026, 12, 12, 23, tzinfo=UTC),
        )
    )
    daily_only = forecast_snapshot(
        forecast_payload(
            hourly_count=1,
            hourly_start=datetime(2026, 12, 8, 0, tzinfo=UTC),
            daily_count=5,
        )
    )

    hourly_api = forecast_to_api(hourly_only)
    daily_api = forecast_to_api(daily_only)

    assert hourly_only.hourly and not hourly_only.daily
    assert hourly_api["coverage"]["has_hourly"] is True
    assert hourly_api["coverage"]["has_daily"] is False
    assert hourly_api["coverage"]["partial"] is True

    assert daily_only.daily and not daily_only.hourly
    assert daily_api["coverage"]["has_hourly"] is False
    assert daily_api["coverage"]["has_daily"] is True
    assert daily_api["coverage"]["partial"] is True


def test_an_entirely_expired_forecast_is_unavailable_not_partial() -> None:
    clock = FrozenClock(BASE_TIME)
    service = ForecastService(
        fetch_json=FakeFetch(forecast_payload()), clock=clock, monotonic=clock.monotonic
    )
    asyncio.run(service.refresh())
    clock.advance(timedelta(days=10))
    snapshot = asyncio.run(service.snapshot())
    api = forecast_to_api(snapshot)

    assert snapshot.status == "unavailable"
    assert api["coverage"]["has_hourly"] is False
    assert api["coverage"]["has_daily"] is False
    assert api["coverage"]["partial"] is False
    assert api["coverage"]["complete"] is False


def test_stale_and_partial_are_reported_as_separate_facts() -> None:
    snapshot = ForecastSnapshot(
        status="stale",
        hourly=tuple(
            HourlyForecast(
                valid_at=BASE_TIME.replace(minute=0, second=0, microsecond=0)
                + timedelta(hours=index + 1),
                temperature_c=1.0,
                precipitation_probability_pct=10.0,
                weather_code=3,
                condition=condition_for(3),
            )
            for index in range(1)
        ),
        daily=tuple(
            DailyForecast(
                date=date(2026, 12, 8) + timedelta(days=index),
                temperature_min_c=-2.0,
                temperature_max_c=3.0,
                weather_code=3,
                condition=condition_for(3),
                precipitation_probability_max_pct=80.0,
                sunrise=None,
                sunset=None,
                daylight_duration_minutes=None,
            )
            for index in range(5)
        ),
        retrieved_at=BASE_TIME - timedelta(hours=3),
        stale_after=BASE_TIME - timedelta(hours=1),
        captured_at=BASE_TIME,
    )

    api = forecast_to_api(snapshot)
    view = build_forecast_view(snapshot, BASE_TIME)

    assert api["status"] == "stale"
    assert api["coverage"]["partial"] is True
    assert view["is_stale"] is True
    assert view["is_partial"] is True


def test_the_dashboard_and_the_api_report_the_same_forecast_coverage() -> None:
    """The panel and the API must describe one forecast horizon identically.

    The API has no separate request clock, so the coverage is derived from the
    instant the snapshot was captured. The dashboard therefore has to use the
    same instant even when the caller passes a later one.
    """
    snapshot = forecast_snapshot(
        forecast_payload(
            hourly_count=20,
            hourly_start=datetime(2026, 12, 8, 18, tzinfo=UTC),
            daily_count=3,
        )
    )
    api = forecast_to_api(snapshot)
    view = build_forecast_view(snapshot, snapshot.captured_at + timedelta(minutes=56))

    assert api["coverage"]["hourly_count"] == 20
    assert api["coverage"]["missing_hourly_count"] == 4
    assert api["coverage"]["daily_count"] == 3
    assert api["coverage"]["missing_daily_count"] == 2
    assert api["coverage"]["partial"] is True
    assert api["coverage"]["complete"] is False

    assert view["coverage"].observed_hourly_count == api["coverage"]["hourly_count"]
    assert view["coverage"].observed_daily_count == api["coverage"]["daily_count"]
    assert view["coverage"].missing_hourly_count == api["coverage"]["missing_hourly_count"]
    assert view["coverage"].missing_daily_count == api["coverage"]["missing_daily_count"]
    assert view["coverage"].expected_hourly_count == api["coverage"]["expected_hourly_count"]
    assert view["coverage"].expected_daily_count == api["coverage"]["expected_daily_count"]
    assert view["coverage"].partial == api["coverage"]["partial"]
    assert view["coverage"].complete == api["coverage"]["complete"]
    assert view["is_partial"] is api["coverage"]["partial"]
    assert "20 z 24 godzin" in view["coverage_label"]
    assert "3 z 5 dni" in view["coverage_label"]


def test_coverage_across_spring_and_autumn_dst_transitions() -> None:
    spring_now = datetime(2026, 3, 29, 0, 30, tzinfo=UTC)
    spring = forecast_snapshot(
        forecast_payload(
            hourly_count=28,
            hourly_start=datetime(2026, 3, 29, 0, tzinfo=UTC),
            daily_count=6,
            daily_start=datetime(2026, 3, 28, 23, tzinfo=UTC),
        ),
        now=spring_now,
    )
    autumn_now = datetime(2026, 10, 24, 23, 30, tzinfo=UTC)
    autumn = forecast_snapshot(
        forecast_payload(
            hourly_count=28,
            hourly_start=datetime(2026, 10, 24, 23, tzinfo=UTC),
            daily_count=6,
            daily_start=datetime(2026, 10, 24, 22, tzinfo=UTC),
        ),
        now=autumn_now,
    )

    for snapshot in (spring, autumn):
        api = forecast_to_api(snapshot)
        assert api["coverage"]["expected_hourly_count"] == 24
        assert api["coverage"]["expected_daily_count"] == 5
        assert api["coverage"]["complete"] is True
        assert len(snapshot.hourly) == 24
        assert len(snapshot.daily) == 5
