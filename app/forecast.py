from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from .http import UpstreamError, fetch_json
from .refresh import RefreshSchedule

logger = logging.getLogger(__name__)

LOCATION_NAME = "Bielsko-Biała"
LATITUDE = 49.8224
LONGITUDE = 19.0435
TIMEZONE = "Europe/Warsaw"
SOURCE_NAME = "Open-Meteo"
SOURCE_URL = "https://open-meteo.com/"
API_URL = "https://api.open-meteo.com/v1/forecast"
LICENSE_NAME = "CC BY 4.0"
LICENSE_URL = "https://open-meteo.com/en/license"
WARSAW_TZ = ZoneInfo(TIMEZONE)

FORECAST_REFRESH_INTERVAL = timedelta(minutes=30)
FORECAST_FRESHNESS_THRESHOLD = timedelta(hours=2)
FETCH_TIMEOUT_SECONDS = 5.0
TOTAL_TIMEOUT_SECONDS = 10.0
MAX_RESPONSE_BYTES = 65_536
MAX_HOURLY_ITEMS = 48
MAX_DAILY_ITEMS = 8
VISIBLE_HOURS = 24
VISIBLE_DAYS = 5
REQUEST_DAYS = 6
REQUEST_HOURS = VISIBLE_HOURS + 4

ForecastStatus = Literal["fresh", "stale", "unavailable"]

_MIN_EPOCH = 946_684_800  # 2000-01-01
_MAX_EPOCH = 4_102_444_800  # 2100-01-01

_HOURLY_PARAMS = "temperature_2m,precipitation_probability,weather_code"
_DAILY_PARAMS = (
    "temperature_2m_max,temperature_2m_min,weather_code,"
    "precipitation_probability_max,sunrise,sunset"
)
_REQUEST_PARAMS = {
    "latitude": str(LATITUDE),
    "longitude": str(LONGITUDE),
    "timezone": TIMEZONE,
    "timeformat": "unixtime",
    "forecast_days": str(REQUEST_DAYS),
    "forecast_hours": str(REQUEST_HOURS),
    "hourly": _HOURLY_PARAMS,
    "daily": _DAILY_PARAMS,
    "temperature_unit": "celsius",
}

_EXPECTED_HOURLY_UNITS = {
    "time": "unixtime",
    "temperature_2m": "°C",
    "precipitation_probability": "%",
    "weather_code": "wmo code",
}
_EXPECTED_DAILY_UNITS = {
    "time": "unixtime",
    "temperature_2m_max": "°C",
    "temperature_2m_min": "°C",
    "weather_code": "wmo code",
    "precipitation_probability_max": "%",
    "sunrise": "unixtime",
    "sunset": "unixtime",
}


@dataclass(frozen=True)
class WeatherCondition:
    code: int | None
    label: str
    icon: str


@dataclass(frozen=True)
class HourlyForecast:
    valid_at: datetime
    temperature_c: float | None
    precipitation_probability_pct: float | None
    weather_code: int | None
    condition: WeatherCondition


@dataclass(frozen=True)
class DailyForecast:
    date: date
    temperature_min_c: float | None
    temperature_max_c: float | None
    weather_code: int | None
    condition: WeatherCondition
    precipitation_probability_max_pct: float | None
    sunrise: datetime | None
    sunset: datetime | None
    daylight_duration_minutes: int | None


@dataclass(frozen=True)
class Forecast:
    hourly: tuple[HourlyForecast, ...]
    daily: tuple[DailyForecast, ...]
    fetched_at: datetime


@dataclass(frozen=True)
class ForecastSnapshot:
    status: ForecastStatus
    hourly: tuple[HourlyForecast, ...]
    daily: tuple[DailyForecast, ...]
    retrieved_at: datetime | None
    stale_after: datetime | None
    # The clock instant used to select the visible horizon. Keeping it in the
    # snapshot makes the coverage calculation consistent in the API and UI.
    captured_at: datetime


@dataclass(frozen=True)
class ForecastCoverage:
    """Actual coverage of the promised visible forecast horizon."""

    expected_hourly_count: int
    observed_hourly_count: int
    expected_daily_count: int
    observed_daily_count: int

    @property
    def missing_hourly_count(self) -> int:
        return max(self.expected_hourly_count - self.observed_hourly_count, 0)

    @property
    def missing_daily_count(self) -> int:
        return max(self.expected_daily_count - self.observed_daily_count, 0)

    @property
    def has_hourly(self) -> bool:
        return self.observed_hourly_count > 0

    @property
    def has_daily(self) -> bool:
        return self.observed_daily_count > 0

    @property
    def complete(self) -> bool:
        return (
            self.observed_hourly_count == self.expected_hourly_count
            and self.observed_daily_count == self.expected_daily_count
        )

    @property
    def partial(self) -> bool:
        # An entirely unavailable forecast is not an ordinary partial one.
        return (self.has_hourly or self.has_daily) and not self.complete


