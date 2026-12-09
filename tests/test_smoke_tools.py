from __future__ import annotations

import json
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import URLError

import pytest
from script_loader import load_script_module

smoke = load_script_module("bielsko_weather_smoke", "smoke_test.py")


PAYLOADS = {
    "/healthz": {"status": "ok"},
    "/readyz": {
        "status": "ready",
        "checks": {
            "application": "ok",
            "collector": {
                "IMGW": "running",
                "Open-Meteo": "running",
                "GIOŚ": "running",
            },
            "storage": {"weather": "ok", "air_quality": "ok"},
        },
    },
    "/api/weather/current": {
        "station": {"id": "12600"},
        "source": {},
        "status": "unavailable",
        "units": {},
        "timezone": "Europe/Warsaw",
    },
    "/api/weather/history": {
        "station": {},
        "source": {},
        "storage": {"status": "ok"},
        "window": {"hours": 24},
        "coverage": {"status": "empty"},
        "observations": [],
    },
    "/api/weather/forecast": {
        "location": {},
        "source": {},
        "status": "unavailable",
        "coverage": {},
        "hourly": [],
        "daily": [],
        "units": {},
    },
    "/api/air-quality/current": {
        "status": "unavailable",
        "source": {},
        "storage": {"status": "ok"},
        "stations": [{}, {}],
    },
    "/api/air-quality/history?pollutant=pm10": {
        "pollutant": {"key": "pm10"},
        "source": {},
        "storage": {"status": "ok"},
        "window": {"hours": 24},
        "stations": [{}, {}],
    },
}


class SmokeServer:
    def __init__(self) -> None:
        self.paths: list[str] = []
        self.fail_path: str | None = None
        self.omit_csp = False
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                owner.paths.append(self.path)
                if owner.fail_path == self.path:
                    self.send_response(503)
                    self.end_headers()
                    return
                if self.path == "/":
                    body = b"<html><body>Bielsko Weather</body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    if not owner.omit_csp:
                        self.send_header(
                            "Content-Security-Policy",
                            "default-src 'none'; frame-ancestors 'none'",
                        )
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("X-Frame-Options", "DENY")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Cache-Control", "no-store")
                elif self.path == "/static/styles.css":
                    body = b"body { color: #111; }" * 20
                    self.send_response(200)
                    self.send_header("Content-Type", "text/css; charset=utf-8")
                elif self.path in PAYLOADS:
                    body = json.dumps(PAYLOADS[self.path]).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Cache-Control", "no-store")
                else:
                    self.send_error(404)
                    return
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


@pytest.fixture
def server():
    instance = SmokeServer()
    try:
        yield instance
    finally:
        instance.close()


def test_local_smoke_passes_and_only_calls_application_endpoints(server, capsys):
    assert smoke.run_checks(server.base_url, "local", timeout=2) == 0
    assert set(server.paths) == {
        "/healthz",
        "/readyz",
        "/",
        "/static/styles.css",
        "/api/weather/current",
        "/api/weather/history",
        "/api/weather/forecast",
        "/api/air-quality/current",
        "/api/air-quality/history?pollutant=pm10",
    }
    output = capsys.readouterr().out
    assert "smoke test passed" in output


def test_missing_security_header_fails(server, capsys):
    server.omit_csp = True
    assert smoke.run_checks(server.base_url, "local", timeout=2) == 1
    assert "Content-Security-Policy" in capsys.readouterr().err


def test_http_failure_is_classified(server, capsys):
    server.fail_path = "/healthz"
    assert smoke.run_checks(server.base_url, "local", timeout=2) == 1
    assert "http" in capsys.readouterr().err


def test_public_mode_requires_https_without_network(capsys):
    assert smoke.run_checks("http://127.0.0.1:1", "public", timeout=1) == 1
    assert "requires https" in capsys.readouterr().err


def test_public_origin_rejects_redirect_to_other_host():
    response = smoke.Response(
        url="https://other.example/",
        status=200,
        headers={},
        body=b"",
    )
    with pytest.raises(smoke.SmokeFailure, match="unexpected final URL"):
        smoke._check_public_origin("https://weather.example", response, "dashboard")


def test_failure_classification():
    assert smoke._classify(socket.gaierror("no dns"))[0] == "dns"
    assert smoke._classify(ssl.SSLError("bad certificate"))[0] == "tls"
    assert smoke._classify(URLError(socket.gaierror("no dns")))[0] == "dns"
    assert smoke._classify(URLError(ssl.SSLError("bad certificate")))[0] == "tls"
    assert smoke._classify(URLError("connection refused"))[0] == "connection"
