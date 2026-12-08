from __future__ import annotations

import asyncio
import gzip
import json
from typing import Any

import httpx
import pytest

from app.http import UpstreamError, UpstreamResponseTooLarge, fetch_json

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
