"""Regression coverage for the production shared SQLite database."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.air_quality import AirQualityService
from app.gios import (
    STATIONS,
    UNIT,
    AirQualityIndex,
    AirQualityReading,
    SensorSeries,
)
from app.storage import AirQualityStore, ObservationStore
from app.weather import Observation, WeatherService

BASE_TIME = datetime(2026, 12, 8, 19, 30, tzinfo=UTC)


def weather_observation(index: int, *, path: Path | None = None) -> Observation:
    observed_at = BASE_TIME - timedelta(hours=1, minutes=index)
    return Observation(
        temperature_c=round(1.0 + index * 0.1, 1),
        observed_at=observed_at,
        fetched_at=observed_at + timedelta(minutes=5),
        relative_humidity_pct=80.0,
        pressure_hpa=1020.0,
    )


def air_reading(station_index: int, sensor_index: int, index: int) -> AirQualityReading:
    station = STATIONS[station_index]
    sensor = station.sensors[sensor_index]
    observed_at = BASE_TIME - timedelta(hours=index + 1)
    return AirQualityReading(
        station_id=station.station_id,
        station_code=station.code,
        sensor_id=sensor.sensor_id,
        sensor_code=sensor.sensor_code,
        pollutant=sensor.pollutant,
        value=round(10.0 + index, 1),
        unit=UNIT,
        averaging_minutes=60,
        observed_at=observed_at,
        retrieved_at=BASE_TIME,
        source_timestamp=observed_at.strftime("%Y-%m-%d %H:%M:%S"),
    )


def table_names(path: Path) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    finally:
        connection.close()
    return {row[0] for row in rows}


def test_concurrent_schema_initialization_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "shared.sqlite3"
    barrier = threading.Barrier(4)

    def initialize(store: ObservationStore | AirQualityStore) -> None:
        barrier.wait()
        store.initialize()
        store.initialize()

    stores = [
        ObservationStore(path),
        AirQualityStore(path),
        ObservationStore(path),
        AirQualityStore(path),
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(initialize, stores))

    names = table_names(path)
    assert {"observations", "air_quality_observations"} <= names
    assert "air_quality_observed_at_idx" in {
        row[0]
        for row in sqlite3.connect(path)
        .execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        .fetchall()
    }


def test_concurrent_weather_and_air_writes_lose_no_rows(tmp_path: Path) -> None:
    path = tmp_path / "shared.sqlite3"
    barrier = threading.Barrier(2)

    def write_weather() -> None:
        store = ObservationStore(path)
        store.initialize()
        barrier.wait()
        for index in range(60):
            store.save(weather_observation(index))

    def write_air() -> None:
        store = AirQualityStore(path)
        store.initialize()
        barrier.wait()
        for station_index, station in enumerate(STATIONS):
            for sensor_index, sensor in enumerate(station.sensors):
                readings = [air_reading(station_index, sensor_index, index) for index in range(24)]
                store.save_batch(station.station_id, sensor.sensor_id, readings)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(write_weather), pool.submit(write_air)]
        for future in futures:
            future.result(timeout=30)

    weather = ObservationStore(path).history(BASE_TIME - timedelta(hours=3), BASE_TIME)
    air = AirQualityStore(path).history(
        BASE_TIME - timedelta(hours=24),
        BASE_TIME,
        STATIONS[0].station_id,
        STATIONS[0].sensors[0].sensor_id,
    )
    assert len(weather) == 60
    assert len(air) == 24
    assert all(item.station_id == STATIONS[0].station_id for item in air)
    assert all(item.sensor_id == STATIONS[0].sensors[0].sensor_id for item in air)


def test_concurrent_history_reads_and_writes_are_safe(tmp_path: Path) -> None:
    path = tmp_path / "shared.sqlite3"
    observation_store = ObservationStore(path)
    observation_store.save(weather_observation(0))
    air_store = AirQualityStore(path)
    air_store.save(air_reading(0, 0, 0))

    barrier = threading.Barrier(2)
    reads = 0
    errors: list[BaseException] = []

    def writer() -> None:
        barrier.wait()
        for index in range(1, 80):
            observation_store.save(weather_observation(index))
            air_store.save(air_reading(0, 0, index % 20))

    def reader() -> None:
        nonlocal reads
        barrier.wait()
        for _ in range(80):
            observation_store.history(BASE_TIME - timedelta(hours=3), BASE_TIME)
            air_store.history(
                BASE_TIME - timedelta(hours=24),
                BASE_TIME,
                STATIONS[0].station_id,
                STATIONS[0].sensors[0].sensor_id,
            )
            reads += 2

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(writer), pool.submit(reader)]
        for future in futures:
            try:
                future.result(timeout=30)
            except BaseException as exc:  # pragma: no cover - failure evidence
                errors.append(exc)

    assert errors == []
    assert reads == 160
    assert observation_store.latest() is not None


def test_busy_timeout_survives_transient_lock_contention(tmp_path: Path) -> None:
    path = tmp_path / "shared.sqlite3"
    store = ObservationStore(path)
    store.initialize()

    locker = sqlite3.connect(path)
    locker.execute("BEGIN IMMEDIATE")
    started = threading.Event()
    result: list[bool] = []

    def write() -> None:
        started.set()
        store.save(weather_observation(1))
        result.append(True)

    try:
        thread = threading.Thread(target=write)
        thread.start()
        assert started.wait(timeout=5)
        locker.rollback()
        thread.join(timeout=10)
        assert not thread.is_alive()
    finally:
        locker.close()

    assert result == [True]
    assert store.latest() is not None


def _initialize_stores_in_parallel(path: Path, workers: int = 4) -> None:
    barrier = threading.Barrier(workers)

    def initialize(store: ObservationStore | AirQualityStore) -> None:
        barrier.wait()
        store.initialize()

    stores: list[ObservationStore | AirQualityStore] = [
        ObservationStore(path) if index % 2 == 0 else AirQualityStore(path)
        for index in range(workers)
    ]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(initialize, store) for store in stores]
        for future in futures:
            future.result(timeout=30)


def test_repeated_parallel_schema_initialization_never_reports_a_locked_database(
    tmp_path: Path,
) -> None:
    """Parallel schema setup on one database file must never fail with a lock.

    Both stores switch the journal to WAL, which needs an exclusive lock. The
    setup is therefore serialized process-wide; without that serialization the
    parallel initialization intermittently fails with "database is locked".
    Every iteration uses a fresh file so the journal mode is really switched.
    """
    failures: list[str] = []
    for iteration in range(40):
        path = tmp_path / f"parallel-{iteration}.sqlite3"
        try:
            _initialize_stores_in_parallel(path)
        except BaseException as exc:  # pragma: no cover - failure evidence
            failures.append(f"{iteration}: {type(exc).__name__}: {exc}")

    assert failures == []
    names = table_names(tmp_path / "parallel-0.sqlite3")
    assert {"observations", "air_quality_observations"} <= names


def test_cross_provider_services_share_one_database_without_false_failures(
    tmp_path: Path,
) -> None:
    path = tmp_path / "shared.sqlite3"

    class Clock:
        def __call__(self) -> datetime:
            return BASE_TIME

        def monotonic(self) -> float:
            return 0.0

    async def weather_payload() -> dict[str, Any]:
        return {
            "id_stacji": "12600",
            "data_pomiaru": "2026-12-08",
            "godzina_pomiaru": "18",
            "temperatura": "0.6",
            "wilgotnosc_wzgledna": "93.0",
            "cisnienie": "1023.2",
        }

    async def sensor_fetcher(station: Any, sensor: Any, now: datetime) -> SensorSeries:
        station_index = STATIONS.index(station)
        sensor_index = station.sensors.index(sensor)
        return SensorSeries(
            readings=tuple(air_reading(station_index, sensor_index, index) for index in range(3)),
            invalidations=(),
            newest_upstream_at=BASE_TIME - timedelta(hours=1),
            latest_missing=False,
        )

    async def index_fetcher(station: Any, now: datetime) -> AirQualityIndex:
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

    clock = Clock()
    weather = WeatherService(
        store=ObservationStore(path),
        fetch_json=weather_payload,
        clock=clock,
        monotonic=clock.monotonic,
    )
    air = AirQualityService(
        store=AirQualityStore(path),
        sensor_fetcher=sensor_fetcher,
        index_fetcher=index_fetcher,
        clock=clock,
        monotonic=clock.monotonic,
    )

    async def scenario() -> tuple[Any, Any, Any, Any]:
        await asyncio.gather(weather.refresh(), air.refresh())
        weather_history, air_history = await asyncio.gather(
            weather.read_history(BASE_TIME - timedelta(hours=3), BASE_TIME),
            air.history("pm10", BASE_TIME - timedelta(hours=24), BASE_TIME),
        )
        return weather.health(), air.health(), weather_history, air_history

    weather_health, air_health, weather_history, air_history = asyncio.run(scenario())

    assert weather_health == {"storage": "ok", "provider": "ok"}
    assert air_health == {"storage": "ok", "provider": "ok"}
    assert weather_history
    assert all(readings for _, readings in air_history.series)