def _next_full_hour(now: datetime) -> datetime:
    utc_now = now.astimezone(UTC)
    start = utc_now.replace(minute=0, second=0, microsecond=0)
    if start <= utc_now:
        start += timedelta(hours=1)
    return start


def forecast_hour_slots(now: datetime) -> tuple[datetime, ...]:
    start = _next_full_hour(now)
    return tuple(start + timedelta(hours=index) for index in range(VISIBLE_HOURS))


def forecast_day_slots(now: datetime) -> tuple[date, ...]:
    today = now.astimezone(WARSAW_TZ).date()
    return tuple(today + timedelta(days=index) for index in range(VISIBLE_DAYS))


def visible_forecast(
    hourly: tuple[HourlyForecast, ...],
    daily: tuple[DailyForecast, ...],
    now: datetime,
) -> tuple[tuple[HourlyForecast, ...], tuple[DailyForecast, ...]]:
    """Keep only entries inside the promised 24-hour / five-local-day horizon."""
    hour_slots = forecast_hour_slots(now)
    day_slots = forecast_day_slots(now)
    hourly_by_time = {item.valid_at: item for item in hourly}
    daily_by_date = {item.date: item for item in daily}
    return (
        tuple(hourly_by_time[slot] for slot in hour_slots if slot in hourly_by_time),
        tuple(daily_by_date[slot] for slot in day_slots if slot in daily_by_date),
    )


def build_forecast_coverage(
    hourly: tuple[HourlyForecast, ...],
    daily: tuple[DailyForecast, ...],
    now: datetime,
) -> ForecastCoverage:
    hour_slots = set(forecast_hour_slots(now))
    day_slots = set(forecast_day_slots(now))
    return ForecastCoverage(
        expected_hourly_count=len(hour_slots),
        observed_hourly_count=sum(1 for item in hourly if item.valid_at in hour_slots),
        expected_daily_count=len(day_slots),
        observed_daily_count=sum(1 for item in daily if item.date in day_slots),
    )


_CONDITION_LABELS = {
    0: ("Bezchmurne niebo", "clear"),
    1: ("Głównie bezchmurnie", "mostly-clear"),
    2: ("Częściowe zachmurzenie", "partly-cloudy"),
    3: ("Zachmurzone", "overcast"),
    45: ("Mgła", "fog"),
    48: ("Mgła z osadem", "fog"),
    51: ("Lekka mżawka", "drizzle"),
    53: ("Umiarkowana mżawka", "drizzle"),
    55: ("Gęsta mżawka", "drizzle"),
    56: ("Lekka marznąca mżawka", "sleet"),
    57: ("Gęsta marznąca mżawka", "sleet"),
    61: ("Lekki deszcz", "rain"),
    63: ("Umiarkowany deszcz", "rain"),
    65: ("Silny deszcz", "rain"),
    66: ("Lekki marznący deszcz", "sleet"),
    67: ("Silny marznący deszcz", "sleet"),
    71: ("Lekki śnieg", "snow"),
    73: ("Umiarkowany śnieg", "snow"),
    75: ("Silny śnieg", "snow"),
    77: ("Ziarna śniegu", "snow"),
    80: ("Lekkie przelotne opady deszczu", "rain"),
    81: ("Umiarkowane przelotne opady deszczu", "rain"),
    82: ("Gwałtowne przelotne opady deszczu", "rain"),
    85: ("Lekkie przelotne opady śniegu", "snow"),
    86: ("Silne przelotne opady śniegu", "snow"),
    95: ("Burza", "storm"),
    96: ("Burza z lekkim gradem", "storm"),
    97: ("Silna burza", "storm"),
    99: ("Burza z silnym gradem", "storm"),
}


def condition_for(code: int | None) -> WeatherCondition:
    if code is None:
        return WeatherCondition(code=None, label="Brak danych", icon="unknown")
    label, icon = _CONDITION_LABELS.get(code, ("Nieznane warunki", "unknown"))
    return WeatherCondition(code=code, label=label, icon=icon)


def utc_now() -> datetime:
    return datetime.now(UTC)


