from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.storage import MAX_QUERY_WINDOW, ObservationStore
from app.weather import Observation

BASE_TIME = datetime(2026, 12, 8, 17, 5, tzinfo=UTC)


def observation(
    *,
    observed_at: datetime = datetime(2026, 12, 8, 16, tzinfo=UTC),
    fetched_at: datetime = BASE_TIME,
    temperature_c: float = 0.6,
    humidity: float | None = 93.0,
) -> Observation:
    return Observation(
        temperature_c=temperature_c,
        observed_at=observed_at,
        fetched_at=fetched_at,
        relative_humidity_pct=humidity,
        wind_speed_kmh=10.8,
        wind_direction_deg=250.0,
        pressure_hpa=1023.2,
        precipitation_mm=0.01,
    )


def test_initialize_is_idempotent_and_history_survives_restart(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "weather.sqlite3"
    store = ObservationStore(path)
    store.initialize()
    store.initialize()
    store.save(observation())

    restarted = ObservationStore(path)
    latest = restarted.latest()

    assert latest is not None
    assert latest.temperature_c == 0.6
    assert latest.relative_humidity_pct == 93.0
    assert latest.observed_at == datetime(2026, 12, 8, 16, tzinfo=UTC)
    assert latest.fetched_at == BASE_TIME


def test_duplicate_save_does_not_create_duplicate_history(tmp_path: Path) -> None:
    store = ObservationStore(tmp_path / "weather.sqlite3")
    first = observation()
    store.save(first)
    store.save(first)

    start = datetime(2026, 12, 8, 0, tzinfo=UTC)
    end = datetime(2026, 12, 9, 0, tzinfo=UTC)
    history = store.history(start, end)

    assert len(history) == 1


def test_newer_retrieval_corrects_an_identical_observation_timestamp(tmp_path: Path) -> None:
    store = ObservationStore(tmp_path / "weather.sqlite3")
    store.save(observation(temperature_c=0.6, humidity=93.0))
    store.save(
        observation(
            temperature_c=1.2,
            humidity=None,
            fetched_at=BASE_TIME + timedelta(minutes=10),
        )
    )

    latest = store.latest()

    assert latest is not None
    assert latest.temperature_c == 1.2
    assert latest.relative_humidity_pct is None
    assert latest.fetched_at == BASE_TIME + timedelta(minutes=10)


def test_older_retrieval_does_not_overwrite_a_correction(tmp_path: Path) -> None:
    store = ObservationStore(tmp_path / "weather.sqlite3")
    store.save(
        observation(
            temperature_c=1.2,
            fetched_at=BASE_TIME + timedelta(minutes=10),
        )
    )
    store.save(observation(temperature_c=-9.0, fetched_at=BASE_TIME))

    latest = store.latest()

    assert latest is not None
    assert latest.temperature_c == 1.2


def test_latest_uses_the_observation_timestamp_not_insertion_order(tmp_path: Path) -> None:
    store = ObservationStore(tmp_path / "weather.sqlite3")
    store.save(observation(observed_at=datetime(2026, 12, 8, 17, tzinfo=UTC)))
    store.save(observation(observed_at=datetime(2026, 12, 8, 16, tzinfo=UTC), temperature_c=-1))

    latest = store.latest()

    assert latest is not None
    assert latest.observed_at == datetime(2026, 12, 8, 17, tzinfo=UTC)
    assert latest.temperature_c == 0.6


def test_history_window_is_inclusive_and_ordered(tmp_path: Path) -> None:
    store = ObservationStore(tmp_path / "weather.sqlite3")
    start = datetime(2026, 12, 7, 17, 5, tzinfo=UTC)
    end = datetime(2026, 12, 8, 17, 5, tzinfo=UTC)
    store.save(observation(observed_at=start - timedelta(minutes=1)))
    store.save(observation(observed_at=start, temperature_c=-4.0))
    store.save(observation(observed_at=start + timedelta(hours=1), temperature_c=-3.0))
    store.save(observation(observed_at=end, temperature_c=-2.0))
    store.save(observation(observed_at=end + timedelta(minutes=1)))

    history = store.history(start, end)

    assert [item.observed_at for item in history] == [
        start,
        start + timedelta(hours=1),
        end,
    ]


def test_history_rejects_unbounded_windows(tmp_path: Path) -> None:
    store = ObservationStore(tmp_path / "weather.sqlite3")
    start = datetime(2026, 12, 7, 17, 5, tzinfo=UTC)

    with pytest.raises(ValueError):
        store.history(start, start + MAX_QUERY_WINDOW + timedelta(seconds=1))

    with pytest.raises(ValueError):
        store.history(start, start)


def test_malformed_stored_rows_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "weather.sqlite3"
    store = ObservationStore(path)
    store.save(observation())

    connection = sqlite3.connect(path)
    try:
        with connection:
            connection.execute("UPDATE observations SET temperature_c = 999")
    finally:
        connection.close()

    assert store.latest() is None


def test_from_env_uses_configured_path(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.storage import DB_PATH_ENV

    configured = tmp_path / "custom" / "history.sqlite3"
    monkeypatch.setenv(DB_PATH_ENV, str(configured))
    store = ObservationStore.from_env()
    store.save(observation())

    assert configured.exists()
    assert store.latest() is not None


def test_history_limit_keeps_the_newest_rows(tmp_path: Path) -> None:
    from app.storage import MAX_HISTORY_ROWS

    store = ObservationStore(tmp_path / "weather.sqlite3")
    start = datetime(2026, 12, 8, 0, tzinfo=UTC)
    for index in range(MAX_HISTORY_ROWS + 5):
        observed_at = start + timedelta(minutes=index)
        store.save(
            observation(
                observed_at=observed_at,
                fetched_at=observed_at + timedelta(minutes=5),
                temperature_c=1.0,
            )
        )

    history = store.history(start, start + timedelta(hours=24))

    assert len(history) == MAX_HISTORY_ROWS
    assert history[0].observed_at == start + timedelta(minutes=5)
    assert history[-1].observed_at == start + timedelta(minutes=MAX_HISTORY_ROWS + 4)


def test_epoch_conversion_round_trips_before_epoch(tmp_path: Path) -> None:
    observed_at = datetime(1969, 12, 31, 23, 59, 59, 500000, tzinfo=UTC)
    store = ObservationStore(tmp_path / "weather.sqlite3")
    store.save(observation(observed_at=observed_at, fetched_at=observed_at))

    latest = store.latest()

    assert latest is not None
    assert latest.observed_at == observed_at
    assert latest.fetched_at == observed_at
