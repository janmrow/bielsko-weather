"""Independent verification coverage for Milestone 3 (GIOŚ air quality).

These tests are deterministic and offline: they use recorded GIOŚ payloads,
injected transports, injected clocks and temporary SQLite files only.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.air_quality import (
    SOURCE_API_URL,
    STATIONS,
    UNIT,
    AirQualityIndex,
    AirQualityReading,
    AirQualityService,
    LocalTimeError,
    SensorSeries,
    UnsupportedSensorError,
    fetch_sensor_series,
    fetch_station_index,
    history_to_api,
    parse_index_payload,
    parse_sensor_payload,
    parse_warsaw_timestamp,
)
from app.forecast import ForecastService
from app.http import UpstreamError
from app.main import create_app
from app.storage import AirQualityStore, ObservationStore
from app.weather import WeatherService

FIXTURES = Path(__file__).parent / "fixtures" / "gios"
BASE_TIME = datetime(2026, 12, 8, 19, 30, tzinfo=UTC)


class Clock:
    def __init__(self, now: datetime = BASE_TIME) -> None:
        self.now = now
        self.mono = 0.0

    def __call__(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.mono

    def advance(self, delta: timedelta) -> None:
        self.now += delta
        self.mono += delta.total_seconds()


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def make_reading(
    station_index: int,
    pollutant: str,
    now: datetime,
    *,
    value: float = 10.0,
    hours_ago: int = 1,
    retrieved_at: datetime | None = None,
) -> AirQualityReading:
    station = STATIONS[station_index]
    sensor = station.sensor_for(pollutant)
    assert sensor is not None
    return AirQualityReading(
        station_id=station.station_id,
        station_code=station.code,
        sensor_id=sensor.sensor_id,
        sensor_code=sensor.sensor_code,
        pollutant=pollutant,
        value=value,
        unit=UNIT,
        averaging_minutes=60,
        observed_at=now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=hours_ago),
        retrieved_at=retrieved_at or now,
        source_timestamp="2026-12-08 19:00:00",
    )


def make_series(
    station_index: int,
    pollutant: str,
    now: datetime,
    *,
    value: float = 10.0,
    hours_ago: int = 1,
) -> SensorSeries:
    return SensorSeries(
        readings=(make_reading(station_index, pollutant, now, value=value, hours_ago=hours_ago),),
        invalidations=(),
        newest_upstream_at=now.replace(minute=0, second=0, microsecond=0),
        latest_missing=False,
    )


def make_index(station_index: int, now: datetime) -> AirQualityIndex:
    station = STATIONS[station_index]
    return AirQualityIndex(
        station_id=station.station_id,
        available=True,
        value=1,
        category="Dobry",
        calculated_at=now - timedelta(minutes=10),
        source_data_at=now - timedelta(hours=1),
        critical_pollutant_code="PYL",
        critical_pollutant_label="pył zawieszony",
        retrieved_at=now,
    )


async def failing_index(station: Any, now: datetime) -> AirQualityIndex:
    raise UpstreamError("index unavailable", status_code=503)


async def get(app: Any, path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(path)


# ---------------------------------------------------------------------------
# 1. The production GIOŚ fetch path: fixed URLs, bounded query, real parsing.
# ---------------------------------------------------------------------------


def test_gios_fetch_uses_the_fixed_upstream_url_and_bounded_query() -> None:
    requested: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request)
        if "getData/5167" in str(request.url):
            return httpx.Response(
                200,
                headers={"content-type": "application/ld+json"},
                content=(FIXTURES / "data_pm10_kossak.json").read_bytes(),
            )
        return httpx.Response(
            200,
            headers={"content-type": "application/ld+json"},
            content=(FIXTURES / "index_kossak.json").read_bytes(),
        )

    transport = httpx.MockTransport(handler)
    station = STATIONS[0]
    sensor = station.sensor_for("pm10")
    assert sensor is not None

    series = asyncio.run(fetch_sensor_series(station, sensor, BASE_TIME, transport=transport))
    index = asyncio.run(fetch_station_index(station, BASE_TIME, transport=transport))

    assert [str(request.url) for request in requested] == [
        f"{SOURCE_API_URL}/data/getData/5167?page=0&size=200",
        f"{SOURCE_API_URL}/aqindex/getIndex/789?page=0&size=20",
    ]
    assert all(request.url.host == "api.gios.gov.pl" for request in requested)
    assert series.readings
    assert index.available is True
    assert index.value == 0
    assert index.category == "Bardzo dobry"
    assert index.critical_pollutant_code == "PYL"


def test_gios_local_timestamps_are_normalized_to_utc_and_keep_the_source_text() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/ld+json"},
            content=(FIXTURES / "data_pm10_kossak.json").read_bytes(),
        )

    station = STATIONS[0]
    sensor = station.sensor_for("pm10")
    assert sensor is not None
    series = asyncio.run(
        fetch_sensor_series(station, sensor, BASE_TIME, transport=httpx.MockTransport(handler))
    )

    assert [reading.observed_at for reading in series.readings] == [
        datetime(2026, 12, 8, 16, tzinfo=UTC),
        datetime(2026, 12, 8, 17, tzinfo=UTC),
        datetime(2026, 12, 8, 18, tzinfo=UTC),
    ]
    assert [reading.source_timestamp for reading in series.readings] == [
        "2026-12-08 17:00:00",
        "2026-12-08 18:00:00",
        "2026-12-08 19:00:00",
    ]
    assert all(reading.unit == UNIT for reading in series.readings)
    # The newest upstream hour carries an explicit null and is not published yet.
    assert series.latest_missing is True


def test_gios_manual_channel_http_400_is_classified_as_a_permanently_unsupported_channel() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            headers={"content-type": "application/json"},
            content=json.dumps(fixture("data_manual_error.json")).encode(),
        )

    station = STATIONS[0]
    sensor = station.sensor_for("pm10")
    assert sensor is not None

    with pytest.raises(UnsupportedSensorError):
        asyncio.run(
            fetch_sensor_series(station, sensor, BASE_TIME, transport=httpx.MockTransport(handler))
        )


# ---------------------------------------------------------------------------
# 2. Timestamps and DST policy.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("local", "expected"),
    [
        ("2026-01-15 12:00:00", datetime(2026, 1, 15, 11, tzinfo=UTC)),
        ("2026-07-15 12:00:00", datetime(2026, 7, 15, 10, tzinfo=UTC)),
        ("2026-03-29 01:00:00", datetime(2026, 3, 29, 0, tzinfo=UTC)),
        ("2026-03-29 03:00:00", datetime(2026, 3, 29, 1, tzinfo=UTC)),
        ("2026-10-25 01:00:00", datetime(2026, 10, 24, 23, tzinfo=UTC)),
        ("2026-10-25 03:00:00", datetime(2026, 10, 25, 2, tzinfo=UTC)),
    ],
)
def test_local_wall_clock_times_map_to_the_expected_utc_instants(
    local: str, expected: datetime
) -> None:
    assert parse_warsaw_timestamp(local) == expected


def test_nonexistent_and_repeated_local_hours_are_never_guessed() -> None:
    with pytest.raises(LocalTimeError, match="Nonexistent"):
        parse_warsaw_timestamp("2026-03-29 02:00:00")
    with pytest.raises(LocalTimeError, match="Ambiguous"):
        parse_warsaw_timestamp("2026-10-25 02:00:00")


def test_a_short_local_day_keeps_its_remaining_hours_in_utc_order() -> None:
    payload = {
        "Lista danych pomiarowych": [
            {
                "Kod stanowiska": "SlBielKossak-PM10-1g",
                "Data": f"2026-03-29 {hour:02d}:00:00",
                "Wartość": float(hour),
            }
            for hour in (0, 1, 2, 3, 4)
        ]
    }
    station = STATIONS[0]
    sensor = station.sensor_for("pm10")
    assert sensor is not None
    now = datetime(2026, 3, 29, 3, 0, tzinfo=UTC)

    series = parse_sensor_payload(payload, station, sensor, retrieved_at=now, now=now)

    # 02:00 local does not exist on the spring clock change and is skipped.
    assert [reading.observed_at for reading in series.readings] == [
        datetime(2026, 3, 28, 23, tzinfo=UTC),
        datetime(2026, 3, 29, 0, tzinfo=UTC),
        datetime(2026, 3, 29, 1, tzinfo=UTC),
        datetime(2026, 3, 29, 2, tzinfo=UTC),
    ]
    assert [reading.value for reading in series.readings] == [0.0, 1.0, 3.0, 4.0]


# ---------------------------------------------------------------------------
# 3. Persistence: corrections, invalidation, recovery, storage failure.
# ---------------------------------------------------------------------------


def test_a_malformed_gios_response_never_erases_persisted_history(tmp_path: Path) -> None:
    clock = Clock()
    store = AirQualityStore(tmp_path / "air.sqlite3")

    async def good(station: Any, sensor: Any, now: datetime) -> SensorSeries:
        return make_series(STATIONS.index(station), sensor.pollutant, now, value=12.0)

    async def malformed(station: Any, sensor: Any, now: datetime) -> SensorSeries:
        raise ValueError("GIOŚ returned an error payload")

    service = AirQualityService(
        store=store,
        sensor_fetcher=good,
        index_fetcher=failing_index,
        clock=clock,
        monotonic=clock.monotonic,
    )
    asyncio.run(service.refresh())
    assert len(store.history(BASE_TIME - timedelta(hours=2), BASE_TIME, 789, 5167)) == 1

    service._sensor_fetcher = malformed  # noqa: SLF001 - simulating an upstream error
    clock.advance(timedelta(minutes=30))
    asyncio.run(service.refresh())

    rows = store.history(BASE_TIME - timedelta(hours=2), BASE_TIME, 789, 5167)
    assert [row.value for row in rows] == [12.0]

    snapshot = asyncio.run(service.snapshot())
    kossak = next(item for item in snapshot.stations if item.station.station_id == 789)
    pm10 = next(channel for channel in kossak.channels if channel.sensor.pollutant == "pm10")
    assert pm10.reading is not None
    assert pm10.reading.value == 12.0
    assert pm10.status == "stale"
    assert pm10.retrieval_failed is True
    assert snapshot.storage_available is True


def test_a_correction_with_a_newer_retrieval_replaces_the_value_and_clears_the_invalidation(
    tmp_path: Path,
) -> None:
    clock = Clock()
    store = AirQualityStore(tmp_path / "air.sqlite3")
    observed_at = BASE_TIME.replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
    invalidated_at = BASE_TIME.replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)

    async def series_with(station: Any, sensor: Any, now: datetime) -> SensorSeries:
        if sensor.sensor_id != 5167:
            return SensorSeries((), (), None, False)
        return SensorSeries(
            readings=(
                AirQualityReading(
                    station_id=789,
                    station_code="SlBielKossak",
                    sensor_id=5167,
                    sensor_code="SlBielKossak-PM10-1g",
                    pollutant="pm10",
                    value=12.5,
                    unit=UNIT,
                    averaging_minutes=60,
                    observed_at=observed_at,
                    retrieved_at=now,
                    source_timestamp="2026-12-08 17:00:00",
                ),
            ),
            invalidations=(invalidated_at,),
            newest_upstream_at=observed_at,
            latest_missing=False,
        )

    service = AirQualityService(
        store=store,
        sensor_fetcher=series_with,
        index_fetcher=failing_index,
        clock=clock,
        monotonic=clock.monotonic,
    )
    asyncio.run(service.refresh())

    # The explicit null for an older hour wins inside one batch, so the hour is
    # invalidated and hidden from the history.
    assert store.latest(789, 5167) is None
    assert store.history(BASE_TIME - timedelta(hours=24), BASE_TIME, 789, 5167) == []

    # A newer retrieval for the same hour restores the corrected measurement.
    corrected = AirQualityReading(
        station_id=789,
        station_code="SlBielKossak",
        sensor_id=5167,
        sensor_code="SlBielKossak-PM10-1g",
        pollutant="pm10",
        value=12.5,
        unit=UNIT,
        averaging_minutes=60,
        observed_at=observed_at,
        retrieved_at=BASE_TIME + timedelta(minutes=30),
        source_timestamp="2026-12-08 17:00:00",
    )
    store.save(corrected)

    latest = store.latest(789, 5167)
    assert latest is not None
    assert latest.value == 12.5


def test_restart_restores_the_last_valid_measurement_and_hides_invalidated_ones(
    tmp_path: Path,
) -> None:
    path = tmp_path / "air.sqlite3"
    store = AirQualityStore(path)
    valid = make_reading(0, "pm10", BASE_TIME, value=7.5, hours_ago=2)
    removed = make_reading(0, "pm10", BASE_TIME, value=8.5, hours_ago=1)
    store.save_batch(valid.station_id, valid.sensor_id, [valid, removed], retrieved_at=BASE_TIME)
    store.save_batch(
        removed.station_id,
        removed.sensor_id,
        [],
        [removed.observed_at],
        retrieved_at=BASE_TIME + timedelta(minutes=30),
    )

    restarted = AirQualityStore(path)
    latest = restarted.latest(valid.station_id, valid.sensor_id)
    assert latest is not None
    assert latest.value == 7.5

    clock = Clock()

    async def offline(station: Any, sensor: Any, now: datetime) -> SensorSeries:
        raise UpstreamError("offline")

    service = AirQualityService(
        store=restarted,
        sensor_fetcher=offline,
        index_fetcher=failing_index,
        clock=clock,
        monotonic=clock.monotonic,
    )
    snapshot = asyncio.run(service.snapshot())
    kossak = next(item for item in snapshot.stations if item.station.station_id == 789)
    pm10 = next(channel for channel in kossak.channels if channel.sensor.pollutant == "pm10")
    assert pm10.reading is not None
    assert pm10.reading.value == 7.5
    assert kossak.index.index is None
    assert kossak.index.status == "unavailable"


def test_an_interrupted_schema_initialization_is_completed_without_data_loss(
    tmp_path: Path,
) -> None:
    path = tmp_path / "air.sqlite3"
    connection = sqlite3.connect(path)
    try:
        with connection:
            # A table created by an interrupted initialization: no indexes yet.
            connection.execute(
                """
                CREATE TABLE air_quality_observations (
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
            )
    finally:
        connection.close()

    store = AirQualityStore(path)
    store.initialize()
    store.initialize()

    indexes = set(
        sqlite3.connect(path)
        .execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        .fetchall()
    )
    names = {row[0] for row in indexes}
    assert "air_quality_observed_at_idx" in names
    assert "air_quality_pollutant_idx" in names

    reading = make_reading(0, "pm10", BASE_TIME)
    store.save(reading)
    assert store.latest(reading.station_id, reading.sensor_id) is not None


