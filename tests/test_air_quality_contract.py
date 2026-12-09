from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app import gios
from app.gios import (
    MAX_PAGES,
    POLLUTANTS,
    STATIONS,
    LocalTimeError,
    SensorSeries,
    fetch_sensor_series,
    parse_index_payload,
    parse_sensor_payload,
    parse_warsaw_timestamp,
)

FIXTURES = Path(__file__).parent / "fixtures" / "gios"
BASE_TIME = datetime(2026, 12, 8, 19, 30, tzinfo=UTC)


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def sensor(station_index: int, pollutant: str):
    return STATIONS[station_index].sensor_for(pollutant)


def test_verified_mapping_matches_captured_station_sensor_lists() -> None:
    kossak = fixture("sensors_kossak.json")["Lista stanowisk pomiarowych dla podanej stacji"]
    partyz = fixture("sensors_partyz.json")["Lista stanowisk pomiarowych dla podanej stacji"]

    for station, captured in zip(STATIONS, (kossak, partyz), strict=True):
        captured_by_id = {item["Identyfikator stanowiska"]: item for item in captured}
        assert set(station.pollutants) == {
            "pm10",
            "no2",
            "o3",
            "so2",
        } or set(station.pollutants) == {"pm25", "pm10", "no2", "co"}
        for mapped in station.sensors:
            assert mapped.sensor_id in captured_by_id
            assert captured_by_id[mapped.sensor_id]["Wskaźnik - kod"] == (
                "PM2.5" if mapped.pollutant == "pm25" else POLLUTANTS[mapped.pollutant].label
            )
            assert mapped.sensor_code.endswith("-1g")
            assert mapped.averaging_minutes == 60
    assert 5167 in {item.sensor_id for item in STATIONS[0].sensors}
    assert 5168 not in {item.sensor_id for item in STATIONS[0].sensors}
    assert 33260 in {item.sensor_id for item in STATIONS[1].sensors}


def test_sensor_payload_normalizes_local_time_and_preserves_zero() -> None:
    payload = fixture("data_pm10_kossak.json")
    payload["Lista danych pomiarowych"] = [
        {"Kod stanowiska": "SlBielKossak-PM10-1g", "Data": "2026-12-08 20:00:00", "Wartość": 0},
        {"Kod stanowiska": "SlBielKossak-PM10-1g", "Data": "2026-12-08 19:00:00", "Wartość": 17.9},
    ]
    result = parse_sensor_payload(
        payload,
        STATIONS[0],
        sensor(0, "pm10"),
        retrieved_at=BASE_TIME,
        now=BASE_TIME,
    )

    assert [reading.value for reading in result.readings] == [17.9, 0.0]
    assert [reading.observed_at for reading in result.readings] == [
        datetime(2026, 12, 8, 18, tzinfo=UTC),
        datetime(2026, 12, 8, 19, tzinfo=UTC),
    ]
    assert all(reading.unit == "µg/m³" for reading in result.readings)
    assert all(reading.averaging_minutes == 60 for reading in result.readings)
    assert result.readings[-1].source_timestamp == "2026-12-08 20:00:00"
    assert result.invalidations == ()
    assert result.latest_missing is False


def test_sensor_payload_keeps_last_valid_when_newest_hour_is_null() -> None:
    result = parse_sensor_payload(
        fixture("data_pm10_kossak.json"),
        STATIONS[0],
        sensor(0, "pm10"),
        retrieved_at=BASE_TIME,
        now=BASE_TIME,
    )

    assert result.readings[-1].value == 17.9
    assert result.readings[-1].observed_at == datetime(2026, 12, 8, 18, tzinfo=UTC)
    assert result.latest_missing is True


@pytest.mark.parametrize(
    "value",
    [None, True, False, "12.5", "abc", float("nan"), float("inf"), -1.0, 99_999.0],
)
def test_invalid_or_missing_values_are_never_turned_into_zero(value: Any) -> None:
    payload = {
        "Lista danych pomiarowych": [
            {
                "Kod stanowiska": "SlBielKossak-PM10-1g",
                "Data": "2026-12-08 20:00:00",
                "Wartość": value,
            },
            {
                "Kod stanowiska": "SlBielKossak-PM10-1g",
                "Data": "2026-12-08 19:00:00",
                "Wartość": 0,
            },
        ]
    }
    result = parse_sensor_payload(
        payload,
        STATIONS[0],
        sensor(0, "pm10"),
        retrieved_at=BASE_TIME,
        now=BASE_TIME,
    )

    assert [reading.value for reading in result.readings] == [0.0]
    assert result.readings[0].value == 0.0


