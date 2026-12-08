from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from .weather import (
    SOURCE_NAME,
    SOURCE_URL,
    STATION_ID,
    STATION_NAME,
    UNITS,
    WARSAW_TZ,
    Observation,
)

HISTORY_WINDOW = timedelta(hours=24)
NOMINAL_OBSERVATION_INTERVAL = timedelta(minutes=60)
GAP_THRESHOLD = timedelta(minutes=90)

CoverageStatus = Literal["empty", "partial", "complete"]


@dataclass(frozen=True)
class HistoryGap:
    start: datetime
    end: datetime
    duration_minutes: int


@dataclass(frozen=True)
class HistoryCoverage:
    status: CoverageStatus
    expected_interval_minutes: int
    expected_observations: int
    observed_observations: int
    first_observed_at: datetime | None
    last_observed_at: datetime | None
    missing_at_start: bool
    missing_at_end: bool
    gaps: tuple[HistoryGap, ...]
    is_complete: bool


@dataclass(frozen=True)
class HistoryWindow:
    start: datetime
    end: datetime
    observations: tuple[Observation, ...]
    coverage: HistoryCoverage


def build_history_window(
    observations: list[Observation] | tuple[Observation, ...],
    start: datetime,
    end: datetime,
) -> HistoryWindow:
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("History window must be timezone-aware")
    start = start.astimezone(UTC)
    end = end.astimezone(UTC)
    if end <= start:
        raise ValueError("History window must end after it starts")

    ordered = tuple(sorted(observations, key=lambda item: item.observed_at))
    expected = max(
        1,
        int((end - start).total_seconds() // NOMINAL_OBSERVATION_INTERVAL.total_seconds()),
    )

    gaps: list[HistoryGap] = []
    for previous, current in zip(ordered, ordered[1:], strict=False):
        delta = current.observed_at - previous.observed_at
        if delta > GAP_THRESHOLD:
            gaps.append(
                HistoryGap(
                    start=previous.observed_at,
                    end=current.observed_at,
                    duration_minutes=int(delta.total_seconds() // 60),
                )
            )

    first = ordered[0].observed_at if ordered else None
    last = ordered[-1].observed_at if ordered else None
    missing_at_start = first is None or first - start > GAP_THRESHOLD
    missing_at_end = last is None or end - last > GAP_THRESHOLD

    is_complete = (
        len(ordered) >= expected and not missing_at_start and not missing_at_end and not gaps
    )
    if not ordered:
        status: CoverageStatus = "empty"
    elif is_complete:
        status = "complete"
    else:
        status = "partial"

    coverage = HistoryCoverage(
        status=status,
        expected_interval_minutes=int(NOMINAL_OBSERVATION_INTERVAL.total_seconds() // 60),
        expected_observations=expected,
        observed_observations=len(ordered),
        first_observed_at=first,
        last_observed_at=last,
        missing_at_start=missing_at_start,
        missing_at_end=missing_at_end,
        gaps=tuple(gaps),
        is_complete=is_complete,
    )
    return HistoryWindow(start=start, end=end, observations=ordered, coverage=coverage)


def _utc_iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _local_iso(value: datetime) -> str:
    return value.astimezone(WARSAW_TZ).isoformat()


def _observation_to_api(observation: Observation) -> dict[str, Any]:
    return {
        "observed_at": _local_iso(observation.observed_at),
        "temperature_c": observation.temperature_c,
        "relative_humidity_pct": observation.relative_humidity_pct,
        "wind_speed_kmh": observation.wind_speed_kmh,
        "wind_direction_deg": observation.wind_direction_deg,
        "wind_direction_compass": observation.wind_direction_compass,
        "wind_direction_label": observation.wind_direction_label,
        "pressure_hpa": observation.pressure_hpa,
        "precipitation_mm": observation.precipitation_mm,
        "fetched_at": _utc_iso(observation.fetched_at),
    }


def history_to_api(window: HistoryWindow) -> dict[str, Any]:
    coverage = window.coverage
    return {
        "station": {"id": STATION_ID, "name": STATION_NAME},
        "source": {"name": SOURCE_NAME, "url": SOURCE_URL},
        "timezone": "Europe/Warsaw",
        "units": UNITS,
        "window": {
            "start": _utc_iso(window.start),
            "end": _utc_iso(window.end),
            "hours": int((window.end - window.start).total_seconds() // 3600),
        },
        "coverage": {
            "status": coverage.status,
            "expected_interval_minutes": coverage.expected_interval_minutes,
            "expected_observations": coverage.expected_observations,
            "observed_observations": coverage.observed_observations,
            "first_observed_at": (
                _local_iso(coverage.first_observed_at)
                if coverage.first_observed_at is not None
                else None
            ),
            "last_observed_at": (
                _local_iso(coverage.last_observed_at)
                if coverage.last_observed_at is not None
                else None
            ),
            "missing_at_start": coverage.missing_at_start,
            "missing_at_end": coverage.missing_at_end,
            "gaps": [
                {
                    "start": _local_iso(gap.start),
                    "end": _local_iso(gap.end),
                    "duration_minutes": gap.duration_minutes,
                }
                for gap in coverage.gaps
            ],
            "is_complete": coverage.is_complete,
        },
        "observations": [_observation_to_api(item) for item in window.observations],
    }
