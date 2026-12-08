from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.weather import (
    FRESHNESS_THRESHOLD,
    REFRESH_INTERVAL,
    WeatherService,
    snapshot_to_api,
)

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


def synop_payload(
    *,
    temperature: Any = "0.6",
    date: Any = "2026-12-08",
    hour: Any = "16",
    station_id: Any = "12600",
) -> dict[str, Any]:
    return {
        "id_stacji": station_id,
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


def get_current(service: WeatherService) -> Any:
    return asyncio.run(service.get_current())


def test_valid_observation_is_fresh() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload())
    snapshot = get_current(WeatherService(fetch_json=fetch, clock=clock))

    assert snapshot.temperature_c == 0.6
    assert snapshot.observed_at == datetime(2026, 12, 8, 16, tzinfo=UTC)
    assert snapshot.fetched_at == BASE_TIME
    assert snapshot.status == "fresh"
    assert fetch.calls == 1


@pytest.mark.parametrize("temperature", ["0", 0, 0.0, "-0.0"])
def test_zero_temperature_is_valid(temperature: Any) -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload(temperature=temperature))
    snapshot = get_current(WeatherService(fetch_json=fetch, clock=clock))

    assert snapshot.temperature_c == 0.0
    assert snapshot.status == "fresh"


@pytest.mark.parametrize(
    "temperature",
    [None, "", "   ", "abc", "nan", "inf", "1000", True, [], {}],
)
def test_invalid_temperature_never_becomes_zero(temperature: Any) -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload(temperature=temperature))
    snapshot = get_current(WeatherService(fetch_json=fetch, clock=clock))

    assert snapshot.temperature_c is None
    assert snapshot.observed_at is None
    assert snapshot.fetched_at is None
    assert snapshot.status == "unavailable"


@pytest.mark.parametrize(
    "payload",
    [
        synop_payload(date=None),
        synop_payload(date=""),
        synop_payload(date="2026-13-01"),
        synop_payload(date="08.12.2026"),
        synop_payload(hour=None),
        synop_payload(hour=""),
        synop_payload(hour="24"),
        synop_payload(hour="abc"),
    ],
)
def test_malformed_timestamps_are_unavailable(payload: dict[str, Any]) -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(payload)
    snapshot = get_current(WeatherService(fetch_json=fetch, clock=clock))

    assert snapshot.status == "unavailable"
    assert snapshot.observed_at is None


def test_wrong_station_and_unexpected_shape_are_unavailable() -> None:
    for payload in (synop_payload(station_id="12345"), []):
        clock = FrozenClock(BASE_TIME)
        fetch = FakeFetch(payload)
        snapshot = get_current(WeatherService(fetch_json=fetch, clock=clock))

        assert snapshot.status == "unavailable"
        assert snapshot.temperature_c is None


def test_future_observation_is_rejected() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload(hour="18"))
    snapshot = get_current(WeatherService(fetch_json=fetch, clock=clock))

    assert snapshot.status == "unavailable"


def test_api_payload_converts_observation_to_warsaw_time() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload(hour="16"))
    service = WeatherService(fetch_json=fetch, clock=clock)
    snapshot = get_current(service)
    payload = snapshot_to_api(snapshot)

    assert payload == {
        "station": {"id": "12600", "name": "Bielsko-Biała"},
        "source": {
            "name": "IMGW-PIB",
            "url": "https://danepubliczne.imgw.pl/api/data/synop/id/12600",
        },
        "temperature_c": 0.6,
        "observed_at": "2026-12-08T17:00:00+01:00",
        "fetched_at": "2026-12-08T17:05:00Z",
        "timezone": "Europe/Warsaw",
        "status": "fresh",
    }


def test_api_payload_uses_summer_offset() -> None:
    clock = FrozenClock(datetime(2026, 7, 1, 13, 0, tzinfo=UTC))
    fetch = FakeFetch(synop_payload(date="2026-07-01", hour="12", temperature="21.4"))
    snapshot = get_current(WeatherService(fetch_json=fetch, clock=clock))
    payload = snapshot_to_api(snapshot)

    assert payload["observed_at"] == "2026-07-01T14:00:00+02:00"
    assert payload["fetched_at"] == "2026-07-01T13:00:00Z"
    assert payload["status"] == "fresh"


