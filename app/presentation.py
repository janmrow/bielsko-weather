from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from .air_presentation import build_air_quality_view
from .air_quality import AirQualityHistory, AirQualitySnapshot
from .charts import (
    DEFAULT_METRIC,
    HISTORY_METRICS,
    build_history_chart,
    build_hourly_trend,
    metric_spec,
)
from .forecast import (
    LICENSE_NAME,
    LICENSE_URL,
    DailyForecast,
    ForecastSnapshot,
    build_forecast_coverage,
)
from .forecast import (
    SOURCE_NAME as FORECAST_SOURCE_NAME,
)
from .forecast import (
    SOURCE_URL as FORECAST_SOURCE_URL,
)
from .formatting import (
    WARSAW_TZ,
    format_date_local,
    format_datetime_local,
    format_day_label,
    format_duration_minutes,
    format_humidity,
    format_local_iso,
    format_measurement,
    format_number,
    format_precipitation,
    format_pressure,
    format_probability,
    format_short_date,
    format_temperature,
    format_time_local,
    format_utc_iso,
    format_wind_speed,
)
from .history import HistoryWindow
from .weather import (
    SOURCE_HOME_URL,
    STATION_ID,
    STATION_NAME,
    WeatherSnapshot,
)

_STATUS_LABELS = {
    "fresh": "Aktualne",
    "stale": "Nieaktualne",
    "unavailable": "Niedostępne",
}
_STATUS_DETAILS = {
    "fresh": "Pomiar jest aktualny.",
    "stale": "Ostatni poprawny pomiar może być nieaktualny.",
    "unavailable": "Brak poprawnego pomiaru z IMGW-PIB. Spróbuj ponownie później.",
}
_FORECAST_STATUS_LABELS = {
    "fresh": "Prognoza aktualna",
    "stale": "Prognoza może być nieaktualna",
    "unavailable": "Prognoza niedostępna",
}


def build_current_view(snapshot: WeatherSnapshot) -> dict[str, Any]:
    has_observation = snapshot.observed_at is not None
    wind_note = "Brak danych"
    if snapshot.wind_speed_kmh is not None and snapshot.wind_speed_kmh <= 0.0:
        wind_note = "cisza"
    elif snapshot.wind_direction_deg is not None:
        wind_note = (
            f"{snapshot.wind_direction_compass} · {format_number(snapshot.wind_direction_deg, 0)}°"
        )
    elif snapshot.wind_speed_kmh is not None:
        wind_note = "Brak kierunku"

    return {
        "status": snapshot.status,
        "status_label": _STATUS_LABELS[snapshot.status],
        "status_detail": _STATUS_DETAILS[snapshot.status],
        "has_observation": has_observation,
        "temperature_value": format_number(snapshot.temperature_c, 1),
        "temperature_display": format_temperature(snapshot.temperature_c),
        "temperature_aria": (
            f"Temperatura {format_temperature(snapshot.temperature_c)}"
            if has_observation
            else "Brak temperatury"
        ),
        "observed_display": format_datetime_local(snapshot.observed_at),
        "observed_iso": format_local_iso(snapshot.observed_at),
        "fetched_display": format_datetime_local(snapshot.fetched_at),
        "fetched_iso": format_utc_iso(snapshot.fetched_at),
        "fetch_label": "Ostatnie udane pobranie" if snapshot.status == "stale" else "Pobrano",
        "station_id": snapshot.station_id,
        "station_name": snapshot.station_name,
        "widgets": [
            {
                "key": "humidity",
                "label": "Wilgotność",
                "value": format_humidity(snapshot.relative_humidity_pct),
                "note": "względna",
                "icon": "humidity",
                "available": snapshot.relative_humidity_pct is not None,
            },
            {
                "key": "wind",
                "label": "Wiatr",
                "value": format_wind_speed(snapshot.wind_speed_kmh),
                "note": wind_note,
                "icon": "wind",
                "available": snapshot.wind_speed_kmh is not None,
            },
            {
                "key": "pressure",
                "label": "Ciśnienie",
                "value": format_pressure(snapshot.pressure_hpa),
                "note": (
                    "poziom odniesienia nieokreślony"
                    if snapshot.pressure_hpa is not None
                    else "Brak danych"
                ),
                "icon": "pressure",
                "available": snapshot.pressure_hpa is not None,
            },
            {
                "key": "precipitation",
                "label": "Suma opadu",
                "value": format_precipitation(snapshot.precipitation_mm),
                "note": (
                    "suma z pomiaru · okres nieokreślony"
                    if snapshot.precipitation_mm is not None
                    else "Brak danych"
                ),
                "icon": "precipitation",
                "available": snapshot.precipitation_mm is not None,
            },
        ],
    }


