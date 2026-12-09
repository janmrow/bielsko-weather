"""GIOŚ service lifecycle, atomic publication and public serialization."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from .formatting import format_local_iso, format_utc_iso
from .gios import (
    INDEX_CATEGORIES,
    POLLUTANT_ORDER,
    POLLUTANTS,
    SOURCE_API_URL,
    SOURCE_HOME_URL,
    SOURCE_NAME,
    SOURCE_SHORT_NAME,
    SOURCE_TERMS_URL,
    STATIONS,
    UNIT,
    AirQualityIndex,
    AirQualityReading,
    SensorConfig,
    SensorSeries,
    StationConfig,
    UnsupportedSensorError,
    fetch_sensor_series,
    fetch_station_index,
)
from .history import HistoryCoverage, build_coverage
from .http import UpstreamError
from .refresh import RefreshSchedule
from .storage import AirQualityStore

logger = logging.getLogger(__name__)

REFRESH_INTERVAL = timedelta(minutes=30)
FRESHNESS_THRESHOLD = timedelta(hours=3)
# GIOŚ current series cover roughly three days. Keeping unpersisted
# invalidations for the same window is bounded by construction and lets a
# later successful cycle reconcile them without a journal.
PENDING_INVALIDATION_MAX_AGE = timedelta(days=3)
MAX_CONCURRENT_REQUESTS = 3
HISTORY_WINDOW = timedelta(hours=24)

Status = Literal["fresh", "stale", "unavailable"]
IndexStatus = Literal["fresh", "stale", "unavailable", "no_index"]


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


def _latest_valid_reading(
    candidates: Iterable[AirQualityReading | None],
    invalidations: Mapping[datetime, datetime],
) -> AirQualityReading | None:
    """Choose the newest reading that is not authoritatively invalidated.

    A valid correction with a newer retrieval timestamp supersedes an older
    invalidation for the same hour. Equal timestamps are treated as invalidated
    because an authoritative null and a value for one hour must not both win.
    """
    by_timestamp: dict[datetime, AirQualityReading] = {}
    for candidate in candidates:
        if candidate is None:
            continue
        invalidated_at = invalidations.get(candidate.observed_at)
        if invalidated_at is not None and invalidated_at >= candidate.retrieved_at:
            continue
        existing = by_timestamp.get(candidate.observed_at)
        if existing is None or candidate.retrieved_at > existing.retrieved_at:
            by_timestamp[candidate.observed_at] = candidate
    if not by_timestamp:
        return None
    return max(by_timestamp.values(), key=lambda item: item.observed_at)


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
    # observed_at -> retrieved_at of authoritative invalidations that could not
    # be written yet. They still govern in-memory reads and are retried later.
    pending_invalidations: dict[datetime, datetime] = field(default_factory=dict)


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
    # (station_id, sensor_id, observed_at) for invalidations not persisted yet.
    invalidated: frozenset[tuple[int, int, datetime]] = frozenset()


class AirQualityService:
    """Single-process GIOŚ cache, persistence and bounded refresh coordinator."""

    def __init__(
        self,
        *,
        store: AirQualityStore | None = None,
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
            invalidated=frozenset(
                (state.station.station_id, state.sensor.sensor_id, observed_at)
                for state in self._channels.values()
                for observed_at in state.pending_invalidations
            ),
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

        cutoff = now - PENDING_INVALIDATION_MAX_AGE
        invalidated = {
            observed_at: retrieved_at
            for observed_at, retrieved_at in state.pending_invalidations.items()
            if observed_at >= cutoff
        }
        for observed_at in series.invalidations:
            if observed_at >= cutoff:
                invalidated[observed_at] = now

        # A valid correction with a newer retrieval clears an invalidation for
        # the same hour. This mirrors the storage upsert rule and keeps the
        # in-memory state from hiding a correction that is already trustworthy.
        for item in series.readings:
            invalidated_at = invalidated.get(item.observed_at)
            if invalidated_at is not None and item.retrieved_at > invalidated_at:
                del invalidated[item.observed_at]

        attempted = bool(series.readings or invalidated)
        persisted = False
        if attempted:
            try:
                await asyncio.to_thread(
                    self._store.save_batch,
                    state.station.station_id,
                    state.sensor.sensor_id,
                    series.readings,
                    sorted(invalidated.items()),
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
                persisted = True
                self._cycle_storage_ok = True

        # Publication must not depend on whether the write succeeded. The
        # current series and the in-memory state are the only trusted sources;
        # never reload the stale database row that the invalidation targets.
        state.reading = _latest_valid_reading(
            (state.reading, *series.readings),
            invalidated,
        )
        state.pending_invalidations = {} if persisted or not attempted else dict(invalidated)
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
            published = _PublishedState((), (), None, None)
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
            # Measurements and indices stay atomic in the published snapshot,
            # while storage health reflects the latest read/write outcome even
            # between provider collection cycles.
            storage_available=self._storage_available is not False,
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
        invalidated_at_start = self._published_invalidations() | self._pending_invalidations()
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
            # A write may have failed, leaving a stale invalidated row in
            # SQLite. Pending invalidations still govern what may be shown.
            # This filter is lock-free: a successful commit landing between the
            # DB read and this check can affect at most one in-flight response;
            # the repeatable write-failure path is the one that must stay closed.
            invalidated = (
                invalidated_at_start
                | self._published_invalidations()
                | self._pending_invalidations()
            )
            readings = [
                item
                for item in readings
                if (station.station_id, sensor.sensor_id, item.observed_at) not in invalidated
            ]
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

    def _published_invalidations(self) -> frozenset[tuple[int, int, datetime]]:
        published = self._published
        return published.invalidated if published is not None else frozenset()

    def _pending_invalidations(self) -> frozenset[tuple[int, int, datetime]]:
        # Channel refresh updates this state before the cycle-level publication.
        # Reading it synchronously in the event loop closes the small window in
        # which a history request could otherwise see an already-invalidated row.
        return frozenset(
            (state.station.station_id, state.sensor.sensor_id, observed_at)
            for state in self._channels.values()
            for observed_at in state.pending_invalidations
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
