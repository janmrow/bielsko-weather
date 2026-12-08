from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.charts import (
    CHART_LEFT,
    PLOT_WIDTH,
    build_history_chart,
    build_hourly_trend,
)
from app.forecast import HourlyForecast, condition_for
from app.history import HISTORY_WINDOW, build_history_window
from app.weather import Observation

END = datetime(2026, 12, 8, 17, 5, tzinfo=UTC)
START = END - HISTORY_WINDOW


def observation(
    observed_at: datetime,
    *,
    temperature: float | None = 0.6,
    humidity: float | None = 93.0,
    pressure: float | None = 1023.2,
) -> Observation:
    return Observation(
        temperature_c=temperature if temperature is not None else 0.0,
        observed_at=observed_at,
        fetched_at=observed_at + timedelta(minutes=5),
        relative_humidity_pct=humidity,
        pressure_hpa=pressure,
    )


def test_empty_chart_is_explicit() -> None:
    window = build_history_window([], START, END)

    chart = build_history_chart(window, "temperature")

    assert chart.has_data is False
    assert chart.segments == ()
    assert chart.dots == ()
    assert chart.min_value is None
    assert "Brak dostępnych pomiarów" in chart.aria_description


def test_single_observation_is_drawn_as_a_dot() -> None:
    point = START + timedelta(hours=6)
    window = build_history_window([observation(point)], START, END)

    chart = build_history_chart(window, "temperature")

    assert chart.has_data is True
    assert chart.segments == ()
    assert len(chart.dots) == 1
    assert chart.dots[0].x == CHART_LEFT + PLOT_WIDTH * 0.25


def test_actual_timestamps_drive_horizontal_positions() -> None:
    observations = [
        observation(START + timedelta(hours=6)),
        observation(START + timedelta(hours=7)),
        observation(START + timedelta(hours=8)),
    ]
    window = build_history_window(observations, START, END)

    chart = build_history_chart(window, "temperature")
    tokens = chart.segments[0].path.replace("M ", "").replace("L ", "").split()
    xs = [float(tokens[index]) for index in range(0, len(tokens), 2)]

    assert len(chart.segments) == 1
    assert xs[0] == pytest.approx(CHART_LEFT + PLOT_WIDTH * 6 / 24, abs=0.1)
    assert xs[1] == pytest.approx(CHART_LEFT + PLOT_WIDTH * 7 / 24, abs=0.1)
    assert xs[2] == pytest.approx(CHART_LEFT + PLOT_WIDTH * 8 / 24, abs=0.1)


def test_hourly_gap_breaks_the_line() -> None:
    observations = [
        observation(START + timedelta(hours=1), temperature=1.0),
        observation(START + timedelta(hours=2), temperature=2.0),
        observation(START + timedelta(hours=5), temperature=5.0),
    ]
    window = build_history_window(observations, START, END)

    chart = build_history_chart(window, "temperature")

    assert len(chart.segments) == 1
    assert len(chart.dots) == 1
    assert chart.gap_count == 1
    assert "Liczba przerw w danych: 1" in chart.aria_description


def test_missing_metric_breaks_the_line_without_interpolation() -> None:
    observations = [
        observation(START + timedelta(hours=1), pressure=1020.0),
        observation(START + timedelta(hours=2), pressure=None),
        observation(START + timedelta(hours=3), pressure=1024.0),
    ]
    window = build_history_window(observations, START, END)

    chart = build_history_chart(window, "pressure")

    assert chart.has_data is True
    assert chart.segments == ()
    assert len(chart.dots) == 2
    assert chart.missing_metric_count == 1
    assert "Braki wybranej metryki: 1" in chart.aria_description


def test_temperature_min_max_and_ticks() -> None:
    observations = [
        observation(START + timedelta(hours=1), temperature=-2.0),
        observation(START + timedelta(hours=2), temperature=5.0),
    ]
    window = build_history_window(observations, START, END)

    chart = build_history_chart(window, "temperature")

    assert chart.min_value == -2.0
    assert chart.max_value == 5.0
    assert chart.min_label == "-2,0°C"
    assert chart.max_label == "5,0°C"
    assert len(chart.y_ticks) == 5
    assert len(chart.x_ticks) == 4
    assert chart.x_ticks[0].anchor == "start"
    assert chart.x_ticks[-1].anchor == "end"


