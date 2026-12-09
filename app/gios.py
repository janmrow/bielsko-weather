"""Pure GIOŚ provider layer: configuration, domain models, parsing and transport.

The service lifecycle, mutable publication state and persistence coordination
live in ``air_quality.py``. Keeping this module independent of storage avoids the
old import cycle and makes provider parsing testable on its own.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .http import UpstreamError, fetch_json

logger = logging.getLogger(__name__)

SOURCE_NAME = "GIOŚ"
SOURCE_SHORT_NAME = "Główny Inspektorat Ochrony Środowiska"
SOURCE_HOME_URL = "https://powietrze.gios.gov.pl/pjp/current"
SOURCE_API_URL = "https://api.gios.gov.pl/pjp-api/v1/rest"
SOURCE_TERMS_URL = "https://powietrze.gios.gov.pl/pjp/content/terms_of_service"
INDEX_INFO_URL = "https://powietrze.gios.gov.pl/pjp/current"
WARSAW_TZ = ZoneInfo("Europe/Warsaw")

INVALIDATION_GRACE = timedelta(hours=2)
FUTURE_TOLERANCE = timedelta(minutes=10)
FETCH_TIMEOUT_SECONDS = 8.0
TOTAL_TIMEOUT_SECONDS = 15.0
MAX_RESPONSE_BYTES = 131_072
PAGE_SIZE = 200
MAX_PAGES = 3
UNIT = "µg/m³"

_SOURCE_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

INDEX_CATEGORIES: dict[str, tuple[str, str]] = {
    "Bardzo dobry": ("very-good", "Bardzo dobry"),
    "Dobry": ("good", "Dobry"),
    "Umiarkowany": ("moderate", "Umiarkowany"),
    "Dostateczny": ("sufficient", "Dostateczny"),
    "Zły": ("poor", "Zły"),
    "Bardzo zły": ("very-poor", "Bardzo zły"),
    "Brak indeksu": ("none", "Brak indeksu"),
}
_INDEX_CATEGORY_BY_VALUE: dict[int, tuple[str, str]] = {
    0: ("very-good", "Bardzo dobry"),
    1: ("good", "Dobry"),
    2: ("moderate", "Umiarkowany"),
    3: ("sufficient", "Dostateczny"),
    4: ("poor", "Zły"),
    5: ("very-poor", "Bardzo zły"),
}


@dataclass(frozen=True)
class PollutantSpec:
    key: str
    label: str
    name: str
    max_value: float
    primary: bool


POLLUTANTS: dict[str, PollutantSpec] = {
    "pm25": PollutantSpec("pm25", "PM2,5", "pył zawieszony PM2,5", 5_000.0, True),
    "pm10": PollutantSpec("pm10", "PM10", "pył zawieszony PM10", 5_000.0, True),
    "no2": PollutantSpec("no2", "NO2", "dwutlenek azotu", 5_000.0, True),
    "o3": PollutantSpec("o3", "O3", "ozon", 5_000.0, True),
    "so2": PollutantSpec("so2", "SO2", "dwutlenek siarki", 10_000.0, False),
    "co": PollutantSpec("co", "CO", "tlenek węgla", 50_000.0, False),
}
POLLUTANT_ORDER = ("pm25", "pm10", "no2", "o3", "so2", "co")
DEFAULT_HISTORY_POLLUTANT = "pm10"


@dataclass(frozen=True)
class SensorConfig:
    sensor_id: int
    pollutant: str
    sensor_code: str
    averaging_minutes: int = 60

    def __post_init__(self) -> None:
        if not self.sensor_code.endswith("-1g"):
            raise ValueError("Only verified automatic hourly GIOŚ channels are supported")
        if self.averaging_minutes != 60:
            raise ValueError("GIOŚ sensor mappings must use a 60-minute averaging period")
        if self.pollutant not in POLLUTANTS:
            raise ValueError("Unsupported GIOŚ pollutant mapping")


@dataclass(frozen=True)
class StationConfig:
    station_id: int
    code: str
    name: str
    short_name: str
    address: str
    station_type: str
    station_type_label: str
    area_type: str
    area_type_label: str
    elevation_m: int
    latitude: float
    longitude: float
    sensors: tuple[SensorConfig, ...] = field(default_factory=tuple)

    @property
    def info_url(self) -> str:
        return f"https://powietrze.gios.gov.pl/pjp/current/station_details/info/{self.station_id}"

    @property
    def pollutants(self) -> tuple[str, ...]:
        return tuple(sensor.pollutant for sensor in self.sensors)

    def sensor_for(self, pollutant: str) -> SensorConfig | None:
        return next((sensor for sensor in self.sensors if sensor.pollutant == pollutant), None)


STATIONS: tuple[StationConfig, ...] = (
    StationConfig(
        station_id=789,
        code="SlBielKossak",
        name="Bielsko-Biała, ul. Kossak-Szczuckiej",
        short_name="Kossak-Szczuckiej",
        address="ul. Kossak-Szczuckiej 19, Bielsko-Biała",
        station_type="tło",
        station_type_label="tło miejskie",
        area_type="miejski",
        area_type_label="miejski",
        elevation_m=365,
        latitude=49.813464,
        longitude=19.027318,
        sensors=(
            SensorConfig(5167, "pm10", "SlBielKossak-PM10-1g"),
            SensorConfig(5162, "no2", "SlBielKossak-NO2-1g"),
            SensorConfig(5164, "o3", "SlBielKossak-O3-1g"),
            SensorConfig(5171, "so2", "SlBielKossak-SO2-1g"),
        ),
    ),
    StationConfig(
        station_id=10158,
        code="SlBielPartyz",
        name="Bielsko-Biała, ul. Partyzantów",
        short_name="Partyzantów",
        address="ul. Partyzantów, Bielsko-Biała",
        station_type="komunikacyjna",
        station_type_label="stacja komunikacyjna",
        area_type="miejski",
        area_type_label="miejski",
        elevation_m=333,
        latitude=49.802075,
        longitude=19.04861,
        sensors=(
            SensorConfig(16551, "pm25", "SlBielPartyz-PM2.5-1g"),
            SensorConfig(33260, "pm10", "SlBielPartyz-PM10-1g"),
            SensorConfig(16549, "no2", "SlBielPartyz-NO2-1g"),
            SensorConfig(16550, "co", "SlBielPartyz-CO-1g"),
        ),
    ),
)


@dataclass(frozen=True)
class AirQualityReading:
    station_id: int
    station_code: str
    sensor_id: int
    sensor_code: str
    pollutant: str
    value: float
    unit: str
    averaging_minutes: int
    observed_at: datetime
    retrieved_at: datetime
    source_timestamp: str


@dataclass(frozen=True)
class PollutantIndex:
    pollutant: str
    value: int
    category: str
    calculated_at: datetime
    source_data_at: datetime | None


@dataclass(frozen=True)
class AirQualityIndex:
    station_id: int
    available: bool
    value: int | None
    category: str
    calculated_at: datetime | None
    source_data_at: datetime | None
    critical_pollutant_code: str | None
    critical_pollutant_label: str | None
    retrieved_at: datetime
    pollutant_indices: tuple[PollutantIndex, ...] = ()


@dataclass(frozen=True)
class SensorSeries:
    readings: tuple[AirQualityReading, ...]
    invalidations: tuple[datetime, ...]
    newest_upstream_at: datetime | None
    latest_missing: bool


def _latest_missing(
    readings: tuple[AirQualityReading, ...],
    newest_upstream_at: datetime | None,
) -> bool:
    """Whether the newest known upstream hour has no valid value yet."""
    latest_valid = readings[-1].observed_at if readings else None
    return not readings or (
        newest_upstream_at is not None
        and (latest_valid is None or newest_upstream_at > latest_valid)
    )


class LocalTimeError(ValueError):
    pass


class UnsupportedSensorError(ValueError):
    """A mapped channel is no longer exposed by the current-measurements API."""


def parse_warsaw_timestamp(value: Any) -> datetime:
    """Parse GIOŚ's offset-less local time, rejecting DST-ambiguous wall times."""
    if not isinstance(value, str):
        raise LocalTimeError("Missing local timestamp")
    try:
        naive = datetime.strptime(value.strip(), _SOURCE_TIME_FORMAT)
    except ValueError as exc:
        raise LocalTimeError("Malformed local timestamp") from exc
    first = naive.replace(tzinfo=WARSAW_TZ, fold=0)
    second = naive.replace(tzinfo=WARSAW_TZ, fold=1)
    utc_value = first.astimezone(UTC)
    if utc_value.astimezone(WARSAW_TZ).replace(tzinfo=None) != naive:
        raise LocalTimeError("Nonexistent local timestamp during the spring clock change")
    if first.utcoffset() != second.utcoffset():
        raise LocalTimeError("Ambiguous local timestamp during the autumn clock change")
    return utc_value