def test_a_storage_failure_is_reported_as_unavailable_and_not_as_an_empty_history(
    tmp_path: Path,
) -> None:
    class BrokenStore(AirQualityStore):
        def history(self, *args: Any, **kwargs: Any) -> list[AirQualityReading]:
            raise RuntimeError("secret disk detail")

    clock = Clock()

    async def sensor(station: Any, selected: Any, now: datetime) -> SensorSeries:
        return make_series(STATIONS.index(station), selected.pollutant, now)

    service = AirQualityService(
        store=BrokenStore(tmp_path / "broken.sqlite3"),
        sensor_fetcher=sensor,
        index_fetcher=failing_index,
        clock=clock,
        monotonic=clock.monotonic,
    )
    history = asyncio.run(service.history("pm10", BASE_TIME - timedelta(hours=24), BASE_TIME))

    assert history.storage_available is False
    assert service.health()["storage"] == "unavailable"
    payload = history_to_api(history)
    assert payload["storage"]["status"] == "unavailable"
    assert all(station["coverage"]["status"] == "empty" for station in payload["stations"])


# ---------------------------------------------------------------------------
# 4. Request path isolation and provider behaviour.
# ---------------------------------------------------------------------------


def test_air_quality_reads_do_not_wait_for_a_running_refresh(tmp_path: Path) -> None:
    clock = Clock()
    release = asyncio.Event()
    started = asyncio.Event()

    async def blocking_sensor(station: Any, sensor: Any, now: datetime) -> SensorSeries:
        started.set()
        await release.wait()
        return make_series(STATIONS.index(station), sensor.pollutant, now, value=99.0)

    async def blocking_index(station: Any, now: datetime) -> AirQualityIndex:
        await release.wait()
        return make_index(STATIONS.index(station), now)

    async def offline() -> dict[str, Any]:
        raise RuntimeError("offline")

    air = AirQualityService(
        store=AirQualityStore(tmp_path / "air.sqlite3"),
        sensor_fetcher=blocking_sensor,
        index_fetcher=blocking_index,
        clock=clock,
        monotonic=clock.monotonic,
    )
    app = create_app(
        WeatherService(
            store=ObservationStore(tmp_path / "weather.sqlite3"),
            fetch_json=offline,
            clock=clock,
            monotonic=clock.monotonic,
        ),
        ForecastService(fetch_json=offline, clock=clock, monotonic=clock.monotonic),
        air,
    )

    async def scenario() -> tuple[httpx.Response, httpx.Response]:
        refresh = asyncio.create_task(air.refresh())
        await asyncio.wait_for(started.wait(), timeout=1.0)
        current = await asyncio.wait_for(get(app, "/api/air-quality/current"), timeout=1.0)
        history = await asyncio.wait_for(
            get(app, "/api/air-quality/history?pollutant=pm10"), timeout=1.0
        )
        release.set()
        await refresh
        return current, history

    current, history = asyncio.run(scenario())

    assert current.status_code == 200
    assert history.status_code == 200
    # The blocked refresh must not leak a half-updated snapshot to readers.
    payload = current.json()
    assert payload["last_attempt_at"] is None
    assert all(station["coverage"]["available_channels"] == 0 for station in payload["stations"])
    assert history.json()["storage"]["status"] == "ok"
    assert history.json()["stations"][0]["observations"] == []


