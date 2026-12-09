from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from app.forecast import (
    DailyForecast,
    ForecastSnapshot,
    HourlyForecast,
    condition_for,
)
from app.formatting import (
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
    format_temperature,
    format_time_local,
    format_wind_speed,
)
from app.history import HISTORY_WINDOW, build_history_window
from app.presentation import (
    build_current_view,
    build_dashboard_context,
    build_forecast_view,
    build_history_view,
    build_sun_view,
)
from app.weather import Observation, WeatherSnapshot

END = datetime(2026, 12, 8, 17, 5, tzinfo=UTC)
START = END - HISTORY_WINDOW


def observation(
    observed_at: datetime,
    *,
    temperature: float = 0.6,
    humidity: float | None = 93.0,
    pressure: float | None = 1023.2,
) -> Observation:
    return Observation(
        temperature_c=temperature,
        observed_at=observed_at,
        fetched_at=observed_at + timedelta(minutes=5),
        relative_humidity_pct=humidity,
        wind_speed_kmh=10.8,
        wind_direction_deg=250.0,
        pressure_hpa=pressure,
        precipitation_mm=0.01,
    )


def weather_snapshot(
    *,
    status: str = "fresh",
    temperature: float | None = 0.6,
    humidity: float | None = 93.0,
    wind: float | None = 10.8,
    direction: float | None = 250.0,
    pressure: float | None = 1023.2,
    precipitation: float | None = 0.01,
    observed_at: datetime | None = END,
) -> WeatherSnapshot:
    return WeatherSnapshot(
        temperature_c=temperature,
        observed_at=observed_at,
        fetched_at=END if observed_at is not None else None,
        status=status,  # type: ignore[arg-type]
        relative_humidity_pct=humidity,
        wind_speed_kmh=wind,
        wind_direction_deg=direction,
        pressure_hpa=pressure,
        precipitation_mm=precipitation,
    )


def forecast_snapshot(
    *,
    status: str = "fresh",
    hourly_count: int = 24,
    daily_count: int = 5,
    missing_temperature: bool = False,
) -> ForecastSnapshot:
    hourly = tuple(
        HourlyForecast(
            valid_at=END + timedelta(hours=index + 1),
            temperature_c=None if missing_temperature else 1.0 + index * 0.1,
            precipitation_probability_pct=45.0,
            weather_code=61,
            condition=condition_for(61),
        )
        for index in range(hourly_count)
    )
    daily = tuple(
        DailyForecast(
            date=date(2026, 12, 8) + timedelta(days=index),
            temperature_min_c=-2.0 + index,
            temperature_max_c=3.0 + index,
            weather_code=3,
            condition=condition_for(3),
            precipitation_probability_max_pct=80.0,
            sunrise=datetime(2026, 12, 8, 6, 30, tzinfo=UTC) + timedelta(days=index),
            sunset=datetime(2026, 12, 8, 14, 45, tzinfo=UTC) + timedelta(days=index),
            daylight_duration_minutes=495,
        )
        for index in range(daily_count)
    )
    return ForecastSnapshot(
        status=status,  # type: ignore[arg-type]
        hourly=() if status == "unavailable" else hourly,
        daily=() if status == "unavailable" else daily,
        retrieved_at=END,
        stale_after=END + timedelta(hours=2),
        captured_at=END,
    )


def test_polish_number_and_measurement_formatting() -> None:
    assert format_number(0.0) == "0,0"
    assert format_number(-0.0) == "0,0"
    assert format_number(None) == "—"
    assert format_temperature(0.6) == "0,6°C"
    assert format_temperature(None) == "—"
    assert format_humidity(93.0) == "93%"
    assert format_humidity(93.5) == "93,5%"
    assert format_humidity(0.0) == "0%"
    assert format_probability(45.0) == "45%"
    assert format_wind_speed(10.8) == "10,8 km/h"
    assert format_pressure(1023.2) == "1023,2 hPa"
    assert format_precipitation(0.01) == "0,01 mm"
    assert format_precipitation(0.0) == "0,0 mm"
    assert format_precipitation(None) == "—"
    assert format_measurement(None, "hPa") == "—"


def test_polish_day_labels_and_duration() -> None:
    today = date(2026, 12, 8)

    assert format_day_label(today, today) == "Dziś"
    assert format_day_label(date(2026, 12, 9), today) == "Jutro"
    assert format_day_label(date(2026, 12, 10), today) == "Czwartek"
    assert format_date_local(today) == "8 grudnia 2026"
    assert format_time_local(datetime(2026, 12, 8, 16, 0, tzinfo=UTC)) == "17:00"
    assert format_duration_minutes(495) == "8 godz. 15 min"
    assert format_duration_minutes(60) == "1 godz."
    assert format_duration_minutes(15) == "15 min"
    assert format_duration_minutes(None) == "—"


