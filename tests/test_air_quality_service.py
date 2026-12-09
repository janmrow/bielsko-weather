from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.air_quality import AirQualityService, history_to_api
from app.gios import (
    STATIONS,
    UNIT,
    AirQualityIndex,
    AirQualityReading,
    SensorSeries,
    UnsupportedSensorError,
)
from app.http import UpstreamError
from app.storage import AirQualityStore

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


def make_reading(
    station_index: int,
    pollutant: str,
    now: datetime,
    *,
    value: float = 10.0,
    hours_ago: int = 1,
) -> AirQualityReading:
    station = STATIONS[station_index]
    sensor = station.sensor_for(pollutant)
    assert sensor is not None
    return AirQualityReading(
        station_id=station.station_id,
        station_code=station.code,
        sensor_id=sensor.sensor_id,
        sensor_code=sensor.sensor_code,
        pollutant=pollutant,
        value=value,
        unit=UNIT,
        averaging_minutes=60,
        observed_at=now - timedelta(hours=hours_ago),
        retrieved_at=now,
        source_timestamp="2026-12-08 19:00:00",
    )


def all_readings(now: datetime, *, value: float = 10.0) -> list[AirQualityReading]:
    return [
        make_reading(station_index, sensor.pollutant, now, value=value)
        for station_index, station in enumerate(STATIONS)
        for sensor in station.sensors
    ]


def make_index(station_index: int, now: datetime) -> AirQualityIndex:
    station = STATIONS[station_index]
    return AirQualityIndex(
        station_id=station.station_id,
        available=True,
        value=1,
        category="Dobry",
        calculated_at=now - timedelta(minutes=10),
        source_data_at=now - timedelta(hours=1),
        critical_pollutant_code="PYL",
        critical_pollutant_label="pył zawieszony",
        retrieved_at=now,
    )


class SensorFetcher:
    def __init__(self, *, value: float = 10.0) -> None:
        self.value = value
        self.calls = 0
        self.failures: set[int] = set()
        self.block: asyncio.Event | None = None

    async def __call__(self, station: Any, sensor: Any, now: datetime) -> SensorSeries:
        self.calls += 1
        if self.block is not None:
            await self.block.wait()
        if sensor.sensor_id in self.failures:
            raise UpstreamError("sensor unavailable", status_code=503)
        return SensorSeries(
            readings=(
                make_reading(STATIONS.index(station), sensor.pollutant, now, value=self.value),
            ),
            invalidations=(),
            newest_upstream_at=now - timedelta(hours=1),
            latest_missing=False,
        )


class IndexFetcher:
    def __init__(self) -> None:
        self.calls = 0
        self.fail = False

    async def __call__(self, station: Any, now: datetime) -> AirQualityIndex:
        self.calls += 1
        if self.fail:
            raise UpstreamError("index unavailable", status_code=503)
        return make_index(STATIONS.index(station), now)


def test_refresh_collects_all_channels_and_indices(tmp_path: Path) -> None:
    clock = Clock()
    sensors = SensorFetcher()
    indexes = IndexFetcher()
    service = AirQualityService(
        store=AirQualityStore(tmp_path / "air.sqlite3"),
        sensor_fetcher=sensors,
        index_fetcher=indexes,
        clock=clock,
        monotonic=clock.monotonic,
        concurrency=3,
    )

    asyncio.run(service.refresh())
    snapshot = asyncio.run(service.snapshot())

    assert sensors.calls == 8
    assert indexes.calls == 2
    assert snapshot.storage_available is True
    assert snapshot.last_success_at == BASE_TIME
    assert [station.station.station_id for station in snapshot.stations] == [789, 10158]
    assert all(
        channel.status == "fresh" for station in snapshot.stations for channel in station.channels
    )
    assert all(station.index.index is not None for station in snapshot.stations)


def test_partial_failure_keeps_other_channels_and_previous_values(tmp_path: Path) -> None:
    clock = Clock()
    sensors = SensorFetcher(value=10.0)
    indexes = IndexFetcher()
    service = AirQualityService(
        store=AirQualityStore(tmp_path / "air.sqlite3"),
        sensor_fetcher=sensors,
        index_fetcher=indexes,
        clock=clock,
        monotonic=clock.monotonic,
    )
    asyncio.run(service.refresh())

    clock.advance(timedelta(minutes=30))
    sensors.value = 99.0
    sensors.failures = {5167}
    indexes.fail = True
    asyncio.run(service.refresh())

    snapshot = asyncio.run(service.snapshot())
    kossak = next(item for item in snapshot.stations if item.station.station_id == 789)
    pm10 = next(channel for channel in kossak.channels if channel.sensor.pollutant == "pm10")
    no2 = next(channel for channel in kossak.channels if channel.sensor.pollutant == "no2")

    assert pm10.reading is not None
    assert pm10.reading.value == 10.0
    assert pm10.status == "stale"
    assert pm10.retrieval_failed is True
    assert no2.reading is not None
    assert no2.reading.value == 99.0
    assert no2.status == "fresh"
    assert kossak.index.retrieval_failed is True
    assert service.health()["provider"] == "degraded"


