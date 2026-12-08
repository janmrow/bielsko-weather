from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta

from .weather import REFRESH_INTERVAL, WeatherService

logger = logging.getLogger(__name__)


class ObservationCollector:
    """One long-lived background task that refills the shared observation cache."""

    def __init__(
        self,
        service: WeatherService,
        *,
        interval: timedelta = REFRESH_INTERVAL,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._service = service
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

    async def run(self) -> None:
        while True:
            await self.run_once()
            await self._sleep(self._interval.total_seconds())

    def start(self) -> asyncio.Task[None]:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name="weather-observation-collector")
            logger.info("Background observation collector started")
        return self._task

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        logger.info("Background observation collector stopped")
