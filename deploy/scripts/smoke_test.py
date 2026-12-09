#!/usr/bin/env python3
"""Small, bounded public/local smoke test for Bielsko Weather.

It checks application contracts only. It never calls IMGW, Open-Meteo or GIOŚ,
so an external provider outage is not automatically a deployment failure.
"""

from __future__ import annotations

import argparse
import json
import socket
import ssl
import sys
from dataclasses import dataclass
from http.client import HTTPMessage
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


class SmokeFailure(RuntimeError):
    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category


@dataclass(frozen=True)
class Response:
    url: str
    status: int
    headers: HTTPMessage
    body: bytes


def _classify(exc: BaseException) -> tuple[str, str]:
    if isinstance(exc, ssl.SSLError):
        return "tls", str(exc)
    if isinstance(exc, socket.gaierror):
        return "dns", str(exc)
    if isinstance(exc, URLError):
        reason = exc.reason
        if isinstance(reason, ssl.SSLError):
            return "tls", str(reason)
        if isinstance(reason, socket.gaierror):
            return "dns", str(reason)
        return "connection", str(reason)
    if isinstance(exc, TimeoutError):
        return "timeout", str(exc)
    return "connection", str(exc)


def fetch(url: str, timeout: float, *, opener=urlopen) -> Response:
    request = Request(url, headers={"User-Agent": "BielskoWeather-Smoke/1.0"})
    try:
        with opener(request, timeout=timeout) as response:
            return Response(
                url=response.geturl(),
                status=int(response.status),
                headers=response.headers,
                body=response.read(),
            )
    except HTTPError as exc:
        return Response(
            url=exc.geturl(),
            status=int(exc.code),
            headers=exc.headers,
            body=exc.read(),
        )
    except (URLError, OSError, TimeoutError) as exc:
        category, message = _classify(exc)
        raise SmokeFailure(category, message) from exc


def _expect_status(response: Response, name: str, expected: int = 200) -> None:
    if response.status != expected:
        raise SmokeFailure(
            "http",
            f"{name}: expected HTTP {expected}, got {response.status}",
        )


