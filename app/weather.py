from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

from .http import UpstreamError, fetch_json
from .refresh import RefreshSchedule

logger = logging.getLogger(__name__)

STATION_ID = "12600"
STATION_NAME = "Bielsko-Biała"
SOURCE_NAME = "IMGW-PIB"
SOURCE_URL = "https://danepubliczne.imgw.pl/api/data/synop/id/12600"
SOURCE_HOME_URL = "https://danepubliczne.imgw.pl/"
WARSAW_TZ = ZoneInfo("Europe/Warsaw")

REFRESH_INTERVAL = timedelta(minutes=10)
FRESHNESS_THRESHOLD = timedelta(minutes=90)
FETCH_TIMEOUT_SECONDS = 5.0
TOTAL_TIMEOUT_SECONDS = 10.0
MAX_RESPONSE_BYTES = 32_768
FUTURE_TOLERANCE = timedelta(minutes=10)

Status = Literal["fresh", "stale", "unavailable"]

_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

UNITS = {
    "temperature_c": "°C",
    "relative_humidity_pct": "%",
    "wind_speed_kmh": "km/h",
    "wind_direction_deg": "°",
    "pressure_hpa": "hPa",
    "precipitation_mm": "mm",
}

_COMPASS_POINTS = (
    ("N", "północny"),
    ("NNE", "północno-północno-wschodni"),
    ("NE", "północno-wschodni"),
    ("ENE", "wschodnio-północno-wschodni"),
    ("E", "wschodni"),
    ("ESE", "wschodnio-południowo-wschodni"),
    ("SE", "południowo-wschodni"),
    ("SSE", "południowo-południowo-wschodni"),
    ("S", "południowy"),
    ("SSW", "południowo-południowo-zachodni"),
    ("SW", "południowo-zachodni"),
    ("WSW", "zachodnio-południowo-zachodni"),
    ("W", "zachodni"),
    ("WNW", "zachodnio-północno-zachodni"),
    ("NW", "północno-zachodni"),
    ("NNW", "północno-północno-zachodni"),
)


class ObservationArchive(Protocol):
    def initialize(self) -> None: ...

    def save(self, observation: Observation) -> None: ...

    def latest(self) -> Observation | None: ...

    def history(self, start: datetime, end: datetime) -> list[Observation]: ...