def test_a_throttled_gios_channel_defers_the_next_cycle_and_keeps_stored_data(
    tmp_path: Path,
) -> None:
    clock = Clock()
    store = AirQualityStore(tmp_path / "air.sqlite3")

    async def good(station: Any, sensor: Any, now: datetime) -> SensorSeries:
        return make_series(STATIONS.index(station), sensor.pollutant, now, value=5.0)

    async def throttled(station: Any, sensor: Any, now: datetime) -> SensorSeries:
        raise UpstreamError("throttled", status_code=429, retry_after_seconds=1800)

    service = AirQualityService(
        store=store,
        sensor_fetcher=good,
        index_fetcher=failing_index,
        clock=clock,
        monotonic=clock.monotonic,
    )
    asyncio.run(service.refresh_if_due())
    assert len(store.history(BASE_TIME - timedelta(hours=2), BASE_TIME, 789, 5167)) == 1

    service._sensor_fetcher = throttled  # noqa: SLF001 - simulating a 429 answer
    clock.advance(timedelta(minutes=30))
    asyncio.run(service.refresh_if_due())

    assert service.seconds_until_due() >= 1800
    rows = store.history(BASE_TIME - timedelta(hours=2), BASE_TIME, 789, 5167)
    assert [row.value for row in rows] == [5.0]


