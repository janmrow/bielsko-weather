"""GIOŚ correction and invalidation semantics under persistence failures."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.air_quality import PENDING_INVALIDATION_MAX_AGE, AirQualityService
from app.gios import (
    STATIONS,
    UNIT,
    AirQualityIndex,
    AirQualityReading,
    SensorSeries,
)
from app.http import UpstreamError
from app.storage import AirQualityStore

BASE_TIME = datetime(2026, 12, 8, 19, 30, tzinfo=UTC)
HOUR = BASE_TIME.replace(minute=0, second=0, microsecond=0)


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


class SwitchableStore(AirQualityStore):
    """Real SQLite store with deterministic, switchable I/O failures."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.fail_writes = False
        self.fail_reads = False

    def save_batch(self, *args: Any, **kwargs: Any) -> None:
        if self.fail_writes:
            raise RuntimeError("injected write failure")
        super().save_batch(*args, **kwargs)

    def latest(self, *args: Any, **kwargs: Any) -> AirQualityReading | None:
        if self.fail_reads:
            raise RuntimeError("injected read failure")
        return super().latest(*args, **kwargs)

    def history(self, *args: Any, **kwargs: Any) -> list[AirQualityReading]:
        if self.fail_reads:
            raise RuntimeError("injected read failure")
        return super().history(*args, **kwargs)


def reading(observed_at: datetime, value: float, retrieved_at: datetime) -> AirQualityReading:
    station = STATIONS[0]
    sensor = station.sensor_for("pm10")
    assert sensor is not None
    return AirQualityReading(
        station_id=station.station_id,
        station_code=station.code,
        sensor_id=sensor.sensor_id,
        sensor_code=sensor.sensor_code,
        pollutant="pm10",
        value=value,
        unit=UNIT,
        averaging_minutes=60,
        observed_at=observed_at,
        retrieved_at=retrieved_at,
        source_timestamp=observed_at.strftime("%Y-%m-%d %H:%M:%S"),
    )


def series(
    readings: tuple[AirQualityReading, ...] = (),
    invalidations: tuple[datetime, ...] = (),
) -> SensorSeries:
    newest = max(
        [item.observed_at for item in readings] + list(invalidations),
        default=None,
    )
    latest_valid = max((item.observed_at for item in readings), default=None)
    return SensorSeries(
        readings=readings,
        invalidations=invalidations,
        newest_upstream_at=newest,
        latest_missing=latest_valid is None or (newest is not None and newest > latest_valid),
    )


class Pm10Fetcher:
    def __init__(self, *results: SensorSeries | BaseException) -> None:
        self._results = list(results)
        self.calls = 0

    async def __call__(self, station: Any, sensor: Any, now: datetime) -> SensorSeries:
        if station.station_id != 789 or sensor.pollutant != "pm10":
            return SensorSeries((), (), None, False)
        self.calls += 1
        index = min(self.calls - 1, len(self._results) - 1)
        result = self._results[index]
        if isinstance(result, BaseException):
            raise result
        # Simulate a fresh retrieval timestamp for every upstream poll.
        return SensorSeries(
            readings=tuple(
                AirQualityReading(
                    item.station_id,
                    item.station_code,
                    item.sensor_id,
                    item.sensor_code,
                    item.pollutant,
                    item.value,
                    item.unit,
                    item.averaging_minutes,
                    item.observed_at,
                    now,
                    item.source_timestamp,
                )
                for item in result.readings
            ),
            invalidations=result.invalidations,
            newest_upstream_at=result.newest_upstream_at,
            latest_missing=result.latest_missing,
        )


async def failing_index(station: Any, now: datetime) -> AirQualityIndex:
    raise UpstreamError("index unavailable")


def service(store: SwitchableStore, fetcher: Pm10Fetcher, clock: Clock) -> AirQualityService:
    return AirQualityService(
        store=store,
        sensor_fetcher=fetcher,
        index_fetcher=failing_index,
        clock=clock,
        monotonic=clock.monotonic,
    )