def test_retry_after_defers_the_next_refresh(tmp_path: Path) -> None:
    clock = Clock()
    calls = 0

    async def throttled(station: Any, sensor: Any, now: datetime) -> SensorSeries:
        nonlocal calls
        calls += 1
        raise UpstreamError(
            "throttled",
            status_code=429,
            retry_after_seconds=2_000,
        )

    async def index(station: Any, now: datetime) -> AirQualityIndex:
        return make_index(STATIONS.index(station), now)

    service = AirQualityService(
        store=AirQualityStore(tmp_path / "air.sqlite3"),
        sensor_fetcher=throttled,
        index_fetcher=index,
        clock=clock,
        monotonic=clock.monotonic,
    )

    assert asyncio.run(service.refresh_if_due()) is True
    assert calls == 8
    assert service.seconds_until_due() >= 2_000
    clock.advance(timedelta(seconds=1_999))
    assert asyncio.run(service.refresh_if_due()) is False
    assert calls == 8
    clock.advance(timedelta(seconds=2))
    assert asyncio.run(service.refresh_if_due()) is True
    assert calls == 16


def test_unsupported_channel_is_not_requested_again(tmp_path: Path) -> None:
    clock = Clock()
    calls: dict[int, int] = {}

    async def unsupported(station: Any, sensor: Any, now: datetime) -> SensorSeries:
        calls[sensor.sensor_id] = calls.get(sensor.sensor_id, 0) + 1
        if sensor.sensor_id == 5167:
            raise UnsupportedSensorError("manual channel")
        return SensorSeries(
            readings=(make_reading(STATIONS.index(station), sensor.pollutant, now),),
            invalidations=(),
            newest_upstream_at=now - timedelta(hours=1),
            latest_missing=False,
        )

    async def index(station: Any, now: datetime) -> AirQualityIndex:
        return make_index(STATIONS.index(station), now)

    service = AirQualityService(
        store=AirQualityStore(tmp_path / "air.sqlite3"),
        sensor_fetcher=unsupported,
        index_fetcher=index,
        clock=clock,
        monotonic=clock.monotonic,
    )

    asyncio.run(service.refresh())
    asyncio.run(service.refresh())
    snapshot = asyncio.run(service.snapshot())
    kossak = next(item for item in snapshot.stations if item.station.station_id == 789)
    pm10 = next(channel for channel in kossak.channels if channel.sensor.pollutant == "pm10")

    assert calls[5167] == 1
    assert pm10.unsupported is True
    assert pm10.retrieval_failed is True


def test_snapshot_is_atomic_while_a_refresh_is_in_progress(tmp_path: Path) -> None:
    clock = Clock()
    sensors = SensorFetcher(value=10.0)
    indexes = IndexFetcher()
    service = AirQualityService(
        store=AirQualityStore(tmp_path / "air.sqlite3"),
        sensor_fetcher=sensors,
        index_fetcher=indexes,
        clock=clock,
        monotonic=clock.monotonic,
    )
    asyncio.run(service.refresh())

    async def scenario() -> tuple[float, float]:
        clock.advance(timedelta(minutes=30))
        sensors.value = 20.0
        sensors.block = asyncio.Event()
        task = asyncio.create_task(service.refresh())
        while sensors.calls < 9:
            await asyncio.sleep(0)
        during = await service.snapshot()
        during_value = next(
            channel.reading.value
            for station in during.stations
            for channel in station.channels
            if channel.reading is not None
            and channel.sensor.pollutant == "pm10"
            and station.station.station_id == 789
        )
        sensors.block.set()
        await task
        after = await service.snapshot()
        after_value = next(
            channel.reading.value
            for station in after.stations
            for channel in station.channels
            if channel.reading is not None
            and channel.sensor.pollutant == "pm10"
            and station.station.station_id == 789
        )
        return during_value, after_value

    during_value, after_value = asyncio.run(scenario())
    assert during_value == 10.0
    assert after_value == 20.0


def test_start_restores_persisted_measurements_but_not_the_index(tmp_path: Path) -> None:
    path = tmp_path / "air.sqlite3"
    store = AirQualityStore(path)
    persisted = make_reading(0, "pm10", BASE_TIME)
    store.save(persisted)

    async def failing_sensor(station: Any, sensor: Any, now: datetime) -> SensorSeries:
        raise UpstreamError("offline")

    async def failing_index(station: Any, now: datetime) -> AirQualityIndex:
        raise UpstreamError("offline")

    clock = Clock()
    service = AirQualityService(
        store=AirQualityStore(path),
        sensor_fetcher=failing_sensor,
        index_fetcher=failing_index,
        clock=clock,
        monotonic=clock.monotonic,
    )

    snapshot = asyncio.run(service.snapshot())
    kossak = next(item for item in snapshot.stations if item.station.station_id == 789)
    pm10 = next(channel for channel in kossak.channels if channel.sensor.pollutant == "pm10")

    assert pm10.reading is not None
    assert pm10.reading.value == 10.0
    assert pm10.status == "fresh"
    assert kossak.index.index is None
    assert kossak.index.status == "unavailable"


