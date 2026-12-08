from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

DEFAULT_USER_AGENT = "BielskoWeather/0.3"
DEFAULT_TOTAL_TIMEOUT_SECONDS = 10.0
MAX_RETRY_AFTER_SECONDS = 3600.0
_JSON_CONTENT_TYPES = frozenset({"application/json", "application/ld+json"})


class UpstreamError(RuntimeError):
    """A provider request failed in a way that must not invalidate stored data."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


class UpstreamResponseTooLarge(UpstreamError):
    pass


def _parse_retry_after(value: str | None, now: datetime) -> float | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        seconds = (retry_at.astimezone(UTC) - now).total_seconds()
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_SECONDS)


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Unsupported JSON constant: {value}")


def _decode_json(body: bytes) -> Any:
    try:
        return json.loads(body, parse_constant=_reject_json_constant)
    except (UnicodeError, ValueError) as exc:
        raise UpstreamError("Upstream response is not valid JSON") from exc


async def fetch_json(
    url: str,
    *,
    params: Mapping[str, str] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout_seconds: float = 6.0,
    total_timeout_seconds: float = DEFAULT_TOTAL_TIMEOUT_SECONDS,
    max_bytes: int,
    transport: httpx.AsyncBaseTransport | None = None,
    client_factory: Callable[..., httpx.AsyncClient] | None = None,
) -> Any:
    """Fetch one fixed JSON/JSON-LD resource with bounded time, size and redirects."""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    request_headers = {"User-Agent": DEFAULT_USER_AGENT}
    if headers:
        request_headers.update(headers)
    client_kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(timeout_seconds),
        "follow_redirects": False,
        "headers": request_headers,
    }
    if transport is not None:
        client_kwargs["transport"] = transport
    factory = client_factory or httpx.AsyncClient

    try:
        async with factory(**client_kwargs) as client:
            async with asyncio.timeout(total_timeout_seconds):
                async with client.stream("GET", url, params=params) as response:
                    if response.status_code == 429:
                        raise UpstreamError(
                            "Upstream throttled the request",
                            status_code=429,
                            retry_after_seconds=_parse_retry_after(
                                response.headers.get("retry-after"),
                                datetime.now(UTC),
                            ),
                        )
                    try:
                        response.raise_for_status()
                    except httpx.HTTPStatusError as exc:
                        raise UpstreamError(
                            f"Upstream returned HTTP {response.status_code}",
                            status_code=response.status_code,
                        ) from exc

                    content_type = (
                        response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    )
                    if content_type not in _JSON_CONTENT_TYPES:
                        raise UpstreamError("Upstream returned an unexpected content type")

                    declared_length = response.headers.get("content-length")
                    if declared_length is not None:
                        try:
                            if int(declared_length) > max_bytes:
                                raise UpstreamResponseTooLarge(
                                    "Upstream response is unexpectedly large"
                                )
                        except ValueError:
                            # A malformed Content-Length is not trusted; the streamed
                            # byte counter below is the authoritative limit.
                            pass

                    chunks: list[bytes] = []
                    received = 0
                    async for chunk in response.aiter_bytes():
                        received += len(chunk)
                        if received > max_bytes:
                            raise UpstreamResponseTooLarge(
                                "Upstream response exceeded the size limit"
                            )
                        chunks.append(chunk)
    except TimeoutError as exc:
        raise UpstreamError("Upstream request exceeded its total time budget") from exc
    except httpx.TimeoutException as exc:
        raise UpstreamError("Upstream request timed out") from exc
    except httpx.HTTPError as exc:
        raise UpstreamError("Upstream request failed") from exc
    except asyncio.CancelledError:
        raise

    return _decode_json(b"".join(chunks))
