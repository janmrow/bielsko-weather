from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .air_quality import (
    AirQualityHistory,
    AirQualitySnapshot,
    ChannelSnapshot,
    IndexSnapshot,
    StationSnapshot,
)
from .charts import ComparisonInput, build_comparison_chart
from .formatting import (
    format_datetime_local,
    format_local_iso,
    format_measurement,
    format_time_local,
    format_utc_iso,
)
from .gios import (
    INDEX_INFO_URL,
    POLLUTANT_ORDER,
    POLLUTANTS,
    SOURCE_HOME_URL,
    SOURCE_NAME,
    SOURCE_TERMS_URL,
    UNIT,
)
from .history import HistoryCoverage

_STATUS_LABELS = {
    "fresh": "Aktualne",
    "stale": "Nieaktualne",
    "unavailable": "Niedostępne",
}


def _category_key(value: int | None) -> str:
    return {
        0: "very-good",
        1: "good",
        2: "moderate",
        3: "sufficient",
        4: "poor",
        5: "very-poor",
    }.get(value, "none")


def _index_view(snapshot: IndexSnapshot) -> dict[str, Any]:
    index = snapshot.index
    available = bool(index is not None and index.available)
    category = index.category if index is not None else "Brak indeksu"
    value = index.value if index is not None else None
    key = _category_key(value) if available else "none"
    if available and snapshot.status == "stale":
        status_label = "Indeks może być nieaktualny"
        detail = "Ostatni poprawny indeks GIOŚ. Najnowsza próba odświeżenia nie powiodła się."
    elif available:
        status_label = "Indeks oficjalny GIOŚ"
        detail = "Kategoria i czas obliczenia pochodzą bezpośrednio z GIOŚ."
    elif snapshot.status == "no_index":
        status_label = "Brak indeksu"
        detail = (
            "GIOŚ nie określił indeksu ogólnego dla tej stacji w tej godzinie. "
            "Nie oznacza to dobrej jakości powietrza."
        )
    elif snapshot.retrieval_failed:
        status_label = "Indeks niedostępny"
        detail = "Nie udało się pobrać indeksu z GIOŚ."
    else:
        status_label = "Indeks niedostępny"
        detail = (
            "Indeks nie został jeszcze pobrany. Zostanie uzupełniony przy najbliższym "
            "odświeżeniu; nie jest on odtwarzany z samych stężeń."
        )
    return {
        "available": available,
        "status": snapshot.status,
        "status_label": status_label,
        "category": category,
        "category_key": key,
        "value": value,
        "detail": detail,
        "calculated_display": format_datetime_local(
            index.calculated_at if index is not None else None
        ),
        "calculated_iso": format_local_iso(index.calculated_at if index is not None else None),
        "source_data_display": format_datetime_local(
            index.source_data_at if index is not None else None
        ),
        "retrieved_display": format_datetime_local(
            index.retrieved_at if index is not None else None
        ),
        "retrieved_iso": format_utc_iso(index.retrieved_at if index is not None else None),
        "critical": (
            {
                "code": index.critical_pollutant_code,
                "label": index.critical_pollutant_label,
            }
            if index is not None and index.critical_pollutant_code is not None
            else None
        ),
        "has_timestamp": bool(available and index is not None and index.calculated_at is not None),
    }


def _measurement_view(channel: ChannelSnapshot, now: datetime) -> dict[str, Any]:
    spec = POLLUTANTS[channel.sensor.pollutant]
    reading = channel.reading
    interval_start = (
        reading.observed_at - timedelta(minutes=channel.sensor.averaging_minutes)
        if reading is not None
        else None
    )
    notes: list[str] = []
    if channel.unsupported:
        notes.append("Kanał nie jest już dostępny w bieżącym API GIOŚ.")
    elif reading is None:
        notes.append("Brak poprawnego pomiaru w ostatnich 24 godzinach.")
    else:
        if channel.retrieval_failed:
            notes.append("Ostatnie odświeżenie się nie powiodło; pokazano ostatni poprawny pomiar.")
        if channel.latest_missing:
            notes.append("Najnowsza godzina nie została jeszcze opublikowana.")
    if reading is not None and channel.status == "stale" and not notes:
        notes.append("Pomiar jest starszy niż trzygodzinny próg aktualności.")

    return {
        "key": spec.key,
        "label": spec.label,
        "name": spec.name,
        "available": reading is not None,
        "status": channel.status,
        "status_label": _STATUS_LABELS[channel.status],
        "value_display": (
            format_measurement(reading.value, reading.unit, decimals=1)
            if reading is not None
            else "—"
        ),
        "unit": reading.unit if reading is not None else UNIT,
        "observed_display": format_datetime_local(
            reading.observed_at if reading is not None else None
        ),
        "observed_iso": format_local_iso(reading.observed_at if reading is not None else None),
        "interval_display": (
            f"{format_time_local(interval_start)}–{format_time_local(reading.observed_at)}"
            if reading is not None and interval_start is not None
            else "—"
        ),
        "retrieved_display": format_datetime_local(
            reading.retrieved_at if reading is not None else None
        ),
        "retrieved_iso": format_utc_iso(reading.retrieved_at if reading is not None else None),
        "latest_missing": channel.latest_missing,
        "retrieval_failed": channel.retrieval_failed,
        "unsupported": channel.unsupported,
        "notes": notes,
        "is_primary": spec.primary,
    }


