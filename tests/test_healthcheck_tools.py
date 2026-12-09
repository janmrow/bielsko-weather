from __future__ import annotations

import fcntl
import json
import os
import subprocess
from pathlib import Path

from script_loader import load_script_module

healthcheck = load_script_module("bielsko_weather_healthcheck", "healthcheck.py")


class FakeResponse:
    def __init__(self, status: int, payload: dict[str, object]) -> None:
        self.status = status
        self._body = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def read(self) -> bytes:
        return self._body


def fake_opener(responses: dict[str, FakeResponse]):
    def opener(url: str, timeout: float):
        _ = timeout
        for suffix, response in responses.items():
            if url.endswith(suffix):
                return response
        raise AssertionError(f"unexpected URL: {url}")

    return opener


def ready_payload(*, status: str = "ready", weather: str = "ok") -> dict[str, object]:
    return {
        "status": status,
        "checks": {
            "application": "ok",
            "collector": {
                "IMGW": "running",
                "Open-Meteo": "running",
                "GIOŚ": "running",
            },
            "storage": {"weather": weather, "air_quality": "ok"},
        },
    }


def test_probe_ready_and_degraded_without_restart():
    ready = healthcheck.probe(
        "http://127.0.0.1:18080",
        opener=fake_opener(
            {
                "/healthz": FakeResponse(200, {"status": "ok"}),
                "/readyz": FakeResponse(200, ready_payload()),
            }
        ),
    )
    assert ready.ok and ready.status == "ready"

    degraded = healthcheck.probe(
        "http://127.0.0.1:18080",
        opener=fake_opener(
            {
                "/healthz": FakeResponse(200, {"status": "ok"}),
                "/readyz": FakeResponse(
                    200, ready_payload(status="degraded", weather="unavailable")
                ),
            }
        ),
    )
    assert degraded.ok and degraded.status == "degraded"


def test_probe_rejects_503_and_stopped_collector():
    unavailable = healthcheck.probe(
        "http://127.0.0.1:18080",
        opener=fake_opener(
            {
                "/healthz": FakeResponse(200, {"status": "ok"}),
                "/readyz": FakeResponse(503, {"status": "not_ready"}),
            }
        ),
    )
    assert not unavailable.ok

    stopped = ready_payload()
    stopped["checks"]["collector"]["GIOŚ"] = "stopped"
    failed = healthcheck.probe(
        "http://127.0.0.1:18080",
        opener=fake_opener(
            {
                "/healthz": FakeResponse(200, {"status": "ok"}),
                "/readyz": FakeResponse(200, stopped),
            }
        ),
    )
    assert not failed.ok
    assert "collector" in failed.detail


def test_decide_restart_is_bounded():
    now = 1_000_000.0
    assert (
        healthcheck.decide_restart({"consecutive_failures": 2, "restart_times": []}, now) == "wait"
    )
    assert (
        healthcheck.decide_restart({"consecutive_failures": 3, "restart_times": []}, now)
        == "restart"
    )
    assert (
        healthcheck.decide_restart(
            {
                "consecutive_failures": 3,
                "restart_times": [now - 10, now - 100, now - 200],
            },
            now,
        )
        == "blocked"
    )
    assert (
        healthcheck.decide_restart({"consecutive_failures": 3, "restart_times": [now - 10]}, now)
        == "wait"
    )
    assert (
        healthcheck.decide_restart(
            {
                "consecutive_failures": 3,
                "restart_times": [now - 90_000],
            },
            now,
        )
        == "restart"
    )


def test_state_roundtrip_and_corrupt_defaults(tmp_path):
    path = tmp_path / "state.json"
    assert healthcheck.read_state(path)["consecutive_failures"] == 0
    healthcheck.write_state(path, {"consecutive_failures": 2, "restart_times": [1.0]})
    assert healthcheck.read_state(path)["consecutive_failures"] == 2
    path.write_text("{not json", encoding="utf-8")
    assert healthcheck.read_state(path)["consecutive_failures"] == 0


def _main_args(tmp_path: Path) -> list[str]:
    return [
        "--base-url",
        "http://127.0.0.1:18080",
        "--state-file",
        str(tmp_path / "state.json"),
        "--lock-file",
        str(tmp_path / "deploy.lock"),
        "--maintenance-file",
        str(tmp_path / "maintenance"),
        "--threshold",
        "3",
        "--startup-grace-seconds",
        "120",
    ]


def test_main_rejects_non_loopback_url(tmp_path, monkeypatch):
    monkeypatch.setattr(healthcheck, "service_active", lambda *_: True)
    monkeypatch.setattr(healthcheck, "active_seconds", lambda *_: 999.0)

    def unexpected(*_args, **_kwargs):
        raise AssertionError("probe must not run for a non-loopback URL")

    monkeypatch.setattr(healthcheck, "probe", unexpected)
    arguments = _main_args(tmp_path)
    arguments[arguments.index("--base-url") + 1] = "http://example.com:18080"
    assert healthcheck.main(arguments) == 1


def test_main_skips_during_maintenance(tmp_path, monkeypatch):
    (tmp_path / "maintenance").write_text("", encoding="utf-8")
    monkeypatch.setattr(healthcheck, "service_active", lambda *_: True)
    assert healthcheck.main(_main_args(tmp_path)) == 0