def test_local_time_handles_spring_forward() -> None:
    before = datetime(2026, 3, 29, 0, 30, tzinfo=UTC)
    after = datetime(2026, 3, 29, 1, 30, tzinfo=UTC)

    assert format_datetime_local(before) == "29 marca 2026, 01:30"
    assert format_datetime_local(after) == "29 marca 2026, 03:30"
    assert format_local_iso(before).endswith("+01:00")
    assert format_local_iso(after).endswith("+02:00")


def test_local_time_handles_autumn_fold() -> None:
    before = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    after = datetime(2026, 10, 25, 1, 30, tzinfo=UTC)

    assert format_datetime_local(before) == "25 października 2026, 02:30"
    assert format_datetime_local(after) == "25 października 2026, 02:30"
    assert format_local_iso(before).endswith("+02:00")
    assert format_local_iso(after).endswith("+01:00")


def test_current_view_distinguishes_zero_from_missing() -> None:
    zero = build_current_view(
        weather_snapshot(humidity=0.0, wind=0.0, direction=0.0, pressure=1000.0, precipitation=0.0)
    )
    missing = build_current_view(
        weather_snapshot(
            temperature=None,
            humidity=None,
            wind=None,
            direction=None,
            pressure=None,
            precipitation=None,
            observed_at=None,
            status="unavailable",
        )
    )

    assert [widget["value"] for widget in zero["widgets"]] == [
        "0%",
        "0,0 km/h",
        "1000,0 hPa",
        "0,0 mm",
    ]
    assert all(widget["available"] for widget in zero["widgets"])
    assert [widget["value"] for widget in missing["widgets"]] == ["—", "—", "—", "—"]
    assert not any(widget["available"] for widget in missing["widgets"])
    assert missing["temperature_value"] == "—"
    assert missing["temperature_display"] == "—"
    assert "0,0°C" not in missing["temperature_display"]


def test_current_view_exposes_station_status_and_source_notes() -> None:
    view = build_current_view(weather_snapshot(status="stale"))

    assert view["status_label"] == "Nieaktualne"
    assert view["status_detail"] == "Ostatni poprawny pomiar może być nieaktualny."
    assert view["station_id"] == "12600"
    assert view["station_name"] == "Bielsko-Biała"
    assert view["fetch_label"] == "Ostatnie udane pobranie"
    assert view["widgets"][2]["note"] == "poziom odniesienia nieokreślony"
    assert view["widgets"][3]["note"] == "suma z pomiaru · okres nieokreślony"


def test_history_view_has_honest_empty_and_complete_states() -> None:
    empty = build_history_view(build_history_window([], START, END), "temperature")
    complete_observations = [
        observation(
            START + timedelta(minutes=55) + timedelta(hours=index), temperature=float(index)
        )
        for index in range(24)
    ]
    complete = build_history_view(
        build_history_window(complete_observations, START, END),
        "temperature",
    )

    assert empty["has_data"] is False
    assert "Historia jest jeszcze zbierana" in empty["coverage_label"]
    assert len(empty["metrics"]) == 3
    assert empty["metrics"][0]["key"] == "temperature"
    assert empty["metrics"][0]["active"] is True

    assert complete["has_data"] is True
    assert complete["coverage_status"] == "complete"
    assert complete["coverage_label"] == "Pełne pokrycie ostatnich 24 godzin."
    assert complete["min_label"] == "0,0°C"
    assert complete["max_label"] == "23,0°C"


def test_history_view_selects_humidity_and_lists_values() -> None:
    observations = [
        observation(START + timedelta(hours=1), humidity=80.0),
        observation(START + timedelta(hours=2), humidity=None),
    ]
    window = build_history_window(observations, START, END)

    view = build_history_view(window, "humidity")

    assert view["metric_key"] == "humidity"
    assert view["metric_title"] == "Wilgotność"
    assert view["metrics"][1]["active"] is True
    assert view["records"][0]["value"] == "80%"
    assert view["records"][1]["value"] == "—"
    assert view["records"][1]["missing"] is True


def test_forecast_view_is_clearly_model_based_and_has_five_days() -> None:
    view = build_forecast_view(forecast_snapshot(), END)

    assert view["status_label"] == "Prognoza aktualna"
    assert view["source_name"] == "Open-Meteo"
    assert len(view["hourly"]) == 24
    assert len(view["daily"]) == 5
    assert [day["day_label"] for day in view["daily"]] == [
        "Dziś",
        "Jutro",
        "Czwartek",
        "Piątek",
        "Sobota",
    ]
    assert view["daily"][0]["condition"] == "Zachmurzone"
    assert view["daily"][0]["temperature_min"] == "-2,0°C"
    assert view["daily"][0]["temperature_max"] == "3,0°C"
    assert 0.0 <= view["daily"][0]["range_left"] <= 100.0
    assert 0.0 <= view["daily"][0]["range_width"] <= 100.0
    assert view["trend"].has_data is True


