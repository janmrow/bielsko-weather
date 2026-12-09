from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.storage import ObservationStore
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
    snapshot = get_current(WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic))

    assert snapshot.temperature_c == 0.6
    assert snapshot.observed_at == datetime(2026, 12, 8, 16, tzinfo=UTC)
    assert snapshot.fetched_at == BASE_TIME
    assert snapshot.status == "fresh"
    assert fetch.calls == 1


@pytest.mark.parametrize("temperature", ["0", 0, 0.0, "-0.0"])
def test_zero_temperature_is_valid(temperature: Any) -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload(temperature=temperature))
    snapshot = get_current(WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic))

    assert snapshot.temperature_c == 0.0
    assert snapshot.status == "fresh"


@pytest.mark.parametrize(
    "temperature",
    [None, "", "   ", "abc", "nan", "inf", "1000", True, [], {}],
)
def test_invalid_temperature_never_becomes_zero(temperature: Any) -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload(temperature=temperature))
    snapshot = get_current(WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic))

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
    snapshot = get_current(WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic))

    assert snapshot.status == "unavailable"
    assert snapshot.observed_at is None


def test_wrong_station_and_unexpected_shape_are_unavailable() -> None:
    for payload in (synop_payload(station_id="12345"), []):
        clock = FrozenClock(BASE_TIME)
        fetch = FakeFetch(payload)
        snapshot = get_current(
            WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)
        )

        assert snapshot.status == "unavailable"
        assert snapshot.temperature_c is None


def test_future_observation_is_rejected() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload(hour="18"))
    snapshot = get_current(WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic))

    assert snapshot.status == "unavailable"


def test_api_payload_converts_observation_to_warsaw_time() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload(hour="16"))
    service = WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)
    snapshot = get_current(service)
    payload = snapshot_to_api(snapshot)

    assert payload == {
        "station": {"id": "12600", "name": "Bielsko-Biała"},
        "source": {
            "name": "IMGW-PIB",
            "url": "https://danepubliczne.imgw.pl/api/data/synop/id/12600",
        },
        "temperature_c": 0.6,
        "relative_humidity_pct": 93.0,
        "wind_speed_kmh": 10.8,
        "wind_direction_deg": 250.0,
        "wind_direction_compass": "WSW",
        "wind_direction_label": "zachodnio-południowo-zachodni",
        "pressure_hpa": 1023.2,
        "precipitation_mm": 0.01,
        "observed_at": "2026-12-08T17:00:00+01:00",
        "fetched_at": "2026-12-08T17:05:00Z",
        "timezone": "Europe/Warsaw",
        "status": "fresh",
        "units": {
            "temperature_c": "°C",
            "relative_humidity_pct": "%",
            "wind_speed_kmh": "km/h",
            "wind_direction_deg": "°",
            "pressure_hpa": "hPa",
            "precipitation_mm": "mm",
        },
    }


def test_optional_measurements_are_normalized() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(synop_payload())
    snapshot = get_current(WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic))

    assert snapshot.relative_humidity_pct == 93.0
    assert snapshot.wind_speed_kmh == 10.8
    assert snapshot.wind_direction_deg == 250.0
    assert snapshot.wind_direction_compass == "WSW"
    assert snapshot.pressure_hpa == 1023.2
    assert snapshot.precipitation_mm == 0.01
    assert snapshot.status == "fresh"


def test_missing_optional_measurements_do_not_invalidate_temperature() -> None:
    payload = synop_payload()
    for field in (
        "wilgotnosc_wzgledna",
        "predkosc_wiatru",
        "kierunek_wiatru",
        "cisnienie",
        "suma_opadu",
    ):
        payload.pop(field)

    clock = FrozenClock(BASE_TIME)
    snapshot = get_current(
        WeatherService(fetch_json=FakeFetch(payload), clock=clock, monotonic=clock.monotonic)
    )

    assert snapshot.temperature_c == 0.6
    assert snapshot.status == "fresh"
    assert snapshot.relative_humidity_pct is None
    assert snapshot.wind_speed_kmh is None
    assert snapshot.wind_direction_deg is None
    assert snapshot.wind_direction_compass is None
    assert snapshot.pressure_hpa is None
    assert snapshot.precipitation_mm is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("wilgotnosc_wzgledna", "abc"),
        ("wilgotnosc_wzgledna", 101),
        ("wilgotnosc_wzgledna", -1),
        ("wilgotnosc_wzgledna", "nan"),
        ("predkosc_wiatru", "inf"),
        ("predkosc_wiatru", 121),
        ("kierunek_wiatru", 361),
        ("kierunek_wiatru", -1),
        ("cisnienie", 799),
        ("cisnienie", 1101),
        ("suma_opadu", -0.1),
        ("suma_opadu", 501),
    ],
)
def test_invalid_optional_measurement_is_null_but_temperature_remains(
    field: str, value: Any
) -> None:
    payload = synop_payload()
    payload[field] = value

    clock = FrozenClock(BASE_TIME)
    snapshot = get_current(
        WeatherService(fetch_json=FakeFetch(payload), clock=clock, monotonic=clock.monotonic)
    )

    assert snapshot.temperature_c == 0.6
    assert snapshot.status == "fresh"
    assert getattr(snapshot, _snapshot_field(field)) is None