def pm10_snapshot(air: AirQualityService) -> Any:
    snapshot = asyncio.run(air.snapshot())
    kossak = next(item for item in snapshot.stations if item.station.station_id == 789)
    return next(channel for channel in kossak.channels if channel.sensor.pollutant == "pm10")


def history_values(air: AirQualityService) -> list[float]:
    history = asyncio.run(air.history("pm10", BASE_TIME - timedelta(hours=6), BASE_TIME))
    return [
        item.value
        for station, readings in history.series
        if station.station_id == 789
        for item in readings
    ]


def test_successful_invalidation_keeps_the_earlier_valid_measurement(tmp_path: Path) -> None:
    clock = Clock()
    store = SwitchableStore(tmp_path / "air.sqlite3")
    earlier = HOUR - timedelta(hours=2)
    invalidated = HOUR - timedelta(hours=1)
    fetcher = Pm10Fetcher(
        series((reading(earlier, 5.0, BASE_TIME), reading(invalidated, 10.0, BASE_TIME))),
        series((reading(earlier, 5.0, BASE_TIME),), (invalidated,)),
        series((reading(earlier, 5.0, BASE_TIME),)),
    )
    air = service(store, fetcher, clock)

    asyncio.run(air.refresh())
    assert pm10_snapshot(air).reading is not None
    assert pm10_snapshot(air).reading.value == 10.0

    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())

    channel = pm10_snapshot(air)
    assert channel.reading is not None
    assert channel.reading.value == 5.0
    assert history_values(air) == [5.0]

    restarted = service(SwitchableStore(tmp_path / "air.sqlite3"), fetcher, clock)
    assert pm10_snapshot(restarted).reading is not None
    assert pm10_snapshot(restarted).reading.value == 5.0


def test_failed_invalidation_write_does_not_restore_the_invalidated_value(
    tmp_path: Path,
) -> None:
    clock = Clock()
    store = SwitchableStore(tmp_path / "air.sqlite3")
    earlier = HOUR - timedelta(hours=2)
    invalidated = HOUR - timedelta(hours=1)
    fetcher = Pm10Fetcher(
        series((reading(earlier, 5.0, BASE_TIME), reading(invalidated, 10.0, BASE_TIME))),
        series((reading(earlier, 5.0, BASE_TIME),), (invalidated,)),
    )
    air = service(store, fetcher, clock)
    asyncio.run(air.refresh())

    store.fail_writes = True
    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())

    channel = pm10_snapshot(air)
    assert channel.reading is not None
    assert channel.reading.value == 5.0
    assert channel.status == "fresh"
    assert pm10_snapshot(air).reading.observed_at != invalidated
    # The database still contains the older row, but history must not expose it.
    assert history_values(air) == [5.0]
    assert asyncio.run(air.snapshot()).storage_available is False

    # A new provider cycle must not silently bring the invalidated hour back.
    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())
    channel = pm10_snapshot(air)
    assert channel.reading is not None
    assert channel.reading.value == 5.0


def test_pending_invalidation_is_reconciled_after_storage_recovers(tmp_path: Path) -> None:
    clock = Clock()
    store = SwitchableStore(tmp_path / "air.sqlite3")
    earlier = HOUR - timedelta(hours=2)
    invalidated = HOUR - timedelta(hours=1)
    fetcher = Pm10Fetcher(
        series((reading(earlier, 5.0, BASE_TIME), reading(invalidated, 10.0, BASE_TIME))),
        series((reading(earlier, 5.0, BASE_TIME),), (invalidated,)),
        series((reading(earlier, 5.0, BASE_TIME),)),
    )
    air = service(store, fetcher, clock)
    asyncio.run(air.refresh())

    store.fail_writes = True
    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())
    assert history_values(air) == [5.0]

    store.fail_writes = False
    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())

    assert asyncio.run(air.snapshot()).storage_available is True
    assert store.latest(789, 5167) is not None
    assert store.latest(789, 5167).value == 5.0
    assert history_values(air) == [5.0]