def test_float_noise_is_normalized() -> None:
    result = parse_sensor_payload(
        fixture("data_co_partyz.json"),
        STATIONS[1],
        sensor(1, "co"),
        retrieved_at=BASE_TIME,
        now=BASE_TIME,
    )

    assert result.readings[0].value == 1013.0
    assert result.readings[0].unit == "µg/m³"


def test_wrong_sensor_code_and_provider_error_reject_the_response() -> None:
    wrong = {
        "Lista danych pomiarowych": [
            {"Kod stanowiska": "SlBielKossak-PM10-24g", "Data": "2026-12-08 20:00:00", "Wartość": 1}
        ]
    }
    with pytest.raises(ValueError):
        parse_sensor_payload(
            wrong, STATIONS[0], sensor(0, "pm10"), retrieved_at=BASE_TIME, now=BASE_TIME
        )

    with pytest.raises(ValueError):
        parse_sensor_payload(
            fixture("data_manual_error.json"),
            STATIONS[0],
            sensor(0, "pm10"),
            retrieved_at=BASE_TIME,
            now=BASE_TIME,
        )


def test_winter_and_summer_local_timestamps_convert_to_utc() -> None:
    winter = parse_warsaw_timestamp("2026-01-15 12:00:00")
    summer = parse_warsaw_timestamp("2026-07-15 12:00:00")
    assert winter == datetime(2026, 1, 15, 11, tzinfo=UTC)
    assert summer == datetime(2026, 7, 15, 10, tzinfo=UTC)


def test_nonexistent_spring_wall_time_is_rejected_per_measurement() -> None:
    with pytest.raises(LocalTimeError, match="Nonexistent"):
        parse_warsaw_timestamp("2026-03-29 02:00:00")
    payload = {
        "Lista danych pomiarowych": [
            {"Kod stanowiska": "SlBielKossak-PM10-1g", "Data": "2026-03-29 03:00:00", "Wartość": 3},
            {"Kod stanowiska": "SlBielKossak-PM10-1g", "Data": "2026-03-29 02:00:00", "Wartość": 2},
            {"Kod stanowiska": "SlBielKossak-PM10-1g", "Data": "2026-03-29 01:00:00", "Wartość": 1},
        ]
    }
    now = datetime(2026, 3, 29, 2, 30, tzinfo=UTC)
    result = parse_sensor_payload(
        payload, STATIONS[0], sensor(0, "pm10"), retrieved_at=now, now=now
    )

    assert [reading.value for reading in result.readings] == [1.0, 3.0]
    assert [reading.observed_at.hour for reading in result.readings] == [0, 1]


def test_ambiguous_autumn_wall_time_is_rejected_per_measurement() -> None:
    with pytest.raises(LocalTimeError, match="Ambiguous"):
        parse_warsaw_timestamp("2026-10-25 02:00:00")

    payload = {
        "Lista danych pomiarowych": [
            {"Kod stanowiska": "SlBielKossak-PM10-1g", "Data": "2026-10-25 03:00:00", "Wartość": 3},
            {"Kod stanowiska": "SlBielKossak-PM10-1g", "Data": "2026-10-25 02:00:00", "Wartość": 2},
            {"Kod stanowiska": "SlBielKossak-PM10-1g", "Data": "2026-10-25 01:00:00", "Wartość": 1},
        ]
    }
    now = datetime(2026, 10, 25, 3, 30, tzinfo=UTC)
    result = parse_sensor_payload(
        payload, STATIONS[0], sensor(0, "pm10"), retrieved_at=now, now=now
    )

    assert [reading.value for reading in result.readings] == [1.0, 3.0]
    assert result.readings[0].observed_at == datetime(2026, 10, 24, 23, tzinfo=UTC)
    assert result.readings[1].observed_at == datetime(2026, 10, 25, 2, tzinfo=UTC)


def test_future_measurements_are_rejected() -> None:
    payload = {
        "Lista danych pomiarowych": [
            {"Kod stanowiska": "SlBielKossak-PM10-1g", "Data": "2026-12-08 22:00:00", "Wartość": 1}
        ]
    }
    result = parse_sensor_payload(
        payload, STATIONS[0], sensor(0, "pm10"), retrieved_at=BASE_TIME, now=BASE_TIME
    )
    assert result.readings == ()