def test_failure_without_cache_is_unavailable_and_throttled() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(RuntimeError("network down"))
    service = WeatherService(fetch_json=fetch, clock=clock)

    first = get_current(service)
    assert first.status == "unavailable"
    assert first.temperature_c is None

    clock.advance(REFRESH_INTERVAL - timedelta(seconds=1))
    second = get_current(service)

    assert second.status == "unavailable"
    assert fetch.calls == 1


def test_failure_with_cache_retains_value_and_marks_stale() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload(), RuntimeError("network down"))
    service = WeatherService(fetch_json=fetch, clock=clock)

    fresh = get_current(service)
    clock.advance(REFRESH_INTERVAL)
    stale = get_current(service)

    assert fresh.status == "fresh"
    assert stale.status == "stale"
    assert stale.temperature_c == fresh.temperature_c
    assert stale.observed_at == fresh.observed_at
    assert stale.fetched_at == fresh.fetched_at
    assert fetch.calls == 2


def test_retry_after_failure_uses_new_observation() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(
        RuntimeError("network down"),
        synop_payload(temperature="-3.2", hour="17"),
    )
    service = WeatherService(fetch_json=fetch, clock=clock)

    assert get_current(service).status == "unavailable"

    clock.advance(REFRESH_INTERVAL)
    snapshot = get_current(service)

    assert snapshot.status == "fresh"
    assert snapshot.temperature_c == -3.2
    assert snapshot.observed_at == datetime(2026, 12, 8, 17, tzinfo=UTC)
    assert fetch.calls == 2


def test_refresh_is_throttled_for_ten_minutes() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload(), synop_payload(temperature="1.2", hour="17"))
    service = WeatherService(fetch_json=fetch, clock=clock)

    first = get_current(service)
    clock.advance(REFRESH_INTERVAL - timedelta(seconds=1))
    second = get_current(service)

    assert second.temperature_c == first.temperature_c
    assert fetch.calls == 1

    clock.advance(timedelta(seconds=1))
    third = get_current(service)

    assert third.temperature_c == 1.2
    assert fetch.calls == 2


def test_older_observation_never_replaces_newer() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(
        synop_payload(temperature="0.6", hour="16"),
        synop_payload(temperature="-5.0", hour="15"),
        synop_payload(temperature="1.2", hour="17"),
    )
    service = WeatherService(fetch_json=fetch, clock=clock)

    first = get_current(service)
    clock.advance(REFRESH_INTERVAL)
    second = get_current(service)

    assert second.temperature_c == first.temperature_c
    assert second.observed_at == first.observed_at
    assert second.fetched_at == first.fetched_at
    assert fetch.calls == 2

    clock.advance(REFRESH_INTERVAL)
    third = get_current(service)

    assert third.temperature_c == 1.2
    assert third.observed_at == datetime(2026, 12, 8, 17, tzinfo=UTC)
    assert third.fetched_at == clock.now


def test_freshness_threshold_is_independent_of_refresh_ttl() -> None:
    clock = FrozenClock(datetime(2026, 12, 8, 17, 30, tzinfo=UTC))
    fetch = FakeFetch(synop_payload(hour="16"))
    service = WeatherService(fetch_json=fetch, clock=clock)

    at_threshold = get_current(service)
    assert at_threshold.status == "fresh"

    clock.advance(timedelta(minutes=1))
    beyond_threshold = get_current(service)

    assert beyond_threshold.status == "stale"
    assert beyond_threshold.temperature_c == at_threshold.temperature_c
    assert fetch.calls == 1
    assert FRESHNESS_THRESHOLD > REFRESH_INTERVAL


def test_concurrent_calls_share_one_refresh() -> None:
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
            return synop_payload()

        service = WeatherService(fetch_json=fetch, clock=clock)
        tasks = [asyncio.create_task(service.get_current()) for _ in range(8)]
        await started.wait()
        release.set()
        snapshots = await asyncio.gather(*tasks)
        return calls, snapshots

    calls, snapshots = asyncio.run(scenario())

    assert calls == 1
    assert all(snapshot.status == "fresh" for snapshot in snapshots)
    assert all(snapshot.temperature_c == 0.6 for snapshot in snapshots)
