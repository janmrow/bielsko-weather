from __future__ import annotations

import logging
import math
import os
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .weather import SOURCE_NAME, STATION_ID, Observation

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "bielsko-weather.sqlite3"
DB_PATH_ENV = "BIELSKO_WEATHER_DB_PATH"
MAX_HISTORY_ROWS = 200
MAX_QUERY_WINDOW = timedelta(hours=24)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS observations (
    station_id TEXT NOT NULL,
    observed_at_us INTEGER NOT NULL,
    fetched_at_us INTEGER NOT NULL,
    source TEXT NOT NULL,
    temperature_c REAL NOT NULL,
    relative_humidity_pct REAL,
    wind_speed_kmh REAL,
    wind_direction_deg REAL,
    pressure_hpa REAL,
    precipitation_mm REAL,
    PRIMARY KEY (station_id, observed_at_us)
)
"""

_UPSERT = """
INSERT INTO observations (
    station_id,
    observed_at_us,
    fetched_at_us,
    source,
    temperature_c,
    relative_humidity_pct,
    wind_speed_kmh,
    wind_direction_deg,
    pressure_hpa,
    precipitation_mm
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (station_id, observed_at_us) DO UPDATE SET
    fetched_at_us = excluded.fetched_at_us,
    source = excluded.source,
    temperature_c = excluded.temperature_c,
    relative_humidity_pct = excluded.relative_humidity_pct,
    wind_speed_kmh = excluded.wind_speed_kmh,
    wind_direction_deg = excluded.wind_direction_deg,
    pressure_hpa = excluded.pressure_hpa,
    precipitation_mm = excluded.precipitation_mm
WHERE excluded.fetched_at_us >= observations.fetched_at_us
"""

_SELECT_COLUMNS = """
station_id,
observed_at_us,
fetched_at_us,
source,
temperature_c,
relative_humidity_pct,
wind_speed_kmh,
wind_direction_deg,
pressure_hpa,
precipitation_mm
"""


def _to_epoch_us(value: datetime) -> int:
    if value.tzinfo is None:
        raise ValueError("Observation timestamps must be timezone-aware")
    delta = value.astimezone(UTC) - _EPOCH
    return delta.days * 86_400_000_000 + delta.seconds * 1_000_000 + delta.microseconds


def _from_epoch_us(value: int) -> datetime:
    return _EPOCH + timedelta(microseconds=value)


class ObservationStore:
    """Small synchronous SQLite store using short-lived connections."""

    def __init__(self, path: str | Path = DEFAULT_DB_PATH) -> None:
        self.path = Path(path)
        self._initialized = False
        self._init_lock = threading.Lock()

    @classmethod
    def from_env(cls) -> ObservationStore:
        configured = os.environ.get(DB_PATH_ENV)
        return cls(Path(configured).expanduser() if configured else DEFAULT_DB_PATH)

    def initialize(self) -> None:
        with self._init_lock:
            if self._initialized:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = self._connect()
            try:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA synchronous = NORMAL")
                with connection:
                    connection.execute(_CREATE_TABLE)
            finally:
                connection.close()
            self._initialized = True

    def save(self, observation: Observation) -> None:
        self.initialize()
        connection = self._connect()
        try:
            with connection:
                connection.execute(
                    _UPSERT,
                    (
                        STATION_ID,
                        _to_epoch_us(observation.observed_at),
                        _to_epoch_us(observation.fetched_at),
                        SOURCE_NAME,
                        observation.temperature_c,
                        observation.relative_humidity_pct,
                        observation.wind_speed_kmh,
                        observation.wind_direction_deg,
                        observation.pressure_hpa,
                        observation.precipitation_mm,
                    ),
                )
        finally:
            connection.close()

    def latest(self) -> Observation | None:
        self.initialize()
        connection = self._connect()
        try:
            row = connection.execute(
                f"""
                SELECT {_SELECT_COLUMNS}
                FROM observations
                WHERE station_id = ?
                ORDER BY observed_at_us DESC
                LIMIT 1
                """,
                (STATION_ID,),
            ).fetchone()
        finally:
            connection.close()
        return self._row_to_observation(row) if row is not None else None

    def history(self, start: datetime, end: datetime) -> list[Observation]:
        if end <= start:
            raise ValueError("History window must end after it starts")
        if end - start > MAX_QUERY_WINDOW:
            raise ValueError("History window is too large")

        self.initialize()
        connection = self._connect()
        try:
            rows = connection.execute(
                f"""
                SELECT {_SELECT_COLUMNS}
                FROM observations
                WHERE station_id = ? AND observed_at_us >= ? AND observed_at_us <= ?
                ORDER BY observed_at_us DESC
                LIMIT ?
                """,
                (STATION_ID, _to_epoch_us(start), _to_epoch_us(end), MAX_HISTORY_ROWS),
            ).fetchall()
        finally:
            connection.close()

        observations: list[Observation] = []
        for row in reversed(rows):
            observation = self._row_to_observation(row)
            if observation is not None:
                observations.append(observation)
        return observations

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    @staticmethod
    def _row_to_observation(row: sqlite3.Row) -> Observation | None:
        if row["station_id"] != STATION_ID:
            logger.warning("Skipping stored observation with unexpected station")
            return None
        try:
            temperature = _validated_number(row["temperature_c"], -100.0, 100.0)
            if temperature is None:
                raise ValueError("Invalid stored temperature")
            return Observation(
                temperature_c=temperature,
                observed_at=_from_epoch_us(int(row["observed_at_us"])),
                fetched_at=_from_epoch_us(int(row["fetched_at_us"])),
                relative_humidity_pct=_validated_number(row["relative_humidity_pct"], 0.0, 100.0),
                wind_speed_kmh=_validated_number(row["wind_speed_kmh"], 0.0, 432.0),
                wind_direction_deg=_validated_number(row["wind_direction_deg"], 0.0, 360.0),
                pressure_hpa=_validated_number(row["pressure_hpa"], 800.0, 1100.0),
                precipitation_mm=_validated_number(row["precipitation_mm"], 0.0, 500.0),
            )
        except (TypeError, ValueError, OverflowError):
            logger.warning("Skipping malformed stored observation")
            return None


def _validated_number(value: object, minimum: float, maximum: float) -> float | None:
    if value is None:
        return None
    number = float(value)  # type: ignore[arg-type]
    if not math.isfinite(number) or not minimum <= number <= maximum:
        return None
    return number + 0.0
