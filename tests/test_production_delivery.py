"""Independent verification of the Milestone 4 production delivery tooling.

These checks complement ``test_deploy_scripts.py`` (happy paths and the main
failure branches) by probing the failure modes that were not exercised there:
release preparation against the *active* release, activation argument
handling, an interrupted activation, backup consistency with a live WAL writer,
restore sidecar handling and the static privilege/workflow boundaries.
"""

from __future__ import annotations

import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from script_loader import load_script_module

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "deploy" / "scripts"
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"

database = load_script_module("bielsko_weather_database_delivery", "database.py")
healthcheck = load_script_module("bielsko_weather_healthcheck_delivery", "healthcheck.py")

SHORT_TIMEOUT = 20


class ReadyServer:
    """Minimal local application endpoint used by the restore flow."""

    def __init__(self) -> None:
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
        self.port = self.server.server_address[1]

    def __enter__(self) -> ReadyServer:
        return self

    def __exit__(self, *_args) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def run(
    command: list[str], *, env: dict[str, str], timeout: float = SHORT_TIMEOUT
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )


def git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def make_remote_repository(tmp_path: Path) -> tuple[Path, str]:
    remote = tmp_path / "remote"
    (remote / "app").mkdir(parents=True)
    (remote / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (remote / "uv.lock").write_text("", encoding="utf-8")
    (remote / "app" / "main.py").write_text("", encoding="utf-8")
    (remote / ".python-version").write_text("3.12\n", encoding="utf-8")
    git(remote, "init", "--quiet")
    git(remote, "config", "user.email", "test@example.com")
    git(remote, "config", "user.name", "Test")
    git(remote, "add", ".")
    git(remote, "commit", "--quiet", "-m", "initial")
    return remote, git(remote, "rev-parse", "HEAD")


def fake_uv(path: Path) -> Path:
    path.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
if [[ ${1:-} == sync ]]; then
  : "${UV_PROJECT_ENVIRONMENT:?}"
  mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"
  printf '#!/bin/sh\\nexit 0\\n' > "$UV_PROJECT_ENVIRONMENT/bin/python"
  chmod +x "$UV_PROJECT_ENVIRONMENT/bin/python"
  printf '#!%s/bin/python\\n' "$UV_PROJECT_ENVIRONMENT" > "$UV_PROJECT_ENVIRONMENT/bin/uvicorn"
  chmod +x "$UV_PROJECT_ENVIRONMENT/bin/uvicorn"
  exit 0
fi
if [[ ${1:-} == cache ]]; then
  exit 0
fi
exit 0
""",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def prepare_environment(tmp_path: Path, remote: Path, uv: Path) -> dict[str, str]:
    app = tmp_path / "app"
    releases = app / "releases"
    releases.mkdir(parents=True)
    environment = os.environ.copy()
    environment.update(
        {
            "BIELSKO_WEATHER_TESTING": "1",
            "BIELSKO_WEATHER_NO_DETACH": "1",
            "BIELSKO_WEATHER_REPO_URL": remote.as_uri(),
            "APP_ROOT": str(app),
            "RELEASES_DIR": str(releases),
            "CURRENT_LINK": str(app / "current"),
            "UV_BIN": str(uv),
            "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
            "PREPARE_MIN_FREE_MB": "0",
            "DEPLOY_USER": os.environ.get("USER", "janek"),
        }
    )
    return environment


# --------------------------------------------------------------------------
# Release preparation
# --------------------------------------------------------------------------


@pytest.mark.parametrize("read_only", [False, True])
def test_prepare_release_refuses_to_remove_the_active_release(tmp_path, read_only):
    """Re-preparing the active SHA must not wipe the running release directory.

    The service reads templates and static files from the release directory on
    every request, so deleting it under a running process breaks the dashboard.
    An activated release is additionally root-owned, which must not be the only
    protection.
    """
    remote, sha = make_remote_repository(tmp_path)
    uv = fake_uv(tmp_path / "uv")
    environment = prepare_environment(tmp_path, remote, uv)
    release = Path(environment["RELEASES_DIR"]) / sha

    # An active but incomplete release (missing the virtualenv) is exactly the
    # state in which the "already prepared" shortcut does not apply.
    (release / "app").mkdir(parents=True)
    (release / "app" / "main.py").write_text("", encoding="utf-8")
    (release / "uv.lock").write_text("", encoding="utf-8")
    (release / ".release-sha").write_text(f"{sha}\n", encoding="utf-8")
    sentinel = release / "SENTINEL"
    sentinel.write_text("active release content\n", encoding="utf-8")
    Path(environment["CURRENT_LINK"]).symlink_to(Path("releases") / sha)
    if read_only:
        # Simulate the root-owned, read-only release that activation produces.
        release.chmod(0o555)
        for child in release.iterdir():
            child.chmod(0o444)
    try:
        result = run(["bash", str(SCRIPTS / "prepare-release.sh"), sha], env=environment)
    finally:
        if read_only:
            release.chmod(0o755)
            for child in release.iterdir():
                child.chmod(0o644)

    assert result.returncode != 0
    assert "is active but incomplete; refusing to remove the running release" in result.stderr
    assert sentinel.exists(), (
        "preparing the active release removed files from the running release directory"
    )
    assert Path(environment["CURRENT_LINK"]).is_symlink()
    assert Path(environment["CURRENT_LINK"]).resolve() == release.resolve()


def test_prepare_release_still_replaces_an_inactive_incomplete_release(tmp_path):
    """The active-release guard must not block normal preparation."""
    remote, sha = make_remote_repository(tmp_path)
    uv = fake_uv(tmp_path / "uv")
    environment = prepare_environment(tmp_path, remote, uv)
    releases = Path(environment["RELEASES_DIR"])
    stale = releases / sha
    (stale / "app").mkdir(parents=True)
    (stale / "STALE").write_text("stale\n", encoding="utf-8")

    result = run(["bash", str(SCRIPTS / "prepare-release.sh"), sha], env=environment)
    assert result.returncode == 0, result.stderr
    assert not (stale / "STALE").exists()
    assert (stale / "app" / "main.py").exists()
    assert (stale / ".release-sha").read_text(encoding="utf-8").strip() == sha


def test_prepare_release_rejects_a_release_path_that_is_a_symlink(tmp_path):
    remote, sha = make_remote_repository(tmp_path)
    uv = fake_uv(tmp_path / "uv")
    environment = prepare_environment(tmp_path, remote, uv)
    outside = tmp_path / "outside"
    outside.mkdir()
    (Path(environment["RELEASES_DIR"]) / sha).symlink_to(outside)

    result = run(["bash", str(SCRIPTS / "prepare-release.sh"), sha], env=environment)
    assert result.returncode != 0
    assert "release path is not a directory" in result.stderr
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize(
    "candidate",
    [
        "../../etc",
        "ABCDEF0123456789ABCDEF0123456789ABCDEF01",
        "abc",
        "a" * 41,
        "g" * 40,
        "",
    ],
)
def test_prepare_release_rejects_unsafe_identifiers(tmp_path, candidate):
    remote, _sha = make_remote_repository(tmp_path)
    uv = fake_uv(tmp_path / "uv")
    environment = prepare_environment(tmp_path, remote, uv)

    result = run(["bash", str(SCRIPTS / "prepare-release.sh"), candidate], env=environment)
    assert result.returncode != 0
    assert "invalid release SHA" in result.stderr or "usage:" in result.stderr
    assert not any(
        path.name not in {".prepare.lock"} for path in Path(environment["RELEASES_DIR"]).iterdir()
    )


# --------------------------------------------------------------------------
# Activation
# --------------------------------------------------------------------------


def make_release(releases: Path, sha: str) -> Path:
    release = releases / sha
    (release / "app").mkdir(parents=True)
    (release / ".venv" / "bin").mkdir(parents=True)
    (release / "app" / "main.py").write_text("", encoding="utf-8")
    (release / "uv.lock").write_text("", encoding="utf-8")
    (release / ".release-sha").write_text(f"{sha}\n", encoding="utf-8")
    uvicorn = release / ".venv" / "bin" / "uvicorn"
    uvicorn.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    uvicorn.chmod(0o755)
    return release


def make_database(path: Path, rows: int = 1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute(
        "CREATE TABLE observations (station_id TEXT, observed_at_us INTEGER, value REAL)"
    )
    connection.execute(
        "CREATE TABLE air_quality_observations "
        "(station_id INTEGER, sensor_id INTEGER, observed_at_us INTEGER, value REAL)"
    )
    for index in range(rows):
        connection.execute("INSERT INTO observations VALUES (?, ?, ?)", ("12600", index, 1.0))
        connection.execute(
            "INSERT INTO air_quality_observations VALUES (?, ?, ?, ?)",
            (789, 5167, index, 10.0),
        )
    connection.commit()
    connection.close()


def fake_systemctl(path: Path) -> Path:
    path.write_text(
        """#!/bin/sh
printf '%s\\n' "$*" >> "${FAKE_SYSTEMCTL_LOG:?}"
case "$1" in
  show) cat "${FAKE_MAIN_PID_FILE:?}" 2>/dev/null || printf '0\\n' ;;
  restart)
    count=$(cat "${FAKE_RESTART_COUNT:?}" 2>/dev/null || printf '0')
    count=$((count + 1))
    printf '%s\\n' "$count" > "${FAKE_RESTART_COUNT:?}"
    if [ "$count" -ge 2 ] && [ -n "${FAKE_READY_FAIL_FILE:-}" ]; then
      rm -f "$FAKE_READY_FAIL_FILE"
    fi
    ;;
  is-active) exit 0 ;;
  *) ;;