def _expect_json(response: Response, name: str) -> dict[str, object]:
    content_type = response.headers.get("Content-Type", "")
    if not content_type.lower().startswith("application/json"):
        raise SmokeFailure("content", f"{name}: unexpected content type {content_type!r}")
    try:
        payload = json.loads(response.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SmokeFailure("content", f"{name}: invalid JSON") from exc
    if not isinstance(payload, dict):
        raise SmokeFailure("content", f"{name}: JSON is not an object")
    return payload


def _expect_header(response: Response, name: str, header: str, needle: str | None = None) -> None:
    value = response.headers.get(header, "")
    if not value:
        raise SmokeFailure("content", f"{name}: missing {header}")
    if needle is not None and needle not in value:
        raise SmokeFailure("content", f"{name}: {header} does not contain {needle!r}")


def _expect_no_store(response: Response, name: str) -> None:
    value = response.headers.get("Cache-Control", "").lower()
    if "no-store" not in value:
        raise SmokeFailure("content", f"{name}: Cache-Control is not no-store")


def _expect_keys(payload: dict[str, object], name: str, keys: set[str]) -> None:
    missing = keys - payload.keys()
    if missing:
        raise SmokeFailure("content", f"{name}: missing keys {sorted(missing)}")


def _check_public_origin(base_url: str, response: Response, name: str) -> None:
    base = urlsplit(base_url)
    final = urlsplit(response.url)
    if base.scheme != "https":
        raise SmokeFailure("config", "public smoke test requires an https base URL")
    if final.scheme != "https" or final.netloc.lower() != base.netloc.lower():
        raise SmokeFailure(
            "redirect",
            f"{name}: unexpected final URL {response.url}",
        )


def run_checks(base_url: str, mode: str, timeout: float = 10.0, *, opener=urlopen) -> int:
    base = base_url.rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        print("ERROR: base URL must include http:// or https:// and a host", file=sys.stderr)
        return 1
    if mode == "public" and parsed.scheme != "https":
        print("ERROR: public smoke test requires https://", file=sys.stderr)
        return 1

    checks: list[tuple[str, str, bool]] = [
        ("healthz", "/healthz", True),
        ("readyz", "/readyz", True),
        ("dashboard", "/", True),
        ("static-css", "/static/styles.css", False),
        ("weather-current", "/api/weather/current", True),
        ("weather-history", "/api/weather/history", True),
        ("forecast", "/api/weather/forecast", True),
        ("air-current", "/api/air-quality/current", True),
        ("air-history", "/api/air-quality/history?pollutant=pm10", True),
    ]
    try:
        for name, path, dynamic in checks:
            response = fetch(base + path, timeout, opener=opener)
            _expect_status(response, name)
            if mode == "public":
                _check_public_origin(base, response, name)

            if name == "dashboard":
                content_type = response.headers.get("Content-Type", "")
                if not content_type.lower().startswith("text/html"):
                    raise SmokeFailure(
                        "content", f"{name}: unexpected content type {content_type!r}"
                    )
                if b"Bielsko" not in response.body or b"<html" not in response.body.lower():
                    raise SmokeFailure("content", f"{name}: dashboard content is missing")
                lowered = response.body.lower()
                if b'src="http://' in lowered or b'href="http://' in lowered:
                    raise SmokeFailure("content", f"{name}: insecure asset or link reference")
                _expect_header(response, name, "Content-Security-Policy", "default-src 'none'")
                _expect_header(response, name, "Content-Security-Policy", "frame-ancestors 'none'")
                _expect_header(response, name, "X-Content-Type-Options", "nosniff")
                _expect_header(response, name, "X-Frame-Options", "DENY")
                _expect_header(response, name, "Referrer-Policy", "no-referrer")
                _expect_no_store(response, name)
            elif name == "static-css":
                content_type = response.headers.get("Content-Type", "")
                if not content_type.lower().startswith("text/css"):
                    raise SmokeFailure(
                        "content", f"{name}: unexpected content type {content_type!r}"
                    )
                if len(response.body) < 100:
                    raise SmokeFailure("content", f"{name}: stylesheet is unexpectedly small")
            else:
                payload = _expect_json(response, name)
                if dynamic:
                    _expect_no_store(response, name)
                if name == "healthz":
                    if payload.get("status") != "ok":
                        raise SmokeFailure("content", f"{name}: status is not ok")
                elif name == "readyz":
                    if payload.get("status") not in {"ready", "degraded"}:
                        raise SmokeFailure("content", f"{name}: status is not ready/degraded")
                    checks_payload = payload.get("checks")
                    if not isinstance(checks_payload, dict):
                        raise SmokeFailure("content", f"{name}: checks is missing")
                    collector = checks_payload.get("collector")
                    if not isinstance(collector, dict) or any(
                        state != "running" for state in collector.values()
                    ):
                        raise SmokeFailure("content", f"{name}: collector is not running")
                    storage = checks_payload.get("storage")
                    if not isinstance(storage, dict) or any(
                        value not in {"ok", "unavailable"} for value in storage.values()
                    ):
                        raise SmokeFailure("content", f"{name}: storage status is invalid")
                elif name == "weather-current":
                    _expect_keys(
                        payload,
                        name,
                        {"station", "source", "status", "units", "timezone"},
                    )
                    if payload.get("status") not in {"fresh", "stale", "unavailable"}:
                        raise SmokeFailure("content", f"{name}: invalid status")
                elif name == "weather-history":
                    _expect_keys(
                        payload,
                        name,
                        {"station", "source", "storage", "window", "coverage", "observations"},
                    )
                    storage = payload.get("storage")
                    if not isinstance(storage, dict) or storage.get("status") not in {
                        "ok",
                        "unavailable",
                    }:
                        raise SmokeFailure("content", f"{name}: invalid storage status")
                    window = payload.get("window")
                    if not isinstance(window, dict) or window.get("hours") != 24:
                        raise SmokeFailure("content", f"{name}: invalid history window")
                    if not isinstance(payload.get("observations"), list):
                        raise SmokeFailure("content", f"{name}: observations is not a list")
                elif name == "forecast":
                    _expect_keys(
                        payload,
                        name,
                        {"location", "source", "status", "coverage", "hourly", "daily", "units"},
                    )
                    if payload.get("status") not in {"fresh", "stale", "unavailable"}:
                        raise SmokeFailure("content", f"{name}: invalid status")
                    if not isinstance(payload.get("hourly"), list) or not isinstance(
                        payload.get("daily"), list
                    ):
                        raise SmokeFailure("content", f"{name}: forecast series is invalid")
                    coverage = payload.get("coverage")
                    if not isinstance(coverage, dict):
                        raise SmokeFailure("content", f"{name}: coverage is missing")
                elif name == "air-current":
                    _expect_keys(payload, name, {"status", "source", "storage", "stations"})
                    if (
                        not isinstance(payload.get("stations"), list)
                        or len(payload["stations"]) != 2
                    ):
                        raise SmokeFailure("content", f"{name}: expected two stations")
                    storage = payload.get("storage")
                    if not isinstance(storage, dict) or storage.get("status") not in {
                        "ok",
                        "unavailable",
                    }:
                        raise SmokeFailure("content", f"{name}: invalid storage status")
                elif name == "air-history":
                    _expect_keys(
                        payload, name, {"pollutant", "source", "storage", "window", "stations"}
                    )
                    pollutant = payload.get("pollutant")
                    if not isinstance(pollutant, dict) or pollutant.get("key") != "pm10":
                        raise SmokeFailure("content", f"{name}: invalid pollutant")
                    if (
                        not isinstance(payload.get("stations"), list)
                        or len(payload["stations"]) != 2
                    ):
                        raise SmokeFailure("content", f"{name}: expected two stations")
                    window = payload.get("window")
                    if not isinstance(window, dict) or window.get("hours") != 24:
                        raise SmokeFailure("content", f"{name}: invalid history window")
            print(f"[ok] {name}")
    except SmokeFailure as exc:
        print(f"[FAIL] {exc.category}: {exc}", file=sys.stderr)
        return 1
    print(f"smoke test passed: {base} ({mode})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--mode", choices=("local", "public"), default="local")
    parser.add_argument("--timeout", type=float, default=10.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    return run_checks(arguments.base_url, arguments.mode, arguments.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