def _snapshot_field(payload_field: str) -> str:
    return {
        "wilgotnosc_wzgledna": "relative_humidity_pct",
        "predkosc_wiatru": "wind_speed_kmh",
        "kierunek_wiatru": "wind_direction_deg",
        "cisnienie": "pressure_hpa",
        "suma_opadu": "precipitation_mm",
    }[payload_field]


def test_zero_optional_measurements_are_preserved() -> None:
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
    snapshot = get_current(
        WeatherService(fetch_json=FakeFetch(payload), clock=clock, monotonic=clock.monotonic)
    )

    assert snapshot.relative_humidity_pct == 0.0
    assert snapshot.wind_speed_kmh == 0.0
    assert snapshot.wind_direction_deg == 0.0
    assert snapshot.wind_direction_compass == "N"
    assert snapshot.pressure_hpa == 1000.0
    assert snapshot.precipitation_mm == 0.0
    assert snapshot.status == "fresh"


@pytest.mark.parametrize(
    ("degrees", "compass", "label"),
    [
        (0, "N", "północny"),
        (11.2, "N", "północny"),
        (11.3, "NNE", "północno-północno-wschodni"),
        (90, "E", "wschodni"),
        (180, "S", "południowy"),
        (250, "WSW", "zachodnio-południowo-zachodni"),
        (270, "W", "zachodni"),
        (348.7, "NNW", "północno-północno-zachodni"),
        (348.8, "N", "północny"),
        (360, "N", "północny"),
    ],
)
def test_wind_direction_boundaries_map_to_compass(degrees: float, compass: str, label: str) -> None:
    payload = synop_payload()
    payload["kierunek_wiatru"] = degrees

    clock = FrozenClock(BASE_TIME)
    snapshot = get_current(
        WeatherService(fetch_json=FakeFetch(payload), clock=clock, monotonic=clock.monotonic)
    )

    assert snapshot.wind_direction_deg == (0.0 if degrees == 360 else degrees)
    assert snapshot.wind_direction_compass == compass
    assert snapshot.wind_direction_label == label


def test_regressive_observation_immediately_marks_refresh_failed() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(
        synop_payload(temperature="0.6", hour="16"),
        synop_payload(temperature="-5.0", hour="15"),
    )
    service = WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

    first = get_current(service)
    clock.advance(REFRESH_INTERVAL)
    regressed = get_current(service)

    assert first.status == "fresh"
    assert regressed.status == "stale"
    assert regressed.temperature_c == 0.6
    assert regressed.observed_at == first.observed_at
    assert regressed.fetched_at == first.fetched_at


def test_equal_timestamp_correction_replaces_the_whole_observation() -> None:
    clock = FrozenClock(BASE_TIME)
    corrected = synop_payload(temperature="1.2", hour="16")
    corrected["wilgotnosc_wzgledna"] = None
    corrected["cisnienie"] = "1024.0"
    fetch = FakeFetch(synop_payload(temperature="0.6", hour="16"), corrected)
    service = WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

    first = get_current(service)
    clock.advance(REFRESH_INTERVAL)
    second = get_current(service)

    assert second.observed_at == first.observed_at
    assert second.temperature_c == 1.2
    assert second.relative_humidity_pct is None
    assert second.pressure_hpa == 1024.0
    assert second.fetched_at == clock.now
    assert second.status == "fresh"


def test_api_payload_uses_summer_offset() -> None:
    clock = FrozenClock(datetime(2026, 7, 1, 13, 0, tzinfo=UTC))
    fetch = FakeFetch(synop_payload(date="2026-07-01", hour="12", temperature="21.4"))
    snapshot = get_current(WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic))
    payload = snapshot_to_api(snapshot)

    assert payload["observed_at"] == "2026-07-01T14:00:00+02:00"
    assert payload["fetched_at"] == "2026-07-01T13:00:00Z"
    assert payload["status"] == "fresh"


def test_failure_without_cache_is_unavailable_and_throttled() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(RuntimeError("network down"))
    service = WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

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
    service = WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

    fresh = get_current(service)
    clock.advance(REFRESH_INTERVAL)
    stale = get_current(service)

    assert fresh.status == "fresh"
    assert stale.status == "stale"
    assert stale.temperature_c == fresh.temperature_c
    assert stale.observed_at == fresh.observed_at
    assert stale.fetched_at == fresh.fetched_at
    assert fetch.calls == 2