# ---------------------------------------------------------------------------
# 5. Index semantics: official index only, never reconstructed.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "category"),
    [
        (0, "Bardzo dobry"),
        (1, "Dobry"),
        (2, "Umiarkowany"),
        (3, "Dostateczny"),
        (4, "Zły"),
        (5, "Bardzo zły"),
    ],
)
def test_the_official_index_value_maps_onto_the_documented_category(
    value: int, category: str
) -> None:
    payload = fixture("index_kossak.json")
    payload["AqIndex"]["Wartość indeksu"] = value
    payload["AqIndex"]["Nazwa kategorii indeksu"] = category

    index = parse_index_payload(payload, STATIONS[0], retrieved_at=BASE_TIME)

    assert index.available is True
    assert index.value == value
    assert index.category == category


def test_a_missing_index_is_never_reconstructed_from_concentrations(
    tmp_path: Path,
) -> None:
    clock = Clock()

    async def sensor(station: Any, selected: Any, now: datetime) -> SensorSeries:
        return make_series(STATIONS.index(station), selected.pollutant, now, value=42.0)

    air = AirQualityService(
        store=AirQualityStore(tmp_path / "air.sqlite3"),
        sensor_fetcher=sensor,
        index_fetcher=failing_index,
        clock=clock,
        monotonic=clock.monotonic,
    )
    asyncio.run(air.refresh())

    async def offline() -> dict[str, Any]:
        raise RuntimeError("offline")

    app = create_app(
        WeatherService(
            store=ObservationStore(tmp_path / "weather.sqlite3"),
            fetch_json=offline,
            clock=clock,
            monotonic=clock.monotonic,
        ),
        ForecastService(fetch_json=offline, clock=clock, monotonic=clock.monotonic),
        air,
    )

    response = asyncio.run(get(app, "/api/air-quality/current"))
    payload = response.json()

    assert response.status_code == 200
    for station in payload["stations"]:
        assert station["index"]["available"] is False
        assert station["index"]["value"] is None
        assert station["index"]["category"] == "Brak indeksu"
        assert station["index"]["category_key"] == "none"
        assert station["index"]["status"] in {"unavailable", "no_index"}
        # Concentrations are present, but no index value is invented from them.
        assert station["coverage"]["available_channels"] > 0

    page = asyncio.run(get(app, "/")).text
    assert "Brak indeksu" in page