def build_history_view(window: HistoryWindow, metric_key: str) -> dict[str, Any]:
    spec = metric_spec(metric_key)
    chart = build_history_chart(window, metric_key)
    coverage = window.coverage

    if not window.storage_available:
        coverage_label = "Nie można teraz odczytać historii z bazy."
    elif coverage.status == "empty":
        coverage_label = (
            "Historia jest jeszcze zbierana. Pierwsze pomiary pojawią się "
            "po rozpoczęciu działania aplikacji."
        )
    elif coverage.status == "complete":
        coverage_label = "Pełne pokrycie ostatnich 24 godzin."
    else:
        coverage_label = (
            f"Pokrycie: {coverage.observed_observations} z ok. "
            f"{coverage.expected_observations} pomiarów w ostatnich 24 godzinach."
        )

    coverage_notes: list[str] = []
    if not window.storage_available:
        coverage_notes.append(
            "Bieżący pomiar może pozostać widoczny, ale zapisana historia jest "
            "chwilowo niedostępna."
        )
    if coverage.gaps:
        coverage_notes.append("Przerwy na wykresie oznaczają brak danych; linia nie jest łączona.")
    if coverage.missing_at_start and coverage.status != "empty":
        coverage_notes.append("Brakuje pomiarów na początku okna.")
    if coverage.missing_at_end and coverage.status != "empty":
        coverage_notes.append("Ostatni pomiar jest starszy niż koniec okna.")

    if not window.storage_available:
        empty_title = "Historia jest chwilowo niedostępna."
        empty_hint = "Nie interpretuj braku wykresu jako braku pomiarów."
    elif not window.observations:
        empty_title = coverage_label
        empty_hint = (
            "Zbieranie odbywa się automatycznie co około 10 minut, także bez odwiedzin strony."
        )
    elif not chart.has_data:
        empty_title = "Brak poprawnych pomiarów dla wybranej metryki w tym oknie."
        empty_hint = "Inne metryki mogą być dostępne. Brakujące wartości nie są zastępowane zerem."
    else:
        empty_title = None
        empty_hint = None

    records = [
        {
            "date": format_short_date(observation.observed_at),
            "time": format_time_local(observation.observed_at),
            "iso": format_local_iso(observation.observed_at),
            "value": format_measurement(
                spec.value(observation),
                spec.unit,
                decimals=spec.decimals,
                space=spec.space,
            ),
            "missing": spec.value(observation) is None,
        }
        for observation in window.observations
    ]

    return {
        "metric_key": metric_key,
        "metric_title": spec.label,
        "metric_unit": spec.unit,
        "metrics": [
            {
                "key": key,
                "label": metric.label,
                "unit": metric.unit,
                "active": key == metric_key,
            }
            for key, metric in HISTORY_METRICS.items()
        ],
        "chart": chart,
        "has_history": bool(window.observations),
        "has_data": chart.has_data,
        "coverage_status": coverage.status,
        "coverage_label": coverage_label,
        "coverage_notes": coverage_notes,
        "empty_title": empty_title,
        "empty_hint": empty_hint,
        "window_label": (
            f"{format_datetime_local(window.start)} – {format_datetime_local(window.end)}"
        ),
        "window_start_iso": format_utc_iso(window.start),
        "window_end_iso": format_utc_iso(window.end),
        "records": records,
        "min_label": chart.min_label,
        "max_label": chart.max_label,
    }


def _daily_range(
    day: DailyForecast,
    scale_min: float,
    scale_max: float,
) -> tuple[float, float] | None:
    if day.temperature_min_c is None or day.temperature_max_c is None:
        return None
    span = scale_max - scale_min
    if span <= 0:
        return None
    left = (day.temperature_min_c - scale_min) / span * 100.0
    width = (day.temperature_max_c - day.temperature_min_c) / span * 100.0
    width = max(width, 2.0)
    left = min(max(left, 0.0), 100.0 - width)
    return left, width


def _day_range_scale(daily: tuple[DailyForecast, ...]) -> tuple[float, float]:
    values = [
        value
        for day in daily
        for value in (day.temperature_min_c, day.temperature_max_c)
        if value is not None
    ]
    if not values:
        return 0.0, 1.0
    minimum = math.floor(min(values)) - 1
    maximum = math.ceil(max(values)) + 1
    if minimum >= maximum:
        maximum = minimum + 1
    return float(minimum), float(maximum)


