from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.collector import WeatherCollector
from app.main import _lifespan


class CountingService:
    def __init__(self, threshold: int = 1) -> None:
        self.calls = 0
        self.threshold = threshold
        self.reached = asyncio.Event()

    async def refresh_if_due(self) -> None:
        self.calls += 1
        if self.calls >= self.threshold:
            self.reached.set()


class BrokenService:
    async def refresh_if_due(self) -> None:
        raise RuntimeError("upstream exploded")


def test_run_once_collects_without_a_visitor_request() -> None:
    service = CountingService()

    asyncio.run(WeatherCollector(service).run_once())

    assert service.calls == 1


def test_run_once_also_refreshes_the_forecast() -> None:
    service = CountingService()

    class FakeForecast:
        def __init__(self) -> None:
            self.calls = 0

        async def refresh_if_due(self) -> None:
            self.calls += 1

    forecast = FakeForecast()

    asyncio.run(WeatherCollector(service, forecast).run_once())

    assert service.calls == 1
    assert forecast.calls == 1


def test_run_once_swallows_upstream_failures(caplog: pytest.LogCaptureFixture) -> None:
    async def scenario() -> None:
        await WeatherCollector(BrokenService()).run_once()

    asyncio.run(scenario())

    assert "Background observation collection failed" in caplog.text


def test_start_is_idempotent_and_stop_cancels_cleanly() -> None:
    async def scenario() -> None:
        service = CountingService(threshold=2)
        collector = WeatherCollector(service, interval=timedelta(0))

        first = collector.start()
        second = collector.start()
        assert first is second

        await service.reached.wait()
        await collector.stop()

        assert service.calls >= 2
        assert first.cancelled()
        assert collector._task is None

    asyncio.run(scenario())


def test_stop_before_start_is_a_noop() -> None:
    async def scenario() -> None:
        collector = WeatherCollector(CountingService())
        await collector.stop()
        assert collector._task is None

    asyncio.run(scenario())


def test_lifespan_starts_and_stops_the_collector() -> None:
    class FakeWeatherService:
        def __init__(self) -> None:
            self.started = False
            self.calls = 0
            self.collected = asyncio.Event()

        async def start(self) -> None:
            self.started = True

        async def refresh_if_due(self) -> None:
            self.calls += 1
            self.collected.set()

    class FakeForecastService:
        def __init__(self) -> None:
            self.calls = 0

        async def refresh_if_due(self) -> None:
            self.calls += 1

    async def scenario() -> None:
        weather = FakeWeatherService()
        forecast = FakeForecastService()
        app = SimpleNamespace(state=SimpleNamespace(weather=weather, forecast=forecast))

        async with _lifespan(app):
            await weather.collected.wait()
            collector = app.state.collector
            assert collector._task is not None

        assert weather.started is True
        assert weather.calls >= 1
        assert forecast.calls >= 1
        assert collector._task is None

    asyncio.run(scenario())