def test_a_retried_invalidation_keeps_its_original_retrieval_timestamp(
    tmp_path: Path,
) -> None:
    """A pending invalidation is retried with the timestamp it was created with.

    Re-stamping it would let a later retry retract a correction that was
    persisted in between, because the correction would look older than the
    invalidation.
    """
    clock = Clock()
    path = tmp_path / "air.sqlite3"
    store = SwitchableStore(path)
    invalidated = HOUR - timedelta(hours=1)
    fetcher = Pm10Fetcher(
        series((reading(invalidated, 10.0, BASE_TIME),)),
        series((), (invalidated,)),
        series(()),
    )
    air = service(store, fetcher, clock)
    asyncio.run(air.refresh())

    store.fail_writes = True
    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())
    assert history_values(air) == []

    store.fail_writes = False
    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())

    connection = sqlite3.connect(path)
    try:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """
            SELECT invalidated, retrieved_at_us
            FROM air_quality_observations
            WHERE station_id = ? AND sensor_id = ? AND observed_at_us = ?
            """,
            (789, 5167, int(invalidated.timestamp() * 1_000_000)),
        ).fetchone()
    finally:
        connection.close()

    assert row is not None
    assert row["invalidated"] == 1
    # The original retrieval time of the invalidation, not the retry time.
    assert row["retrieved_at_us"] == int(
        (BASE_TIME + timedelta(minutes=30)).timestamp() * 1_000_000
    )


def test_an_invalidation_older_than_the_retention_window_is_dropped(
    tmp_path: Path,
) -> None:
    """Pending invalidations stay bounded to the GIOŚ series window."""
    clock = Clock()
    store = SwitchableStore(tmp_path / "air.sqlite3")
    stale = BASE_TIME - PENDING_INVALIDATION_MAX_AGE - timedelta(hours=1)
    fetcher = Pm10Fetcher(
        series((reading(stale, 10.0, BASE_TIME),)),
        series((), (stale,)),
    )
    air = service(store, fetcher, clock)
    asyncio.run(air.refresh())

    store.fail_writes = True
    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())

    # The hour is outside the retention window, so it is neither applied nor
    # kept for a later retry.
    assert pm10_snapshot(air).reading is not None
    assert pm10_snapshot(air).reading.value == 10.0
    latest = store.latest(789, 5167)
    assert latest is not None
    assert latest.value == 10.0


def test_a_failed_follow_up_refresh_keeps_the_degraded_but_honest_state(
    tmp_path: Path,
) -> None:
    clock = Clock()
    store = SwitchableStore(tmp_path / "air.sqlite3")
    earlier = HOUR - timedelta(hours=2)
    invalidated = HOUR - timedelta(hours=1)
    fetcher = Pm10Fetcher(
        series((reading(earlier, 5.0, BASE_TIME), reading(invalidated, 10.0, BASE_TIME))),
        series((reading(earlier, 5.0, BASE_TIME),), (invalidated,)),
        UpstreamError("sensor offline"),
    )
    air = service(store, fetcher, clock)
    asyncio.run(air.refresh())

    store.fail_writes = True
    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())

    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())

    channel = pm10_snapshot(air)
    assert channel.reading is not None
    assert channel.reading.value == 5.0
    assert channel.status == "stale"
    assert channel.retrieval_failed is True
    assert history_values(air) == [5.0]


def test_invalidation_without_a_valid_replacement_is_unavailable(tmp_path: Path) -> None:
    clock = Clock()
    store = SwitchableStore(tmp_path / "air.sqlite3")
    invalidated = HOUR - timedelta(hours=1)
    fetcher = Pm10Fetcher(
        series((reading(invalidated, 10.0, BASE_TIME),)),
        series((), (invalidated,)),
        series((), ()),
    )
    air = service(store, fetcher, clock)
    asyncio.run(air.refresh())

    store.fail_writes = True
    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())

    channel = pm10_snapshot(air)
    assert channel.reading is None
    assert channel.status == "unavailable"
    assert history_values(air) == []

    store.fail_writes = False
    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())
    assert pm10_snapshot(air).reading is None
    assert store.latest(789, 5167) is None


