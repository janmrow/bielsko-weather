from __future__ import annotations

import logging
import math
import os
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .gios import POLLUTANTS, AirQualityReading
from .gios import UNIT as AIR_QUALITY_UNIT
from .weather import SOURCE_NAME, STATION_ID, Observation

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "bielsko-weather.sqlite3"
DB_PATH_ENV = "BIELSKO_WEATHER_DB_PATH"
MAX_HISTORY_ROWS = 200
MAX_QUERY_WINDOW = timedelta(hours=24)
MAX_AIR_HISTORY_ROWS = 500
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# SQLite's journal-mode change takes an exclusive lock. Both stores may be
# initialized from different threads at startup, so serialize the short schema
# setup inside this process; the per-instance lock alone is not enough.
_SCHEMA_INIT_LOCK = threading.Lock()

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

_CREATE_AIR_QUALITY_TABLE = """
CREATE TABLE IF NOT EXISTS air_quality_observations (
    station_id INTEGER NOT NULL,
    station_code TEXT NOT NULL,
    sensor_id INTEGER NOT NULL,
    sensor_code TEXT NOT NULL,
    pollutant TEXT NOT NULL,
    averaging_minutes INTEGER NOT NULL,
    observed_at_us INTEGER NOT NULL,
    retrieved_at_us INTEGER NOT NULL,
    source_timestamp TEXT NOT NULL,
    value REAL NOT NULL,
    unit TEXT NOT NULL,
    invalidated INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (station_id, sensor_id, observed_at_us)
)
"""

_CREATE_AIR_QUALITY_INDEXES = (
    """
    CREATE INDEX IF NOT EXISTS air_quality_observed_at_idx
    ON air_quality_observations (observed_at_us, invalidated)
    """,
    """
    CREATE INDEX IF NOT EXISTS air_quality_pollutant_idx
    ON air_quality_observations (pollutant, observed_at_us, invalidated)
    """,
)

_AIR_QUALITY_UPSERT = """
INSERT INTO air_quality_observations (
    station_id,
    station_code,
    sensor_id,
    sensor_code,
    pollutant,
    averaging_minutes,
    observed_at_us,
    retrieved_at_us,
    source_timestamp,
    value,
    unit,
    invalidated
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
ON CONFLICT (station_id, sensor_id, observed_at_us) DO UPDATE SET
    station_code = excluded.station_code,
    sensor_code = excluded.sensor_code,
    pollutant = excluded.pollutant,
    averaging_minutes = excluded.averaging_minutes,
    retrieved_at_us = excluded.retrieved_at_us,
    source_timestamp = excluded.source_timestamp,
    value = excluded.value,
    unit = excluded.unit,
    invalidated = 0
WHERE excluded.retrieved_at_us >= air_quality_observations.retrieved_at_us
"""

_AIR_QUALITY_INVALIDATE = """
UPDATE air_quality_observations
SET invalidated = 1, retrieved_at_us = ?
WHERE station_id = ?
  AND sensor_id = ?
  AND observed_at_us = ?
  AND retrieved_at_us <= ?
"""

