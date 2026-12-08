from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .charts import DEFAULT_METRIC, HISTORY_METRICS
from .collector import WeatherCollector
from .forecast import ForecastService, forecast_to_api
from .history import HISTORY_WINDOW, build_history_window, history_to_api
from .presentation import build_dashboard_context
from .weather import Observation, WeatherService, snapshot_to_api

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

_INVALID_METRIC_PAGE = """<!doctype html>
<html lang="pl">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Nieprawidłowy wykres — Bielsko Weather</title>
  <link rel="stylesheet" href="/static/styles.css">
</head>
<body>
  <main class="error-page">
    <h1>Nieprawidłowy parametr wykresu</h1>
    <p>Dostępne metryki to temperatura, wilgotność i ciśnienie.</p>
    <p><a href="/">Wróć do panelu pogodowego</a></p>
  </main>
</body>
</html>
"""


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

    async def read_history(
        service: WeatherService, start: datetime, end: datetime
    ) -> list[Observation]:
        try:
            return await service.read_history(start, end)
        except Exception:
            logger.exception("History query failed; rendering without stored observations")
            return []

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        metric = request.query_params.get("metric", DEFAULT_METRIC)
        if metric not in HISTORY_METRICS:
            return HTMLResponse(
                _INVALID_METRIC_PAGE,
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )

        service: WeatherService = request.app.state.weather
        forecast_service: ForecastService = request.app.state.forecast
        forecast_task = asyncio.create_task(forecast_service.get_forecast())
        try:
            # Finish the observation refresh before reading history, so the
            # current card and the chart always describe the same persisted data.
            weather = await service.get_current()
            now = service.now()
            start = now - HISTORY_WINDOW
            observations = await read_history(service, start, now)
            forecast = await forecast_task
        finally:
            if not forecast_task.done():
                forecast_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await forecast_task
        window = build_history_window(observations, start, now)
        context = build_dashboard_context(
            weather=weather,
            history=window,
            forecast=forecast,
            metric_key=metric,
            now=now,
        )
        rendered = templates.TemplateResponse(
            request=request,
            name="index.html",
            context=context,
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
        observations = await read_history(service, start, end)
        response.headers["Cache-Control"] = "no-store"
        return history_to_api(build_history_window(observations, start, end))

    @app.get("/api/weather/forecast")
    async def weather_forecast(request: Request, response: Response) -> dict[str, Any]:
        snapshot = await request.app.state.forecast.get_forecast()
        response.headers["Cache-Control"] = "no-store"
        return forecast_to_api(snapshot)

    return app


app = create_app()