def test_multiple_pending_invalidations_are_reconciled_together(tmp_path: Path) -> None:
    clock = Clock()
    store = SwitchableStore(tmp_path / "air.sqlite3")
    kept = HOUR - timedelta(hours=3)
    first_invalidated = HOUR - timedelta(hours=2)
    second_invalidated = HOUR - timedelta(hours=1)
    fetcher = Pm10Fetcher(
        series(
            (
                reading(kept, 1.0, BASE_TIME),
                reading(first_invalidated, 2.0, BASE_TIME),
                reading(second_invalidated, 3.0, BASE_TIME),
            )
        ),
        series(
            (reading(kept, 1.0, BASE_TIME),),
            (first_invalidated, second_invalidated),
        ),
        series((reading(kept, 1.0, BASE_TIME),)),
    )
    air = service(store, fetcher, clock)
    asyncio.run(air.refresh())

    store.fail_writes = True
    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())
    assert history_values(air) == [1.0]

    store.fail_writes = False
    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())

    assert history_values(air) == [1.0]
    assert store.latest(789, 5167) is not None
    assert store.latest(789, 5167).value == 1.0


def test_a_newer_correction_supersedes_a_pending_invalidation(tmp_path: Path) -> None:
    clock = Clock()
    store = SwitchableStore(tmp_path / "air.sqlite3")
    observed_at = HOUR - timedelta(hours=1)
    fetcher = Pm10Fetcher(
        series((reading(observed_at, 10.0, BASE_TIME),)),
        series((), (observed_at,)),
        series((reading(observed_at, 12.5, BASE_TIME),)),
        series((reading(observed_at, 12.5, BASE_TIME),)),
    )
    air = service(store, fetcher, clock)
    asyncio.run(air.refresh())

    store.fail_writes = True
    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())
    assert pm10_snapshot(air).reading is None

    # The newer correction arrives while the invalidation is still pending.
    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())
    channel = pm10_snapshot(air)
    assert channel.reading is not None
    assert channel.reading.value == 12.5

    store.fail_writes = False
    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())

    assert pm10_snapshot(air).reading is not None
    assert pm10_snapshot(air).reading.value == 12.5
    assert history_values(air) == [12.5]


def test_same_retrieval_timestamp_keeps_the_invalidation_authoritative(
    tmp_path: Path,
) -> None:
    """A value and an authoritative null for one hour never both win.

    Both carry the same retrieval timestamp, so the invalidation governs the
    hour: the measurement stays hidden in the API, in the history and in the
    database row itself.
    """
    clock = Clock()
    store = SwitchableStore(tmp_path / "air.sqlite3")
    observed_at = HOUR - timedelta(hours=1)
    fetcher = Pm10Fetcher(
        series((reading(observed_at, 10.0, BASE_TIME),), (observed_at,)),
        series((reading(observed_at, 10.0, BASE_TIME),), (observed_at,)),
    )
    air = service(store, fetcher, clock)

    asyncio.run(air.refresh())

    channel = pm10_snapshot(air)
    assert channel.reading is None
    assert channel.status == "unavailable"
    assert history_values(air) == []
    assert store.latest(789, 5167) is None


