from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from .forecast import HourlyForecast
from .formatting import (
    format_datetime_local,
    format_measurement,
    format_number,
    format_time_local,
)
from .history import GAP_THRESHOLD, HistoryWindow
from .weather import WARSAW_TZ, Observation

CHART_WIDTH = 560
CHART_HEIGHT = 260
CHART_LEFT = 46
CHART_RIGHT = 14
CHART_TOP = 16
CHART_BOTTOM = 34
PLOT_WIDTH = CHART_WIDTH - CHART_LEFT - CHART_RIGHT
PLOT_HEIGHT = CHART_HEIGHT - CHART_TOP - CHART_BOTTOM


@dataclass(frozen=True)
class MetricSpec:
    key: str
    label: str
    unit: str
    decimals: int
    tick_decimals: int
    min_padding: float
    space: bool
    clamp_min: float | None
    clamp_max: float | None
    value: Callable[[Observation], float | None]


HISTORY_METRICS: dict[str, MetricSpec] = {
    "temperature": MetricSpec(
        key="temperature",
        label="Temperatura",
        unit="°C",
        decimals=1,
        tick_decimals=1,
        min_padding=0.8,
        space=False,
        clamp_min=None,
        clamp_max=None,
        value=lambda observation: observation.temperature_c,
    ),
    "humidity": MetricSpec(
        key="humidity",
        label="Wilgotność",
        unit="%",
        decimals=0,
        tick_decimals=0,
        min_padding=4.0,
        space=False,
        clamp_min=0.0,
        clamp_max=100.0,
        value=lambda observation: observation.relative_humidity_pct,
    ),
    "pressure": MetricSpec(
        key="pressure",
        label="Ciśnienie",
        unit="hPa",
        decimals=1,
        tick_decimals=1,
        min_padding=1.5,
        space=True,
        clamp_min=None,
        clamp_max=None,
        value=lambda observation: observation.pressure_hpa,
    ),
}

DEFAULT_METRIC = "temperature"


@dataclass(frozen=True)
class ChartPoint:
    x: float
    y: float
    observed_at: datetime
    value: float
    break_before: bool = False


@dataclass(frozen=True)
class ChartSegment:
    path: str
    area_path: str


@dataclass(frozen=True)
class ChartTick:
    position: float
    label: str
    anchor: str = "middle"


@dataclass(frozen=True)
class HistoryChart:
    metric: MetricSpec
    has_data: bool
    width: int
    height: int
    left: int
    right: int
    top: int
    bottom: int
    segments: tuple[ChartSegment, ...]
    dots: tuple[ChartPoint, ...]
    min_value: float | None
    max_value: float | None
    min_label: str
    max_label: str
    y_ticks: tuple[ChartTick, ...]
    x_ticks: tuple[ChartTick, ...]
    aria_description: str
    gap_count: int
    missing_metric_count: int
    observation_count: int


@dataclass(frozen=True)
class TrendChart:
    has_data: bool
    width: int
    height: int
    segments: tuple[ChartSegment, ...]
    dots: tuple[ChartPoint, ...]
    min_label: str
    max_label: str
    aria_description: str


@dataclass(frozen=True)
class ComparisonInput:
    key: str
    label: str
    values: tuple[tuple[datetime, float | None], ...]
    line_style: str = "solid"
    marker: str = "circle"


@dataclass(frozen=True)
class ComparisonSeries:
    key: str
    label: str
    line_style: str
    marker: str
    segments: tuple[ChartSegment, ...]
    dots: tuple[ChartPoint, ...]
    min_value: float | None
    max_value: float | None
    min_label: str
    max_label: str
    observation_count: int
    gap_count: int
    missing_count: int


@dataclass(frozen=True)
class ComparisonChart:
    has_data: bool
    width: int
    height: int
    left: int
    right: int
    top: int
    bottom: int
    unit: str
    y_ticks: tuple[ChartTick, ...]
    x_ticks: tuple[ChartTick, ...]
    series: tuple[ComparisonSeries, ...]
    aria_description: str


def metric_spec(metric_key: str) -> MetricSpec:
    return HISTORY_METRICS.get(metric_key, HISTORY_METRICS[DEFAULT_METRIC])


def _x_for(value: datetime, start: datetime, end: datetime) -> float:
    span = (end - start).total_seconds()
    elapsed = (value - start).total_seconds()
    ratio = 0.0 if span <= 0 else min(max(elapsed / span, 0.0), 1.0)
    return CHART_LEFT + ratio * PLOT_WIDTH


def _y_for(value: float, lower: float, upper: float) -> float:
    span = upper - lower
    ratio = 0.5 if span <= 0 else (value - lower) / span
    return CHART_TOP + (1.0 - ratio) * PLOT_HEIGHT