def test_imgw_retry_after_defers_the_next_attempt() -> None:
    from app.http import UpstreamError

    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(
        UpstreamError("throttled", status_code=429, retry_after_seconds=3600),
        synop_payload(hour="18"),
    )
    service = WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

    assert get_current(service).status == "unavailable"
    clock.advance(REFRESH_INTERVAL)
    assert get_current(service).status == "unavailable"
    assert fetch.calls == 1
    clock.advance(timedelta(minutes=50))
    assert get_current(service).status == "fresh"
    assert fetch.calls == 2


def test_retry_after_failure_uses_new_observation() -> None:
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(
        RuntimeError("network down"),
        synop_payload(temperature="-3.2", hour="17"),
    )
    service = WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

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
    service = WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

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
    service = WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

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
    service = WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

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

        service = WeatherService(fetch_json=fetch, clock=clock, monotonic=clock.monotonic)
        tasks = [asyncio.create_task(service.get_current()) for _ in range(8)]
        await started.wait()
        release.set()
        snapshots = await asyncio.gather(*tasks)
        return calls, snapshots

    calls, snapshots = asyncio.run(scenario())

    assert calls == 1
    assert all(snapshot.status == "fresh" for snapshot in snapshots)
    assert all(snapshot.temperature_c == 0.6 for snapshot in snapshots)


def test_observation_is_restored_after_restart(tmp_path) -> None:
    path = tmp_path / "weather.sqlite3"
    first_clock = FrozenClock(BASE_TIME)
    first = WeatherService(
        store=ObservationStore(path),
        fetch_json=FakeFetch(synop_payload()),
        clock=first_clock,
        monotonic=first_clock.monotonic,
    )
    asyncio.run(first.get_current())

    restart_clock = FrozenClock(BASE_TIME + timedelta(minutes=1))
    restarted = WeatherService(
        store=ObservationStore(path),
        fetch_json=FakeFetch(RuntimeError("network down")),
        clock=restart_clock,
        monotonic=restart_clock.monotonic,
    )
    snapshot = asyncio.run(restarted.get_current())

    assert snapshot.temperature_c == 0.6
    assert snapshot.observed_at == datetime(2026, 12, 8, 16, tzinfo=UTC)
    assert snapshot.fetched_at == BASE_TIME
    assert snapshot.status == "stale"


def test_restored_latest_is_not_replaced_by_an_older_upstream_response(tmp_path) -> None:
    path = tmp_path / "weather.sqlite3"
    first_clock = FrozenClock(BASE_TIME)
    first = WeatherService(
        store=ObservationStore(path),
        fetch_json=FakeFetch(synop_payload(temperature="5.0", hour="16")),
        clock=first_clock,
        monotonic=first_clock.monotonic,
    )
    asyncio.run(first.get_current())

    restart_clock = FrozenClock(BASE_TIME + timedelta(minutes=1))
    restarted = WeatherService(
        store=ObservationStore(path),
        fetch_json=FakeFetch(synop_payload(temperature="-5.0", hour="15")),
        clock=restart_clock,
        monotonic=restart_clock.monotonic,
    )
    snapshot = asyncio.run(restarted.get_current())

    assert snapshot.temperature_c == 5.0
    assert snapshot.observed_at == datetime(2026, 12, 8, 16, tzinfo=UTC)
    assert snapshot.status == "stale"


def test_regressive_observation_is_archived_without_replacing_current(tmp_path) -> None:
    path = tmp_path / "weather.sqlite3"
    store = ObservationStore(path)
    clock = FrozenClock(BASE_TIME)
    fetch = FakeFetch(
        synop_payload(temperature="5.0", hour="16"),
        synop_payload(temperature="-5.0", hour="15"),
    )
    service = WeatherService(store=store, fetch_json=fetch, clock=clock, monotonic=clock.monotonic)

    current = get_current(service)
    clock.advance(REFRESH_INTERVAL)
    regressed = get_current(service)

    history = store.history(
        datetime(2026, 12, 8, 14, tzinfo=UTC),
        datetime(2026, 12, 8, 17, tzinfo=UTC),
    )

    assert current.temperature_c == 5.0
    assert regressed.temperature_c == 5.0
    assert regressed.status == "stale"
    assert [(item.observed_at.hour, item.temperature_c) for item in history] == [
        (15, -5.0),
        (16, 5.0),
    ]


def test_persistence_failure_keeps_the_observation_in_memory(caplog) -> None:
    class FailingStore:
        def initialize(self) -> None:
            return None

        def latest(self):
            return None

        def save(self, observation) -> None:
            raise RuntimeError("disk full")

    clock = FrozenClock(BASE_TIME)
    service = WeatherService(
        store=FailingStore(),
        fetch_json=FakeFetch(synop_payload()),
        clock=clock,
        monotonic=clock.monotonic,
    )

    snapshot = get_current(service)

    assert snapshot.temperature_c == 0.6
    assert snapshot.status == "fresh"
    assert "Failed to persist IMGW observation" in caplog.text


