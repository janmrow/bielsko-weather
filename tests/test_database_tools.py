from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_database_module():
    spec = importlib.util.spec_from_file_location(
        "bielsko_weather_database", ROOT / "deploy" / "scripts" / "database.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


database = _load_database_module()


def _create_database(path: Path, rows: int = 2) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute(
        """
        CREATE TABLE observations (
            station_id TEXT NOT NULL,
            observed_at_us INTEGER NOT NULL,
            temperature_c REAL NOT NULL,
            PRIMARY KEY (station_id, observed_at_us)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE air_quality_observations (
            station_id INTEGER NOT NULL,
            sensor_id INTEGER NOT NULL,
            observed_at_us INTEGER NOT NULL,
            value REAL NOT NULL,
            PRIMARY KEY (station_id, sensor_id, observed_at_us)
        )
        """
    )
    for index in range(rows):
        connection.execute(
            "INSERT INTO observations VALUES (?, ?, ?)",
            ("12600", index, 1.0 + index),
        )
        connection.execute(
            "INSERT INTO air_quality_observations VALUES (?, ?, ?, ?)",
            (789, 5167, index, 10.0 + index),
        )
    connection.commit()
    return connection


class _ReadyServer:
    def __init__(self) -> None:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/healthz":
                    payload = {"status": "ok"}
                elif self.path == "/readyz":
                    payload = {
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
                    }
                else:
                    self.send_error(404)
                    return
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        owner.port = self.server.server_address[1]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def _fake_systemctl(path: Path) -> Path:
    path.write_text(
        """#!/bin/sh
state="${FAKE_SYSTEMCTL_STATE:?}"
case "$1" in
  is-active)
    [ "$(cat "$state" 2>/dev/null)" = active ] && exit 0 || exit 3
    ;;
  stop) printf 'inactive\\n' > "$state" ;;
  start) printf 'active\\n' > "$state" ;;
  *) exit 0 ;;
esac
""",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def test_backup_copies_wal_data_and_verifies(tmp_path):
    source = tmp_path / "live.sqlite3"
    writer = _create_database(source)
    try:
        with sqlite3.connect(source) as second:
            second.execute("INSERT INTO observations VALUES (?, ?, ?)", ("12600", 100, 9.5))
            second.commit()
        destination = tmp_path / "backups"
        backup = database.create_backup(source, destination, kind="daily")
        assert backup.is_file()
        assert oct(backup.stat().st_mode & 0o777) == "0o600"
        info = database.verify_database(backup)
        assert info["rows"] == {"air_quality_observations": 2, "observations": 3}
        assert (destination / "latest.sqlite3").resolve() == backup.resolve()
    finally:
        writer.close()


def test_missing_source_fails_and_preserves_existing_backup(tmp_path):
    source = tmp_path / "live.sqlite3"
    writer = _create_database(source)
    writer.close()
    destination = tmp_path / "backups"
    first = database.create_backup(source, destination, kind="manual")
    source.unlink()
    with pytest.raises(database.DatabaseError):
        database.create_backup(source, destination, kind="manual")
    assert first.exists()
    assert (destination / "latest.sqlite3").resolve() == first.resolve()


def test_uninitialized_source_is_rejected(tmp_path):
    source = tmp_path / "empty.sqlite3"
    connection = sqlite3.connect(source)
    connection.execute("CREATE TABLE unrelated (id INTEGER)")
    connection.commit()
    connection.close()
    destination = tmp_path / "backups"
    with pytest.raises(database.DatabaseError, match="lacks required tables"):
        database.create_backup(source, destination, kind="daily")
    assert list(destination.glob("weather-*.sqlite3")) == []


def test_retention_keeps_newest_and_latest(tmp_path, monkeypatch):
    source = tmp_path / "live.sqlite3"
    writer = _create_database(source)
    writer.close()
    destination = tmp_path / "backups"
    stamps = iter([f"2026010{index}T030000Z" for index in range(1, 10)])
    monkeypatch.setattr(database, "utc_stamp", lambda: next(stamps))
    created = [
        database.create_backup(source, destination, kind="daily", retention={"daily": 3})
        for _ in range(9)
    ]
    remaining = sorted(destination.glob("weather-*-daily.sqlite3"))
    assert len(remaining) == 3
    assert remaining == sorted(created[-3:])
    assert (destination / "latest.sqlite3").resolve() == created[-1].resolve()


def test_publish_does_not_overwrite_same_timestamp(tmp_path, monkeypatch):
    source = tmp_path / "live.sqlite3"
    writer = _create_database(source)
    writer.close()
    destination = tmp_path / "backups"
    monkeypatch.setattr(database, "utc_stamp", lambda: "20260101T030000Z")
    first = database.create_backup(source, destination, kind="manual")
    second = database.create_backup(source, destination, kind="manual")
    assert first != second
    assert first.exists() and second.exists()
    assert second.name.endswith("-1.sqlite3")


def test_quarantine_moves_database_and_sidecars(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    source = data / "weather.sqlite3"
    writer = _create_database(source)
    writer.close()
    (data / "weather.sqlite3-wal").write_bytes(b"wal")
    (data / "weather.sqlite3-shm").write_bytes(b"shm")
    recovery = data / "recovery"
    quarantine, moved = database.quarantine_current(source, recovery)
    assert quarantine is not None and quarantine.parent == recovery
    assert len(moved) == 3
    assert not source.exists()
    assert (quarantine / "weather.sqlite3").exists()
    assert (quarantine / "weather.sqlite3-wal").read_bytes() == b"wal"


def test_verify_wal_mode_database_uses_an_isolated_copy(tmp_path):
    source = tmp_path / "external.sqlite3"
    writer = _create_database(source, rows=3)
    try:
        before = sorted(path.name for path in tmp_path.iterdir())
        info = database.verify_database(source)
        after = sorted(path.name for path in tmp_path.iterdir())
        assert info["rows"] == {"air_quality_observations": 3, "observations": 3}
        assert before == after
        assert not any(name.startswith(".verify-") for name in after)
    finally:
        writer.close()


def test_install_database_preserves_rows(tmp_path):
    backup = tmp_path / "backup.sqlite3"
    writer = _create_database(backup, rows=4)
    writer.close()
    target = tmp_path / "data" / "weather.sqlite3"
    database.install_database(backup, target)
    info = database.verify_database(target)
    assert info["rows"] == {"air_quality_observations": 4, "observations": 4}
    assert oct(target.stat().st_mode & 0o777) == "0o600"


def test_restore_rejects_backup_outside_managed_directory(tmp_path):
    backup = tmp_path / "outside.sqlite3"
    writer = _create_database(backup)
    writer.close()
    managed = tmp_path / "backups"
    managed.mkdir()
    with pytest.raises(database.DatabaseError, match="outside"):
        database.restore_database(
            backup,
            tmp_path / "data" / "weather.sqlite3",
            backup_dir=managed,
            quarantine_dir=tmp_path / "data" / "recovery",
            service="bielsko-weather",
            health_url="http://127.0.0.1:1",
            lock_file=tmp_path / "deploy.lock",
            systemctl="/bin/false",
        )


def test_restore_quarantines_current_data_and_starts_service(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    live = data / "weather.sqlite3"
    writer = _create_database(live, rows=1)
    writer.close()

    backups = tmp_path / "backups"
    backup = database.create_backup(live, backups, kind="manual")

    # Change the live database so restoration is observable.
    connection = sqlite3.connect(live)
    connection.execute("DELETE FROM observations")
    connection.commit()
    connection.close()

    state = tmp_path / "service-state"
    state.write_text("active", encoding="utf-8")
    systemctl = _fake_systemctl(tmp_path / "systemctl")
    ready = _ReadyServer()
    monkeypatch.setenv("FAKE_SYSTEMCTL_STATE", str(state))
    try:
        database.restore_database(
            backup,
            live,
            backup_dir=backups,
            quarantine_dir=data / "recovery",
            service="bielsko-weather",
            health_url=f"http://127.0.0.1:{ready.port}",
            lock_file=tmp_path / "deploy.lock",
            systemctl=str(systemctl),
            smoke_script=None,
            timeout=5,
        )
    finally:
        ready.close()
    info = database.verify_database(live)
    assert info["rows"]["observations"] == 1
    quarantine = list((data / "recovery").iterdir())
    assert len(quarantine) == 1
    assert (quarantine[0] / "weather.sqlite3").exists()
    assert state.read_text(encoding="utf-8").strip() == "active"


def test_verify_rejects_missing_table(tmp_path):
    path = tmp_path / "plain.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE observations (id INTEGER)")
    connection.commit()
    connection.close()
    with pytest.raises(database.DatabaseError, match="lacks required tables"):
        database.verify_database(path)


def test_acquire_lock_rejects_concurrent_holder(tmp_path):
    lock = tmp_path / "deploy.lock"
    descriptor = database.acquire_lock(lock, timeout_seconds=0.1)
    try:
        with pytest.raises(database.DatabaseError, match="holds the lock"):
            database.acquire_lock(lock, timeout_seconds=0.1)
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def test_restore_cli_requires_root_without_testing_flag(tmp_path, monkeypatch, capsys):
    if os.geteuid() == 0:
        pytest.skip("cannot exercise the non-root guard as root")
    monkeypatch.delenv("BIELSKO_WEATHER_TESTING", raising=False)
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "deploy" / "scripts" / "database.py"),
            "restore",
            "--backup",
            str(tmp_path / "backup.sqlite3"),
            "--database",
            str(tmp_path / "weather.sqlite3"),
            "--backup-dir",
            str(tmp_path),
            "--quarantine-dir",
            str(tmp_path / "recovery"),
            "--health-url",
            "http://127.0.0.1:1",
            "--lock-file",
            str(tmp_path / "lock"),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "must run as root" in result.stderr
    _ = capsys
