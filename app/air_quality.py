from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from .formatting import format_local_iso, format_utc_iso
from .history import HistoryCoverage, build_coverage
from .http import UpstreamError, fetch_json
from .refresh import RefreshSchedule

logger = logging.getLogger(__name__)

SOURCE_NAME = "GIOŚ"
SOURCE_SHORT_NAME = "Główny Inspektorat Ochrony Środowiska"
SOURCE_HOME_URL = "https://powietrze.gios.gov.pl/pjp/current"
SOURCE_API_URL = "https://api.gios.gov.pl/pjp-api/v1/rest"
SOURCE_TERMS_URL = "https://powietrze.gios.gov.pl/pjp/content/terms_of_service"
INDEX_INFO_URL = "https://powietrze.gios.gov.pl/pjp/current"
WARSAW_TZ = ZoneInfo("Europe/Warsaw")

REFRESH_INTERVAL = timedelta(minutes=30)
FRESHNESS_THRESHOLD = timedelta(hours=3)
INVALIDATION_GRACE = timedelta(hours=2)
FUTURE_TOLERANCE = timedelta(minutes=10)
FETCH_TIMEOUT_SECONDS = 8.0
TOTAL_TIMEOUT_SECONDS = 15.0
MAX_RESPONSE_BYTES = 131_072
PAGE_SIZE = 200
MAX_PAGES = 3
MAX_CONCURRENT_REQUESTS = 3
HISTORY_WINDOW = timedelta(hours=24)
UNIT = "µg/m³"

Status = Literal["fresh", "stale", "unavailable"]
IndexStatus = Literal["fresh", "stale", "unavailable", "no_index"]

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
    measurement_type: str = "automatyczny"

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
STATIONS_BY_ID = {station.station_id: station for station in STATIONS}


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


@dataclass(frozen=True)
class ChannelSnapshot:
    sensor: SensorConfig
    reading: AirQualityReading | None
    status: Status
    latest_missing: bool
    last_attempt_at: datetime | None
    last_success_at: datetime | None
    retrieval_failed: bool
    unsupported: bool = False


@dataclass(frozen=True)
class IndexSnapshot:
    station: StationConfig
    index: AirQualityIndex | None
    status: IndexStatus
    last_attempt_at: datetime | None
    last_success_at: datetime | None
    retrieval_failed: bool


@dataclass(frozen=True)
class StationSnapshot:
    station: StationConfig
    channels: tuple[ChannelSnapshot, ...]
    index: IndexSnapshot
    available_channels: int


@dataclass(frozen=True)
class AirQualitySnapshot:
    stations: tuple[StationSnapshot, ...]
    last_attempt_at: datetime | None
    last_success_at: datetime | None
    storage_available: bool
    captured_at: datetime