def test_history_returns_bounded_station_series(tmp_path: Path) -> None:
    path = tmp_path / "air.sqlite3"
    store = AirQualityStore(path)
    start = BASE_TIME - timedelta(hours=24)
    for station_index in (0, 1):
        for hours_ago in range(1, 4):
            store.save(
                make_reading(
                    station_index,
                    "pm10",
                    BASE_TIME,
                    value=float(hours_ago),
                    hours_ago=hours_ago,
                )
            )

    async def sensor(station: Any, selected: Any, now: datetime) -> SensorSeries:
        return SensorSeries((), (), None, False)

    async def index(station: Any, now: datetime) -> AirQualityIndex:
        raise UpstreamError("offline")

    service = AirQualityService(
        store=AirQualityStore(path),
        sensor_fetcher=sensor,
        index_fetcher=index,
        clock=Clock(),
        monotonic=Clock().monotonic,
    )
    history = asyncio.run(service.history("pm10", start, BASE_TIME))

    assert history.storage_available is True
    assert len(history.series) == 2
    assert all(len(readings) == 3 for _, readings in history.series)
    assert history.coverage_for(STATIONS[0]).observed_observations == 3


def test_history_storage_failure_is_explicit(tmp_path: Path) -> None:
    class BrokenStore(AirQualityStore):
        def history(self, *args: Any, **kwargs: Any) -> list[AirQualityReading]:
            raise RuntimeError("disk unavailable")

    clock = Clock()
    service = AirQualityService(
        store=BrokenStore(tmp_path / "air.sqlite3"),
        sensor_fetcher=SensorFetcher(),
        index_fetcher=IndexFetcher(),
        clock=clock,
        monotonic=clock.monotonic,
    )
    history = asyncio.run(service.history("pm10", BASE_TIME - timedelta(hours=24), BASE_TIME))

    assert history.storage_available is False
    assert all(readings == () for _, readings in history.series)
    assert service.health()["storage"] == "unavailable"
    payload = history_to_api(history)
    assert payload["storage"]["status"] == "unavailable"
    assert all(station["coverage"]["status"] == "empty" for station in payload["stations"])


def test_refresh_respects_the_bounded_concurrency_limit(tmp_path: Path) -> None:
    clock = Clock()
    active = 0
    maximum = 0

    async def sensor(station: Any, selected: Any, now: datetime) -> SensorSeries:
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        try:
            await asyncio.sleep(0)
            return SensorSeries(
                readings=(make_reading(STATIONS.index(station), selected.pollutant, now),),
                invalidations=(),
                newest_upstream_at=now - timedelta(hours=1),
                latest_missing=False,
            )
        finally:
            active -= 1

    async def index(station: Any, now: datetime) -> AirQualityIndex:
        return make_index(STATIONS.index(station), now)

    service = AirQualityService(
        store=AirQualityStore(tmp_path / "air.sqlite3"),
        sensor_fetcher=sensor,
        index_fetcher=index,
        clock=clock,
        monotonic=clock.monotonic,
        concurrency=3,
    )
    asyncio.run(service.refresh())

    assert 1 <= maximum <= 3


def test_successful_history_read_does_not_mask_a_write_failure(tmp_path: Path) -> None:
    class FailingWritesStore(AirQualityStore):
        fail_writes = True

        def save_batch(self, *args: Any, **kwargs: Any) -> None:
            if self.fail_writes:
                raise RuntimeError("disk write failed")
            return super().save_batch(*args, **kwargs)

    clock = Clock()
    store = FailingWritesStore(tmp_path / "air.sqlite3")
    service = AirQualityService(
        store=store,
        sensor_fetcher=SensorFetcher(),
        index_fetcher=IndexFetcher(),
        clock=clock,
        monotonic=clock.monotonic,
    )

    asyncio.run(service.refresh())
    assert asyncio.run(service.snapshot()).storage_available is False
    assert service.health()["storage"] == "unavailable"

    history = asyncio.run(service.history("pm10", BASE_TIME - timedelta(hours=24), BASE_TIME))
    assert history.storage_available is True
    assert service.health()["storage"] == "unavailable"

    store.fail_writes = False
    clock.advance(timedelta(minutes=30))
    asyncio.run(service.refresh())
    assert service.health()["storage"] == "ok"
