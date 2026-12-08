from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .collector import WeatherCollector
from .forecast import ForecastService, forecast_to_api
from .history import HISTORY_WINDOW, build_history_window, history_to_api
from .weather import (
    SOURCE_HOME_URL,
    WARSAW_TZ,
    WeatherService,
    WeatherSnapshot,
    snapshot_to_api,
)

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

_MONTHS_PL = (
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


def _format_temperature(value: float | None) -> str:
    if value is None:
        return "—"
    formatted = f"{value:.1f}".replace(".", ",")
    if formatted == "-0,0":
        formatted = "0,0"
    return f"{formatted}°C"


def _format_warsaw_datetime(value: Any) -> str:
    local = value.astimezone(WARSAW_TZ)
    return f"{local.day} {_MONTHS_PL[local.month - 1]} {local.year}, {local:%H:%M}"


def _template_context(snapshot: WeatherSnapshot) -> dict[str, Any]:
    observed_at = snapshot.observed_at
    fetched_at = snapshot.fetched_at
    return {
        "weather": snapshot,
        "temperature_display": _format_temperature(snapshot.temperature_c),
        "observed_display": (
            _format_warsaw_datetime(observed_at) if observed_at is not None else None
        ),
        "observed_iso": (
            observed_at.astimezone(WARSAW_TZ).isoformat() if observed_at is not None else None
        ),
        "fetched_display": (
            _format_warsaw_datetime(fetched_at) if fetched_at is not None else None
        ),
        "fetched_iso": (
            fetched_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
            if fetched_at is not None
            else None
        ),
        "fetch_label": ("Ostatnie udane pobranie" if snapshot.status == "stale" else "Pobrano"),
        "status_label": _STATUS_LABELS[snapshot.status],
        "status_detail": _STATUS_DETAILS[snapshot.status],
        "source_home_url": SOURCE_HOME_URL,
    }


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    await app.state.weather.start()
    collector = WeatherCollector(app.state.weather, app.state.forecast)
    app.state.collector = collector
    collector.start()
    try:
        yield
    finally:
        await collector.stop()


def create_app(
    service: WeatherService | None = None,
    forecast_service: ForecastService | None = None,
) -> FastAPI:
    app = FastAPI(
        title="Bielsko Weather",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_lifespan,
    )
    app.state.weather = service or WeatherService()
    app.state.forecast = forecast_service or ForecastService()
    app.state.collector = None
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        snapshot = await request.app.state.weather.get_current()
        rendered = templates.TemplateResponse(
            request=request,
            name="index.html",
            context=_template_context(snapshot),
        )
        rendered.headers["Cache-Control"] = "no-store"
        return rendered

    @app.get("/api/weather/current")
    async def current_weather(request: Request, response: Response) -> dict[str, Any]:
        snapshot = await request.app.state.weather.get_current()
        response.headers["Cache-Control"] = "no-store"
        return snapshot_to_api(snapshot)

    @app.get("/api/weather/history")
    async def weather_history(request: Request, response: Response) -> dict[str, Any]:
        service = request.app.state.weather
        end = service.now()
        start = end - HISTORY_WINDOW
        observations = await service.read_history(start, end)
        response.headers["Cache-Control"] = "no-store"
        return history_to_api(build_history_window(observations, start, end))

    @app.get("/api/weather/forecast")
    async def weather_forecast(request: Request, response: Response) -> dict[str, Any]:
        snapshot = await request.app.state.forecast.get_forecast()
        response.headers["Cache-Control"] = "no-store"
        return forecast_to_api(snapshot)

    return app


app = create_app()
