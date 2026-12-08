from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .air_quality import (
    DEFAULT_HISTORY_POLLUTANT,
    POLLUTANTS,
    AirQualityService,
)
from .air_quality import (
    history_to_api as air_quality_history_to_api,
)
from .air_quality import (
    snapshot_to_api as air_quality_snapshot_to_api,
)
from .charts import DEFAULT_METRIC, HISTORY_METRICS
from .collector import WeatherCollector
from .forecast import ForecastService, forecast_to_api
from .history import HISTORY_WINDOW, build_history_window, history_to_api
from .presentation import build_dashboard_context
from .weather import Observation, WeatherService, snapshot_to_api

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

_CSP = (
    "default-src 'none'; "
    "style-src 'self'; "
    "img-src 'self'; "
    "script-src 'none'; "
    "connect-src 'none'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)

_INVALID_PARAMETER_PAGE = """<!doctype html>
<html lang="pl">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Nieprawidłowy parametr — Bielsko Weather</title>
  <link rel="stylesheet" href="/static/styles.css">
</head>
<body>
  <main class="error-page">
    <h1>Nieprawidłowy parametr wykresu</h1>
    <p>Dostępne metryki pogody to temperatura, wilgotność i ciśnienie.</p>
    <p>Dostępne zanieczyszczenia to PM2,5, PM10, NO2, O3, SO2 i CO.</p>
    <p><a href="/">Wróć do panelu</a></p>
  </main>
</body>
</html>
"""


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    weather: WeatherService = app.state.weather
    forecast: ForecastService = app.state.forecast
    air_quality: AirQualityService | None = getattr(app.state, "air_quality", None)
    await weather.start()
    if air_quality is not None:
        await air_quality.start()
    collector = WeatherCollector(weather, forecast, air_quality)
    app.state.collector = collector
    collector.start()
    app.state.started = True
    logger.info("Bielsko Weather started")
    try:
        yield
    finally:
        app.state.started = False
        await collector.stop()
        logger.info("Bielsko Weather stopped")


def create_app(
    service: WeatherService | None = None,
    forecast_service: ForecastService | None = None,
    air_quality_service: AirQualityService | None = None,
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
    app.state.air_quality = air_quality_service or AirQualityService()
    app.state.collector = None
    app.state.started = False
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers["Content-Security-Policy"] = _CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if not request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    async def read_history(
        request_service: WeatherService,
        start: datetime,
        end: datetime,
    ) -> tuple[list[Observation], bool]:
        try:
            observations = await request_service.read_history(start, end)
        except Exception:
            logger.debug("History query failed; reporting storage as unavailable", exc_info=True)
            return [], False
        return observations, True

    async def read_forecast(
        forecast_service: ForecastService,
    ) -> Any:
        snapshot_method = getattr(forecast_service, "snapshot", None)
        if callable(snapshot_method):
            return await snapshot_method()
        return await forecast_service.get_forecast()

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        metric = request.query_params.get("metric", DEFAULT_METRIC)
        air_metric = request.query_params.get("aq", DEFAULT_HISTORY_POLLUTANT)
        if metric not in HISTORY_METRICS or air_metric not in POLLUTANTS:
            return HTMLResponse(
                _INVALID_PARAMETER_PAGE,
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )

        weather: WeatherService = request.app.state.weather
        forecast_service: ForecastService = request.app.state.forecast
        air_service: AirQualityService = request.app.state.air_quality
        weather_snapshot = await weather.snapshot()
        forecast_snapshot = await read_forecast(forecast_service)
        air_snapshot = await air_service.snapshot()
        now = weather.now()
        start = now - HISTORY_WINDOW
        observations, storage_available = await read_history(weather, start, now)
        window = build_history_window(
            observations,
            start,
            now,
            storage_available=storage_available,
        )
        air_end = air_service.now()
        air_history = await air_service.history(
            air_metric,
            air_end - HISTORY_WINDOW,
            air_end,
        )
        context = build_dashboard_context(
            weather=weather_snapshot,
            history=window,
            forecast=forecast_snapshot,
            air_quality=air_snapshot,
            air_history=air_history,
            metric_key=metric,
            air_metric_key=air_metric,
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
        snapshot = await request.app.state.weather.snapshot()
        response.headers["Cache-Control"] = "no-store"
        return snapshot_to_api(snapshot)

    @app.get("/api/weather/history")
    async def weather_history(request: Request, response: Response) -> dict[str, Any]:
        weather: WeatherService = request.app.state.weather
        end = weather.now()
        start = end - HISTORY_WINDOW
        observations, storage_available = await read_history(weather, start, end)
        window = build_history_window(
            observations,
            start,
            end,
            storage_available=storage_available,
        )
        response.headers["Cache-Control"] = "no-store"
        return history_to_api(window)

    @app.get("/api/weather/forecast")
    async def weather_forecast(request: Request, response: Response) -> dict[str, Any]:
        snapshot = await read_forecast(request.app.state.forecast)
        response.headers["Cache-Control"] = "no-store"
        return forecast_to_api(snapshot)

    @app.get("/api/air-quality/current")
    async def current_air_quality(request: Request, response: Response) -> dict[str, Any]:
        snapshot = await request.app.state.air_quality.snapshot()
        response.headers["Cache-Control"] = "no-store"
        return air_quality_snapshot_to_api(snapshot)

    @app.get("/api/air-quality/history")
    async def air_quality_history(
        request: Request,
        response: Response,
        pollutant: str = DEFAULT_HISTORY_POLLUTANT,
    ) -> dict[str, Any]:
        if pollutant not in POLLUTANTS:
            raise HTTPException(
                status_code=400,
                detail="Nieobsługiwane zanieczyszczenie. Dostępne: pm25, pm10, no2, o3, so2, co.",
            )
        air_service: AirQualityService = request.app.state.air_quality
        end = air_service.now()
        history = await air_service.history(pollutant, end - HISTORY_WINDOW, end)
        response.headers["Cache-Control"] = "no-store"
        return air_quality_history_to_api(history)

    @app.get("/healthz")
    async def healthz(response: Response) -> dict[str, str]:
        response.headers["Cache-Control"] = "no-store"
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(request: Request, response: Response) -> dict[str, Any]:
        collector: WeatherCollector | None = request.app.state.collector
        started = bool(request.app.state.started)
        collector_running = bool(collector is not None and collector.is_running)
        weather: WeatherService = request.app.state.weather
        forecast: ForecastService = request.app.state.forecast
        air_quality: AirQualityService = request.app.state.air_quality
        weather_health = weather.health()
        air_health = air_quality.health()
        provider_states = {
            "imgw": weather_health["provider"],
            "forecast": forecast.health()["provider"],
            "air_quality": air_health["provider"],
        }
        storage_ok = weather_health["storage"] == "ok" and air_health["storage"] == "ok"
        providers_ok = all(state in {"ok", "pending"} for state in provider_states.values())
        ready = started and collector_running
        if not ready:
            response.status_code = 503
        healthy = storage_ok and providers_ok
        response.headers["Cache-Control"] = "no-store"
        return {
            "status": "ready" if ready and healthy else "degraded" if ready else "not_ready",
            "checks": {
                "application": "ok" if started else "not_started",
                "collector": collector.status() if collector is not None else "not_started",
                "storage": {
                    "weather": weather_health["storage"],
                    "air_quality": air_health["storage"],
                },
                "providers": provider_states,
            },
        }

    return app


app = create_app()