def test_explicit_old_null_is_marked_for_invalidation() -> None:
    payload = {
        "Lista danych pomiarowych": [
            {
                "Kod stanowiska": "SlBielKossak-PM10-1g",
                "Data": "2026-12-08 10:00:00",
                "Wartość": None,
            },
            {"Kod stanowiska": "SlBielKossak-PM10-1g", "Data": "2026-12-08 19:00:00", "Wartość": 5},
        ]
    }
    result = parse_sensor_payload(
        payload, STATIONS[0], sensor(0, "pm10"), retrieved_at=BASE_TIME, now=BASE_TIME
    )
    assert result.invalidations == (datetime(2026, 12, 8, 9, tzinfo=UTC),)


def test_recent_explicit_null_is_not_an_invalidation() -> None:
    result = parse_sensor_payload(
        fixture("data_pm10_kossak.json"),
        STATIONS[0],
        sensor(0, "pm10"),
        retrieved_at=BASE_TIME,
        now=BASE_TIME,
    )
    assert result.invalidations == ()


def test_index_payload_uses_numeric_categories_and_exact_keys() -> None:
    kossak = parse_index_payload(fixture("index_kossak.json"), STATIONS[0], retrieved_at=BASE_TIME)
    assert kossak.available is True
    assert kossak.value == 0
    assert kossak.category == "Bardzo dobry"
    assert kossak.calculated_at == datetime(2026, 12, 8, 19, 20, 26, tzinfo=UTC)
    assert kossak.source_data_at == datetime(2026, 12, 8, 18, tzinfo=UTC)
    assert kossak.critical_pollutant_code == "PYL"
    assert {entry.pollutant for entry in kossak.pollutant_indices} == {
        "pm10",
        "so2",
        "no2",
        "o3",
    }

    partyz = parse_index_payload(fixture("index_partyz.json"), STATIONS[1], retrieved_at=BASE_TIME)
    assert partyz.category == "Dobry"
    assert partyz.value == 1
    assert {(entry.pollutant, entry.category) for entry in partyz.pollutant_indices} == {
        ("pm10", "Bardzo dobry"),
        ("pm25", "Dobry"),
        ("no2", "Bardzo dobry"),
    }


def test_missing_index_is_explicit_and_never_zero() -> None:
    index = parse_index_payload(fixture("index_missing.json"), STATIONS[0], retrieved_at=BASE_TIME)
    assert index.available is False
    assert index.value is None
    assert index.category == "Brak indeksu"
    assert index.calculated_at is None


def test_index_status_false_is_unavailable() -> None:
    payload = fixture("index_kossak.json")
    payload["AqIndex"]["Status indeksu ogólnego dla stacji pomiarowej"] = False
    index = parse_index_payload(payload, STATIONS[0], retrieved_at=BASE_TIME)
    assert index.available is False
    assert index.category == "Brak indeksu"


def test_index_rejects_wrong_station_and_malformed_envelopes() -> None:
    payload = fixture("index_kossak.json")
    payload["AqIndex"]["Identyfikator stacji pomiarowej"] = 10158
    with pytest.raises(ValueError):
        parse_index_payload(payload, STATIONS[0], retrieved_at=BASE_TIME)

    with pytest.raises(ValueError):
        parse_index_payload({"AqIndex": []}, STATIONS[0], retrieved_at=BASE_TIME)


def test_bounded_pagination_merges_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    page_zero = {
        "Lista danych pomiarowych": [
            {"Kod stanowiska": "SlBielKossak-PM10-1g", "Data": "2026-12-08 20:00:00", "Wartość": 2}
        ],
        "totalPages": 2,
    }
    page_one = {
        "Lista danych pomiarowych": [
            {"Kod stanowiska": "SlBielKossak-PM10-1g", "Data": "2026-12-08 19:00:00", "Wartość": 1}
        ],
        "totalPages": 2,
    }
    calls: list[int] = []

    async def fake_fetch(url: str, *, params: dict[str, str], **kwargs: Any) -> Any:
        calls.append(int(params["page"]))
        return page_zero if params["page"] == "0" else page_one

    monkeypatch.setattr(gios, "fetch_json", fake_fetch)
    result = asyncio_run(fetch_sensor_series(STATIONS[0], sensor(0, "pm10"), BASE_TIME))

    assert calls == [0, 1]
    assert [reading.value for reading in result.readings] == [1.0, 2.0]


def test_a_missing_page_count_is_rejected_instead_of_assuming_one_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_fetch(url: str, **kwargs: Any) -> Any:
        return {
            "Lista danych pomiarowych": [
                {
                    "Kod stanowiska": "SlBielKossak-PM10-1g",
                    "Data": "2026-12-08 19:00:00",
                    "Wartość": 5,
                }
            ]
        }

    monkeypatch.setattr(gios, "fetch_json", fake_fetch)
    with pytest.raises(ValueError, match="page count"):
        asyncio_run(fetch_sensor_series(STATIONS[0], sensor(0, "pm10"), BASE_TIME))