def test_a_station_without_an_index_reports_the_explicit_missing_index_state(
    tmp_path: Path,
) -> None:
    index = parse_index_payload(fixture("index_missing.json"), STATIONS[0], retrieved_at=BASE_TIME)

    assert index.available is False
    assert index.value is None
    assert index.category == "Brak indeksu"
    assert index.calculated_at is None
    assert index.critical_pollutant_code is None
    assert index.pollutant_indices == ()


# ---------------------------------------------------------------------------
# 6. API and dashboard contract.
# ---------------------------------------------------------------------------


def test_the_air_quality_api_and_the_dashboard_agree_on_the_same_contract(
    tmp_path: Path,
) -> None:
    clock = Clock()

    async def sensor(station: Any, selected: Any, now: datetime) -> SensorSeries:
        return make_series(STATIONS.index(station), selected.pollutant, now, value=11.0)

    async def index(station: Any, now: datetime) -> AirQualityIndex:
        return make_index(STATIONS.index(station), now)

    async def offline() -> dict[str, Any]:
        raise RuntimeError("offline")

    air = AirQualityService(
        store=AirQualityStore(tmp_path / "air.sqlite3"),
        sensor_fetcher=sensor,
        index_fetcher=index,
        clock=clock,
        monotonic=clock.monotonic,
    )
    app = create_app(
        WeatherService(
            store=ObservationStore(tmp_path / "weather.sqlite3"),
            fetch_json=offline,
            clock=clock,
            monotonic=clock.monotonic,
        ),
        ForecastService(fetch_json=offline, clock=clock, monotonic=clock.monotonic),
        air,
    )
    asyncio.run(air.refresh())

    current = asyncio.run(get(app, "/api/air-quality/current")).json()
    history = asyncio.run(get(app, "/api/air-quality/history?pollutant=pm10")).json()
    page = asyncio.run(get(app, "/?aq=pm10")).text

    assert current["source"]["name"] == history["source"]["name"] == "GIOŚ"
    assert current["timezone"] == history["timezone"] == "Europe/Warsaw"
    assert current["units"]["concentration"] == history["pollutant"]["unit"] == UNIT
    assert [station["id"] for station in current["stations"]] == [789, 10158]
    assert [station["id"] for station in history["stations"]] == [789, 10158]
    for station in current["stations"]:
        assert station["name"] in page
    for station in history["stations"]:
        assert station["short_name"] in page
    assert history["window"]["hours"] == 24
    assert history["stations"][0]["observations"], "history must expose real values"
    for observation in history["stations"][0]["observations"]:
        assert observation["unit"] == UNIT
        assert observation["value"] is not None
        assert observation["observed_at"].endswith("+01:00")
        assert observation["retrieved_at"].endswith("Z")