async def fetch_open_meteo(*, transport: Any = None) -> dict[str, Any]:
    """Fetch the fixed Open-Meteo forecast endpoint. No user input reaches this URL."""
    payload = await fetch_json(
        API_URL,
        params=_REQUEST_PARAMS,
        timeout_seconds=FETCH_TIMEOUT_SECONDS,
        total_timeout_seconds=TOTAL_TIMEOUT_SECONDS,
        max_bytes=MAX_RESPONSE_BYTES,
        transport=transport,
    )
    if not isinstance(payload, dict):
        raise ValueError("Unexpected Open-Meteo response shape")
    return payload


def _required_list(container: dict[str, Any], key: str) -> list[Any]:
    value = container.get(key)
    if not isinstance(value, list):
        raise ValueError(f"Missing Open-Meteo array: {key}")
    return value


def _validate_units(container: dict[str, Any], expected: dict[str, str]) -> None:
    for key, unit in expected.items():
        if container.get(key) != unit:
            raise ValueError(f"Unexpected Open-Meteo unit for {key}")


def _parse_epoch(value: Any) -> datetime:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("Malformed Open-Meteo timestamp")
    if not math.isfinite(value) or not _MIN_EPOCH <= value <= _MAX_EPOCH:
        raise ValueError("Open-Meteo timestamp outside supported range")
    return datetime.fromtimestamp(value, UTC)