def _station_view(snapshot: StationSnapshot, now: datetime) -> dict[str, Any]:
    station = snapshot.station
    channels = [_measurement_view(channel, now) for channel in snapshot.channels]
    primary = [channel for channel in channels if channel["is_primary"]]
    secondary = [channel for channel in channels if not channel["is_primary"]]
    configured = set(station.pollutants)
    unsupported = [POLLUTANTS[key].label for key in POLLUTANT_ORDER if key not in configured]
    available = sum(1 for channel in channels if channel["available"])
    return {
        "id": station.station_id,
        "code": station.code,
        "name": station.name,
        "short_name": station.short_name,
        "address": station.address,
        "type_label": station.station_type_label,
        "area_label": station.area_type_label,
        "elevation_m": station.elevation_m,
        "info_url": station.info_url,
        "index": _index_view(snapshot.index),
        "primary": primary,
        "secondary": secondary,
        "unsupported": unsupported,
        "coverage_label": f"Dostępne {available} z {len(channels)} kanałów pomiarowych.",
        "has_any_measurement": available > 0,
    }


def _coverage_label(coverage: HistoryCoverage, storage_available: bool) -> str:
    if not storage_available:
        return "Nie można teraz odczytać historii z bazy."
    if coverage.status == "empty":
        return "Brak zapisanych pomiarów w tym oknie."
    if coverage.status == "complete":
        return "Pełne pokrycie ostatnich 24 godzin."
    return (
        f"Pokrycie: {coverage.observed_observations} z ok. "
        f"{coverage.expected_observations} godzinnych pomiarów."
    )


def _coverage_notes(coverage: HistoryCoverage, storage_available: bool) -> list[str]:
    if not storage_available:
        return ["Historia jest chwilowo niedostępna, ale bieżące pomiary mogą pozostać widoczne."]
    notes: list[str] = []
    if coverage.gaps:
        notes.append("Przerwy na wykresie oznaczają brak danych; linia nie jest łączona.")
    if coverage.missing_at_start and coverage.status != "empty":
        notes.append("Brakuje pomiarów na początku okna.")
    if coverage.missing_at_end and coverage.status != "empty":
        notes.append("Ostatni pomiar jest starszy niż koniec okna.")
    return notes