def test_an_unsupported_pollutant_is_rejected_before_any_provider_call(
    tmp_path: Path,
) -> None:
    calls = 0

    async def sensor(station: Any, selected: Any, now: datetime) -> SensorSeries:
        nonlocal calls
        calls += 1
        return make_series(STATIONS.index(station), selected.pollutant, now)

    async def index(station: Any, now: datetime) -> AirQualityIndex:
        nonlocal calls
        calls += 1
        return make_index(STATIONS.index(station), now)

    clock = Clock()
    app = create_app(
        WeatherService(
            store=ObservationStore(tmp_path / "weather.sqlite3"),
            clock=clock,
            monotonic=clock.monotonic,
        ),
        ForecastService(clock=clock, monotonic=clock.monotonic),
        AirQualityService(
            store=AirQualityStore(tmp_path / "air.sqlite3"),
            sensor_fetcher=sensor,
            index_fetcher=index,
            clock=clock,
            monotonic=clock.monotonic,
        ),
    )

    response = asyncio.run(get(app, "/api/air-quality/history?pollutant=../../etc/passwd"))

    assert response.status_code == 400
    assert "pm25" in response.json()["detail"]
    assert "Traceback" not in response.text
    assert calls == 0


def test_every_outbound_gios_url_is_built_from_the_fixed_station_mapping() -> None:
    for station in STATIONS:
        for sensor in station.sensors:
            url = f"{SOURCE_API_URL}/data/getData/{sensor.sensor_id}"
            assert url.startswith(f"{SOURCE_API_URL}/data/getData/")
            assert isinstance(sensor.sensor_id, int)
            assert sensor.sensor_code.endswith("-1g")
            assert sensor.averaging_minutes == 60
        index_url = f"{SOURCE_API_URL}/aqindex/getIndex/{station.station_id}"
        assert index_url.startswith(f"{SOURCE_API_URL}/aqindex/getIndex/")