def _night_icon(icon: str) -> str:
    if icon == "clear":
        return "clear-night"
    if icon == "mostly-clear":
        return "mostly-clear-night"
    if icon == "partly-cloudy":
        return "partly-cloudy-night"
    return icon


def build_forecast_view(snapshot: ForecastSnapshot, now: datetime) -> dict[str, Any]:
    today = now.astimezone(WARSAW_TZ).date()
    sun_windows = {
        day.date: (day.sunrise, day.sunset)
        for day in snapshot.daily
        if day.sunrise is not None and day.sunset is not None
    }
    hourly_items = []
    for item in snapshot.hourly:
        night = False
        window = sun_windows.get(item.valid_at.astimezone(WARSAW_TZ).date())
        if window is not None and (item.valid_at < window[0] or item.valid_at >= window[1]):
            night = True
        icon = _night_icon(item.condition.icon) if night else item.condition.icon
        condition = item.condition.label + (" · noc" if night else "")
        hourly_items.append(
            {
                "time": format_time_local(item.valid_at),
                "datetime_label": format_datetime_local(item.valid_at),
                "iso": format_utc_iso(item.valid_at),
                "temperature": format_temperature(item.temperature_c),
                "temperature_value": format_number(item.temperature_c, 1),
                "probability": format_probability(item.precipitation_probability_pct),
                "condition": condition,
                "icon": icon,
                "aria_label": (
                    f"{format_datetime_local(item.valid_at)}: "
                    f"{format_temperature(item.temperature_c)}, "
                    f"{condition.lower()}, "
                    f"opad {format_probability(item.precipitation_probability_pct)}"
                ),
            }
        )

    scale_min, scale_max = _day_range_scale(snapshot.daily)
    daily_items = []
    for day in snapshot.daily:
        range_position = _daily_range(day, scale_min, scale_max)
        daily_items.append(
            {
                "date": day.date.isoformat(),
                "day_label": format_day_label(day.date, today),
                "date_label": format_short_date(day.date),
                "condition": day.condition.label,
                "icon": day.condition.icon,
                "probability": format_probability(day.precipitation_probability_max_pct),
                "temperature_min": format_temperature(day.temperature_min_c),
                "temperature_max": format_temperature(day.temperature_max_c),
                "range_left": range_position[0] if range_position else None,
                "range_width": range_position[1] if range_position else None,
                "aria_label": (
                    f"{format_day_label(day.date, today)}, "
                    f"{day.condition.label.lower()}, "
                    f"od {format_temperature(day.temperature_min_c)} "
                    f"do {format_temperature(day.temperature_max_c)}, "
                    f"opad {format_probability(day.precipitation_probability_max_pct)}"
                ),
            }
        )

    trend = build_hourly_trend(snapshot.hourly)
    coverage = build_forecast_coverage(snapshot.hourly, snapshot.daily, snapshot.captured_at)
    retrieved_display = format_datetime_local(snapshot.retrieved_at)
    stale_after_display = format_datetime_local(snapshot.stale_after)
    detail = ""
    if snapshot.status == "unavailable" and snapshot.retrieved_at is not None:
        detail = (
            f"Ostatnie pobranie {retrieved_display} nie zawiera już użytecznych przyszłych danych."
        )
    elif snapshot.status == "stale":
        detail = (
            f"Ostatnia poprawna prognoza pochodzi z {retrieved_display}. "
            "Nowa próba pobrania nie powiodła się."
        )
    elif snapshot.status == "unavailable":
        detail = "Nie udało się pobrać prognozy modelowej."
    elif snapshot.retrieved_at is not None:
        detail = f"Prognoza pobrana {retrieved_display}."

    if snapshot.status == "unavailable":
        coverage_label = "Brak użytecznej prognozy w wybranym horyzoncie."
    elif coverage.complete:
        coverage_label = "Pełne pokrycie 24 godzin i 5 dni."
    else:
        coverage_label = (
            f"Prognoza częściowa: dostępne {coverage.observed_hourly_count} z "
            f"{coverage.expected_hourly_count} godzin i {coverage.observed_daily_count} z "
            f"{coverage.expected_daily_count} dni."
        )
        detail = f"{detail} {coverage_label}".strip()

    return {
        "status": snapshot.status,
        "status_label": _FORECAST_STATUS_LABELS[snapshot.status],
        "detail": detail,
        "coverage_label": coverage_label,
        "coverage": coverage,
        "has_hourly": coverage.has_hourly,
        "has_daily": coverage.has_daily,
        "is_partial": coverage.partial and snapshot.status != "unavailable",
        "hourly_count": len(hourly_items),
        "daily_count": len(daily_items),
        "hourly": hourly_items,
        "daily": daily_items,
        "trend": trend,
        "retrieved_display": retrieved_display if snapshot.retrieved_at else None,
        "retrieved_iso": format_utc_iso(snapshot.retrieved_at),
        "stale_after_display": (stale_after_display if snapshot.stale_after else None),
        "stale_after_iso": format_utc_iso(snapshot.stale_after),
        "is_stale": snapshot.status == "stale",
        "is_unavailable": snapshot.status == "unavailable",
        "source_name": FORECAST_SOURCE_NAME,
        "source_url": FORECAST_SOURCE_URL,
        "license_name": LICENSE_NAME,
        "license_url": LICENSE_URL,
    }


