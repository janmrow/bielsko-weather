from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.air_quality import STATIONS, UNIT, AirQualityReading
from app.storage import AirQualityStore, ObservationStore
from app.weather import Observation

BASE_TIME = datetime(2026, 12, 8, 19, 30, tzinfo=UTC)


def reading(
    *,
    station_index: int = 0,
    pollutant: str = "pm10",
    observed_at: datetime | None = None,
    retrieved_at: datetime | None = None,
    value: float = 10.0,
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
        observed_at=observed_at or BASE_TIME - timedelta(hours=1),
        retrieved_at=retrieved_at or BASE_TIME,
        source_timestamp="2026-12-08 19:00:00",
    )


def weather_observation() -> Observation:
    return Observation(
        temperature_c=0.6,
        observed_at=BASE_TIME - timedelta(hours=1),
        fetched_at=BASE_TIME,
        relative_humidity_pct=90.0,
    )


def test_schema_is_additive_and_preserves_existing_weather_history(tmp_path: Path) -> None:
    path = tmp_path / "shared.sqlite3"
    weather = ObservationStore(path)
    weather.save(weather_observation())

    air = AirQualityStore(path)
    air.initialize()
    air.initialize()
    air.save(reading())

    assert ObservationStore(path).latest() is not None
    assert AirQualityStore(path).latest(STATIONS[0].station_id, 5167) is not None


def test_duplicate_batch_writes_do_not_duplicate_rows(tmp_path: Path) -> None:
    store = AirQualityStore(tmp_path / "air.sqlite3")
    item = reading()
    store.save_batch(
        item.station_id,
        item.sensor_id,
        [item, item],
        retrieved_at=BASE_TIME,
    )
    store.save(item)

    history = store.history(
        BASE_TIME - timedelta(hours=2), BASE_TIME, item.station_id, item.sensor_id
    )
    assert len(history) == 1


def test_newer_retrieval_corrects_value_and_clears_invalidation(tmp_path: Path) -> None:
    store = AirQualityStore(tmp_path / "air.sqlite3")
    first = reading(value=10.0)
    observed_at = first.observed_at
    store.save(first)
    store.save_batch(
        first.station_id,
        first.sensor_id,
        [],
        [observed_at],
        retrieved_at=BASE_TIME + timedelta(minutes=10),
    )
    assert store.latest(first.station_id, first.sensor_id) is None

    corrected = reading(
        observed_at=observed_at,
        retrieved_at=BASE_TIME + timedelta(minutes=20),
        value=12.5,
    )
    store.save(corrected)

    latest = store.latest(first.station_id, first.sensor_id)
    assert latest is not None
    assert latest.value == 12.5


def test_older_retrieval_never_overwrites_a_correction(tmp_path: Path) -> None:
    store = AirQualityStore(tmp_path / "air.sqlite3")
    item = reading(value=10.0)
    store.save(item)
    newer = reading(
        observed_at=item.observed_at,
        retrieved_at=BASE_TIME + timedelta(minutes=20),
        value=15.0,
    )
    store.save(newer)
    older = reading(
        observed_at=item.observed_at,
        retrieved_at=BASE_TIME,
        value=1.0,
    )
    store.save(older)

    latest = store.latest(item.station_id, item.sensor_id)
    assert latest is not None
    assert latest.value == 15.0


def test_older_invalidation_does_not_retract_a_newer_value(tmp_path: Path) -> None:
    store = AirQualityStore(tmp_path / "air.sqlite3")
    item = reading(retrieved_at=BASE_TIME + timedelta(minutes=20), value=15.0)
    store.save(item)
    store.save_batch(
        item.station_id,
        item.sensor_id,
        [],
        [item.observed_at],
        retrieved_at=BASE_TIME,
    )

    latest = store.latest(item.station_id, item.sensor_id)
    assert latest is not None
    assert latest.value == 15.0