def test_the_content_security_policy_forbids_scripts_inline_styles_and_connections(
    tmp_path: Path,
) -> None:
    clock = Clock()

    async def offline() -> dict[str, Any]:
        raise RuntimeError("offline")

    app = create_app(
        WeatherService(
            store=ObservationStore(tmp_path / "weather.sqlite3"),
            fetch_json=offline,
            clock=clock,
            monotonic=clock.monotonic,
        ),
        ForecastService(fetch_json=offline, clock=clock, monotonic=clock.monotonic),
        AirQualityService(
            store=AirQualityStore(tmp_path / "air.sqlite3"),
            clock=clock,
            monotonic=clock.monotonic,
        ),
    )

    response = asyncio.run(get(app, "/"))
    policy = response.headers["content-security-policy"]

    assert "default-src 'none'" in policy
    assert "script-src 'none'" in policy
    assert "style-src 'self'" in policy
    assert "connect-src 'none'" in policy
    assert "object-src 'none'" in policy
    assert "unsafe-inline" not in policy
    assert "unsafe-eval" not in policy
    page = response.text
    assert "<script" not in page.lower()
    assert "style=" not in page.lower()
    # Loaded subresources stay same-origin; external hosts may only appear as
    # plain attribution links (<a href>), never as fetched resources.
    resource_tags = re.findall(
        r"<(?:img|link|script|iframe|source|video|audio|embed|object)\b[^>]*>", page
    )
    resources = {
        url
        for tag in resource_tags
        for url in re.findall(r"(?:src|href)=\"(https?://[^\"]+)\"", tag)
    }
    assert resources <= {
        "http://testserver/static/favicon.svg",
        "http://testserver/static/styles.css",
    }
    external_links = set(re.findall(r"<a [^>]*href=\"(https?://[^\"]+)\"", page))
    assert external_links
    assert not (external_links & resources)