def _optional_temperature(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    if not math.isfinite(number) or not -100.0 <= number <= 100.0:
        return None
    return number + 0.0


def _optional_probability(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 100.0:
        return None
    return number + 0.0


def _optional_weather_code(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value) or not 0 <= value <= 99 or int(value) != value:
        return None
    return int(value)


def _parse_forecast(payload: dict[str, Any], *, fetched_at: datetime, now: datetime) -> Forecast:
    if payload.get("timezone") != TIMEZONE:
        raise ValueError("Unexpected Open-Meteo timezone")

    hourly = payload.get("hourly")
    daily = payload.get("daily")
    hourly_units = payload.get("hourly_units")
    daily_units = payload.get("daily_units")
    if not isinstance(hourly, dict) or not isinstance(daily, dict):
        raise ValueError("Missing Open-Meteo time series")
    if not isinstance(hourly_units, dict) or not isinstance(daily_units, dict):
        raise ValueError("Missing Open-Meteo units")
    _validate_units(hourly_units, _EXPECTED_HOURLY_UNITS)
    _validate_units(daily_units, _EXPECTED_DAILY_UNITS)

    hourly_arrays = {
        "time": _required_list(hourly, "time"),
        "temperature_2m": _required_list(hourly, "temperature_2m"),
        "precipitation_probability": _required_list(hourly, "precipitation_probability"),
        "weather_code": _required_list(hourly, "weather_code"),
    }
    if len({len(values) for values in hourly_arrays.values()}) != 1:
        raise ValueError("Mismatched Open-Meteo hourly arrays")
    hourly_count = len(hourly_arrays["time"])
    if not 1 <= hourly_count <= MAX_HOURLY_ITEMS:
        raise ValueError("Unexpected Open-Meteo hourly array length")

    hourly_times = [_parse_epoch(value) for value in hourly_arrays["time"]]
    _validate_chronological(hourly_times)
    if any(value.minute or value.second or value.microsecond for value in hourly_times):
        raise ValueError("Open-Meteo hourly timestamp is not a full hour")
    if hourly_times[0] < now - timedelta(hours=36) or hourly_times[-1] > now + timedelta(days=3):
        raise ValueError("Open-Meteo hourly timestamps outside supported range")

    hourly_items = tuple(
        HourlyForecast(
            valid_at=hourly_times[index],
            temperature_c=_optional_temperature(hourly_arrays["temperature_2m"][index]),
            precipitation_probability_pct=_optional_probability(
                hourly_arrays["precipitation_probability"][index]
            ),
            weather_code=_optional_weather_code(hourly_arrays["weather_code"][index]),
            condition=condition_for(_optional_weather_code(hourly_arrays["weather_code"][index])),
        )
        for index in range(hourly_count)
    )

    daily_arrays = {
        "time": _required_list(daily, "time"),
        "temperature_2m_max": _required_list(daily, "temperature_2m_max"),
        "temperature_2m_min": _required_list(daily, "temperature_2m_min"),
        "weather_code": _required_list(daily, "weather_code"),
        "precipitation_probability_max": _required_list(daily, "precipitation_probability_max"),
        "sunrise": _required_list(daily, "sunrise"),
        "sunset": _required_list(daily, "sunset"),
    }
    if len({len(values) for values in daily_arrays.values()}) != 1:
        raise ValueError("Mismatched Open-Meteo daily arrays")
    daily_count = len(daily_arrays["time"])
    if not 1 <= daily_count <= MAX_DAILY_ITEMS:
        raise ValueError("Unexpected Open-Meteo daily array length")

    daily_times = [_parse_epoch(value) for value in daily_arrays["time"]]
    daily_dates = [value.astimezone(WARSAW_TZ).date() for value in daily_times]
    _validate_chronological_dates(daily_dates)
    for value in daily_times:
        local = value.astimezone(WARSAW_TZ)
        if local.hour or local.minute or local.second or local.microsecond:
            raise ValueError("Open-Meteo daily timestamp is not local midnight")
    if daily_times[0] < now - timedelta(hours=36) or daily_times[-1] > now + timedelta(days=8):
        raise ValueError("Open-Meteo daily timestamps outside supported range")

    daily_items: list[DailyForecast] = []
    for index in range(daily_count):
        temperature_max = _optional_temperature(daily_arrays["temperature_2m_max"][index])
        temperature_min = _optional_temperature(daily_arrays["temperature_2m_min"][index])
        if (
            temperature_min is not None
            and temperature_max is not None
            and temperature_min > temperature_max
        ):
            temperature_min = None
            temperature_max = None

        weather_code = _optional_weather_code(daily_arrays["weather_code"][index])
        sunrise = _optional_epoch(daily_arrays["sunrise"][index])
        sunset = _optional_epoch(daily_arrays["sunset"][index])
        if sunrise is not None and sunrise.astimezone(WARSAW_TZ).date() != daily_dates[index]:
            sunrise = None
        if sunset is not None and sunset.astimezone(WARSAW_TZ).date() != daily_dates[index]:
            sunset = None
        daylight_minutes = None
        if (
            sunrise is not None
            and sunset is not None
            and timedelta(0) < (sunset - sunrise) < timedelta(days=1)
        ):
            daylight_minutes = int((sunset - sunrise).total_seconds() // 60)

        daily_items.append(
            DailyForecast(
                date=daily_dates[index],
                temperature_min_c=temperature_min,
                temperature_max_c=temperature_max,
                weather_code=weather_code,
                condition=condition_for(weather_code),
                precipitation_probability_max_pct=_optional_probability(
                    daily_arrays["precipitation_probability_max"][index]
                ),
                sunrise=sunrise,
                sunset=sunset,
                daylight_duration_minutes=daylight_minutes,
            )
        )

    return Forecast(hourly=hourly_items, daily=tuple(daily_items), fetched_at=fetched_at)


def _optional_epoch(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        return _parse_epoch(value)
    except ValueError:
        return None


def _validate_chronological(values: list[datetime]) -> None:
    if any(current <= previous for previous, current in zip(values, values[1:], strict=False)):
        raise ValueError("Open-Meteo timestamps are not strictly increasing")


def _validate_chronological_dates(values: list[date]) -> None:
    if any(current <= previous for previous, current in zip(values, values[1:], strict=False)):
        raise ValueError("Open-Meteo daily dates are not strictly increasing")


class ForecastService:
    """Single-process cache and refresh guard for the Open-Meteo forecast."""

    def __init__(
        self,
        *,
        fetch_json: Callable[[], Awaitable[dict[str, Any]]] = fetch_open_meteo,
        clock: Callable[[], datetime] = utc_now,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetch_json = fetch_json
        self._clock = clock
        self._schedule = RefreshSchedule(FORECAST_REFRESH_INTERVAL, monotonic)
        self._locks: dict[asyncio.AbstractEventLoop, asyncio.Lock] = {}
        self._forecast: Forecast | None = None
        self._last_attempt_at: datetime | None = None
        self._last_refresh_failed = False

    def _loop_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[loop] = lock
        return lock

    async def get_forecast(self) -> ForecastSnapshot:
        """Refresh when due, then return a snapshot. HTTP handlers must use snapshot()."""
        await self.refresh_if_due()
        return await self.snapshot()

    async def refresh_if_due(self) -> bool:
        async with self._loop_lock():
            if not self._schedule.due():
                return False
            self._schedule.note_attempt()
            await self._refresh(self._clock())
            return True

    async def refresh(self) -> None:
        """Unconditionally refresh. Owned by the background collector and tests."""
        async with self._loop_lock():
            await self._refresh(self._clock())

    async def snapshot(self) -> ForecastSnapshot:
        """Return the cached forecast without network or refresh locks."""
        return self._snapshot(self._clock())

    def seconds_until_due(self) -> float:
        return self._schedule.seconds_until_due()

    def health(self) -> dict[str, str]:
        if self._forecast is None:
            provider = "pending" if self._last_attempt_at is None else "unavailable"
        elif self._last_refresh_failed:
            provider = "degraded"
        else:
            provider = "ok"
        return {"provider": provider}

    async def _refresh(self, now: datetime) -> None:
        self._last_attempt_at = now
        try:
            payload = await self._fetch_json()
            forecast = _parse_forecast(payload, fetched_at=self._clock(), now=self._clock())
        except UpstreamError as exc:
            logger.warning("Open-Meteo refresh failed; keeping cached forecast: %s", exc)
            if exc.retry_after_seconds is not None:
                self._schedule.defer(exc.retry_after_seconds)
            self._last_refresh_failed = True
            return
        except Exception:
            logger.warning("Open-Meteo refresh failed; keeping cached forecast", exc_info=True)
            self._last_refresh_failed = True
            return

        self._forecast = forecast
        self._last_refresh_failed = False

    def _snapshot(self, now: datetime) -> ForecastSnapshot:
        if self._forecast is None:
            return ForecastSnapshot(
                status="unavailable",
                hourly=(),
                daily=(),
                retrieved_at=None,
                stale_after=None,
                captured_at=now,
            )

        forecast = self._forecast
        age = now - forecast.fetched_at
        hourly, daily = visible_forecast(forecast.hourly, forecast.daily, now)
        if not hourly and not daily:
            status: ForecastStatus = "unavailable"
        elif self._last_refresh_failed or age > FORECAST_FRESHNESS_THRESHOLD:
            status = "stale"
        else:
            status = "fresh"
        return ForecastSnapshot(
            status=status,
            hourly=hourly,
            daily=daily,
            retrieved_at=forecast.fetched_at,
            stale_after=forecast.fetched_at + FORECAST_FRESHNESS_THRESHOLD,
            captured_at=now,
        )


def _utc_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _condition_to_api(condition: WeatherCondition) -> dict[str, Any]:
    return {
        "code": condition.code,
        "label": condition.label,
        "icon": condition.icon,
    }


def forecast_to_api(snapshot: ForecastSnapshot) -> dict[str, Any]:
    coverage = build_forecast_coverage(snapshot.hourly, snapshot.daily, snapshot.captured_at)
    return {
        "location": {
            "name": LOCATION_NAME,
            "latitude": LATITUDE,
            "longitude": LONGITUDE,
            "timezone": TIMEZONE,
        },
        "source": {
            "name": SOURCE_NAME,
            "url": SOURCE_URL,
            "license": LICENSE_NAME,
            "license_url": LICENSE_URL,
        },
        "status": snapshot.status,
        "retrieved_at": _utc_iso(snapshot.retrieved_at),
        "stale_after": _utc_iso(snapshot.stale_after),
        "coverage": {
            "hourly_count": coverage.observed_hourly_count,
            "daily_count": coverage.observed_daily_count,
            "expected_hourly_count": coverage.expected_hourly_count,
            "expected_daily_count": coverage.expected_daily_count,
            "missing_hourly_count": coverage.missing_hourly_count,
            "missing_daily_count": coverage.missing_daily_count,
            "has_hourly": coverage.has_hourly,
            "has_daily": coverage.has_daily,
            "complete": coverage.complete,
            "partial": coverage.partial,
        },
        "timezone": TIMEZONE,
        "units": {
            "temperature_c": "°C",
            "precipitation_probability_pct": "%",
            "weather_code": "WMO",
        },
        "hourly": [
            {
                "valid_at": _utc_iso(item.valid_at),
                "temperature_c": item.temperature_c,
                "precipitation_probability_pct": item.precipitation_probability_pct,
                "weather_code": item.weather_code,
                "condition": _condition_to_api(item.condition),
            }
            for item in snapshot.hourly
        ],
        "daily": [
            {
                "date": item.date.isoformat(),
                "temperature_min_c": item.temperature_min_c,
                "temperature_max_c": item.temperature_max_c,
                "weather_code": item.weather_code,
                "condition": _condition_to_api(item.condition),
                "precipitation_probability_max_pct": item.precipitation_probability_max_pct,
                "sunrise": _utc_iso(item.sunrise),
                "sunset": _utc_iso(item.sunset),
                "daylight_duration_minutes": item.daylight_duration_minutes,
            }
            for item in snapshot.daily
        ],
    }