def test_repeated_collection_does_not_duplicate_history(tmp_path) -> None:
    store = ObservationStore(tmp_path / "weather.sqlite3")
    clock = FrozenClock(BASE_TIME)
    service = WeatherService(
        store=store,
        fetch_json=FakeFetch(synop_payload(), synop_payload(temperature="0.7")),
        clock=clock,
        monotonic=clock.monotonic,
    )

    get_current(service)
    clock.advance(REFRESH_INTERVAL)
    get_current(service)

    history = store.history(
        datetime(2026, 12, 8, 15, tzinfo=UTC),
        datetime(2026, 12, 8, 17, tzinfo=UTC),
    )

    assert len(history) == 1
    assert history[0].temperature_c == 0.7


def test_missing_optional_fields_serialize_as_null(tmp_path) -> None:
    payload = synop_payload()
    for field in (
        "wilgotnosc_wzgledna",
        "predkosc_wiatru",
        "kierunek_wiatru",
        "cisnienie",
        "suma_opadu",
    ):
        payload.pop(field)

    clock = FrozenClock(BASE_TIME)
    service = WeatherService(fetch_json=FakeFetch(payload), clock=clock, monotonic=clock.monotonic)
    api = snapshot_to_api(get_current(service))

    assert api["temperature_c"] == 0.6
    assert api["relative_humidity_pct"] is None
    assert api["wind_speed_kmh"] is None
    assert api["wind_direction_deg"] is None
    assert api["wind_direction_compass"] is None
    assert api["pressure_hpa"] is None
    assert api["precipitation_mm"] is None


def test_storage_failure_is_reported_and_recovery_resumes_persistence(tmp_path) -> None:
    from app.storage import ObservationStore

    class FlakyStore:
        def __init__(self) -> None:
            self.inner = ObservationStore(tmp_path / "weather.sqlite3")
            self.fail_save = True

        def initialize(self) -> None:
            self.inner.initialize()

        def latest(self):
            return self.inner.latest()

        def save(self, observation) -> None:
            if self.fail_save:
                raise RuntimeError("disk temporarily unavailable")
            self.inner.save(observation)

        def history(self, start, end):
            return self.inner.history(start, end)

    clock = FrozenClock(BASE_TIME)
    payloads = [synop_payload(), synop_payload(temperature="1.2", hour="17")]
    store = FlakyStore()
    service = WeatherService(
        store=store,
        fetch_json=FakeFetch(*payloads),
        clock=clock,
        monotonic=clock.monotonic,
    )

    first = asyncio.run(service.get_current())
    assert first.temperature_c == 0.6
    assert first.status == "fresh"
    assert service.health()["storage"] == "unavailable"

    # A successful read must not mask a failed write.
    assert asyncio.run(service.read_history(BASE_TIME - timedelta(hours=2), BASE_TIME)) == []
    assert service.health()["storage"] == "unavailable"

    store.fail_save = False
    clock.advance(REFRESH_INTERVAL)
    second = asyncio.run(service.get_current())

    assert second.temperature_c == 1.2
    assert service.health()["storage"] == "ok"
    history = store.history(BASE_TIME - timedelta(hours=1), clock.now)
    assert [item.temperature_c for item in history] == [1.2]


def test_history_read_failure_and_recovery_are_distinguishable(tmp_path) -> None:
    from app.storage import ObservationStore

    class FlakyStore:
        def __init__(self) -> None:
            self.inner = ObservationStore(tmp_path / "weather.sqlite3")
            self.fail_history = True

        def initialize(self) -> None:
            self.inner.initialize()

        def latest(self):
            return self.inner.latest()

        def save(self, observation) -> None:
            self.inner.save(observation)

        def history(self, start, end):
            if self.fail_history:
                raise RuntimeError("read failed")
            return self.inner.history(start, end)

    store = FlakyStore()
    service = WeatherService(
        store=store,
        fetch_json=FakeFetch(synop_payload()),
        clock=FrozenClock(BASE_TIME),
        monotonic=FrozenClock(BASE_TIME).monotonic,
    )
    asyncio.run(service.refresh())

    with pytest.raises(RuntimeError):
        asyncio.run(service.read_history(BASE_TIME - timedelta(hours=2), BASE_TIME))
    assert service.health()["storage"] == "unavailable"

    store.fail_history = False
    observations = asyncio.run(service.read_history(BASE_TIME - timedelta(hours=2), BASE_TIME))
    assert service.health()["storage"] == "ok"
    assert observations