def build_sun_view(snapshot: ForecastSnapshot, now: datetime) -> dict[str, Any]:
    today = now.astimezone(WARSAW_TZ).date()
    day: DailyForecast | None = None
    for candidate in snapshot.daily:
        if candidate.sunrise is not None and candidate.sunset is not None:
            day = candidate
            break

    if day is None:
        return {
            "available": False,
            "day_label": "Dziś",
            "date_label": format_date_local(today),
            "sunrise": "—",
            "sunset": "—",
            "daylight": "—",
            "progress_pct": None,
            "sun_x": None,
            "sun_y": None,
            "phase": None,
            "progress_label": None,
            "path_description": "",
            "note": "Brak danych o wschodzie i zachodzie słońca.",
        }

    daylight = None
    progress = None
    phase = None
    progress_label = None
    sun_x = None
    sun_y = None
    path_description = ""
    if day.sunrise is not None and day.sunset is not None and day.sunset > day.sunrise:
        daylight = int((day.sunset - day.sunrise).total_seconds() // 60)
        total = (day.sunset - day.sunrise).total_seconds()
        ratio = min(max((now - day.sunrise).total_seconds() / total, 0.0), 1.0)
        progress = round(ratio * 100)
        sun_x = (1 - ratio) ** 2 * 20 + 2 * (1 - ratio) * ratio * 120 + ratio**2 * 220
        sun_y = (1 - ratio) ** 2 * 100 + 2 * (1 - ratio) * ratio * -10 + ratio**2 * 100
        if now < day.sunrise:
            phase = "Przed wschodem"
            progress_label = phase
        elif now > day.sunset:
            phase = "Po zachodzie"
            progress_label = phase
        else:
            phase = "Dzień"
            progress_label = f"Dzień · {progress}% światła dziennego"
        path_description = (
            f"Symboliczna droga słońca. Wschód {format_time_local(day.sunrise)}, "
            f"zachód {format_time_local(day.sunset)}. {phase}."
        )

    return {
        "available": True,
        "day_label": format_day_label(day.date, today),
        "date_label": format_date_local(day.date),
        "sunrise": format_time_local(day.sunrise),
        "sunset": format_time_local(day.sunset),
        "daylight": format_duration_minutes(daylight),
        "progress_pct": progress,
        "sun_x": round(sun_x, 1) if sun_x is not None else None,
        "sun_y": round(sun_y, 1) if sun_y is not None else None,
        "phase": phase,
        "progress_label": progress_label,
        "path_description": path_description,
        "note": "Dane modelowe Open-Meteo, nie pomiar IMGW.",
    }


def build_dashboard_context(
    *,
    weather: WeatherSnapshot,
    history: HistoryWindow,
    forecast: ForecastSnapshot,
    air_quality: AirQualitySnapshot,
    air_history: AirQualityHistory,
    metric_key: str,
    air_metric_key: str,
    now: datetime,
) -> dict[str, Any]:
    air_view = build_air_quality_view(air_quality, air_history, air_metric_key, now)
    return {
        "current": build_current_view(weather),
        "history": build_history_view(history, metric_key),
        "forecast": build_forecast_view(forecast, now),
        "air": air_view,
        "sun": build_sun_view(forecast, now),
        "location_name": STATION_NAME,
        "station_id": STATION_ID,
        "metric_key": metric_key,
        "air_metric_key": air_metric_key,
        "metric_default": DEFAULT_METRIC,
        "source_home_url": SOURCE_HOME_URL,
        "forecast_source_url": FORECAST_SOURCE_URL,
        "forecast_license_url": LICENSE_URL,
        "generated_display": format_datetime_local(now),
        "generated_iso": format_utc_iso(now),
    }