def _parse_optional_local(value: Any) -> datetime | None:
    if value is None or not isinstance(value, str) or not value.strip():
        return None
    try:
        return parse_warsaw_timestamp(value)
    except LocalTimeError:
        return None


def _parse_concentration(value: Any, maximum: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= maximum:
        return None
    return round(number, 1) + 0.0


def _parse_index_value(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value) or not 0 <= value <= 5 or int(value) != value:
        return None
    return int(value)


def _category_for_value(value: int | None) -> tuple[str, str]:
    if value is None:
        return ("none", "Brak indeksu")
    return _INDEX_CATEGORY_BY_VALUE[value]


def parse_sensor_payload(
    payload: Any,
    station: StationConfig,
    sensor: SensorConfig,
    *,
    retrieved_at: datetime,
    now: datetime,
) -> SensorSeries:
    if not isinstance(payload, dict):
        raise ValueError("Unexpected GIOŚ response shape")
    if "error_code" in payload:
        raise ValueError("GIOŚ returned an error payload")
    items = payload.get("Lista danych pomiarowych")
    if not isinstance(items, list):
        raise ValueError("Missing GIOŚ measurement list")

    spec = POLLUTANTS[sensor.pollutant]
    by_timestamp: dict[datetime, AirQualityReading] = {}
    null_timestamps: set[datetime] = set()
    malformed = 0
    newest_upstream_at: datetime | None = None

    for item in items:
        if not isinstance(item, dict):
            malformed += 1
            continue
        if item.get("Kod stanowiska") != sensor.sensor_code:
            raise ValueError("GIOŚ returned data for an unexpected sensor")
        try:
            observed_at = parse_warsaw_timestamp(item.get("Data"))
        except LocalTimeError:
            malformed += 1
            continue
        if observed_at > now + FUTURE_TOLERANCE:
            malformed += 1
            continue
        newest_upstream_at = max(newest_upstream_at or observed_at, observed_at)

        raw_value = item.get("Wartość")
        value = _parse_concentration(raw_value, spec.max_value)
        if value is None:
            if raw_value is None:
                null_timestamps.add(observed_at)
            else:
                malformed += 1
            continue
        if observed_at in by_timestamp:
            continue
        by_timestamp[observed_at] = AirQualityReading(
            station_id=station.station_id,
            station_code=station.code,
            sensor_id=sensor.sensor_id,
            sensor_code=sensor.sensor_code,
            pollutant=sensor.pollutant,
            value=value,
            unit=UNIT,
            averaging_minutes=sensor.averaging_minutes,
            observed_at=observed_at,
            retrieved_at=retrieved_at,
            source_timestamp=str(item.get("Data")).strip(),
        )

    if malformed:
        logger.warning(
            "GIOŚ sensor %s returned %d malformed or unusable records",
            sensor.sensor_id,
            malformed,
        )

    readings = tuple(sorted(by_timestamp.values(), key=lambda item: item.observed_at))
    valid_timestamps = set(by_timestamp)
    invalidations = tuple(
        sorted(
            timestamp
            for timestamp in null_timestamps - valid_timestamps
            if timestamp <= retrieved_at - INVALIDATION_GRACE
        )
    )
    return SensorSeries(
        readings=readings,
        invalidations=invalidations,
        newest_upstream_at=newest_upstream_at,
        latest_missing=_latest_missing(readings, newest_upstream_at),
    )


def _index_pollutant_fields(pollutant: str) -> tuple[str, str, str]:
    label = "PM2.5" if pollutant == "pm25" else POLLUTANTS[pollutant].label
    return (
        f"Data wykonania obliczeń indeksu dla wskaźnika {label}",
        f"Wartość indeksu dla wskaźnika {label}",
        f"Data danych źródłowych, z których policzono wartość indeksu dla wskaźnika {label}",
    )


def parse_index_payload(
    payload: Any,
    station: StationConfig,
    *,
    retrieved_at: datetime,
) -> AirQualityIndex:
    if not isinstance(payload, dict):
        raise ValueError("Unexpected GIOŚ index response shape")
    item = payload.get("AqIndex")
    if not isinstance(item, dict):
        raise ValueError("Missing GIOŚ index object")
    station_value = item.get("Identyfikator stacji pomiarowej")
    if station_value is not None and station_value != station.station_id:
        raise ValueError("GIOŚ returned an index for an unexpected station")

    value = _parse_index_value(item.get("Wartość indeksu"))
    calculated_at = _parse_optional_local(item.get("Data wykonania obliczeń indeksu"))
    status_valid = item.get("Status indeksu ogólnego dla stacji pomiarowej")
    if status_valid is None:
        # The all-null envelope used for a station without an index has no status.
        status_valid = False
    if not isinstance(status_valid, bool):
        raise ValueError("Malformed GIOŚ index status")

    available = status_valid and value is not None and calculated_at is not None
    if calculated_at is not None and calculated_at > retrieved_at + FUTURE_TOLERANCE:
        raise ValueError("GIOŚ index timestamp is in the future")
    _, category = _category_for_value(value if available else None)

    pollutant_indices: list[PollutantIndex] = []
    for pollutant in ("pm10", "pm25", "so2", "no2", "o3"):
        calculated_key, value_key, source_key = _index_pollutant_fields(pollutant)
        pollutant_value = _parse_index_value(item.get(value_key))
        pollutant_calculated = _parse_optional_local(item.get(calculated_key))
        if (
            pollutant_calculated is not None
            and pollutant_calculated > retrieved_at + FUTURE_TOLERANCE
        ):
            continue
        if pollutant_value is not None and pollutant_calculated is not None:
            _, pollutant_category = _category_for_value(pollutant_value)
            pollutant_indices.append(
                PollutantIndex(
                    pollutant=pollutant,
                    value=pollutant_value,
                    category=pollutant_category,
                    calculated_at=pollutant_calculated,
                    source_data_at=_parse_optional_local(item.get(source_key)),
                )
            )

    critical_code = item.get("Kod zanieczyszczenia krytycznego")
    critical_label = None
    if critical_code == "PYL":
        critical_label = "pył zawieszony"
    elif critical_code == "OZON":
        critical_label = "ozon"
    elif critical_code is not None:
        critical_code = None

    return AirQualityIndex(
        station_id=station.station_id,
        available=available,
        value=value if available else None,
        category=category,
        calculated_at=calculated_at,
        source_data_at=(
            _parse_optional_local(
                item.get(
                    "Data danych źródłowych, z których policzono wartość indeksu dla wskaźnika st"
                )
            )
            if available
            else None
        ),
        critical_pollutant_code=critical_code if available else None,
        critical_pollutant_label=critical_label if available else None,
        retrieved_at=retrieved_at,
        pollutant_indices=tuple(pollutant_indices),
    )


async def fetch_sensor_series(
    station: StationConfig,
    sensor: SensorConfig,
    now: datetime,
    *,
    transport: Any = None,
) -> SensorSeries:
    url = f"{SOURCE_API_URL}/data/getData/{sensor.sensor_id}"
    readings: list[AirQualityReading] = []
    invalidations: list[datetime] = []
    newest: datetime | None = None
    pages = 1
    for page in range(MAX_PAGES):
        try:
            payload = await fetch_json(
                url,
                params={"page": str(page), "size": str(PAGE_SIZE)},
                timeout_seconds=FETCH_TIMEOUT_SECONDS,
                total_timeout_seconds=TOTAL_TIMEOUT_SECONDS,
                max_bytes=MAX_RESPONSE_BYTES,
                transport=transport,
            )
        except UpstreamError as exc:
            if exc.status_code == 400 and page == 0:
                raise UnsupportedSensorError(
                    "Mapped GIOŚ sensor is not available in the current-data API"
                ) from exc
            raise
        if not isinstance(payload, dict):
            raise ValueError("Unexpected GIOŚ response shape")
        total_pages = payload.get("totalPages")
        if page == 0:
            if not isinstance(total_pages, int) or isinstance(total_pages, bool):
                raise ValueError("GIOŚ response is missing a valid page count")
            if total_pages > MAX_PAGES:
                raise ValueError("GIOŚ pagination exceeds the safe request bound")
            pages = max(total_pages, 1)
        retrieved_at = now
        series = parse_sensor_payload(
            payload,
            station,
            sensor,
            retrieved_at=retrieved_at,
            now=now,
        )
        readings.extend(series.readings)
        invalidations.extend(series.invalidations)
        if series.newest_upstream_at is not None:
            newest = max(newest or series.newest_upstream_at, series.newest_upstream_at)
        if page + 1 >= pages:
            break

    merged = {item.observed_at: item for item in readings}
    ordered = tuple(sorted(merged.values(), key=lambda item: item.observed_at))
    valid_timestamps = set(merged)
    return SensorSeries(
        readings=ordered,
        invalidations=tuple(sorted(set(invalidations) - valid_timestamps)),
        newest_upstream_at=newest,
        # Derive the flag from the globally merged series. A page-local flag
        # would let an older page with a null mark a newer valid hour as missing.
        latest_missing=_latest_missing(ordered, newest),
    )


async def fetch_station_index(
    station: StationConfig,
    now: datetime,
    *,
    transport: Any = None,
) -> AirQualityIndex:
    payload = await fetch_json(
        f"{SOURCE_API_URL}/aqindex/getIndex/{station.station_id}",
        params={"page": "0", "size": "20"},
        timeout_seconds=FETCH_TIMEOUT_SECONDS,
        total_timeout_seconds=TOTAL_TIMEOUT_SECONDS,
        max_bytes=MAX_RESPONSE_BYTES,
        transport=transport,
    )
    return parse_index_payload(payload, station, retrieved_at=now)