@dataclass(frozen=True)
class AirQualityHistory:
    pollutant: str
    start: datetime
    end: datetime
    series: tuple[tuple[StationConfig, tuple[AirQualityReading, ...]], ...]
    storage_available: bool

    def coverage_for(self, station: StationConfig) -> HistoryCoverage:
        readings = next(
            (
                items
                for candidate, items in self.series
                if candidate.station_id == station.station_id
            ),
            (),
        )
        return build_coverage(
            [item.observed_at for item in readings],
            self.start,
            self.end,
            storage_available=self.storage_available,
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
    latest_valid = readings[-1].observed_at if readings else None
    latest_missing = not readings or (
        newest_upstream_at is not None
        and (latest_valid is None or newest_upstream_at > latest_valid)
    )
    return SensorSeries(
        readings=readings,
        invalidations=invalidations,
        newest_upstream_at=newest_upstream_at,
        latest_missing=latest_missing,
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
    latest_missing = False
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
        if page == 0 and isinstance(total_pages, int) and not isinstance(total_pages, bool):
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
        latest_missing = latest_missing or series.latest_missing
        if page + 1 >= pages:
            break

    merged = {item.observed_at: item for item in readings}
    ordered = tuple(sorted(merged.values(), key=lambda item: item.observed_at))
    valid_timestamps = set(merged)
    latest_valid = ordered[-1].observed_at if ordered else None
    return SensorSeries(
        readings=ordered,
        invalidations=tuple(sorted(set(invalidations) - valid_timestamps)),
        newest_upstream_at=newest,
        latest_missing=latest_missing
        or (newest is not None and (latest_valid is None or newest > latest_valid)),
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


def _status_for(
    *,
    observed_at: datetime | None,
    failed: bool,
    now: datetime,
    threshold: timedelta = FRESHNESS_THRESHOLD,
) -> Status:
    if observed_at is None:
        return "unavailable"
    age = now - observed_at
    if failed or age > threshold:
        return "stale"
    return "fresh"


@dataclass
class _ChannelState:
    station: StationConfig
    sensor: SensorConfig
    reading: AirQualityReading | None = None
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    failed: bool = False
    latest_missing: bool = False
    unsupported: bool = False


@dataclass
class _IndexState:
    station: StationConfig
    index: AirQualityIndex | None = None
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    failed: bool = False


@dataclass(frozen=True)
class _PublishedChannel:
    sensor: SensorConfig
    reading: AirQualityReading | None
    last_attempt_at: datetime | None
    last_success_at: datetime | None
    failed: bool
    latest_missing: bool
    unsupported: bool


@dataclass(frozen=True)
class _PublishedIndex:
    station: StationConfig
    index: AirQualityIndex | None
    last_attempt_at: datetime | None
    last_success_at: datetime | None
    failed: bool


@dataclass(frozen=True)
class _PublishedState:
    channels: tuple[_PublishedChannel, ...]
    indexes: tuple[_PublishedIndex, ...]
    last_attempt_at: datetime | None
    last_success_at: datetime | None
    storage_available: bool


class AirQualityService:
    """Single-process GIOŚ cache, persistence and bounded refresh coordinator."""

    def __init__(
        self,
        *,
        store: Any = None,
        sensor_fetcher: Callable[
            [StationConfig, SensorConfig, datetime], Awaitable[SensorSeries]
        ] = fetch_sensor_series,
        index_fetcher: Callable[
            [StationConfig, datetime], Awaitable[AirQualityIndex]
        ] = fetch_station_index,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        concurrency: int = MAX_CONCURRENT_REQUESTS,
    ) -> None:
        if store is None:
            from .storage import AirQualityStore

            store = AirQualityStore.from_env()
        self._store = store
        self._sensor_fetcher = sensor_fetcher
        self._index_fetcher = index_fetcher
        self._clock = clock
        self._schedule = RefreshSchedule(REFRESH_INTERVAL, monotonic)
        self._concurrency = max(1, concurrency)
        self._locks: dict[asyncio.AbstractEventLoop, asyncio.Lock] = {}
        self._channels = {
            (station.station_id, sensor.sensor_id): _ChannelState(station, sensor)
            for station in STATIONS
            for sensor in station.sensors
        }
        self._indexes = {station.station_id: _IndexState(station) for station in STATIONS}
        self._last_attempt_at: datetime | None = None
        self._last_success_at: datetime | None = None
        self._storage_available: bool | None = None
        self._last_write_failed = False
        self._cycle_storage_failed = False
        self._cycle_storage_ok = False
        self._published: _PublishedState | None = None
        self._started = False

    def _loop_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[loop] = lock
        return lock

    async def start(self) -> None:
        if self._started:
            return
        async with self._loop_lock():
            if self._started:
                return
            try:
                await asyncio.to_thread(self._restore)
            except Exception:
                self._set_storage_available(False)
                logger.warning("Air quality store unavailable; starting without restored data")
            self._publish()
            self._started = True

    def _restore(self) -> None:
        self._store.initialize()
        for state in self._channels.values():
            latest = self._store.latest(state.station.station_id, state.sensor.sensor_id)
            if latest is not None:
                state.reading = latest
        self._last_write_failed = False
        self._set_storage_available(True)

    def _set_storage_available(self, available: bool) -> None:
        if self._storage_available != available:
            if available:
                logger.info("Air quality storage is available")
            else:
                logger.warning("Air quality storage is unavailable")
        self._storage_available = available

    def now(self) -> datetime:
        return self._clock()

    def seconds_until_due(self) -> float:
        return self._schedule.seconds_until_due()

    async def refresh_if_due(self) -> bool:
        if not self._schedule.due():
            return False
        self._schedule.note_attempt()
        await self.refresh()
        return True

    async def refresh(self) -> None:
        await self.start()
        async with self._loop_lock():
            now = self._clock()
            self._last_attempt_at = now
            self._cycle_storage_failed = False
            self._cycle_storage_ok = False
            semaphore = asyncio.Semaphore(self._concurrency)
            tasks = [
                self._guarded(semaphore, lambda state=state: self._refresh_channel(state, now))
                for state in self._channels.values()
            ]
            tasks.extend(
                self._guarded(semaphore, lambda state=state: self._refresh_index(state, now))
                for state in self._indexes.values()
            )
            results = await asyncio.gather(*tasks, return_exceptions=True)
            if any(result is True for result in results):
                self._last_success_at = now
            if self._cycle_storage_failed:
                self._last_write_failed = True
                self._set_storage_available(False)
            elif self._cycle_storage_ok:
                self._last_write_failed = False
                self._set_storage_available(True)
            self._publish()

    def _publish(self) -> None:
        self._published = _PublishedState(
            channels=tuple(
                _PublishedChannel(
                    sensor=state.sensor,
                    reading=state.reading,
                    last_attempt_at=state.last_attempt_at,
                    last_success_at=state.last_success_at,
                    failed=state.failed,
                    latest_missing=state.latest_missing,
                    unsupported=state.unsupported,
                )
                for state in self._channels.values()
            ),
            indexes=tuple(
                _PublishedIndex(
                    station=state.station,
                    index=state.index,
                    last_attempt_at=state.last_attempt_at,
                    last_success_at=state.last_success_at,
                    failed=state.failed,
                )
                for state in self._indexes.values()
            ),
            last_attempt_at=self._last_attempt_at,
            last_success_at=self._last_success_at,
            storage_available=self._storage_available is not False,
        )

    async def _guarded(
        self,
        semaphore: asyncio.Semaphore,
        operation: Callable[[], Awaitable[bool]],
    ) -> bool:
        try:
            async with semaphore:
                return await operation()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unexpected air quality refresh failure")
            return False

    async def _refresh_channel(self, state: _ChannelState, now: datetime) -> bool:
        if state.unsupported:
            return False
        state.last_attempt_at = now
        try:
            series = await self._sensor_fetcher(state.station, state.sensor, now)
        except UnsupportedSensorError:
            state.unsupported = True
            state.failed = True
            logger.warning(
                "Mapped GIOŚ sensor %s is no longer available; update the station mapping",
                state.sensor.sensor_id,
            )
            return False
        except UpstreamError as exc:
            state.failed = True
            if exc.retry_after_seconds is not None:
                self._schedule.defer(exc.retry_after_seconds)
                logger.warning(
                    "GIOŚ throttled sensor %s; retrying after %.0fs",
                    state.sensor.sensor_id,
                    exc.retry_after_seconds,
                )
            else:
                logger.warning(
                    "GIOŚ sensor %s refresh failed: %s",
                    state.sensor.sensor_id,
                    exc,
                )
            return False
        except Exception:
            state.failed = True
            logger.warning("GIOŚ sensor %s refresh failed", state.sensor.sensor_id, exc_info=True)
            return False

        if series.readings or series.invalidations:
            try:
                await asyncio.to_thread(
                    self._store.save_batch,
                    state.station.station_id,
                    state.sensor.sensor_id,
                    series.readings,
                    series.invalidations,
                    retrieved_at=now,
                )
            except Exception:
                was_available = self._storage_available is not False
                self._cycle_storage_failed = True
                if was_available:
                    logger.exception(
                        "Failed to persist GIOŚ sensor %s; keeping valid data in memory",
                        state.sensor.sensor_id,
                    )
                else:
                    logger.debug("GIOŚ persistence still unavailable")
            else:
                self._cycle_storage_ok = True

        latest = series.readings[-1] if series.readings else None
        if latest is not None and (
            state.reading is None or latest.observed_at >= state.reading.observed_at
        ):
            state.reading = latest
        if state.reading is not None and state.reading.observed_at in set(series.invalidations):
            try:
                replacement = await asyncio.to_thread(
                    self._store.latest,
                    state.station.station_id,
                    state.sensor.sensor_id,
                )
            except Exception:
                replacement = None
                self._cycle_storage_failed = True
                logger.debug(
                    "Failed to reload GIOŚ sensor %s after invalidation",
                    state.sensor.sensor_id,
                    exc_info=True,
                )
            state.reading = replacement
        state.latest_missing = series.latest_missing
        state.failed = False
        state.last_success_at = now
        return True

    async def _refresh_index(self, state: _IndexState, now: datetime) -> bool:
        state.last_attempt_at = now
        try:
            index = await self._index_fetcher(state.station, now)
        except UpstreamError as exc:
            state.failed = True
            if exc.retry_after_seconds is not None:
                self._schedule.defer(exc.retry_after_seconds)
                logger.warning(
                    "GIOŚ throttled index %s; retrying after %.0fs",
                    state.station.station_id,
                    exc.retry_after_seconds,
                )
            else:
                logger.warning(
                    "GIOŚ index %s refresh failed: %s",
                    state.station.station_id,
                    exc,
                )
            return False
        except Exception:
            state.failed = True
            logger.warning("GIOŚ index %s refresh failed", state.station.station_id, exc_info=True)
            return False

        state.index = index
        state.failed = False
        state.last_success_at = now
        return True

    async def snapshot(self) -> AirQualitySnapshot:
        await self.start()
        now = self._clock()
        published = self._published
        if published is None:
            published = _PublishedState((), (), None, None, True)
        channels_by_sensor = {channel.sensor.sensor_id: channel for channel in published.channels}
        indexes_by_station = {index.station.station_id: index for index in published.indexes}
        stations: list[StationSnapshot] = []
        for station in STATIONS:
            channels = tuple(
                self._channel_snapshot(channels_by_sensor[sensor.sensor_id], now)
                for sensor in station.sensors
                if sensor.sensor_id in channels_by_sensor
            )
            index = self._index_snapshot(indexes_by_station[station.station_id], now)
            stations.append(
                StationSnapshot(
                    station=station,
                    channels=channels,
                    index=index,
                    available_channels=sum(
                        1 for channel in channels if channel.reading is not None
                    ),
                )
            )
        return AirQualitySnapshot(
            stations=tuple(stations),
            last_attempt_at=published.last_attempt_at,
            last_success_at=published.last_success_at,
            storage_available=published.storage_available,
            captured_at=now,
        )

    def _channel_snapshot(self, state: _PublishedChannel, now: datetime) -> ChannelSnapshot:
        observed_at = state.reading.observed_at if state.reading is not None else None
        return ChannelSnapshot(
            sensor=state.sensor,
            reading=state.reading,
            status=_status_for(observed_at=observed_at, failed=state.failed, now=now),
            latest_missing=state.latest_missing,
            last_attempt_at=state.last_attempt_at,
            last_success_at=state.last_success_at,
            retrieval_failed=state.failed,
            unsupported=state.unsupported,
        )

    def _index_snapshot(self, state: _PublishedIndex, now: datetime) -> IndexSnapshot:
        index = state.index
        if index is None:
            status: IndexStatus = "unavailable"
        elif not index.available:
            status = "no_index"
        else:
            status = _status_for(
                observed_at=index.calculated_at,
                failed=state.failed,
                now=now,
            )
        return IndexSnapshot(
            station=state.station,
            index=index,
            status=status,
            last_attempt_at=state.last_attempt_at,
            last_success_at=state.last_success_at,
            retrieval_failed=state.failed,
        )

    async def history(
        self,
        pollutant: str,
        start: datetime,
        end: datetime,
    ) -> AirQualityHistory:
        if pollutant not in POLLUTANTS:
            raise ValueError("Unsupported pollutant")
        if start.tzinfo is None or end.tzinfo is None:
            raise ValueError("History window must be timezone-aware")
        start = start.astimezone(UTC)
        end = end.astimezone(UTC)
        if end <= start or end - start > HISTORY_WINDOW:
            raise ValueError("History window must be bounded to 24 hours")
        await self.start()
        series: list[tuple[StationConfig, tuple[AirQualityReading, ...]]] = []
        storage_available = True
        for station in STATIONS:
            sensor = station.sensor_for(pollutant)
            if sensor is None:
                continue
            try:
                readings = await asyncio.to_thread(
                    self._store.history,
                    start,
                    end,
                    station.station_id,
                    sensor.sensor_id,
                )
            except Exception:
                storage_available = False
                if self._storage_available is not False:
                    logger.exception(
                        "Failed to read GIOŚ history for station %s", station.station_id
                    )
                else:
                    logger.debug("GIOŚ history storage still unavailable")
                readings = []
            series.append((station, tuple(readings)))
        if not self._last_write_failed:
            self._set_storage_available(storage_available)
        return AirQualityHistory(
            pollutant=pollutant,
            start=start,
            end=end,
            series=tuple(series),
            storage_available=storage_available,
        )

    def health(self) -> dict[str, str]:
        storage = "ok" if self._storage_available is not False else "unavailable"
        if self._last_success_at is None:
            provider = "pending" if self._last_attempt_at is None else "unavailable"
        elif any(state.failed for state in self._channels.values()) or any(
            state.failed for state in self._indexes.values()
        ):
            provider = "degraded"
        else:
            provider = "ok"
        return {"storage": storage, "provider": provider}


def _measurement_to_api(channel: ChannelSnapshot, now: datetime) -> dict[str, Any]:
    spec = POLLUTANTS[channel.sensor.pollutant]
    reading = channel.reading
    age_minutes = (
        max(int((now - reading.observed_at).total_seconds() // 60), 0)
        if reading is not None
        else None
    )
    interval_start = (
        reading.observed_at - timedelta(minutes=channel.sensor.averaging_minutes)
        if reading is not None
        else None
    )
    return {
        "pollutant": spec.key,
        "label": spec.label,
        "name": spec.name,
        "value": reading.value if reading is not None else None,
        "unit": reading.unit if reading is not None else UNIT,
        "averaging_minutes": channel.sensor.averaging_minutes,
        "observed_at": format_local_iso(reading.observed_at) if reading is not None else None,
        "interval": (
            {
                "start": format_local_iso(interval_start),
                "end": format_local_iso(reading.observed_at),
                "minutes": channel.sensor.averaging_minutes,
            }
            if reading is not None and interval_start is not None
            else None
        ),
        "source_timestamp": reading.source_timestamp if reading is not None else None,
        "retrieved_at": format_utc_iso(reading.retrieved_at) if reading is not None else None,
        "age_minutes": age_minutes,
        "status": channel.status,
        "latest_missing": channel.latest_missing,
        "retrieval_failed": channel.retrieval_failed,
        "unsupported": channel.unsupported,
        "last_attempt_at": format_utc_iso(channel.last_attempt_at),
        "last_success_at": format_utc_iso(channel.last_success_at),
        "sensor": {"id": channel.sensor.sensor_id, "code": channel.sensor.sensor_code},
    }


def _index_to_api(channel: IndexSnapshot) -> dict[str, Any]:
    index = channel.index
    category_key = None
    if index is not None:
        category_key = INDEX_CATEGORIES.get(index.category, ("none", index.category))[0]
    return {
        "available": bool(index is not None and index.available),
        "status": channel.status,
        "category": index.category if index is not None else "Brak indeksu",
        "category_key": category_key or "none",
        "value": index.value if index is not None else None,
        "calculated_at": (
            format_local_iso(index.calculated_at)
            if index is not None and index.calculated_at is not None
            else None
        ),
        "source_data_at": (
            format_local_iso(index.source_data_at)
            if index is not None and index.source_data_at is not None
            else None
        ),
        "retrieved_at": (format_utc_iso(index.retrieved_at) if index is not None else None),
        "critical_pollutant": (
            {
                "code": index.critical_pollutant_code,
                "label": index.critical_pollutant_label,
            }
            if index is not None and index.critical_pollutant_code is not None
            else None
        ),
        "pollutants": {
            item.pollutant: {
                "value": item.value,
                "category": item.category,
                "category_key": INDEX_CATEGORIES.get(item.category, ("none", item.category))[0],
                "calculated_at": format_local_iso(item.calculated_at),
                "source_data_at": format_local_iso(item.source_data_at),
            }
            for item in (index.pollutant_indices if index is not None else ())
        },
        "retrieval_failed": channel.retrieval_failed,
        "last_attempt_at": format_utc_iso(channel.last_attempt_at),
        "last_success_at": format_utc_iso(channel.last_success_at),
    }


def snapshot_to_api(snapshot: AirQualitySnapshot) -> dict[str, Any]:
    now = snapshot.captured_at
    stations = []
    for station_snapshot in snapshot.stations:
        station = station_snapshot.station
        configured = set(station.pollutants)
        stations.append(
            {
                "id": station.station_id,
                "code": station.code,
                "name": station.name,
                "short_name": station.short_name,
                "address": station.address,
                "type": {
                    "code": station.station_type,
                    "label": station.station_type_label,
                    "area": station.area_type,
                    "area_label": station.area_type_label,
                },
                "elevation_m": station.elevation_m,
                "coordinates": {
                    "latitude": station.latitude,
                    "longitude": station.longitude,
                },
                "source_url": station.info_url,
                "supported_pollutants": [
                    {"key": key, "label": POLLUTANTS[key].label}
                    for key in POLLUTANT_ORDER
                    if key in configured
                ],
                "unsupported_pollutants": [
                    {"key": key, "label": POLLUTANTS[key].label}
                    for key in POLLUTANT_ORDER
                    if key not in configured
                ],
                "coverage": {
                    "status": (
                        "unavailable"
                        if station_snapshot.available_channels == 0
                        else "complete"
                        if all(channel.status == "fresh" for channel in station_snapshot.channels)
                        else "partial"
                    ),
                    "available_channels": station_snapshot.available_channels,
                    "fresh_channels": sum(
                        1 for channel in station_snapshot.channels if channel.status == "fresh"
                    ),
                    "configured_channels": len(station.sensors),
                },
                "index": _index_to_api(station_snapshot.index),
                "measurements": [
                    _measurement_to_api(channel, now) for channel in station_snapshot.channels
                ],
            }
        )
    available = sum(station["coverage"]["available_channels"] for station in stations)
    fresh = sum(station["coverage"]["fresh_channels"] for station in stations)
    configured = sum(station["coverage"]["configured_channels"] for station in stations)
    overall_status = (
        "unavailable" if available == 0 else "complete" if fresh == configured else "partial"
    )
    return {
        "status": overall_status,
        "source": {
            "name": SOURCE_NAME,
            "full_name": SOURCE_SHORT_NAME,
            "url": SOURCE_HOME_URL,
            "api_url": SOURCE_API_URL,
            "terms_url": SOURCE_TERMS_URL,
        },
        "timezone": "Europe/Warsaw",
        "units": {"concentration": UNIT},
        "freshness_threshold_minutes": int(FRESHNESS_THRESHOLD.total_seconds() // 60),
        "storage": {"status": "ok" if snapshot.storage_available else "unavailable"},
        "last_attempt_at": format_utc_iso(snapshot.last_attempt_at),
        "last_success_at": format_utc_iso(snapshot.last_success_at),
        "stations": stations,
    }


def _history_coverage_to_api(coverage: HistoryCoverage) -> dict[str, Any]:
    return {
        "status": coverage.status,
        "expected_interval_minutes": coverage.expected_interval_minutes,
        "expected_observations": coverage.expected_observations,
        "observed_observations": coverage.observed_observations,
        "first_observed_at": (
            format_local_iso(coverage.first_observed_at)
            if coverage.first_observed_at is not None
            else None
        ),
        "last_observed_at": (
            format_local_iso(coverage.last_observed_at)
            if coverage.last_observed_at is not None
            else None
        ),
        "missing_at_start": coverage.missing_at_start,
        "missing_at_end": coverage.missing_at_end,
        "gaps": [
            {
                "start": format_local_iso(gap.start),
                "end": format_local_iso(gap.end),
                "duration_minutes": gap.duration_minutes,
            }
            for gap in coverage.gaps
        ],
        "is_complete": coverage.is_complete,
    }


def history_to_api(history: AirQualityHistory) -> dict[str, Any]:
    spec = POLLUTANTS[history.pollutant]
    stations = []
    for station, readings in history.series:
        coverage = history.coverage_for(station)
        stations.append(
            {
                "id": station.station_id,
                "code": station.code,
                "name": station.name,
                "short_name": station.short_name,
                "supported": True,
                "coverage": _history_coverage_to_api(coverage),
                "observations": [
                    {
                        "observed_at": format_local_iso(reading.observed_at),
                        "source_timestamp": reading.source_timestamp,
                        "value": reading.value,
                        "unit": reading.unit,
                        "retrieved_at": format_utc_iso(reading.retrieved_at),
                    }
                    for reading in readings
                ],
            }
        )
    return {
        "pollutant": {
            "key": spec.key,
            "label": spec.label,
            "name": spec.name,
            "unit": UNIT,
            "averaging_minutes": 60,
        },
        "source": {
            "name": SOURCE_NAME,
            "full_name": SOURCE_SHORT_NAME,
            "url": SOURCE_HOME_URL,
            "terms_url": SOURCE_TERMS_URL,
        },
        "timezone": "Europe/Warsaw",
        "storage": {"status": "ok" if history.storage_available else "unavailable"},
        "window": {
            "start": format_utc_iso(history.start),
            "end": format_utc_iso(history.end),
            "hours": int((history.end - history.start).total_seconds() // 3600),
        },
        "stations": stations,
    }