def _bounds(values: list[float], spec: MetricSpec) -> tuple[float, float]:
    minimum = min(values)
    maximum = max(values)
    if minimum == maximum:
        lower = minimum - spec.min_padding
        upper = maximum + spec.min_padding
    else:
        padding = max((maximum - minimum) * 0.16, spec.min_padding)
        lower = minimum - padding
        upper = maximum + padding
    if spec.clamp_min is not None:
        lower = max(lower, spec.clamp_min)
    if spec.clamp_max is not None:
        upper = min(upper, spec.clamp_max)
    if lower >= upper:
        lower = minimum - spec.min_padding
        upper = maximum + spec.min_padding
        if spec.clamp_min is not None:
            lower = max(lower, spec.clamp_min)
        if spec.clamp_max is not None:
            upper = min(upper, spec.clamp_max)
    if lower >= upper:
        upper = lower + 1.0
        if spec.clamp_max is not None:
            upper = min(upper, spec.clamp_max)
            lower = upper - 1.0
    return lower, upper


def _segments(
    points: list[ChartPoint],
) -> tuple[tuple[ChartSegment, ...], tuple[ChartPoint, ...]]:
    segment_points: list[list[ChartPoint]] = []
    current: list[ChartPoint] = []
    for point in points:
        if current and (
            point.break_before or (point.observed_at - current[-1].observed_at) > GAP_THRESHOLD
        ):
            segment_points.append(current)
            current = []
        current.append(point)
    if current:
        segment_points.append(current)

    segments: list[ChartSegment] = []
    dots: list[ChartPoint] = []
    bottom = CHART_TOP + PLOT_HEIGHT
    for segment in segment_points:
        if len(segment) == 1:
            dots.append(segment[0])
            continue
        path = " ".join(
            [
                f"M {segment[0].x:.1f} {segment[0].y:.1f}",
                *[f"L {point.x:.1f} {point.y:.1f}" for point in segment[1:]],
            ]
        )
        area = (
            f"M {segment[0].x:.1f} {bottom:.1f} "
            f"L {segment[0].x:.1f} {segment[0].y:.1f} "
            + " ".join(f"L {point.x:.1f} {point.y:.1f}" for point in segment[1:])
            + f" L {segment[-1].x:.1f} {bottom:.1f} Z"
        )
        segments.append(ChartSegment(path=path, area_path=area))
    return tuple(segments), tuple(dots)


def build_history_chart(window: HistoryWindow, metric_key: str) -> HistoryChart:
    spec = metric_spec(metric_key)
    values: list[tuple[datetime, float | None]] = [
        (observation.observed_at, spec.value(observation)) for observation in window.observations
    ]
    valid_values = [value for _, value in values if value is not None]
    has_data = bool(valid_values)

    if not has_data:
        return HistoryChart(
            metric=spec,
            has_data=False,
            width=CHART_WIDTH,
            height=CHART_HEIGHT,
            left=CHART_LEFT,
            right=CHART_RIGHT,
            top=CHART_TOP,
            bottom=CHART_BOTTOM,
            segments=(),
            dots=(),
            min_value=None,
            max_value=None,
            min_label="—",
            max_label="—",
            y_ticks=(),
            x_ticks=(),
            aria_description=(
                f"Brak dostępnych pomiarów {spec.label.lower()} w ostatnich 24 godzinach."
            ),
            gap_count=0,
            missing_metric_count=sum(1 for _, value in values if value is None),
            observation_count=len(values),
        )

    lower, upper = _bounds(valid_values, spec)
    points: list[ChartPoint] = []
    gap_count = 0
    missing_metric_count = 0
    previous_time: datetime | None = None
    break_next = False
    for observed_at, value in values:
        if value is None:
            missing_metric_count += 1
            previous_time = None
            break_next = True
            continue
        timestamp_gap = previous_time is not None and (observed_at - previous_time) > GAP_THRESHOLD
        if timestamp_gap:
            gap_count += 1
        points.append(
            ChartPoint(
                x=_x_for(observed_at, window.start, window.end),
                y=_y_for(value, lower, upper),
                observed_at=observed_at,
                value=value,
                break_before=break_next or timestamp_gap,
            )
        )
        break_next = False
        previous_time = observed_at

    segments, dots = _segments(points)

    y_ticks = tuple(
        ChartTick(
            position=CHART_TOP + PLOT_HEIGHT * (1.0 - index / 4.0),
            label=format_number(
                lower + (upper - lower) * index / 4.0,
                spec.tick_decimals,
            ),
        )
        for index in range(5)
    )
    x_ticks: list[ChartTick] = []
    for index in range(4):
        position = CHART_LEFT + PLOT_WIDTH * index / 3.0
        tick_time = window.start + (window.end - window.start) * (index / 3.0)
        anchor = "start" if index == 0 else "end" if index == 3 else "middle"
        x_ticks.append(
            ChartTick(
                position=position,
                label=tick_time.astimezone(WARSAW_TZ).strftime("%H:%M"),
                anchor=anchor,
            )
        )

    minimum = min(valid_values)
    maximum = max(valid_values)
    min_label = format_measurement(minimum, spec.unit, decimals=spec.decimals, space=spec.space)
    max_label = format_measurement(maximum, spec.unit, decimals=spec.decimals, space=spec.space)
    gap_text = (
        f"Liczba przerw w danych: {gap_count}."
        if gap_count
        else "Brak przerw między kolejnymi pomiarami."
    )
    missing_text = (
        f"Braki wybranej metryki: {missing_metric_count}." if missing_metric_count else ""
    )
    aria_description = (
        f"Wykres {spec.label.lower()} od {format_datetime_local(window.start)} "
        f"do {format_datetime_local(window.end)}. "
        f"Dostępne pomiary: {len(points)} z {len(values)}. "
        f"Minimum {min_label}, maksimum {max_label}. {gap_text} {missing_text}"
    ).strip()

    return HistoryChart(
        metric=spec,
        has_data=True,
        width=CHART_WIDTH,
        height=CHART_HEIGHT,
        left=CHART_LEFT,
        right=CHART_RIGHT,
        top=CHART_TOP,
        bottom=CHART_BOTTOM,
        segments=segments,
        dots=dots,
        min_value=minimum,
        max_value=maximum,
        min_label=min_label,
        max_label=max_label,
        y_ticks=y_ticks,
        x_ticks=tuple(x_ticks),
        aria_description=aria_description,
        gap_count=gap_count,
        missing_metric_count=missing_metric_count,
        observation_count=len(values),
    )


