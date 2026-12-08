from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

WARSAW_TZ = ZoneInfo("Europe/Warsaw")

MONTHS_PL = (
    "stycznia",
    "lutego",
    "marca",
    "kwietnia",
    "maja",
    "czerwca",
    "lipca",
    "sierpnia",
    "września",
    "października",
    "listopada",
    "grudnia",
)

MONTHS_SHORT_PL = (
    "sty",
    "lut",
    "mar",
    "kwi",
    "maj",
    "cze",
    "lip",
    "sie",
    "wrz",
    "paź",
    "lis",
    "gru",
)

WEEKDAYS_PL = (
    "poniedziałek",
    "wtorek",
    "środa",
    "czwartek",
    "piątek",
    "sobota",
    "niedziela",
)


def format_number(value: float | None, decimals: int = 1) -> str:
    if value is None:
        return "—"
    formatted = f"{value:.{decimals}f}".replace(".", ",")
    if formatted.startswith("-0,") and float(formatted.replace(",", ".")) == 0:
        formatted = formatted[1:]
    return formatted


def format_measurement(
    value: float | None,
    unit: str,
    *,
    decimals: int = 1,
    space: bool = True,
) -> str:
    if value is None:
        return "—"
    separator = " " if space else ""
    return f"{format_number(value, decimals)}{separator}{unit}"


def format_temperature(value: float | None) -> str:
    return format_measurement(value, "°C", decimals=1, space=False)


def format_humidity(value: float | None) -> str:
    decimals = 0 if value is None or float(value).is_integer() else 1
    return format_measurement(value, "%", decimals=decimals, space=False)


def format_probability(value: float | None) -> str:
    return format_measurement(value, "%", decimals=0, space=False)


def format_wind_speed(value: float | None) -> str:
    return format_measurement(value, "km/h", decimals=1)


def format_pressure(value: float | None) -> str:
    return format_measurement(value, "hPa", decimals=1)


def format_precipitation(value: float | None) -> str:
    return format_measurement(
        value, "mm", decimals=2 if value is not None and 0 < value < 0.1 else 1
    )


def to_warsaw(value: datetime) -> datetime:
    return value.astimezone(WARSAW_TZ)


def format_time_local(value: datetime | None) -> str:
    if value is None:
        return "—"
    return to_warsaw(value).strftime("%H:%M")


def format_datetime_local(value: datetime | None) -> str:
    if value is None:
        return "—"
    local = to_warsaw(value)
    return f"{local.day} {MONTHS_PL[local.month - 1]} {local.year}, {local:%H:%M}"


def format_date_local(value: date | datetime | None) -> str:
    if value is None:
        return "—"
    if isinstance(value, datetime):
        value = to_warsaw(value).date()
    return f"{value.day} {MONTHS_PL[value.month - 1]} {value.year}"


def format_short_date(value: date | datetime | None) -> str:
    if value is None:
        return "—"
    if isinstance(value, datetime):
        value = to_warsaw(value).date()
    return f"{value.day} {MONTHS_SHORT_PL[value.month - 1]}"


def format_day_label(value: date, today: date) -> str:
    if value == today:
        return "Dziś"
    if value.toordinal() == today.toordinal() + 1:
        return "Jutro"
    return WEEKDAYS_PL[value.weekday()].capitalize()


def format_duration_minutes(minutes: int | None) -> str:
    if minutes is None:
        return "—"
    hours, remainder = divmod(max(minutes, 0), 60)
    if hours and remainder:
        return f"{hours} godz. {remainder} min"
    if hours:
        return f"{hours} godz."
    return f"{remainder} min"


def format_utc_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def format_local_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return to_warsaw(value).isoformat()
