from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Protocol

logger = logging.getLogger(__name__)


class RefreshableService(Protocol):
    async def refresh_if_due(self) -> bool: ...

    def seconds_until_due(self) -> float: ...


@dataclass
class _Provider:
    name: str
    service: RefreshableService
    fallback_interval: timedelta
    task: asyncio.Task[None] | None = field(default=None, init=False)


class WeatherCollector:
    """Independent supervised refresh loops, one per upstream provider."""

    def __init__(
        self,
        weather: RefreshableService,
        forecast: RefreshableService | None = None,
        air_quality: RefreshableService | None = None,
        *,
        weather_interval: timedelta = timedelta(minutes=10),
        forecast_interval: timedelta = timedelta(minutes=30),
        air_quality_interval: timedelta = timedelta(minutes=30),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._sleep = sleep
        self._providers = [
            _Provider("IMGW", weather, weather_interval),
        ]
        if forecast is not None:
            self._providers.append(_Provider("Open-Meteo", forecast, forecast_interval))
        if air_quality is not None:
            self._providers.append(_Provider("GIOŚ", air_quality, air_quality_interval))

    async def _run_provider(self, provider: _Provider) -> None:
        logger.info("Background %s collector started", provider.name)
        while True:
            try:
                await provider.service.refresh_if_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Background %s collection failed", provider.name)
                delay = provider.fallback_interval.total_seconds()
            else:
                try:
                    delay = provider.service.seconds_until_due()
                except Exception:
                    logger.exception("Background %s scheduling failed", provider.name)
                    delay = provider.fallback_interval.total_seconds()
            await self._sleep(max(delay, 0.5))

    async def _run_once_provider(self, provider: _Provider) -> None:
        try:
            await provider.service.refresh_if_due()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Background %s collection failed", provider.name)

    async def run_once(self) -> None:
        """Run one non-overlapping collection pass. Used by verification/tests."""
        await asyncio.gather(
            *(self._run_once_provider(provider) for provider in self._providers),
        )

    def _task_done(self, provider: _Provider, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exception = task.exception()
        if exception is not None:
            logger.error(
                "Background %s collector terminated unexpectedly",
                provider.name,
                exc_info=(type(exception), exception, exception.__traceback__),
            )
        else:
            logger.warning("Background %s collector stopped unexpectedly", provider.name)

    def start(self) -> tuple[asyncio.Task[None], ...]:
        running = [provider.task for provider in self._providers]
        if all(task is not None and not task.done() for task in running):
            return tuple(task for task in running if task is not None)
        for provider in self._providers:
            if provider.task is not None and not provider.task.done():
                provider.task.cancel()
            task = asyncio.create_task(
                self._run_provider(provider),
                name=f"weather-collector-{provider.name.lower()}",
            )
            provider.task = task
            task.add_done_callback(
                lambda finished, selected=provider: self._task_done(selected, finished)
            )
        logger.info("Background weather collectors started")
        return tuple(provider.task for provider in self._providers if provider.task is not None)

    @property
    def tasks(self) -> tuple[asyncio.Task[None], ...]:
        return tuple(provider.task for provider in self._providers if provider.task is not None)

    def status(self) -> dict[str, str]:
        return {
            provider.name: (
                "running" if provider.task is not None and not provider.task.done() else "stopped"
            )
            for provider in self._providers
        }

    @property
    def is_running(self) -> bool:
        tasks = self.tasks
        return bool(tasks) and all(not task.done() for task in tasks)

    async def stop(self) -> None:
        tasks = self.tasks
        if not tasks:
            return
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for provider in self._providers:
            provider.task = None
        logger.info("Background weather collectors stopped")