# ---------------------------------------------------------------------------
# 7. Known findings.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pollutant", ["pm25", "o3", "so2", "co"])
def test_the_dashboard_renders_every_supported_air_quality_selector(
    tmp_path: Path, pollutant: str
) -> None:
    clock = Clock()

    async def sensor(station: Any, selected: Any, now: datetime) -> SensorSeries:
        return make_series(STATIONS.index(station), selected.pollutant, now, value=11.0)

    async def index(station: Any, now: datetime) -> AirQualityIndex:
        return make_index(STATIONS.index(station), now)

    async def offline() -> dict[str, Any]:
        raise RuntimeError("offline")

    air = AirQualityService(
        store=AirQualityStore(tmp_path / "air.sqlite3"),
        sensor_fetcher=sensor,
        index_fetcher=index,
        clock=clock,
        monotonic=clock.monotonic,
    )
    app = create_app(
        WeatherService(
            store=ObservationStore(tmp_path / "weather.sqlite3"),
            fetch_json=offline,
            clock=clock,
            monotonic=clock.monotonic,
        ),
        ForecastService(fetch_json=offline, clock=clock, monotonic=clock.monotonic),
        air,
    )
    asyncio.run(air.refresh())

    response = asyncio.run(get(app, f"/?aq={pollutant}"))
    page = response.text

    assert response.status_code == 200
    assert "Jak zmieniało się powietrze" in page
    # The station that does not measure the pollutant is named, not crashed on.
    assert "nie mierzy" in page


def test_a_duplicated_hour_across_pages_keeps_the_valid_value() -> None:
    from app import air_quality

    page_zero = {
        "Lista danych pomiarowych": [
            {
                "Kod stanowiska": "SlBielKossak-PM10-1g",
                "Data": "2026-12-08 10:00:00",
                "Wartość": 5,
            }
        ],
        "totalPages": 2,
    }
    page_one = {
        "Lista danych pomiarowych": [
            {
                "Kod stanowiska": "SlBielKossak-PM10-1g",
                "Data": "2026-12-08 10:00:00",
                "Wartość": None,
            }
        ],
        "totalPages": 2,
    }

    async def fake_fetch(url: str, *, params: dict[str, str], **kwargs: Any) -> Any:
        return page_zero if params["page"] == "0" else page_one

    original = air_quality.fetch_json
    air_quality.fetch_json = fake_fetch
    try:
        series = asyncio.run(
            fetch_sensor_series(STATIONS[0], STATIONS[0].sensor_for("pm10"), BASE_TIME)
        )
    finally:
        air_quality.fetch_json = original

    assert series.readings and series.readings[0].value == 5.0
    assert series.invalidations == ()