_AIR_QUALITY_COLUMNS = """
station_id,
station_code,
sensor_id,
sensor_code,
pollutant,
averaging_minutes,
observed_at_us,
retrieved_at_us,
source_timestamp,
value,
unit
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
        if self._initialized:
            return
        with _SCHEMA_INIT_LOCK, self._init_lock:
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
        connection.execute("PRAGMA synchronous = NORMAL")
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


class AirQualityStore:
    """Cohesive SQLite storage extension for validated GIOŚ observations."""

    def __init__(self, path: str | Path = DEFAULT_DB_PATH) -> None:
        self.path = Path(path)
        self._initialized = False
        self._init_lock = threading.Lock()

    @classmethod
    def from_env(cls) -> AirQualityStore:
        configured = os.environ.get(DB_PATH_ENV)
        return cls(Path(configured).expanduser() if configured else DEFAULT_DB_PATH)

    def initialize(self) -> None:
        if self._initialized:
            return
        with _SCHEMA_INIT_LOCK, self._init_lock:
            if self._initialized:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = self._connect()
            try:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA synchronous = NORMAL")
                with connection:
                    connection.execute(_CREATE_AIR_QUALITY_TABLE)
                    for statement in _CREATE_AIR_QUALITY_INDEXES:
                        connection.execute(statement)
            finally:
                connection.close()
            self._initialized = True

    def save_batch(
        self,
        station_id: int,
        sensor_id: int,
        readings: tuple[AirQualityReading, ...] | list[AirQualityReading],
        invalidations: tuple[tuple[datetime, datetime], ...] | list[tuple[datetime, datetime]] = (),
    ) -> None:
        """Atomically upsert readings and invalidations for one channel.

        An invalidation is ``(observed_at, retrieved_at)`` so a failed batch can
        be retried later without pretending it arrived after a newer correction.
        """
        if not readings and not invalidations:
            return
        self.initialize()
        connection = self._connect()
        try:
            with connection:
                if readings:
                    connection.executemany(
                        _AIR_QUALITY_UPSERT,
                        [
                            (
                                reading.station_id,
                                reading.station_code,
                                reading.sensor_id,
                                reading.sensor_code,
                                reading.pollutant,
                                reading.averaging_minutes,
                                _to_epoch_us(reading.observed_at),
                                _to_epoch_us(reading.retrieved_at),
                                reading.source_timestamp,
                                reading.value,
                                reading.unit,
                            )
                            for reading in readings
                        ],
                    )
                if invalidations:
                    connection.executemany(
                        _AIR_QUALITY_INVALIDATE,
                        [
                            (
                                _to_epoch_us(invalidated_at),
                                station_id,
                                sensor_id,
                                _to_epoch_us(observed_at),
                                _to_epoch_us(invalidated_at),
                            )
                            for observed_at, invalidated_at in invalidations
                        ],
                    )
        finally:
            connection.close()

    def save(self, reading: AirQualityReading) -> None:
        self.save_batch(reading.station_id, reading.sensor_id, [reading])

    def latest(self, station_id: int, sensor_id: int) -> AirQualityReading | None:
        self.initialize()
        connection = self._connect()
        try:
            row = connection.execute(
                f"""
                SELECT {_AIR_QUALITY_COLUMNS}
                FROM air_quality_observations
                WHERE station_id = ? AND sensor_id = ? AND invalidated = 0
                ORDER BY observed_at_us DESC
                LIMIT 1
                """,
                (station_id, sensor_id),
            ).fetchone()
        finally:
            connection.close()
        return self._row_to_reading(row) if row is not None else None

    def history(
        self,
        start: datetime,
        end: datetime,
        station_id: int,
        sensor_id: int,
    ) -> list[AirQualityReading]:
        if end <= start:
            raise ValueError("History window must end after it starts")
        if end - start > MAX_QUERY_WINDOW:
            raise ValueError("History window is too large")

        self.initialize()
        connection = self._connect()
        try:
            rows = connection.execute(
                f"""
                SELECT {_AIR_QUALITY_COLUMNS}
                FROM air_quality_observations
                WHERE station_id = ?
                  AND sensor_id = ?
                  AND observed_at_us >= ?
                  AND observed_at_us <= ?
                  AND invalidated = 0
                ORDER BY observed_at_us ASC
                LIMIT ?
                """,
                (
                    station_id,
                    sensor_id,
                    _to_epoch_us(start),
                    _to_epoch_us(end),
                    MAX_AIR_HISTORY_ROWS,
                ),
            ).fetchall()
        finally:
            connection.close()

        readings: list[AirQualityReading] = []
        for row in rows:
            reading = self._row_to_reading(row)
            if reading is not None:
                readings.append(reading)
        return readings

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA synchronous = NORMAL")
        return connection

    @staticmethod
    def _row_to_reading(row: sqlite3.Row) -> AirQualityReading | None:
        pollutant = row["pollutant"]
        spec = POLLUTANTS.get(str(pollutant))
        if spec is None:
            logger.warning("Skipping stored air quality row with unexpected pollutant")
            return None
        try:
            if row["unit"] != AIR_QUALITY_UNIT:
                raise ValueError("Unexpected stored unit")
            if int(row["averaging_minutes"]) != 60:
                raise ValueError("Unexpected stored averaging period")
            value = float(row["value"])
            if not math.isfinite(value) or not 0.0 <= value <= spec.max_value:
                raise ValueError("Invalid stored concentration")
            return AirQualityReading(
                station_id=int(row["station_id"]),
                station_code=str(row["station_code"]),
                sensor_id=int(row["sensor_id"]),
                sensor_code=str(row["sensor_code"]),
                pollutant=str(pollutant),
                value=round(value, 1) + 0.0,
                unit=str(row["unit"]),
                averaging_minutes=int(row["averaging_minutes"]),
                observed_at=_from_epoch_us(int(row["observed_at_us"])),
                retrieved_at=_from_epoch_us(int(row["retrieved_at_us"])),
                source_timestamp=str(row["source_timestamp"]),
            )
        except (TypeError, ValueError, OverflowError):
            logger.warning("Skipping malformed stored air quality observation")
            return None


def _validated_number(value: object, minimum: float, maximum: float) -> float | None:
    if value is None:
        return None
    number = float(value)  # type: ignore[arg-type]
    if not math.isfinite(number) or not minimum <= number <= maximum:
        return None
    return number + 0.0
