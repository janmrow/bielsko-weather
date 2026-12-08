from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.history import (
    HISTORY_WINDOW,
    HistoryGap,
    build_history_window,
    history_to_api,
)
from app.weather import Observation

END = datetime(2026, 12, 8, 17, 5, tzinfo=UTC)
START = END - HISTORY_WINDOW


def observation(observed_at: datetime, temperature_c: float = 0.6) -> Observation:
    return Observation(
        temperature_c=temperature_c,
        observed_at=observed_at,
        fetched_at=observed_at + timedelta(minutes=5),
        relative_humidity_pct=93.0,
        wind_speed_kmh=10.8,
        wind_direction_deg=250.0,
        pressure_hpa=1023.2,
        precipitation_mm=0.01,
    )


def hourly_observations(
    start: datetime, count: int, *, skip: int | None = None
) -> list[Observation]:
    return [
        observation(start + timedelta(hours=index), temperature_c=float(index))
        for index in range(count)
        if index != skip
    ]


def test_empty_history_is_explicit() -> None:
    window = build_history_window([], START, END)

    assert window.start == START
    assert window.end == END
    assert window.end - window.start == timedelta(hours=24)
    assert window.coverage.status == "empty"
    assert window.coverage.expected_observations == 24
    assert window.coverage.observed_observations == 0
    assert window.coverage.first_observed_at is None
    assert window.coverage.last_observed_at is None
    assert window.coverage.missing_at_start is True
    assert window.coverage.missing_at_end is True
    assert window.coverage.is_complete is False


def test_single_observation_is_partial_and_ordered() -> None:
    point = START + timedelta(hours=1)
    window = build_history_window([observation(point)], START, END)

    assert window.observations == (observation(point),)
    assert window.coverage.status == "partial"
    assert window.coverage.first_observed_at == point
    assert window.coverage.last_observed_at == point
    assert window.coverage.gaps == ()
    assert window.coverage.missing_at_start is False
    assert window.coverage.missing_at_end is True


def test_complete_hourly_history_is_recognized() -> None:
    observations = hourly_observations(START + timedelta(minutes=55), 24)
    window = build_history_window(list(reversed(observations)), START, END)

    assert window.coverage.status == "complete"
    assert window.coverage.expected_observations == 24
    assert window.coverage.observed_observations == 24
    assert window.coverage.gaps == ()
    assert window.coverage.is_complete is True
    assert [item.observed_at for item in window.observations] == sorted(
        item.observed_at for item in observations
    )


def test_missing_hour_is_a_visible_gap() -> None:
    observations = hourly_observations(START + timedelta(minutes=55), 24, skip=8)
    window = build_history_window(observations, START, END)

    assert window.coverage.status == "partial"
    assert window.coverage.observed_observations == 23
    assert len(window.coverage.gaps) == 1
    gap = window.coverage.gaps[0]
    assert gap.duration_minutes == 120


def test_missing_start_and_end_are_reported() -> None:
    observations = hourly_observations(START + timedelta(hours=3), 18)
    window = build_history_window(observations, START, END)

    assert window.coverage.status == "partial"
    assert window.coverage.missing_at_start is True
    assert window.coverage.missing_at_end is True


def test_history_api_includes_source_units_and_coverage() -> None:
    observations = hourly_observations(START + timedelta(minutes=55), 24, skip=4)
    window = build_history_window(observations, START, END)

    payload = history_to_api(window)

    assert payload["station"] == {"id": "12600", "name": "Bielsko-Biała"}
    assert payload["source"]["name"] == "IMGW-PIB"
    assert payload["timezone"] == "Europe/Warsaw"
    assert payload["units"]["temperature_c"] == "°C"
    assert payload["window"] == {
        "start": "2026-12-07T17:05:00Z",
        "end": "2026-12-08T17:05:00Z",
        "hours": 24,
    }
    assert payload["coverage"]["status"] == "partial"
    assert payload["coverage"]["observed_observations"] == 23
    assert len(payload["observations"]) == 23

    first = payload["observations"][0]
    assert first["observed_at"] == "2026-12-07T19:00:00+01:00"
    assert first["temperature_c"] == 0.0
    assert first["relative_humidity_pct"] == 93.0
    assert first["wind_speed_kmh"] == 10.8
    assert first["wind_direction_compass"] == "WSW"
    assert first["wind_direction_label"] == "zachodnio-południowo-zachodni"
    assert first["pressure_hpa"] == 1023.2
    assert first["precipitation_mm"] == 0.01
    assert first["fetched_at"] == "2026-12-07T18:05:00Z"


def test_gap_objects_keep_actual_timestamps() -> None:
    observations = hourly_observations(START + timedelta(minutes=55), 24, skip=8)
    window = build_history_window(observations, START, END)
    gap = window.coverage.gaps[0]

    assert isinstance(gap, HistoryGap)
    assert gap.start == START + timedelta(hours=7, minutes=55)
    assert gap.end == gap.start + timedelta(hours=2)
    assert gap.duration_minutes == 120


def test_history_window_is_24_elapsed_hours_across_spring_transition() -> None:
    from app.formatting import format_datetime_local, format_local_iso

    start = datetime(2026, 3, 28, 23, tzinfo=UTC)
    end = start + HISTORY_WINDOW

    window = build_history_window([observation(start), observation(end)], start, end)

    assert window.end - window.start == timedelta(hours=24)
    assert format_datetime_local(window.start) == "29 marca 2026, 00:00"
    assert format_datetime_local(window.end) == "30 marca 2026, 01:00"
    assert format_local_iso(window.start).endswith("+01:00")
    assert format_local_iso(window.end).endswith("+02:00")


def test_history_window_is_24_elapsed_hours_across_autumn_transition() -> None:
    from app.formatting import format_datetime_local, format_local_iso

    start = datetime(2026, 10, 24, 22, tzinfo=UTC)
    end = start + HISTORY_WINDOW

    window = build_history_window([observation(start), observation(end)], start, end)

    assert window.end - window.start == timedelta(hours=24)
    assert format_datetime_local(window.start) == "25 października 2026, 00:00"
    assert format_datetime_local(window.end) == "25 października 2026, 23:00"
    assert format_local_iso(window.start).endswith("+02:00")
    assert format_local_iso(window.end).endswith("+01:00")


def test_storage_unavailable_is_distinct_from_empty_history() -> None:
    window = build_history_window([], START, END, storage_available=False)

    assert window.storage_available is False
    assert window.coverage.status == "empty"
    assert window.observations == ()
    payload = history_to_api(window)
    assert payload["storage"] == {"status": "unavailable"}
    assert payload["coverage"]["status"] == "empty"