def test_humidity_scale_stays_within_physical_bounds() -> None:
    observations = [
        observation(START + timedelta(hours=1), humidity=100.0),
        observation(START + timedelta(hours=2), humidity=100.0),
    ]
    window = build_history_window(observations, START, END)

    chart = build_history_chart(window, "humidity")

    assert chart.has_data is True
    assert chart.metric.unit == "%"
    values = [float(tick.label.replace("%", "").replace(",", ".")) for tick in chart.y_ticks]
    assert min(values) >= 0.0
    assert max(values) <= 100.0


def test_unknown_metric_falls_back_to_temperature() -> None:
    window = build_history_window([observation(START + timedelta(hours=1))], START, END)

    chart = build_history_chart(window, "unknown")

    assert chart.metric.key == "temperature"


def test_hourly_trend_uses_utc_timestamps_and_breaks_on_missing_temperature() -> None:
    hourly = tuple(
        HourlyForecast(
            valid_at=START + timedelta(hours=index),
            temperature_c=None if index == 2 else float(index),
            precipitation_probability_pct=10.0,
            weather_code=3,
            condition=condition_for(3),
        )
        for index in range(6)
    )

    trend = build_hourly_trend(hourly)

    assert trend.has_data is True
    assert len(trend.segments) == 2
    assert trend.min_label == "0,0°C"
    assert trend.max_label == "5,0°C"
    assert trend.dots == ()


def test_comparison_chart_uses_one_shared_scale_for_both_stations() -> None:
    from app.charts import ComparisonInput, build_comparison_chart

    first = ComparisonInput(
        key="kossak",
        label="Kossak",
        values=(
            (START + timedelta(hours=1), 10.0),
            (START + timedelta(hours=2), 20.0),
        ),
    )
    second = ComparisonInput(
        key="partyz",
        label="Partyzantów",
        values=(
            (START + timedelta(hours=1), 10.0),
            (START + timedelta(hours=2), 20.0),
        ),
        line_style="dashed",
        marker="square",
    )

    chart = build_comparison_chart((first, second), START, END, unit="µg/m³", label="PM10")

    assert chart.has_data is True
    assert len(chart.series) == 2
    assert chart.series[0].segments[0].path == chart.series[1].segments[0].path
    assert chart.series[0].min_label == "10,0 µg/m³"
    assert chart.series[0].max_label == "20,0 µg/m³"
    assert chart.series[1].line_style == "dashed"
    assert chart.series[1].marker == "square"
    assert len(chart.x_ticks) == 4
    assert len(chart.y_ticks) == 5


def test_comparison_chart_breaks_lines_at_gaps_and_missing_values() -> None:
    from app.charts import ComparisonInput, build_comparison_chart

    values = (
        (START + timedelta(hours=1), 10.0),
        (START + timedelta(hours=2), 11.0),
        (START + timedelta(hours=3), None),
        (START + timedelta(hours=4), 12.0),
        (START + timedelta(hours=8), 13.0),
    )
    chart = build_comparison_chart(
        (ComparisonInput(key="a", label="A", values=values),),
        START,
        END,
        unit="µg/m³",
        label="PM10",
    )

    series = chart.series[0]
    assert series.missing_count == 1
    assert series.gap_count == 1
    assert len(series.segments) == 1
    assert len(series.dots) == 2
    assert series.observation_count == 4
    assert series.segments[0].path.startswith("M ")
    assert "L " in series.segments[0].path


def test_comparison_chart_handles_a_single_point_and_empty_input() -> None:
    from app.charts import ComparisonInput, build_comparison_chart

    single = build_comparison_chart(
        (
            ComparisonInput(
                key="a",
                label="A",
                values=((START + timedelta(hours=1), 0.0),),
            ),
        ),
        START,
        END,
        unit="µg/m³",
        label="PM10",
    )
    assert single.has_data is True
    assert single.series[0].segments == ()
    assert len(single.series[0].dots) == 1
    assert single.series[0].min_label == "0,0 µg/m³"

    empty = build_comparison_chart((), START, END, unit="µg/m³", label="PM10")
    assert empty.has_data is False
    assert empty.series == ()
    assert "Brak zapisanych pomiarów" in empty.aria_description