esac
exit 0
""",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def fake_curl(path: Path) -> Path:
    path.write_text(
        """#!/bin/sh
url=""
write_out=0
for arg in "$@"; do
  case "$arg" in
    http*) url=$arg ;;
    *http_code*) write_out=1 ;;
  esac
done
code=200
body='{}'
case "$url" in
  */healthz) body='{"status":"ok"}' ;;
  */readyz)
    if [ -n "${FAKE_READY_FAIL_FILE:-}" ] && [ -e "$FAKE_READY_FAIL_FILE" ]; then
      code=503
      body='{"status":"not_ready"}'
    else
      body='{"status":"ready","checks":{"application":"ok","collector":{"IMGW":"running","Open-Meteo":"running","GIOŚ":"running"},"storage":{"weather":"ok","air_quality":"ok"}}}'
    fi
    ;;
esac
if [ "$write_out" = 1 ]; then
  printf '%s' "$code"
else
  printf '%s' "$body"
fi
exit 0
""",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def fake_smoke(path: Path) -> Path:
    path.write_text(
        """#!/usr/bin/env python3
import os
import sys

sys.exit(int(os.environ.get("FAKE_SMOKE_EXIT", "0")))
""",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


class ActivationFixture:
    def __init__(
        self,
        tmp_path: Path,
        releases: list[str],
        current: str | None,
        *,
        db: bool = True,
    ):
        self.tmp_path = tmp_path
        self.app = tmp_path / "app"
        self.releases = self.app / "releases"
        self.releases.mkdir(parents=True)
        for sha in releases:
            make_release(self.releases, sha)
        self.current = self.app / "current"
        if current is not None:
            self.current.symlink_to(Path("releases") / current)
        self.data = tmp_path / "data"
        self.data.mkdir()
        self.db = self.data / "weather.sqlite3"
        if db:
            make_database(self.db)
        self.backups = tmp_path / "backups"
        self.state = self.data / "deploy-state"
        self.lock = self.data / "deploy.lock"
        self.marker = tmp_path / "etc" / "db-established"
        self.environment_file = tmp_path / "environment"
        self.environment_file.write_text(
            "\n".join(
                [
                    f"BIELSKO_WEATHER_DB_PATH={self.db}",
                    "BIELSKO_WEATHER_HOST=127.0.0.1",
                    "BIELSKO_WEATHER_PORT=18080",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        self.systemctl = fake_systemctl(tmp_path / "systemctl")
        self.curl = fake_curl(tmp_path / "curl")
        self.smoke = fake_smoke(tmp_path / "smoke")
        self.systemctl_log = tmp_path / "systemctl.log"
        self.restart_count = tmp_path / "restart-count"
        self.ready_fail = tmp_path / "ready-fail"
        self.main_pid = tmp_path / "main-pid"
        self.main_pid.write_text("0\n", encoding="utf-8")
        self.env = os.environ.copy()
        self.env.update(
            {
                "BIELSKO_WEATHER_TESTING": "1",
                "BIELSKO_WEATHER_NO_DETACH": "1",
                "APP_ROOT": str(self.app),
                "RELEASES_DIR": str(self.releases),
                "CURRENT_LINK": str(self.current),
                "DATA_DIR": str(self.data),
                "DB_PATH": str(self.db),
                "BACKUP_DIR": str(self.backups),
                "ENV_FILE": str(self.environment_file),
                "DEPLOY_STATE_FILE": str(self.state),
                "DB_MARKER": str(self.marker),
                "LOCK_FILE": str(self.lock),
                "SERVICE_NAME": "bielsko-weather",
                "SERVICE_USER": os.environ.get("USER", "janek"),
                "SERVICE_GROUP": os.environ.get("USER", "janek"),
                "DEPLOY_USER": os.environ.get("USER", "janek"),
                "SYSTEMCTL": str(self.systemctl),
                "CURL": str(self.curl),
                "PYTHON": sys.executable,
                "FLOCK": "/usr/bin/flock",
                "DATABASE_TOOL": str(SCRIPTS / "database.py"),
                "SMOKE_SCRIPT": str(self.smoke),
                "MIN_FREE_MB": "0",
                "READY_TIMEOUT_SECONDS": "2",
                "READY_INTERVAL_SECONDS": "0.05",
                "DEPLOY_LOCK_WAIT": "2",
                "SKIP_IDENTITY_CHECK": "1",
                "FAKE_SYSTEMCTL_LOG": str(self.systemctl_log),
                "FAKE_MAIN_PID_FILE": str(self.main_pid),
                "FAKE_RESTART_COUNT": str(self.restart_count),
                "FAKE_READY_FAIL_FILE": str(self.ready_fail),
            }
        )

    def run(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return run(["bash", str(SCRIPTS / "activate-release.sh"), *arguments], env=self.env)

    def state_text(self) -> str:
        return self.state.read_text(encoding="utf-8")

    def current_sha(self) -> str | None:
        if not self.current.is_symlink():
            return None
        return self.current.resolve().name


def test_activation_rejects_malformed_arguments(tmp_path):
    candidate = "b" * 40
    fixture = ActivationFixture(tmp_path, [candidate], None, db=False)
    for arguments in ([], [candidate, candidate], ["--rollback", candidate, candidate]):
        result = fixture.run(*arguments)
        assert result.returncode == 2, (arguments, result.returncode, result.stderr)
        assert "usage:" in result.stderr
    assert fixture.current_sha() is None
    assert not fixture.state.exists()


def test_activation_rejects_an_invalid_release_sha(tmp_path):
    candidate = "b" * 40
    fixture = ActivationFixture(tmp_path, [candidate], None, db=False)
    result = fixture.run("not-a-sha")
    assert result.returncode != 0
    assert "invalid release SHA" in result.stderr
    assert fixture.current_sha() is None


def test_activation_reports_manual_intervention_when_the_previous_release_is_gone(tmp_path):
    previous = "a" * 40
    candidate = "b" * 40
    fixture = ActivationFixture(tmp_path, [previous, candidate], previous)
    fixture.ready_fail.write_text("fail", encoding="utf-8")
    # The previous release directory disappears (for example after a manual
    # cleanup) while the symlink still points at it.
    import shutil

    shutil.rmtree(fixture.releases / previous)

    result = fixture.run(candidate)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "previous release" in result.stdout
    assert "STATUS=failed" in fixture.state_text()


def test_interrupted_activation_leaves_a_consistent_deploy_state(tmp_path):
    previous = "a" * 40
    candidate = "b" * 40
    fixture = ActivationFixture(tmp_path, [previous, candidate], previous)
    fixture.ready_fail.write_text("fail", encoding="utf-8")
    fixture.env["READY_TIMEOUT_SECONDS"] = "30"
    fixture.env["READY_INTERVAL_SECONDS"] = "0.5"

    process = subprocess.Popen(
        ["bash", str(SCRIPTS / "activate-release.sh"), candidate],
        env=fixture.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 15
    activating = False
    while time.monotonic() < deadline:
        if fixture.state.exists() and "STATUS=activating" in fixture.state_text():
            activating = True
            break
        if process.poll() is not None:
            break
        time.sleep(0.05)
    assert activating, "the activation never reached the activating state"
    process.send_signal(signal.SIGTERM)
    _stdout, _stderr = process.communicate(timeout=30)
    assert process.returncode != 0
    final_state = fixture.state_text()
    if fixture.current_sha() == candidate:
        # The symlink was switched, so the interruption must have been
        # recorded and the previous release restored.
        assert "STATUS=activating" not in final_state, final_state
        assert "STATUS=rolled_back" in final_state or "STATUS=failed" in final_state, final_state
    else:
        # The interruption landed before the symlink switch. The previous
        # release is still active and verified, so the stale "activating"
        # marker is harmless, but it must never claim a switched release.
        assert fixture.current_sha() == previous
        assert "TARGET=" in final_state


def test_activation_never_restores_the_database_on_a_code_rollback(tmp_path):
    script = (SCRIPTS / "activate-release.sh").read_text(encoding="utf-8")
    # A code rollback only switches the release symlink; the database is never
    # restored automatically.
    assert "restore-database" not in script
    assert "restore_database" not in script
    assert "database.py restore" not in script
    assert "--quarantine-dir" not in script
    assert "quarantine" not in script


# --------------------------------------------------------------------------
# Backup and restore
# --------------------------------------------------------------------------


def test_backup_is_consistent_while_a_wal_writer_is_active(tmp_path):
    source = tmp_path / "live.sqlite3"
    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("CREATE TABLE observations (station_id TEXT, observed_at_us INTEGER)")
    connection.execute(
        "CREATE TABLE air_quality_observations (station_id INTEGER, sensor_id INTEGER)"
    )
    connection.commit()
    for index in range(20):
        connection.execute("INSERT INTO observations VALUES (?, ?)", ("12600", index))
        connection.commit()
    # Keep the writer connection open so the -wal file stays populated.
    destination = tmp_path / "backups"
    backup = database.create_backup(source, destination, kind="daily")
    info = database.verify_database(backup)
    assert info["rows"]["observations"] == 20
    assert set(info["tables"]) >= {"observations", "air_quality_observations"}
    connection.execute("INSERT INTO observations VALUES (?, ?)", ("12600", 999))
    connection.commit()
    connection.close()


def test_backup_never_overwrites_an_existing_destination_file(tmp_path, monkeypatch):
    source = tmp_path / "live.sqlite3"
    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("CREATE TABLE observations (station_id TEXT, observed_at_us INTEGER)")
    connection.execute(
        "CREATE TABLE air_quality_observations (station_id INTEGER, sensor_id INTEGER)"
    )
    connection.commit()
    connection.close()
    destination = tmp_path / "backups"
    destination.mkdir()
    existing = destination / "weather-20260101T030000Z-daily.sqlite3"
    existing.write_bytes(b"do not overwrite me")
    monkeypatch.setattr(database, "utc_stamp", lambda: "20260101T030000Z")

    backup = database.create_backup(source, destination, kind="daily")
    assert existing.read_bytes() == b"do not overwrite me"
    assert backup.name == "weather-20260101T030000Z-daily-1.sqlite3"
    assert database.verify_database(backup)["rows"] == {
        "air_quality_observations": 0,
        "observations": 0,
    }


def test_backup_only_touches_the_destination_directory(tmp_path):
    source = tmp_path / "live.sqlite3"
    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("CREATE TABLE observations (station_id TEXT, observed_at_us INTEGER)")
    connection.execute(
        "CREATE TABLE air_quality_observations (station_id INTEGER, sensor_id INTEGER)"
    )
    connection.commit()
    connection.close()
    destination = tmp_path / "backups"
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    (sibling / "keep.txt").write_text("keep\n", encoding="utf-8")

    backup = database.create_backup(source, destination, kind="manual")
    assert (sibling / "keep.txt").exists()
    assert backup.parent == destination
    assert backup.is_file()
    assert (destination / "latest.sqlite3").is_symlink()


def test_backup_leaves_no_orphan_sidecar_files(tmp_path):
    source = tmp_path / "live.sqlite3"
    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("CREATE TABLE observations (station_id TEXT, observed_at_us INTEGER)")
    connection.execute(
        "CREATE TABLE air_quality_observations (station_id INTEGER, sensor_id INTEGER)"
    )
    connection.commit()
    connection.close()
    destination = tmp_path / "backups"
    # A temporary file left behind by an interrupted earlier backup.
    stale = destination / ".weather-backup-stale.sqlite3"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"stale")
    old = time.time() - 2 * 86_400
    os.utime(stale, (old, old))

    database.create_backup(source, destination, kind="manual")
    leftovers = [
        path.name
        for path in destination.iterdir()
        if path.name.endswith(("-wal", "-shm", "-journal"))
        or path.name.startswith(".weather-backup-")
    ]
    assert leftovers == []
    assert not stale.exists()


def test_published_backup_is_a_standalone_rollback_journal_database(tmp_path):
    """A verified backup must not depend on sidecar files to be readable."""
    source = tmp_path / "live.sqlite3"
    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("CREATE TABLE observations (station_id TEXT, observed_at_us INTEGER)")
    connection.execute(
        "CREATE TABLE air_quality_observations (station_id INTEGER, sensor_id INTEGER)"
    )
    connection.commit()
    connection.close()
    destination = tmp_path / "backups"

    backup = database.create_backup(source, destination, kind="manual")
    journal_mode = sqlite3.connect(backup).execute("PRAGMA journal_mode").fetchone()[0]
    assert journal_mode == "delete"
    # Verifying the published backup must not create sidecar files either.
    database.verify_database(backup)
    assert sorted(path.name for path in destination.iterdir()) == [
        "latest.sqlite3",
        backup.name,
    ]


def test_restore_quarantines_sidecars_and_keeps_both_row_sets(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    live = data / "weather.sqlite3"
    connection = sqlite3.connect(live)
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("CREATE TABLE observations (station_id TEXT, observed_at_us INTEGER)")
    connection.execute(
        "CREATE TABLE air_quality_observations (station_id INTEGER, sensor_id INTEGER)"
    )
    for index in range(3):
        connection.execute("INSERT INTO observations VALUES (?, ?)", ("12600", index))
        connection.execute("INSERT INTO air_quality_observations VALUES (?, ?)", (789, 5167))
    connection.commit()
    connection.close()

    backups = tmp_path / "backups"
    backup = database.create_backup(live, backups, kind="manual")

    # A live WAL writer leaves sidecar files next to the database.
    (data / "weather.sqlite3-wal").write_bytes(b"wal")
    (data / "weather.sqlite3-shm").write_bytes(b"shm")

    state = tmp_path / "service-state"
    state.write_text("active", encoding="utf-8")
    systemctl = tmp_path / "systemctl"
    systemctl.write_text(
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
    systemctl.chmod(0o755)
    monkeypatch.setenv("FAKE_SYSTEMCTL_STATE", str(state))

    with ReadyServer() as ready:
        database.restore_database(
            backup,
            live,
            backup_dir=backups,
            quarantine_dir=data / "recovery",
            service="bielsko-weather",
            health_url=f"http://127.0.0.1:{ready.port}",
            lock_file=tmp_path / "deploy.lock",
            systemctl=str(systemctl),
            timeout=5,
        )
    info = database.verify_database(live)
    assert info["rows"]["observations"] == 3
    assert info["rows"]["air_quality_observations"] == 3
    quarantined = list((data / "recovery").iterdir())
    assert len(quarantined) == 1
    assert (quarantined[0] / "weather.sqlite3-wal").read_bytes() == b"wal"
    assert (quarantined[0] / "weather.sqlite3-shm").read_bytes() == b"shm"
    # The stale sidecars are not reused by the restored database.
    for suffix in ("-wal", "-shm"):
        live_sidecar = data / f"weather.sqlite3{suffix}"
        if live_sidecar.exists():
            assert live_sidecar.read_bytes() not in {b"wal", b"shm"}


def test_restore_refuses_a_corrupt_backup(tmp_path):
    backups = tmp_path / "backups"
    backups.mkdir()
    corrupt = backups / "weather-20260101T030000Z-daily.sqlite3"
    corrupt.write_bytes(b"this is not a database")
    with pytest.raises(database.DatabaseError):
        database.restore_database(
            corrupt,
            tmp_path / "data" / "weather.sqlite3",
            backup_dir=backups,
            quarantine_dir=tmp_path / "data" / "recovery",
            service="bielsko-weather",
            health_url="http://127.0.0.1:1",
            lock_file=tmp_path / "deploy.lock",
            systemctl="/bin/false",
        )


# --------------------------------------------------------------------------
# Health check
# --------------------------------------------------------------------------


def test_healthcheck_skips_recovery_when_the_service_is_not_active(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    healthcheck.write_state(state, {"consecutive_failures": 5, "restart_times": []})
    calls: list[tuple[str, ...]] = []

    def fake_systemctl(_systemctl, *args, timeout=15.0):
        _ = timeout
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(healthcheck, "service_active", lambda *_: False)
    monkeypatch.setattr(
        healthcheck,
        "probe",
        lambda *_args, **_kwargs: healthcheck.ProbeResult(False, "failed", "unreachable"),
    )
    monkeypatch.setattr(healthcheck, "_systemctl", fake_systemctl)
    arguments = [
        "--base-url",
        "http://127.0.0.1:18080",
        "--state-file",
        str(state),
        "--lock-file",
        str(tmp_path / "deploy.lock"),
        "--maintenance-file",
        str(tmp_path / "maintenance"),
    ]
    assert healthcheck.main(arguments) == 0
    assert calls == []
    assert healthcheck.read_state(state)["consecutive_failures"] == 5


def test_loopback_only_invariant_is_enforced_by_the_configuration():
    common = (SCRIPTS / "common.sh").read_text(encoding="utf-8")
    activate = (SCRIPTS / "activate-release.sh").read_text(encoding="utf-8")
    restore = (SCRIPTS / "restore-database.sh").read_text(encoding="utf-8")
    bootstrap = (SCRIPTS / "bootstrap.sh").read_text(encoding="utf-8")
    health_unit = (ROOT / "deploy" / "systemd" / "bielsko-weather-healthcheck.service").read_text(
        encoding="utf-8"
    )
    environment_example = (ROOT / "deploy" / "environment.example").read_text(encoding="utf-8")

    assert "validate_loopback" in common
    assert "[[ $host == 127.0.0.1 ]]" in common
    assert "validate_loopback" in activate
    assert "validate_loopback" in restore
    assert "validate_loopback" in bootstrap
    assert "BIELSKO_WEATHER_HOST=127.0.0.1" in bootstrap
    assert "BIELSKO_WEATHER_HOST=127.0.0.1" in environment_example
    # The health check never hard-codes an external endpoint; it uses the
    # root-owned environment file that the bootstrap validates.
    assert "--base-url" not in health_unit
    assert "http://" not in health_unit


# --------------------------------------------------------------------------
# Workflow and privilege boundaries
# --------------------------------------------------------------------------


def test_deploy_job_is_gated_and_uses_non_interactive_sudo():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    deploy_index = workflow.index("\n  deploy:\n")
    deploy = workflow[deploy_index:]

    assert "github.event_name == 'push'" in deploy
    assert "github.ref == 'refs/heads/main'" in deploy
    assert "vars.DEPLOY_ENABLED == 'true'" in deploy
    assert "needs: checks" in deploy
    assert "environment:\n      name: production" in deploy
    assert "group: production-deploy" in deploy
    assert "cancel-in-progress: false" in deploy
    assert "sudo -n /usr/local/sbin/bielsko-weather-activate" in deploy
    assert "sudo " not in deploy.replace("sudo -n ", "")
    assert "StrictHostKeyChecking=yes" in deploy
    assert "IdentitiesOnly=yes" in deploy
    assert "BatchMode=yes" in deploy
    assert "UserKnownHostsFile=" in deploy
    # Every step that uses a secret or the key material is gated by the
    # exact-revision check.
    gated = re.findall(
        r"- name: ([^\n]+)\n(?:.*\n)*?\s+if: steps\.revision\.outputs\.deploy", deploy
    )
    assert len(gated) >= 4, gated
    assert "Remove temporary SSH credentials" in deploy
    assert "if: always()" in deploy


def test_checks_job_never_touches_production_secrets():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    checks = workflow[: workflow.index("\n  deploy:\n")]
    assert "secrets." not in checks
    assert "vars." not in checks
    assert "environment:" not in checks
    assert "pull_request_target" not in workflow
    assert workflow.count("permissions:") >= 2


def test_bootstrap_installs_root_owned_helpers_and_a_fixed_sudoers_rule():
    bootstrap = (SCRIPTS / "bootstrap.sh").read_text(encoding="utf-8")

    for helper, destination in (
        ("prepare-release.sh", "/usr/local/bin/bielsko-weather-prepare"),
        ("activate-release.sh", "/usr/local/sbin/bielsko-weather-activate"),
        ("rollback-release.sh", "/usr/local/sbin/bielsko-weather-rollback"),
        ("restore-database.sh", "/usr/local/sbin/bielsko-weather-restore"),
    ):
        assert f'install -o root -g root -m 0755 "$SCRIPT_DIR/{helper}" {destination}' in bootstrap

    assert 'install -o root -g root -m 0755 "$SCRIPT_DIR/database.py"' in bootstrap
    assert 'install -o root -g root -m 0644 "$SCRIPT_DIR/common.sh"' in bootstrap
    assert (
        'install -o root -g root -m 0440 "$STAGE_DIR/sudoers" /etc/sudoers.d/bielsko-weather'
        in bootstrap
    )
    assert (
        "$DEPLOY_USER ALL=(root) NOPASSWD: /usr/local/sbin/bielsko-weather-activate, "
        "/usr/local/sbin/bielsko-weather-rollback, /usr/local/sbin/bielsko-weather-restore"
        in bootstrap
    )
    assert 'install -o root -g "$SERVICE_GROUP" -m 0640' in bootstrap
    assert 'install -d -o root -g root -m 0755 "$APP_ROOT"' in bootstrap
    # The releases parent stays root-owned, group-writable and sticky: the
    # deploy user may create candidates there, but the sticky bit plus root
    # ownership stops it from renaming or deleting a root-owned activated
    # release. The deploy user must not own the releases directory itself.
    assert 'install -d -o root -g "$DEPLOY_GROUP" -m 1775 "$RELEASES_DIR"' in bootstrap
    assert (
        'install -d -o "$DEPLOY_USER" -g "$DEPLOY_GROUP" -m 0755 "$RELEASES_DIR"' not in bootstrap
    )
    # The runtime account is never granted sudo.
    sudoers_block = bootstrap.split('cat > "$STAGE_DIR/sudoers" <<EOF', 1)[1].split("EOF", 1)[0]
    assert "$SERVICE_USER" not in sudoers_block
    assert "$DEPLOY_USER" in sudoers_block