def build_hourly_trend(hourly: tuple[HourlyForecast, ...]) -> TrendChart:
    width = 560
    height = 64
    left = 4
    top = 6
    bottom = 6
    plot_width = width - 2 * left
    plot_height = height - top - bottom

    values = [(item.valid_at, item.temperature_c) for item in hourly]
    valid_values = [value for _, value in values if value is not None]
    if not valid_values:
        return TrendChart(
            has_data=False,
            width=width,
            height=height,
            segments=(),
            dots=(),
            min_label="—",
            max_label="—",
            aria_description="Brak dostępnych temperatur w prognozie godzinowej.",
        )

    minimum = min(valid_values)
    maximum = max(valid_values)
    if minimum == maximum:
        lower = minimum - 1.0
        upper = maximum + 1.0
    else:
        lower = minimum
        upper = maximum

    start = values[0][0]
    end = values[-1][0]
    span = (end - start).total_seconds()
    points: list[ChartPoint] = []
    break_next = False
    for valid_at, value in values:
        if value is None:
            break_next = True
            continue
        ratio = 0.5 if span <= 0 else (valid_at - start).total_seconds() / span
        points.append(
            ChartPoint(
                x=left + ratio * plot_width,
                y=top + (1.0 - (value - lower) / (upper - lower)) * plot_height,
                observed_at=valid_at,
                value=value,
                break_before=break_next,
            )
        )
        break_next = False

    segment_points: list[list[ChartPoint]] = []
    current: list[ChartPoint] = []
    for point in points:
        if current and (
            point.break_before or (point.observed_at - current[-1].observed_at) > GAP_THRESHOLD
        ):
            segment_points.append(current)
            current = []
        current.append(point)
    if current:
        segment_points.append(current)

    segments: list[ChartSegment] = []
    dots: list[ChartPoint] = []
    bottom_y = top + plot_height
    for segment in segment_points:
        if len(segment) == 1:
            dots.append(segment[0])
            continue
        path = " ".join(
            [
                f"M {segment[0].x:.1f} {segment[0].y:.1f}",
                *[f"L {point.x:.1f} {point.y:.1f}" for point in segment[1:]],
            ]
        )
        area = (
            f"M {segment[0].x:.1f} {bottom_y:.1f} "
            f"L {segment[0].x:.1f} {segment[0].y:.1f} "
            + " ".join(f"L {point.x:.1f} {point.y:.1f}" for point in segment[1:])
            + f" L {segment[-1].x:.1f} {bottom_y:.1f} Z"
        )
        segments.append(ChartSegment(path=path, area_path=area))

    min_label = format_measurement(minimum, "°C", decimals=1, space=False)
    max_label = format_measurement(maximum, "°C", decimals=1, space=False)
    aria_description = (
        f"Trend temperatury w prognozie godzinowej. "
        f"Minimum {min_label}, maksimum {max_label}. "
        f"Godziny od {format_time_local(start)} do {format_time_local(end)}."
    )
    return TrendChart(
        has_data=True,
        width=width,
        height=height,
        segments=tuple(segments),
        dots=tuple(dots),
        min_label=min_label,
        max_label=max_label,
        aria_description=aria_description,
    )