def test_forecast_view_stale_and_unavailable_states() -> None:
    stale = build_forecast_view(forecast_snapshot(status="stale"), END)
    unavailable = build_forecast_view(forecast_snapshot(status="unavailable"), END)

    assert stale["status_label"] == "Prognoza może być nieaktualna"
    assert "Ostatnia poprawna prognoza" in stale["detail"]
    assert stale["is_stale"] is True

    assert unavailable["status_label"] == "Prognoza niedostępna"
    assert "nie zawiera już użytecznych przyszłych danych" in unavailable["detail"]
    assert unavailable["has_hourly"] is False
    assert unavailable["has_daily"] is False


def test_forecast_missing_temperature_is_not_rendered_as_zero() -> None:
    view = build_forecast_view(forecast_snapshot(missing_temperature=True), END)

    assert view["hourly"][0]["temperature"] == "—"
    assert view["hourly"][0]["temperature_value"] == "—"
    assert view["daily"][0]["temperature_min"] == "-2,0°C"


def test_sun_view_uses_model_data_and_derives_daylight() -> None:
    view = build_sun_view(forecast_snapshot(), END)

    assert view["available"] is True
    assert view["day_label"] == "Dziś"
    assert view["sunrise"] == "07:30"
    assert view["sunset"] == "15:45"
    assert view["daylight"] == "8 godz. 15 min"
    assert view["phase"] == "Po zachodzie"
    assert view["progress_label"] == "Po zachodzie"
    assert view["progress_pct"] == 100
    assert view["sun_x"] == 220.0
    assert view["sun_y"] == 100.0
    assert "Open-Meteo" in view["note"]

    daytime = build_sun_view(
        forecast_snapshot(),
        datetime(2026, 12, 8, 10, 0, tzinfo=UTC),
    )
    assert daytime["phase"] == "Dzień"
    assert "światła dziennego" in daytime["progress_label"]
    assert 0 < daytime["progress_pct"] < 100
    assert daytime["sun_y"] < 100.0

    before_sunrise = build_sun_view(
        forecast_snapshot(),
        datetime(2026, 12, 8, 5, 0, tzinfo=UTC),
    )
    assert before_sunrise["phase"] == "Przed wschodem"
    assert before_sunrise["progress_pct"] == 0


def test_sun_view_is_honest_when_unavailable() -> None:
    view = build_sun_view(
        ForecastSnapshot(
            status="unavailable",
            hourly=(),
            daily=(),
            retrieved_at=None,
            stale_after=None,
            captured_at=END,
        ),
        END,
    )

    assert view["available"] is False
    assert view["sunrise"] == "—"
    assert view["sunset"] == "—"


def test_dashboard_context_carries_attribution_and_metric() -> None:
    from app.air_quality import AirQualityHistory, AirQualitySnapshot

    context = build_dashboard_context(
        weather=weather_snapshot(),
        history=build_history_window([observation(START + timedelta(hours=1))], START, END),
        forecast=forecast_snapshot(),
        air_quality=AirQualitySnapshot(
            stations=(),
            last_attempt_at=None,
            last_success_at=None,
            storage_available=True,
            captured_at=END,
        ),
        air_history=AirQualityHistory(
            pollutant="pm10",
            start=START,
            end=END,
            series=(),
            storage_available=True,
        ),
        metric_key="pressure",
        air_metric_key="pm10",
        now=END,
    )

    assert context["metric_key"] == "pressure"
    assert context["air_metric_key"] == "pm10"
    assert context["air"]["selected"]["key"] == "pm10"
    assert context["location_name"] == "Bielsko-Biała"
    assert context["source_home_url"] == "https://danepubliczne.imgw.pl/"
    assert context["forecast_source_url"] == "https://open-meteo.com/"
    assert context["forecast_license_url"] == "https://open-meteo.com/en/license"
    assert context["generated_display"] == "8 grudnia 2026, 18:05"


def test_clear_sky_at_night_uses_a_neutral_night_icon() -> None:
    hourly = (
        HourlyForecast(
            valid_at=datetime(2026, 12, 8, 20, tzinfo=UTC),
            temperature_c=-2.0,
            precipitation_probability_pct=0.0,
            weather_code=0,
            condition=condition_for(0),
        ),
    )
    daily = (
        DailyForecast(
            date=date(2026, 12, 8),
            temperature_min_c=-3.0,
            temperature_max_c=2.0,
            weather_code=0,
            condition=condition_for(0),
            precipitation_probability_max_pct=0.0,
            sunrise=datetime(2026, 12, 8, 6, 30, tzinfo=UTC),
            sunset=datetime(2026, 12, 8, 14, 45, tzinfo=UTC),
            daylight_duration_minutes=495,
        ),
    )
    snapshot = ForecastSnapshot(
        status="fresh",
        hourly=hourly,
        daily=daily,
        retrieved_at=END,
        stale_after=END + timedelta(hours=2),
        captured_at=END,
    )

    view = build_forecast_view(snapshot, END)
    assert view["hourly"][0]["icon"] == "clear-night"
    assert "noc" in view["hourly"][0]["condition"].lower()
    assert "noc" in view["hourly"][0]["aria_label"].lower()