def build_air_quality_view(
    snapshot: AirQualitySnapshot,
    history: AirQualityHistory,
    selected_pollutant: str,
    now: datetime,
) -> dict[str, Any]:
    spec = POLLUTANTS[selected_pollutant]
    station_views = [_station_view(station, now) for station in snapshot.stations]

    inputs: list[ComparisonInput] = []
    for index, (station, readings) in enumerate(history.series):
        inputs.append(
            ComparisonInput(
                key=station.code,
                label=station.short_name,
                values=tuple((reading.observed_at, reading.value) for reading in readings),
                line_style="solid" if index % 2 == 0 else "dashed",
                marker="circle" if index % 2 == 0 else "square",
            )
        )
    chart = build_comparison_chart(
        tuple(inputs),
        history.start,
        history.end,
        unit=UNIT,
        label=spec.label,
        decimals=1,
    )

    supported_station_ids = {station.station_id for station, _ in history.series}
    unsupported_stations = [
        station.station.short_name
        for station in snapshot.stations
        if station.station.station_id not in supported_station_ids
    ]

    values_by_station: dict[int, dict[datetime, float]] = {}
    for station, readings in history.series:
        values_by_station[station.station_id] = {
            reading.observed_at: reading.value for reading in readings
        }
    timestamps = sorted(
        {timestamp for values in values_by_station.values() for timestamp in values}
    )
    table_stations = [
        {
            "id": station.station_id,
            "label": station.short_name,
            "code": station.code,
        }
        for station, _ in history.series
    ]
    records = [
        {
            "iso": format_local_iso(timestamp),
            "time": format_time_local(timestamp),
            "date": format_datetime_local(timestamp).split(",", 1)[0],
            "cells": [
                {
                    "station_id": station["id"],
                    "display": (
                        format_measurement(
                            values_by_station[station["id"]][timestamp],
                            UNIT,
                            decimals=1,
                        )
                        if timestamp in values_by_station.get(station["id"], {})
                        else "—"
                    ),
                    "missing": timestamp not in values_by_station.get(station["id"], {}),
                }
                for station in table_stations
            ],
        }
        for timestamp in timestamps
    ]

    series_views = []
    coverage_notes: list[str] = []
    for chart_series in chart.series:
        station_id = next(
            (
                station.station_id
                for station, _ in history.series
                if station.code == chart_series.key
            ),
            None,
        )
        coverage = (
            history.coverage_for(
                next(station for station, _ in history.series if station.station_id == station_id)
            )
            if station_id is not None
            else None
        )
        if coverage is not None:
            for note in _coverage_notes(coverage, history.storage_available):
                if note not in coverage_notes:
                    coverage_notes.append(note)
        series_views.append(
            {
                "label": chart_series.label,
                "min_label": chart_series.min_label,
                "max_label": chart_series.max_label,
                "observation_count": chart_series.observation_count,
                "coverage_label": (
                    _coverage_label(coverage, history.storage_available)
                    if coverage is not None
                    else "Brak danych."
                ),
            }
        )

    if unsupported_stations:
        coverage_notes.insert(
            0,
            f"Stacja {', '.join(unsupported_stations)} nie mierzy {spec.label}. "
            "Wykres nie zawiera dla niej sztucznej serii.",
        )
    if not history.storage_available:
        empty_title = "Historia jakości powietrza jest chwilowo niedostępna."
        empty_hint = (
            "Bieżące pomiary mogą być nadal widoczne. Nie interpretuj braku wykresu "
            "jako braku zanieczyszczeń."
        )
    elif not chart.has_data:
        empty_title = f"Brak zapisanych pomiarów {spec.label} w ostatnich 24 godzinach."
        empty_hint = (
            "Historia jest zbierana automatycznie, a pierwsze pobranie obejmuje dostępne "
            "dane GIOŚ z ostatnich trzech dni."
        )
    else:
        empty_title = None
        empty_hint = None

    metrics = [
        {
            "key": key,
            "label": POLLUTANTS[key].label,
            "active": key == selected_pollutant,
        }
        for key in POLLUTANT_ORDER
    ]
    return {
        "status": (
            "available"
            if any(item["has_any_measurement"] for item in station_views)
            else "unavailable"
        ),
        "has_stations": bool(station_views),
        "stations": station_views,
        "selected": {
            "key": spec.key,
            "label": spec.label,
            "name": spec.name,
            "unit": UNIT,
        },
        "metrics": metrics,
        "chart": chart,
        "table_stations": table_stations,
        "records": records,
        "series": series_views,
        "coverage_notes": coverage_notes,
        "storage_available": history.storage_available,
        "window_label": (
            f"{format_datetime_local(history.start)} – {format_datetime_local(history.end)}"
        ),
        "window_start_iso": format_utc_iso(history.start),
        "window_end_iso": format_utc_iso(history.end),
        "empty_title": empty_title,
        "empty_hint": empty_hint,
        "has_data": chart.has_data,
        "family_explanation": (
            "Kossak-Szczuckiej to stacja tła miejskiego, a Partyzantów leży przy ruchliwej "
            "ulicy. Dlatego stężenia NO2 i CO mogą być wyższe na Partyzantów, a pyły i ozon "
            "zależą od pogody, sezonu i napływu mas powietrza. Żadna z tych stacji nie "
            "reprezentuje całego miasta."
        ),
        "source": {
            "name": SOURCE_NAME,
            "url": SOURCE_HOME_URL,
            "terms_url": SOURCE_TERMS_URL,
            "index_url": INDEX_INFO_URL,
        },
    }