def test_main_skips_during_startup_grace(tmp_path, monkeypatch):
    monkeypatch.setattr(healthcheck, "service_active", lambda *_: True)
    monkeypatch.setattr(healthcheck, "active_seconds", lambda *_: 10.0)

    def unexpected(*_args, **_kwargs):
        raise AssertionError("probe must not run during startup grace")

    monkeypatch.setattr(healthcheck, "probe", unexpected)
    assert healthcheck.main(_main_args(tmp_path)) == 0


def test_main_skips_when_deployment_lock_is_held(tmp_path, monkeypatch):
    lock = tmp_path / "deploy.lock"
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    try:
        monkeypatch.setattr(healthcheck, "service_active", lambda *_: True)
        monkeypatch.setattr(healthcheck, "active_seconds", lambda *_: 999.0)

        def unexpected(*_args, **_kwargs):
            raise AssertionError("probe must not run while locked")

        monkeypatch.setattr(healthcheck, "probe", unexpected)
        assert healthcheck.main(_main_args(tmp_path)) == 0
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def test_main_restarts_after_threshold_and_resets_failed_state(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    healthcheck.write_state(state, {"consecutive_failures": 2, "restart_times": []})
    calls: list[tuple[str, ...]] = []

    def fake_systemctl(_systemctl, *args, timeout=15.0):
        _ = timeout
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(healthcheck, "service_active", lambda *_: True)
    monkeypatch.setattr(healthcheck, "active_seconds", lambda *_: 999.0)
    monkeypatch.setattr(
        healthcheck,
        "probe",
        lambda *_args, **_kwargs: healthcheck.ProbeResult(False, "failed", "readyz HTTP 503"),
    )
    monkeypatch.setattr(healthcheck, "_systemctl", fake_systemctl)
    assert healthcheck.main(_main_args(tmp_path)) == 0
    assert ("reset-failed", "bielsko-weather") in calls
    assert ("restart", "bielsko-weather") in calls
    updated = healthcheck.read_state(state)
    assert updated["consecutive_failures"] == 0
    assert len(updated["restart_times"]) == 1


def test_failed_restart_consumes_rate_limit_budget(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    healthcheck.write_state(state, {"consecutive_failures": 2, "restart_times": []})
    calls: list[tuple[str, ...]] = []

    def fake_systemctl(_systemctl, *args, timeout=15.0):
        _ = timeout
        calls.append(args)
        code = 1 if args and args[0] == "restart" else 0
        return subprocess.CompletedProcess(args, code, "", "restart failed")

    monkeypatch.setattr(healthcheck, "service_active", lambda *_: True)
    monkeypatch.setattr(healthcheck, "active_seconds", lambda *_: 999.0)
    monkeypatch.setattr(
        healthcheck,
        "probe",
        lambda *_args, **_kwargs: healthcheck.ProbeResult(False, "failed", "readyz HTTP 503"),
    )
    monkeypatch.setattr(healthcheck, "_systemctl", fake_systemctl)
    assert healthcheck.main(_main_args(tmp_path)) == 1
    updated = healthcheck.read_state(state)
    assert len(updated["restart_times"]) == 1
    assert updated["last_status"] == "restart_failed"
    assert ("reset-failed", "bielsko-weather") in calls
    assert ("restart", "bielsko-weather") in calls


def test_main_stops_after_restart_budget(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    now = healthcheck.time.time()
    healthcheck.write_state(
        state,
        {
            "consecutive_failures": 3,
            "restart_times": [now - 10, now - 100, now - 200],
        },
    )
    calls: list[tuple[str, ...]] = []

    def fake_systemctl(_systemctl, *args, timeout=15.0):
        _ = timeout
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(healthcheck, "service_active", lambda *_: True)
    monkeypatch.setattr(healthcheck, "active_seconds", lambda *_: 999.0)
    monkeypatch.setattr(
        healthcheck,
        "probe",
        lambda *_args, **_kwargs: healthcheck.ProbeResult(False, "failed", "readyz HTTP 503"),
    )
    monkeypatch.setattr(healthcheck, "_systemctl", fake_systemctl)
    assert healthcheck.main(_main_args(tmp_path)) == 1
    assert calls == []
    assert healthcheck.read_state(state)["last_status"] == "failed"


def test_main_recovers_without_restart_when_degraded(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    healthcheck.write_state(state, {"consecutive_failures": 2, "restart_times": []})
    calls: list[tuple[str, ...]] = []

    def fake_systemctl(_systemctl, *args, timeout=15.0):
        _ = timeout
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(healthcheck, "service_active", lambda *_: True)
    monkeypatch.setattr(healthcheck, "active_seconds", lambda *_: 999.0)
    monkeypatch.setattr(
        healthcheck,
        "probe",
        lambda *_args, **_kwargs: healthcheck.ProbeResult(True, "degraded", "provider outage"),
    )
    monkeypatch.setattr(healthcheck, "_systemctl", fake_systemctl)
    assert healthcheck.main(_main_args(tmp_path)) == 0
    assert calls == []
    assert healthcheck.read_state(state)["consecutive_failures"] == 0