def test_an_unpersisted_invalidation_is_lost_after_a_restart(tmp_path: Path) -> None:
    """The documented restart limitation of the journal-less invalidation.

    An invalidation that could not be written lives in process memory only.
    After a restart the stale database row returns until the next successful
    GIOŚ cycle repeats the invalidation. README and docs/operations.md
    describe this boundary explicitly.
    """
    clock = Clock()
    path = tmp_path / "air.sqlite3"
    store = SwitchableStore(path)
    observed_at = HOUR - timedelta(hours=1)
    fetcher = Pm10Fetcher(
        series((reading(observed_at, 10.0, BASE_TIME),)),
        series((), (observed_at,)),
    )
    air = service(store, fetcher, clock)
    asyncio.run(air.refresh())
    assert store.latest(789, 5167) is not None

    store.fail_writes = True
    clock.advance(timedelta(minutes=30))
    asyncio.run(air.refresh())
    assert history_values(air) == []
    assert pm10_snapshot(air).reading is None

    restarted = service(SwitchableStore(path), Pm10Fetcher(series()), clock)
    channel = pm10_snapshot(restarted)
    assert channel.reading is not None
    assert channel.reading.value == 10.0
    assert history_values(restarted) == [10.0]


def test_history_hides_a_pending_invalidation_before_the_cycle_publishes(
    tmp_path: Path,
) -> None:
    """A slow sibling must not reopen the race between write failure and publish."""
    clock = Clock()
    store = SwitchableStore(tmp_path / "air.sqlite3")
    observed_at = HOUR - timedelta(hours=1)

    class RaceFetcher:
        def __init__(self) -> None:
            self.pm10_calls = 0
            self.block_sibling = False
            self.blocked = asyncio.Event()
            self.release = asyncio.Event()

        async def __call__(self, station: Any, sensor: Any, now: datetime) -> SensorSeries:
            if station.station_id != 789:
                return SensorSeries((), (), None, False)
            if sensor.pollutant == "pm10":
                self.pm10_calls += 1
                if self.pm10_calls == 1:
                    return SensorSeries((reading(observed_at, 10.0, now),), (), now, False)
                return SensorSeries((), (observed_at,), now, True)
            if sensor.pollutant == "no2" and self.block_sibling:
                self.blocked.set()
                await self.release.wait()
            return SensorSeries((), (), None, False)

    fetcher = RaceFetcher()
    air = AirQualityService(
        store=store,
        sensor_fetcher=fetcher,
        index_fetcher=failing_index,
        clock=clock,
        monotonic=clock.monotonic,
    )
    asyncio.run(air.refresh())

    async def scenario() -> list[float]:
        store.fail_writes = True
        fetcher.block_sibling = True
        clock.advance(timedelta(minutes=30))
        refresh = asyncio.create_task(air.refresh())
        try:
            await asyncio.wait_for(fetcher.blocked.wait(), timeout=1.0)
            for _ in range(1000):
                if air._pending_invalidations():  # noqa: SLF001 - observing interleaving
                    break
                await asyncio.sleep(0)
            else:
                raise AssertionError("the invalidation was not recorded before publication")
            history = await air.history("pm10", BASE_TIME - timedelta(hours=6), BASE_TIME)
            return [
                item.value
                for station, readings in history.series
                if station.station_id == 789
                for item in readings
            ]
        finally:
            fetcher.release.set()
            await refresh

    assert asyncio.run(scenario()) == []
    assert history_values(air) == []


def test_snapshot_storage_status_is_not_stuck_on_the_last_publication(tmp_path: Path) -> None:
    clock = Clock()
    store = SwitchableStore(tmp_path / "air.sqlite3")
    fetcher = Pm10Fetcher(series((reading(HOUR - timedelta(hours=1), 10.0, BASE_TIME),)))
    air = service(store, fetcher, clock)
    asyncio.run(air.refresh())
    assert asyncio.run(air.snapshot()).storage_available is True

    store.fail_reads = True
    history = asyncio.run(air.history("pm10", BASE_TIME - timedelta(hours=24), BASE_TIME))
    assert history.storage_available is False
    assert asyncio.run(air.snapshot()).storage_available is False

    store.fail_reads = False
    history = asyncio.run(air.history("pm10", BASE_TIME - timedelta(hours=24), BASE_TIME))
    assert history.storage_available is True
    assert asyncio.run(air.snapshot()).storage_available is True