def test_pagination_above_the_safe_bound_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_fetch(url: str, **kwargs: Any) -> Any:
        return {"Lista danych pomiarowych": [], "totalPages": MAX_PAGES + 1}

    monkeypatch.setattr(gios, "fetch_json", fake_fetch)
    with pytest.raises(ValueError):
        asyncio_run(fetch_sensor_series(STATIONS[0], sensor(0, "pm10"), BASE_TIME))


def asyncio_run(coroutine: Any) -> Any:
    import asyncio

    return asyncio.run(coroutine)


def test_sensor_series_shape_is_stable() -> None:
    result = SensorSeries((), (), None, False)
    assert result.readings == ()
    assert result.invalidations == ()


def test_future_index_timestamp_is_rejected() -> None:
    payload = fixture("index_kossak.json")
    payload["AqIndex"]["Data wykonania obliczeń indeksu"] = "2026-12-08 22:00:00"
    with pytest.raises(ValueError):
        parse_index_payload(payload, STATIONS[0], retrieved_at=BASE_TIME)


def test_transient_http_404_is_not_classified_as_permanently_unsupported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.http import UpstreamError

    async def fake_fetch(url: str, **kwargs: Any) -> Any:
        raise UpstreamError("not found", status_code=404)

    monkeypatch.setattr(gios, "fetch_json", fake_fetch)
    with pytest.raises(UpstreamError):
        asyncio_run(fetch_sensor_series(STATIONS[0], sensor(0, "pm10"), BASE_TIME))


def test_http_400_on_a_later_page_does_not_disable_the_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.http import UpstreamError

    page_zero = {
        "Lista danych pomiarowych": [
            {
                "Kod stanowiska": "SlBielKossak-PM10-1g",
                "Data": "2026-12-08 19:00:00",
                "Wartość": 5,
            }
        ],
        "totalPages": 2,
    }

    async def fake_fetch(url: str, *, params: dict[str, str], **kwargs: Any) -> Any:
        if params["page"] == "0":
            return page_zero
        raise UpstreamError("transient bad request", status_code=400)

    monkeypatch.setattr(gios, "fetch_json", fake_fetch)
    with pytest.raises(UpstreamError):
        asyncio_run(fetch_sensor_series(STATIONS[0], sensor(0, "pm10"), BASE_TIME))


def test_future_sub_index_timestamp_is_ignored() -> None:
    payload = fixture("index_kossak.json")
    payload["AqIndex"]["Data wykonania obliczeń indeksu dla wskaźnika PM10"] = "2026-12-08 22:00:00"
    index = parse_index_payload(payload, STATIONS[0], retrieved_at=BASE_TIME)

    assert index.available is True
    assert "pm10" not in {entry.pollutant for entry in index.pollutant_indices}


def test_an_older_null_page_does_not_mark_a_newer_valid_measurement_as_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page_zero = {
        "Lista danych pomiarowych": [
            {
                "Kod stanowiska": "SlBielKossak-PM10-1g",
                "Data": "2026-12-08 19:00:00",
                "Wartość": 20,
            }
        ],
        "totalPages": 2,
    }
    page_one = {
        "Lista danych pomiarowych": [
            {
                "Kod stanowiska": "SlBielKossak-PM10-1g",
                "Data": "2026-12-08 18:00:00",
                "Wartość": None,
            },
            {
                "Kod stanowiska": "SlBielKossak-PM10-1g",
                "Data": "2026-12-08 17:00:00",
                "Wartość": 3,
            },
        ],
        "totalPages": 2,
    }

    async def fake_fetch(url: str, *, params: dict[str, str], **kwargs: Any) -> Any:
        return page_zero if params["page"] == "0" else page_one

    monkeypatch.setattr(gios, "fetch_json", fake_fetch)
    result = asyncio_run(fetch_sensor_series(STATIONS[0], sensor(0, "pm10"), BASE_TIME))

    assert [reading.value for reading in result.readings] == [3.0, 20.0]
    assert [reading.observed_at for reading in result.readings] == [
        datetime(2026, 12, 8, 16, tzinfo=UTC),
        datetime(2026, 12, 8, 18, tzinfo=UTC),
    ]
    # The newer 18:00Z observation is a valid measurement. The older page's
    # null at 17:00Z is an invalidation, not evidence that 18:00Z is missing.
    assert result.invalidations == (datetime(2026, 12, 8, 17, tzinfo=UTC),)
    assert result.latest_missing is False
