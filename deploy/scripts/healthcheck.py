#!/usr/bin/env python3
"""Bounded local health check and recovery for Bielsko Weather.

The check probes the backend loopback endpoint, never the public proxy. A
degraded provider or storage state returns HTTP 200 from /readyz and must not
cause a restart. Only repeated 503/unreachable responses may restart the
service, and that recovery is rate-limited.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import urlopen


def log(message: str) -> None:
    print(f"{datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')} {message}", flush=True)


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    status: str
    detail: str


def _get_json(url: str, timeout: float, opener=urlopen) -> tuple[int, object | None]:
    try:
        with opener(url, timeout=timeout) as response:
            status = int(response.status)
            body = response.read()
    except HTTPError as exc:
        status = int(exc.code)
        body = exc.read()
    except (URLError, OSError, TimeoutError) as exc:
        return 0, {"_error": str(exc)}
    try:
        return status, json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return status, None


def probe(base_url: str, timeout: float = 5.0, opener=urlopen) -> ProbeResult:
    base = base_url.rstrip("/")
    health_status, health = _get_json(f"{base}/healthz", timeout, opener)
    if health_status != 200 or not isinstance(health, dict) or health.get("status") != "ok":
        detail = health.get("_error") if isinstance(health, dict) else "invalid response"
        return ProbeResult(False, "failed", f"healthz HTTP {health_status}: {detail}")

    ready_status, ready = _get_json(f"{base}/readyz", timeout, opener)
    if ready_status != 200 or not isinstance(ready, dict):
        detail = ready.get("_error") if isinstance(ready, dict) else "invalid response"
        return ProbeResult(False, "failed", f"readyz HTTP {ready_status}: {detail}")
    if ready.get("status") not in {"ready", "degraded"}:
        return ProbeResult(False, "failed", f"readyz status: {ready.get('status')}")

    checks = ready.get("checks")
    if not isinstance(checks, dict):
        return ProbeResult(False, "failed", "readyz has no checks object")
    if checks.get("application") != "ok":
        return ProbeResult(False, "failed", "application is not started")
    collector = checks.get("collector")
    if not isinstance(collector, dict) or not collector:
        return ProbeResult(False, "failed", "collector status is missing")
    stopped = sorted(name for name, state in collector.items() if state != "running")
    if stopped:
        return ProbeResult(False, "failed", f"collector stopped: {', '.join(stopped)}")

    storage = checks.get("storage")
    if not isinstance(storage, dict):
        return ProbeResult(False, "failed", "storage status is missing")
    storage_values = {str(value) for value in storage.values()}
    if not storage_values or not storage_values <= {"ok", "unavailable"}:
        return ProbeResult(False, "failed", f"unexpected storage status: {storage}")

    if ready.get("status") == "degraded" or "unavailable" in storage_values:
        return ProbeResult(True, "degraded", f"degraded: {ready.get('status')} {storage}")
    return ProbeResult(True, "ready", "ready")


def read_state(path: Path) -> dict[str, object]:
    defaults: dict[str, object] = {
        "consecutive_failures": 0,
        "restart_times": [],
        "last_status": None,
        "last_detail": None,
    }
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return defaults
    if not isinstance(data, dict):
        return defaults
    defaults.update(data)
    if (
        not isinstance(defaults["consecutive_failures"], int)
        or defaults["consecutive_failures"] < 0
    ):
        defaults["consecutive_failures"] = 0
    restarts = defaults.get("restart_times")
    if not isinstance(restarts, list):
        defaults["restart_times"] = []
    else:
        defaults["restart_times"] = [
            float(value) for value in restarts if isinstance(value, (int, float))
        ]
    return defaults


def write_state(path: Path, state: dict[str, object]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def decide_restart(
    state: dict[str, object],
    now: float,
    *,
    threshold: int = 3,
    max_restarts: int = 3,
    window_seconds: float = 86_400,
    min_interval_seconds: float = 900,
) -> str:
    failures = int(state.get("consecutive_failures", 0))
    if failures < threshold:
        return "wait"
    restarts = [
        value
        for value in state.get("restart_times", [])
        if isinstance(value, (int, float)) and now - float(value) < window_seconds
    ]
    state["restart_times"] = restarts
    if len(restarts) >= max_restarts:
        return "blocked"
    if restarts and now - float(restarts[-1]) < min_interval_seconds:
        return "wait"
    return "restart"


def _systemctl(
    systemctl: str, *arguments: str, timeout: float = 15.0
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [systemctl, *arguments],
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def service_active(systemctl: str, service: str) -> bool:
    return _systemctl(systemctl, "is-active", "--quiet", service).returncode == 0


def active_seconds(systemctl: str, service: str) -> float | None:
    result = _systemctl(
        systemctl, "show", "-p", "ActiveEnterTimestampMonotonic", "--value", service
    )
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    if not value.isdigit() or int(value) == 0:
        return None
    try:
        uptime = float(Path("/proc/uptime").read_text(encoding="ascii").split()[0])
    except (OSError, ValueError):
        return None
    return uptime - int(value) / 1_000_000.0


def hold_lock(path: Path) -> int | None:
    """Return a locked descriptor, or None when a deployment/restore holds it."""
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return -1
    except OSError as exc:
        log(f"cannot open deployment lock {path}: {exc}; skipping recovery")
        return None
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return None
    return descriptor


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url")
    parser.add_argument("--service", default="bielsko-weather")
    parser.add_argument("--state-file", type=Path, required=True)
    parser.add_argument("--lock-file", type=Path, required=True)
    parser.add_argument(
        "--maintenance-file", type=Path, default=Path("/etc/bielsko-weather/maintenance")
    )
    parser.add_argument("--systemctl", default="systemctl")
    parser.add_argument("--threshold", type=int, default=3)
    parser.add_argument("--max-restarts", type=int, default=3)
    parser.add_argument("--window-seconds", type=float, default=86_400)
    parser.add_argument("--min-interval-seconds", type=float, default=900)
    parser.add_argument("--startup-grace-seconds", type=float, default=120)
    parser.add_argument("--timeout", type=float, default=5.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    if arguments.maintenance_file.exists():
        log(f"maintenance marker present: {arguments.maintenance_file}; skipping")
        return 0

    lock_descriptor = hold_lock(arguments.lock_file)
    if lock_descriptor is None:
        log("deployment or restore lock is held; skipping recovery")
        return 0

    try:
        if not service_active(arguments.systemctl, arguments.service):
            log(f"{arguments.service} is not active; systemd supervision owns recovery")
            return 0

        uptime = active_seconds(arguments.systemctl, arguments.service)
        if uptime is not None and uptime < arguments.startup_grace_seconds:
            log(f"{arguments.service} is in startup grace ({uptime:.0f}s); skipping")
            return 0

        base_url = arguments.base_url
        if not base_url:
            host = os.environ.get("BIELSKO_WEATHER_HOST")
            port = os.environ.get("BIELSKO_WEATHER_PORT")
            if not host or not port:
                log("BIELSKO_WEATHER_HOST/PORT are not configured")
                return 1
            base_url = f"http://{host}:{port}"
        if urlsplit(base_url).hostname != "127.0.0.1":
            log(f"refusing non-loopback health URL: {base_url}")
            return 1

        state = read_state(arguments.state_file)
        now = time.time()
        try:
            result = probe(base_url, arguments.timeout)
        except Exception as exc:  # pragma: no cover - defensive boundary
            result = ProbeResult(False, "failed", f"probe failed: {exc}")

        if result.ok:
            previous_failures = int(state.get("consecutive_failures", 0))
            previous_status = state.get("last_status")
            state["consecutive_failures"] = 0
            state["last_status"] = result.status
            state["last_detail"] = result.detail
            write_state(arguments.state_file, state)
            if result.status == "degraded" and previous_status != "degraded":
                log(f"degraded but alive: {result.detail}")
            elif previous_failures:
                log(f"recovered after {previous_failures} failed checks")
            else:
                log(result.detail)
            return 0

        state["consecutive_failures"] = int(state.get("consecutive_failures", 0)) + 1
        state["last_status"] = "failed"
        state["last_detail"] = result.detail
        action = decide_restart(
            state,
            now,
            threshold=arguments.threshold,
            max_restarts=arguments.max_restarts,
            window_seconds=arguments.window_seconds,
            min_interval_seconds=arguments.min_interval_seconds,
        )
        write_state(arguments.state_file, state)
        failures = int(state["consecutive_failures"])
        if action != "restart":
            if action == "blocked":
                log(
                    f"UNHEALTHY: {result.detail}; {failures} consecutive failures and "
                    "restart budget exhausted; operator intervention required"
                )
                return 1
            log(f"unhealthy ({failures}/{arguments.threshold}): {result.detail}")
            return 0

        log(f"unhealthy ({failures}/{arguments.threshold}): {result.detail}; restarting")
        restarts = [
            float(value)
            for value in state.get("restart_times", [])
            if isinstance(value, (int, float)) and now - float(value) < arguments.window_seconds
        ]
        restarts.append(now)
        # Record the attempt before calling systemd so a failed or interrupted
        # restart still consumes the rate-limit budget.
        state["restart_times"] = restarts
        state["last_status"] = "restart_attempted"
        state["last_detail"] = result.detail
        write_state(arguments.state_file, state)
        _systemctl(arguments.systemctl, "reset-failed", arguments.service)
        restart = _systemctl(arguments.systemctl, "restart", arguments.service)
        if restart.returncode != 0:
            state["last_status"] = "restart_failed"
            write_state(arguments.state_file, state)
            log(f"restart failed: {restart.stderr.strip()}")
            return 1
        state["consecutive_failures"] = 0
        state["last_status"] = "restarted"
        write_state(arguments.state_file, state)
        log(f"restart requested; {len(restarts)} restart(s) in the last 24h")
        return 0
    finally:
        if lock_descriptor >= 0:
            fcntl.flock(lock_descriptor, fcntl.LOCK_UN)
            os.close(lock_descriptor)


if __name__ == "__main__":
    raise SystemExit(main())
