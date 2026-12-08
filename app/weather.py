from __future__ import annotations

import asyncio
import logging
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx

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
MAX_RESPONSE_BYTES = 32_768
FUTURE_TOLERANCE = timedelta(minutes=10)

Status = Literal["fresh", "stale", "unavailable"]

_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_UA = "BielskoWeather/0.1"


@dataclass(frozen=True)
class Observation:
    temperature_c: float
    observed_at: datetime
    fetched_at: datetime


@dataclass(frozen=True)
class WeatherSnapshot:
    temperature_c: float | None
    observed_at: datetime | None
    fetched_at: datetime | None
    status: Status
    station_id: str = STATION_ID
    station_name: str = STATION_NAME
    source_name: str = SOURCE_NAME
    source_url: str = SOURCE_URL
    timezone: str = "Europe/Warsaw"


def utc_now() -> datetime:
    return datetime.now(UTC)


async def fetch_imgw_synop() -> dict[str, Any]:
    """Fetch the fixed public IMGW endpoint. No user input reaches this URL."""
    timeout = httpx.Timeout(FETCH_TIMEOUT_SECONDS)
    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        headers={"User-Agent": _UA},
    ) as client:
        response = await client.get(SOURCE_URL)
        response.raise_for_status()
        if len(response.content) > MAX_RESPONSE_BYTES:
            raise ValueError("IMGW response is unexpectedly large")
        payload = response.json()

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

    return Observation(
        temperature_c=_parse_temperature(payload.get("temperatura")),
        observed_at=observed_at,
        fetched_at=fetched_at,
    )


class WeatherService:
    """Single-process cache and refresh guard for the current observation."""

    def __init__(
        self,
        *,
        fetch_json: Callable[[], Awaitable[dict[str, Any]]] = fetch_imgw_synop,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._fetch_json = fetch_json
        self._clock = clock
        # asyncio locks bind to one event loop. A lock per loop keeps the
        # service reusable by test clients while preserving stampede protection
        # in the single event loop used by the deployed uvicorn process.
        self._locks: dict[asyncio.AbstractEventLoop, asyncio.Lock] = {}
        self._observation: Observation | None = None
        self._last_attempt_at: datetime | None = None
        self._last_refresh_failed = False

    def _loop_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[loop] = lock
        return lock

    async def get_current(self) -> WeatherSnapshot:
        async with self._loop_lock():
            now = self._clock()
            if self._should_refresh(now):
                self._last_attempt_at = now
                try:
                    payload = await self._fetch_json()
                    candidate = _parse_observation(payload, self._clock())
                except Exception:
                    logger.warning("IMGW refresh failed; keeping cached data", exc_info=True)
                    self._last_refresh_failed = True
                else:
                    if (
                        self._observation is None
                        or candidate.observed_at >= self._observation.observed_at
                    ):
                        self._observation = candidate
                        self._last_refresh_failed = False
                    else:
                        logger.warning("IMGW returned an older observation; keeping cached data")

            return self._snapshot(self._clock())

    def _should_refresh(self, now: datetime) -> bool:
        return self._last_attempt_at is None or now - self._last_attempt_at >= REFRESH_INTERVAL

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
        return WeatherSnapshot(
            temperature_c=self._observation.temperature_c,
            observed_at=self._observation.observed_at,
            fetched_at=self._observation.fetched_at,
            status=status,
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
        "observed_at": observed_at,
        "fetched_at": fetched_at,
        "timezone": snapshot.timezone,
        "status": snapshot.status,
    }
