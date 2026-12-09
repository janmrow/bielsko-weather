from __future__ import annotations

import asyncio
import threading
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


def test_start_refreshes_all_providers_without_a_visitor() -> None:
    weather = FakeService()
    forecast = FakeService()
    air = FakeService()

    async def scenario() -> None:
        collector = WeatherCollector(weather, forecast, air, sleep=idle_sleep)
        collector.start()
        try:
            await asyncio.wait_for(
                asyncio.gather(
                    weather.called.wait(),
                    forecast.called.wait(),
                    air.called.wait(),
                ),
                timeout=1.0,
            )
        finally:
            await collector.stop()

    asyncio.run(scenario())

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


def test_a_dead_provider_is_replaced_without_restarting_healthy_siblings() -> None:
    async def scenario() -> tuple[bool, bool, bool]:
        weather = FakeService(due=0.0)
        forecast = FakeService(due=0.0)
        collector = WeatherCollector(weather, forecast, sleep=idle_sleep)
        collector.start()
        try:
            await asyncio.wait_for(weather.called.wait(), timeout=1.0)
            await asyncio.wait_for(forecast.called.wait(), timeout=1.0)
            weather_task, forecast_task = collector.tasks
            forecast_task.cancel()
            await asyncio.gather(forecast_task, return_exceptions=True)

            new_tasks = collector.start()
            weather_kept = new_tasks[0] is weather_task
            forecast_replaced = new_tasks[1] is not forecast_task
            healthy_still_running = not weather_task.done()
            return weather_kept, forecast_replaced, healthy_still_running
        finally:
            await collector.stop()

    weather_kept, forecast_replaced, healthy_still_running = asyncio.run(scenario())

    assert weather_kept is True
    assert forecast_replaced is True
    assert healthy_still_running is True


def test_repeated_start_and_stop_cycles_leave_no_tasks_behind() -> None:
    async def scenario() -> int:
        weather = FakeService(due=0.0)
        collector = WeatherCollector(weather, sleep=idle_sleep)
        previous = None
        starts = 0
        for _ in range(3):
            tasks = collector.start()
            await asyncio.wait_for(weather.called.wait(), timeout=1.0)
            assert tasks
            if previous is not None:
                assert tasks[0] is not previous
            previous = tasks[0]
            starts += 1
            assert collector.is_running
            await collector.stop()
            assert collector.tasks == ()
            assert not collector.is_running
        return starts

    assert asyncio.run(scenario()) == 3


def test_scheduling_failure_uses_the_fallback_interval(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class BrokenScheduling(FakeService):
        def seconds_until_due(self) -> float:
            raise RuntimeError("clock broke")

    async def scenario() -> None:
        service = BrokenScheduling()
        collector = WeatherCollector(service, sleep=idle_sleep)
        collector.start()
        try:
            await asyncio.wait_for(service.called.wait(), timeout=1.0)
            await asyncio.sleep(0)
        finally:
            await collector.stop()

    asyncio.run(scenario())

    assert "scheduling failed" in caplog.text


def test_unexpected_task_termination_is_logged_and_visible(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class CrashingService(FakeService):
        async def refresh_if_due(self) -> bool:
            raise BaseException("fatal collector bug")

    async def scenario() -> None:
        collector = WeatherCollector(CrashingService(), sleep=idle_sleep)
        tasks = collector.start()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert collector.status() == {"IMGW": "stopped"}
        assert collector.is_running is False

    asyncio.run(scenario())

    assert "terminated unexpectedly" in caplog.text


def test_stop_during_a_blocked_refresh_cleans_up_the_coroutine() -> None:
    async def scenario() -> None:
        release = asyncio.Event()
        weather = FakeService(delay=release)
        collector = WeatherCollector(weather, sleep=idle_sleep)
        collector.start()
        await asyncio.wait_for(weather.called.wait(), timeout=1.0)
        await collector.stop()
        assert collector.tasks == ()
        assert weather.active == 0
        release.set()

    asyncio.run(scenario())


def test_stop_does_not_claim_to_cancel_blocking_to_thread_work() -> None:
    """Cancellation stops the loop; it cannot force-terminate the thread."""

    async def scenario() -> None:
        thread_started = threading.Event()
        release = threading.Event()

        class BlockingService:
            async def refresh_if_due(self) -> bool:
                def blocking_work() -> None:
                    thread_started.set()
                    release.wait()

                await asyncio.to_thread(blocking_work)
                return True

            def seconds_until_due(self) -> float:
                return 60.0

        collector = WeatherCollector(BlockingService(), sleep=idle_sleep)
        collector.start()
        started = await asyncio.wait_for(asyncio.to_thread(thread_started.wait), timeout=1.0)
        assert started is True

        await asyncio.wait_for(collector.stop(), timeout=1.0)
        assert collector.tasks == ()
        # The synchronous thread is still blocked until explicitly released.
        assert release.is_set() is False
        release.set()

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
