from __future__ import annotations

import asyncio
import gzip
import json
import math
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any

import httpx
import pytest

from app.http import (
    MAX_RETRY_AFTER_SECONDS,
    UpstreamError,
    UpstreamResponseTooLarge,
    _parse_retry_after,
    fetch_json,
)
from app.refresh import RefreshSchedule

URL = "https://example.invalid/data"


def test_valid_json_and_json_ld_are_accepted() -> None:
    async def scenario() -> tuple[Any, Any]:
        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                headers={"content-type": "application/ld+json;charset=utf-8"},
                content=json.dumps({"ok": True}).encode(),
            )
        )
        first = await fetch_json(URL, max_bytes=1024, transport=transport)
        second = await fetch_json(URL, max_bytes=1024, transport=transport)
        return first, second

    first, second = asyncio.run(scenario())
    assert first == {"ok": True}
    assert first == second


def test_oversized_content_length_is_rejected_before_reading() -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            headers={"content-type": "application/json", "content-length": "9999"},
            content=b"{}",
        )
    )

    with pytest.raises(UpstreamResponseTooLarge):
        asyncio.run(fetch_json(URL, max_bytes=32, transport=transport))


def test_chunked_stream_is_bounded_even_without_content_length() -> None:
    async def chunks() -> Any:
        for _index in range(10):
            yield b"x" * 8

    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=chunks(),
        )
    )

    with pytest.raises(UpstreamResponseTooLarge):
        asyncio.run(fetch_json(URL, max_bytes=32, transport=transport))


def test_compressed_body_is_bounded_after_decoding() -> None:
    body = gzip.compress(b"x" * 500)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            headers={
                "content-type": "application/json",
                "content-encoding": "gzip",
            },
            content=body,
        )
    )

    with pytest.raises(UpstreamResponseTooLarge):
        asyncio.run(fetch_json(URL, max_bytes=64, transport=transport))


def test_unexpected_content_type_is_rejected() -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"<html></html>",
        )
    )

    with pytest.raises(UpstreamError):
        asyncio.run(fetch_json(URL, max_bytes=1024, transport=transport))


def test_redirects_are_not_followed() -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            302,
            headers={"location": "https://elsewhere.invalid/"},
        )
    )

    with pytest.raises(UpstreamError):
        asyncio.run(fetch_json(URL, max_bytes=1024, transport=transport))


def test_http_429_exposes_retry_after() -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            429,
            headers={"retry-after": "120", "content-type": "application/json"},
            content=b"{}",
        )
    )

    with pytest.raises(UpstreamError) as captured:
        asyncio.run(fetch_json(URL, max_bytes=1024, transport=transport))

    assert captured.value.status_code == 429
    assert captured.value.retry_after_seconds == 120.0


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("0", 0.0),
        ("120", 120.0),
        (" 120 ", 120.0),
        ("3600", 3600.0),
        ("999999", MAX_RETRY_AFTER_SECONDS),
        ("9" * 100, MAX_RETRY_AFTER_SECONDS),
        ("0" * 24 + "120", 120.0),
    ],
)
def test_retry_after_delay_seconds_is_bounded(header: str, expected: float) -> None:
    assert _parse_retry_after(header, datetime(2026, 12, 8, 19, 30, tzinfo=UTC)) == expected


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "   ",
        "-1",
        "-0.5",
        "1.5",
        "NaN",
        "nan",
        "inf",
        "-inf",
        "1e400",
        "0x10",
        "not a date",
    ],
)
def test_invalid_retry_after_values_are_ignored(header: str | None) -> None:
    assert _parse_retry_after(header, datetime(2026, 12, 8, 19, 30, tzinfo=UTC)) is None


def test_retry_after_http_date_is_relative_and_bounded() -> None:
    now = datetime(2026, 12, 8, 19, 30, tzinfo=UTC)
    future = format_datetime(now + timedelta(seconds=90), usegmt=True)
    past = format_datetime(now - timedelta(hours=1), usegmt=True)

    assert _parse_retry_after(future, now) == pytest.approx(90.0)
    assert _parse_retry_after(past, now) == 0.0


def test_refresh_interval_must_be_positive() -> None:
    with pytest.raises(ValueError):
        RefreshSchedule(timedelta(0))
    with pytest.raises(ValueError):
        RefreshSchedule(timedelta(seconds=-1))


def test_non_finite_retry_after_cannot_corrupt_the_refresh_deadline() -> None:
    clock_value = [100.0]
    schedule = RefreshSchedule(timedelta(minutes=10), monotonic=lambda: clock_value[0])

    schedule.defer(float("nan"))
    assert math.isfinite(schedule.seconds_until_due())
    assert schedule.due() is True

    schedule.defer(float("inf"))
    schedule.defer(float("-inf"))
    assert math.isfinite(schedule.seconds_until_due())
    assert schedule.due() is True

    schedule.note_attempt()
    schedule.defer(float("nan"))
    assert schedule.seconds_until_due() == pytest.approx(600.0)

    schedule.defer(999_999.0)
    assert schedule.seconds_until_due() == pytest.approx(MAX_RETRY_AFTER_SECONDS)

    clock_value[0] += MAX_RETRY_AFTER_SECONDS
    assert schedule.due() is True


def test_a_past_retry_after_date_does_not_shorten_the_normal_interval() -> None:
    clock_value = [0.0]
    schedule = RefreshSchedule(timedelta(minutes=10), monotonic=lambda: clock_value[0])
    schedule.note_attempt()
    schedule.defer(0.0)

    assert schedule.seconds_until_due() == pytest.approx(600.0)


def test_malformed_and_non_finite_json_are_rejected() -> None:
    malformed = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=b"{not json",
        )
    )
    non_finite = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=b'{"value": NaN}',
        )
    )

    with pytest.raises(UpstreamError):
        asyncio.run(fetch_json(URL, max_bytes=1024, transport=malformed))
    with pytest.raises(UpstreamError):
        asyncio.run(fetch_json(URL, max_bytes=1024, transport=non_finite))


def test_total_time_budget_stops_a_slow_stream() -> None:
    class SlowStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            await asyncio.sleep(10)
            yield b"{}"

    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=SlowStream(),
        )
    )

    with pytest.raises(UpstreamError):
        asyncio.run(
            fetch_json(
                URL,
                max_bytes=1024,
                timeout_seconds=0.05,
                total_timeout_seconds=0.1,
                transport=transport,
            )
        )
