from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.collector import WeatherCollector
from app.main import _lifespan


class FakeService:
    def __init__(
        self,
        *,
        fail: bool = False,
        delay: asyncio.Event | None = None,
        due: float = 0.0,
    ) -> None:
        self.calls = 0
        self.active = 0
        self.max_active = 0
        self.fail = fail
        self.delay = delay
        self.due = due
        self.called = asyncio.Event()

    async def refresh_if_due(self) -> bool:
        self.calls += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.called.set()
        try:
            if self.delay is not None:
                await self.delay.wait()
            if self.fail:
                raise RuntimeError("upstream failed")
            return True
        finally:
            self.active -= 1

    def seconds_until_due(self) -> float:
        return self.due


async def idle_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def test_run_once_refreshes_all_providers_without_a_visitor() -> None:
    weather = FakeService()
    forecast = FakeService()
    air = FakeService()

    asyncio.run(WeatherCollector(weather, forecast, air).run_once())

    assert (weather.calls, forecast.calls, air.calls) == (1, 1, 1)


def test_slow_provider_does_not_delay_another_provider() -> None:
    release_weather = asyncio.Event()

    async def scenario() -> None:
        weather = FakeService(delay=release_weather)
        forecast = FakeService()
        collector = WeatherCollector(weather, forecast, sleep=idle_sleep)
        collector.start()
        try:
            await asyncio.wait_for(forecast.called.wait(), timeout=1.0)
            assert weather.calls == 1
            assert forecast.calls == 1
        finally:
            release_weather.set()
            await collector.stop()

    asyncio.run(scenario())


def test_failed_provider_is_contained_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    async def scenario() -> None:
        weather = FakeService(fail=True)
        forecast = FakeService()
        collector = WeatherCollector(weather, forecast, sleep=idle_sleep)
        collector.start()
        try:
            await asyncio.wait_for(forecast.called.wait(), timeout=1.0)
            await asyncio.sleep(0)
        finally:
            await collector.stop()

    asyncio.run(scenario())

    assert "collection failed" in caplog.text


def test_no_overlapping_refreshes_for_the_same_provider() -> None:
    release = asyncio.Event()

    async def scenario() -> None:
        weather = FakeService(delay=release, due=0.0)
        collector = WeatherCollector(weather, sleep=idle_sleep)
        collector.start()
        try:
            await asyncio.wait_for(weather.called.wait(), timeout=1.0)
            await asyncio.sleep(0.02)
            assert weather.max_active == 1
        finally:
            release.set()
            await collector.stop()

    asyncio.run(scenario())


def test_start_is_idempotent_and_stop_cancels_all_tasks() -> None:
    async def scenario() -> None:
        weather = FakeService(due=0.0)
        forecast = FakeService(due=0.0)
        collector = WeatherCollector(weather, forecast, sleep=idle_sleep)

        first = collector.start()
        second = collector.start()
        assert first == second
        assert collector.is_running
        assert set(collector.status().values()) == {"running"}

        await asyncio.wait_for(weather.called.wait(), timeout=1.0)
        await collector.stop()

        assert collector.tasks == ()
        assert not collector.is_running
        assert all(task.done() for task in first)

    asyncio.run(scenario())


def test_stop_before_start_is_a_noop() -> None:
    async def scenario() -> None:
        collector = WeatherCollector(FakeService())
        await collector.stop()
        assert collector.tasks == ()

    asyncio.run(scenario())


def test_lifespan_starts_and_stops_the_collector() -> None:
    class FakeWeather(FakeService):
        async def start(self) -> None:
            return None

    async def scenario() -> None:
        weather = FakeWeather()
        forecast = FakeService()
        app = SimpleNamespace(state=SimpleNamespace(weather=weather, forecast=forecast))

        async with _lifespan(app):
            await asyncio.wait_for(weather.called.wait(), timeout=1.0)
            collector = app.state.collector
            assert collector.is_running
            assert app.state.started is True

        assert collector.tasks == ()
        assert app.state.started is False
        assert weather.calls >= 1
        assert forecast.calls >= 1

    asyncio.run(scenario())


def test_scheduler_uses_the_service_monotonic_interval() -> None:
    sleeps: list[float] = []

    async def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        await asyncio.sleep(0)

    async def scenario() -> None:
        weather = FakeService(due=12.5)
        collector = WeatherCollector(
            weather,
            weather_interval=timedelta(seconds=7),
            sleep=record_sleep,
        )
        collector.start()
        try:
            await asyncio.wait_for(weather.called.wait(), timeout=1.0)
            for _ in range(10):
                if sleeps:
                    break
                await asyncio.sleep(0)
        finally:
            await collector.stop()

    asyncio.run(scenario())

    assert sleeps
    assert sleeps[0] == pytest.approx(12.5)
