from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta

from .forecast import ForecastService
from .weather import REFRESH_INTERVAL, WeatherService

logger = logging.getLogger(__name__)


class WeatherCollector:
    """One long-lived background task for observations and forecast refresh."""

    def __init__(
        self,
        service: WeatherService,
        forecast: ForecastService | None = None,
        *,
        interval: timedelta = REFRESH_INTERVAL,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._service = service
        self._forecast = forecast
        self._interval = interval
        self._sleep = sleep
        self._task: asyncio.Task[None] | None = None

    async def run_once(self) -> None:
        try:
            await self._service.refresh_if_due()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Background observation collection failed")

        if self._forecast is None:
            return
        try:
            await self._forecast.refresh_if_due()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Background forecast refresh failed")

    async def run(self) -> None:
        while True:
            await self.run_once()
            await self._sleep(self._interval.total_seconds())

    def start(self) -> asyncio.Task[None]:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name="weather-background-collector")
            logger.info("Background weather collector started")
        return self._task

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        logger.info("Background weather collector stopped")