@dataclass(frozen=True)
class Observation:
    temperature_c: float
    observed_at: datetime
    fetched_at: datetime
    relative_humidity_pct: float | None = None
    wind_speed_kmh: float | None = None
    wind_direction_deg: float | None = None
    pressure_hpa: float | None = None
    precipitation_mm: float | None = None

    @property
    def wind_direction_compass(self) -> str | None:
        if self.wind_direction_deg is None:
            return None
        index = int((self.wind_direction_deg + 11.25) // 22.5) % len(_COMPASS_POINTS)
        return _COMPASS_POINTS[index][0]

    @property
    def wind_direction_label(self) -> str | None:
        if self.wind_direction_deg is None:
            return None
        index = int((self.wind_direction_deg + 11.25) // 22.5) % len(_COMPASS_POINTS)
        return _COMPASS_POINTS[index][1]


@dataclass(frozen=True)
class WeatherSnapshot:
    temperature_c: float | None
    observed_at: datetime | None
    fetched_at: datetime | None
    status: Status
    relative_humidity_pct: float | None = None
    wind_speed_kmh: float | None = None
    wind_direction_deg: float | None = None
    pressure_hpa: float | None = None
    precipitation_mm: float | None = None
    station_id: str = STATION_ID
    station_name: str = STATION_NAME
    source_name: str = SOURCE_NAME
    source_url: str = SOURCE_URL
    timezone: str = "Europe/Warsaw"

    @property
    def wind_direction_compass(self) -> str | None:
        if self.wind_direction_deg is None:
            return None
        index = int((self.wind_direction_deg + 11.25) // 22.5) % len(_COMPASS_POINTS)
        return _COMPASS_POINTS[index][0]

    @property
    def wind_direction_label(self) -> str | None:
        if self.wind_direction_deg is None:
            return None
        index = int((self.wind_direction_deg + 11.25) // 22.5) % len(_COMPASS_POINTS)
        return _COMPASS_POINTS[index][1]


def utc_now() -> datetime:
    return datetime.now(UTC)


async def fetch_imgw_synop(*, transport: Any = None) -> dict[str, Any]:
    """Fetch the fixed public IMGW endpoint. No user input reaches this URL."""
    payload = await fetch_json(
        SOURCE_URL,
        timeout_seconds=FETCH_TIMEOUT_SECONDS,
        total_timeout_seconds=TOTAL_TIMEOUT_SECONDS,
        max_bytes=MAX_RESPONSE_BYTES,
        transport=transport,
    )
    if not isinstance(payload, dict):
        raise ValueError("Unexpected IMGW response shape")
    return payload


def _parse_temperature(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError("Missing temperature")

    if isinstance(value, int | float):
        temperature = float(value)
    elif isinstance(value, str) and value.strip():
        try:
            temperature = float(value.strip().replace(",", "."))
        except ValueError as exc:
            raise ValueError("Malformed temperature") from exc
    else:
        raise ValueError("Missing temperature")

    if not math.isfinite(temperature) or not -100.0 <= temperature <= 100.0:
        raise ValueError("Temperature outside supported range")
    return temperature + 0.0


def _parse_optional_measurement(
    value: Any,
    *,
    minimum: float,
    maximum: float,
    scale: float = 1.0,
) -> float | None:
    """Parse one optional measurement without invalidating the observation."""
    if value is None or isinstance(value, bool):
        return None

    if isinstance(value, int | float):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text.replace(",", "."))
        except ValueError:
            return None
    else:
        return None

    if not math.isfinite(number) or not minimum <= number <= maximum:
        return None

    scaled = number * scale
    return scaled + 0.0


def _parse_hour(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("Malformed observation hour")
    if isinstance(value, int):
        hour = value
    elif isinstance(value, str) and value.strip().isdigit():
        hour = int(value.strip())
    else:
        raise ValueError("Malformed observation hour")

    if not 0 <= hour <= 23:
        raise ValueError("Observation hour outside 0-23")
    return hour


def _parse_observation(payload: dict[str, Any], fetched_at: datetime) -> Observation:
    if str(payload.get("id_stacji", "")).strip() != STATION_ID:
        raise ValueError("Unexpected IMGW station")

    date_value = payload.get("data_pomiaru")
    if not isinstance(date_value, str) or not _DATE_PATTERN.fullmatch(date_value):
        raise ValueError("Malformed observation date")

    try:
        observed_at = datetime.fromisoformat(date_value).replace(
            hour=_parse_hour(payload.get("godzina_pomiaru")),
            tzinfo=UTC,
        )
    except ValueError as exc:
        raise ValueError("Malformed observation timestamp") from exc

    if observed_at > fetched_at + FUTURE_TOLERANCE:
        raise ValueError("Observation timestamp is in the future")

    wind_direction = _parse_optional_measurement(
        payload.get("kierunek_wiatru"),
        minimum=0.0,
        maximum=360.0,
    )
    if wind_direction is not None:
        wind_direction %= 360.0

    return Observation(
        temperature_c=_parse_temperature(payload.get("temperatura")),
        observed_at=observed_at,
        fetched_at=fetched_at,
        relative_humidity_pct=_parse_optional_measurement(
            payload.get("wilgotnosc_wzgledna"),
            minimum=0.0,
            maximum=100.0,
        ),
        # IMGW reports wind speed in m/s. The public API does not document the
        # averaging period, so it is presented as a measurement, not a gust.
        wind_speed_kmh=_parse_optional_measurement(
            payload.get("predkosc_wiatru"),
            minimum=0.0,
            maximum=120.0,
            scale=3.6,
        ),
        wind_direction_deg=wind_direction,
        pressure_hpa=_parse_optional_measurement(
            payload.get("cisnienie"),
            minimum=800.0,
            maximum=1100.0,
        ),
        # The accumulation period of suma_opadu is not documented by IMGW.
        # Keep the raw millimetre value and label it neutrally in presentation.
        precipitation_mm=_parse_optional_measurement(
            payload.get("suma_opadu"),
            minimum=0.0,
            maximum=500.0,
        ),
    )


class WeatherService:
    """Single-process cache and refresh guard for the current observation."""

    def __init__(
        self,
        *,
        store: ObservationArchive | None = None,
        fetch_json: Callable[[], Awaitable[dict[str, Any]]] = fetch_imgw_synop,
        clock: Callable[[], datetime] = utc_now,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if store is None:
            # Imported lazily to keep storage and observation modules independent.
            from .storage import ObservationStore

            store = ObservationStore.from_env()

        self._store = store
        self._fetch_json = fetch_json
        self._clock = clock
        self._schedule = RefreshSchedule(REFRESH_INTERVAL, monotonic)
        # asyncio locks bind to one event loop. A lock per loop keeps the
        # service reusable by test clients while preserving stampede protection
        # in the single event loop used by the deployed uvicorn process.
        self._locks: dict[asyncio.AbstractEventLoop, asyncio.Lock] = {}
        self._observation: Observation | None = None
        self._last_attempt_at: datetime | None = None
        self._last_refresh_failed = False
        self._storage_available: bool | None = None
        self._last_write_failed = False
        self._started = False

    def _loop_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[loop] = lock
        return lock

    async def start(self) -> None:
        """Initialize storage and restore the latest persisted observation once."""
        if self._started:
            return

        async with self._loop_lock():
            if self._started:
                return
            try:
                await asyncio.to_thread(self._store.initialize)
                latest = await asyncio.to_thread(self._store.latest)
            except Exception:
                self._set_storage_available(False)
                logger.exception("Observation store unavailable; starting without restored history")
            else:
                self._last_write_failed = False
                self._set_storage_available(True)
                if latest is not None and (
                    self._observation is None or latest.observed_at > self._observation.observed_at
                ):
                    self._observation = latest
            self._started = True

    async def get_current(self) -> WeatherSnapshot:
        """Refresh when due, then return a snapshot. HTTP handlers must use snapshot()."""
        await self.start()
        await self._refresh_if_due()
        return await self.snapshot()

    async def refresh_if_due(self) -> bool:
        await self.start()
        return await self._refresh_if_due()

    async def refresh(self) -> None:
        """Unconditionally refresh. Owned by the background collector and tests."""
        await self.start()
        async with self._loop_lock():
            await self._refresh(self._clock())

    async def _refresh_if_due(self) -> bool:
        async with self._loop_lock():
            if not self._schedule.due():
                return False
            self._schedule.note_attempt()
            await self._refresh(self._clock())
            return True

    async def snapshot(self) -> WeatherSnapshot:
        """Return the last accepted observation without network or refresh locks."""
        await self.start()
        return self._snapshot(self._clock())

    def seconds_until_due(self) -> float:
        return self._schedule.seconds_until_due()

    def now(self) -> datetime:
        return self._clock()

    def _set_storage_available(self, available: bool) -> None:
        if self._storage_available != available:
            if available:
                logger.info("Weather storage is available")
            else:
                logger.warning("Weather storage is unavailable")
        self._storage_available = available

    def health(self) -> dict[str, str]:
        storage = "ok" if self._storage_available is not False else "unavailable"
        if self._observation is None:
            provider = "pending" if self._last_attempt_at is None else "unavailable"
        elif self._last_refresh_failed:
            provider = "degraded"
        else:
            provider = "ok"
        return {"storage": storage, "provider": provider}

    async def read_history(self, start: datetime, end: datetime) -> list[Observation]:
        await self.start()
        try:
            observations = await asyncio.to_thread(self._store.history, start, end)
        except Exception:
            self._set_storage_available(False)
            raise
        if not self._last_write_failed:
            self._set_storage_available(True)
        return observations

    async def _refresh(self, now: datetime) -> None:
        self._last_attempt_at = now
        try:
            payload = await self._fetch_json()
            candidate = _parse_observation(payload, self._clock())
        except UpstreamError as exc:
            logger.warning("IMGW refresh failed; keeping cached data: %s", exc)
            if exc.retry_after_seconds is not None:
                self._schedule.defer(exc.retry_after_seconds)
            self._last_refresh_failed = True
            return
        except Exception:
            logger.warning("IMGW refresh failed; keeping cached data", exc_info=True)
            self._last_refresh_failed = True
            return

        if self._observation is not None:
            if candidate.observed_at < self._observation.observed_at:
                logger.warning("IMGW returned an older observation; keeping cached data")
                self._last_refresh_failed = True
                # A valid older observation may still fill a history gap, but it
                # must never replace the current snapshot.
                await self._persist(candidate)
                return
            if (
                candidate.observed_at == self._observation.observed_at
                and candidate.fetched_at < self._observation.fetched_at
            ):
                logger.warning(
                    "IMGW returned an older retrieval for an existing observation; "
                    "keeping the newer cached record"
                )
                return

        self._observation = candidate
        self._last_refresh_failed = False
        await self._persist(candidate)

    async def _persist(self, observation: Observation) -> None:
        try:
            await asyncio.to_thread(self._store.save, observation)
        except Exception:
            was_available = self._storage_available is not False
            self._last_write_failed = True
            self._set_storage_available(False)
            if was_available:
                logger.exception(
                    "Failed to persist IMGW observation; keeping the valid observation in memory"
                )
            else:
                logger.debug("IMGW persistence still unavailable")
        else:
            self._last_write_failed = False
            self._set_storage_available(True)

    def _snapshot(self, now: datetime) -> WeatherSnapshot:
        if self._observation is None:
            return WeatherSnapshot(
                temperature_c=None,
                observed_at=None,
                fetched_at=None,
                status="unavailable",
            )

        age = now - self._observation.observed_at
        status: Status = (
            "stale" if self._last_refresh_failed or age > FRESHNESS_THRESHOLD else "fresh"
        )
        observation = self._observation
        return WeatherSnapshot(
            temperature_c=observation.temperature_c,
            observed_at=observation.observed_at,
            fetched_at=observation.fetched_at,
            status=status,
            relative_humidity_pct=observation.relative_humidity_pct,
            wind_speed_kmh=observation.wind_speed_kmh,
            wind_direction_deg=observation.wind_direction_deg,
            pressure_hpa=observation.pressure_hpa,
            precipitation_mm=observation.precipitation_mm,
        )


def snapshot_to_api(snapshot: WeatherSnapshot) -> dict[str, Any]:
    observed_at = (
        snapshot.observed_at.astimezone(WARSAW_TZ).isoformat()
        if snapshot.observed_at is not None
        else None
    )
    fetched_at = (
        snapshot.fetched_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
        if snapshot.fetched_at is not None
        else None
    )
    return {
        "station": {
            "id": snapshot.station_id,
            "name": snapshot.station_name,
        },
        "source": {
            "name": snapshot.source_name,
            "url": snapshot.source_url,
        },
        "temperature_c": snapshot.temperature_c,
        "relative_humidity_pct": snapshot.relative_humidity_pct,
        "wind_speed_kmh": snapshot.wind_speed_kmh,
        "wind_direction_deg": snapshot.wind_direction_deg,
        "wind_direction_compass": snapshot.wind_direction_compass,
        "wind_direction_label": snapshot.wind_direction_label,
        "pressure_hpa": snapshot.pressure_hpa,
        "precipitation_mm": snapshot.precipitation_mm,
        "observed_at": observed_at,
        "fetched_at": fetched_at,
        "timezone": snapshot.timezone,
        "status": snapshot.status,
        "units": UNITS,
    }