def test_invalidated_measurements_are_hidden_from_history(tmp_path: Path) -> None:
    store = AirQualityStore(tmp_path / "air.sqlite3")
    kept = reading(observed_at=BASE_TIME - timedelta(hours=2), value=5.0)
    removed = reading(observed_at=BASE_TIME - timedelta(hours=1), value=6.0)
    store.save_batch(kept.station_id, kept.sensor_id, [kept, removed], retrieved_at=BASE_TIME)
    store.save_batch(
        removed.station_id,
        removed.sensor_id,
        [],
        [removed.observed_at],
        retrieved_at=BASE_TIME + timedelta(minutes=30),
    )

    history = store.history(
        BASE_TIME - timedelta(hours=3), BASE_TIME, kept.station_id, kept.sensor_id
    )
    assert [item.value for item in history] == [5.0]


def test_history_is_station_and_sensor_separated_and_ordered(tmp_path: Path) -> None:
    store = AirQualityStore(tmp_path / "air.sqlite3")
    kossak = reading(observed_at=BASE_TIME - timedelta(hours=2), value=1.0)
    kossak_later = reading(observed_at=BASE_TIME - timedelta(hours=1), value=2.0)
    partyz = reading(
        station_index=1,
        pollutant="pm10",
        observed_at=BASE_TIME - timedelta(hours=2),
        value=99.0,
    )
    store.save_batch(
        kossak.station_id, kossak.sensor_id, [kossak, kossak_later], retrieved_at=BASE_TIME
    )
    store.save_batch(partyz.station_id, partyz.sensor_id, [partyz], retrieved_at=BASE_TIME)

    kossak_history = store.history(
        BASE_TIME - timedelta(hours=3), BASE_TIME, kossak.station_id, kossak.sensor_id
    )
    partyz_history = store.history(
        BASE_TIME - timedelta(hours=3), BASE_TIME, partyz.station_id, partyz.sensor_id
    )

    assert [item.value for item in kossak_history] == [1.0, 2.0]
    assert [item.value for item in partyz_history] == [99.0]


def test_history_window_is_bounded_and_inclusive(tmp_path: Path) -> None:
    store = AirQualityStore(tmp_path / "air.sqlite3")
    start = BASE_TIME - timedelta(hours=24)
    store.save(reading(observed_at=start - timedelta(seconds=1), value=1.0))
    store.save(reading(observed_at=start, value=2.0))
    store.save(reading(observed_at=BASE_TIME, value=3.0))
    store.save(reading(observed_at=BASE_TIME + timedelta(seconds=1), value=4.0))

    history = store.history(start, BASE_TIME, STATIONS[0].station_id, 5167)
    assert [item.value for item in history] == [2.0, 3.0]

    with pytest.raises(ValueError):
        store.history(start - timedelta(seconds=1), BASE_TIME, STATIONS[0].station_id, 5167)
    with pytest.raises(ValueError):
        store.history(BASE_TIME, BASE_TIME, STATIONS[0].station_id, 5167)


def test_latest_survives_restart_and_malformed_rows_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "air.sqlite3"
    store = AirQualityStore(path)
    store.save(reading(value=7.5))

    restarted = AirQualityStore(path)
    latest = restarted.latest(STATIONS[0].station_id, 5167)
    assert latest is not None
    assert latest.value == 7.5
    assert latest.unit == "µg/m³"

    connection = sqlite3.connect(path)
    try:
        with connection:
            connection.execute("UPDATE air_quality_observations SET value = -5")
    finally:
        connection.close()
    assert AirQualityStore(path).latest(STATIONS[0].station_id, 5167) is None


def test_missing_store_does_nothing_and_does_not_create_rows(tmp_path: Path) -> None:
    store = AirQualityStore(tmp_path / "air.sqlite3")
    store.save_batch(STATIONS[0].station_id, 5167, [], [], retrieved_at=BASE_TIME)
    assert not (tmp_path / "air.sqlite3").exists()