def build_comparison_chart(
    inputs: tuple[ComparisonInput, ...],
    start: datetime,
    end: datetime,
    *,
    unit: str,
    label: str,
    decimals: int = 1,
) -> ComparisonChart:
    """Build one bounded, gap-aware chart with a shared scale across stations."""
    all_values = [value for item in inputs for _, value in item.values if value is not None]
    has_data = bool(all_values)
    if not has_data:
        return ComparisonChart(
            has_data=False,
            width=CHART_WIDTH,
            height=CHART_HEIGHT,
            left=CHART_LEFT,
            right=CHART_RIGHT,
            top=CHART_TOP,
            bottom=CHART_BOTTOM,
            unit=unit,
            y_ticks=(),
            x_ticks=(),
            series=(),
            aria_description=(
                f"Brak zapisanych pomiarów {label.lower()} dla wybranych stacji "
                "w ostatnich 24 godzinach."
            ),
        )

    minimum = min(all_values)
    maximum = max(all_values)
    padding = max((maximum - minimum) * 0.16, 1.0)
    lower = max(0.0, minimum - padding)
    upper = maximum + padding
    if upper <= lower:
        upper = lower + 1.0

    series_items: list[ComparisonSeries] = []
    for item in inputs:
        points: list[ChartPoint] = []
        previous_time: datetime | None = None
        break_next = False
        gap_count = 0
        missing_count = 0
        valid_values: list[float] = []
        for observed_at, value in item.values:
            if value is None:
                missing_count += 1
                previous_time = None
                break_next = True
                continue
            timestamp_gap = (
                previous_time is not None and (observed_at - previous_time) > GAP_THRESHOLD
            )
            if timestamp_gap:
                gap_count += 1
            valid_values.append(value)
            points.append(
                ChartPoint(
                    x=_x_for(observed_at, start, end),
                    y=_y_for(value, lower, upper),
                    observed_at=observed_at,
                    value=value,
                    break_before=break_next or timestamp_gap,
                )
            )
            break_next = False
            previous_time = observed_at

        segments, dots = _segments(points)
        series_items.append(
            ComparisonSeries(
                key=item.key,
                label=item.label,
                line_style=item.line_style,
                marker=item.marker,
                segments=segments,
                dots=dots,
                min_value=min(valid_values) if valid_values else None,
                max_value=max(valid_values) if valid_values else None,
                min_label=(
                    format_measurement(min(valid_values), unit, decimals=decimals)
                    if valid_values
                    else "—"
                ),
                max_label=(
                    format_measurement(max(valid_values), unit, decimals=decimals)
                    if valid_values
                    else "—"
                ),
                observation_count=len(valid_values),
                gap_count=gap_count,
                missing_count=missing_count,
            )
        )

    y_ticks = tuple(
        ChartTick(
            position=CHART_TOP + PLOT_HEIGHT * (1.0 - index / 4.0),
            label=format_number(lower + (upper - lower) * index / 4.0, decimals),
        )
        for index in range(5)
    )
    x_ticks: list[ChartTick] = []
    for index in range(4):
        position = CHART_LEFT + PLOT_WIDTH * index / 3.0
        tick_time = start + (end - start) * (index / 3.0)
        anchor = "start" if index == 0 else "end" if index == 3 else "middle"
        x_ticks.append(
            ChartTick(
                position=position,
                label=tick_time.astimezone(WARSAW_TZ).strftime("%H:%M"),
                anchor=anchor,
            )
        )

    station_summary = "; ".join(
        f"{item.label}: {item.observation_count} pomiarów, od {item.min_label} do {item.max_label}"
        for item in series_items
    )
    aria_description = (
        f"Wykres porównawczy {label.lower()} od {format_datetime_local(start)} "
        f"do {format_datetime_local(end)}. Wspólna skala. {station_summary}."
    )
    return ComparisonChart(
        has_data=True,
        width=CHART_WIDTH,
        height=CHART_HEIGHT,
        left=CHART_LEFT,
        right=CHART_RIGHT,
        top=CHART_TOP,
        bottom=CHART_BOTTOM,
        unit=unit,
        y_ticks=y_ticks,
        x_ticks=tuple(x_ticks),
        series=tuple(series_items),
        aria_description=aria_description,
    )
