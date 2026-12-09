from __future__ import annotations

import fcntl
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "deploy" / "scripts"


def run(
    command: list[str], *, env: dict[str, str], timeout: float = 30
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )


def run_git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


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


def fake_uv(path: Path, *, fail: bool = False) -> Path:
    path.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
if [[ ${{1:-}} == sync ]]; then
  {"exit 1" if fail else ""}
  : "${{UV_PROJECT_ENVIRONMENT:?}}"
  mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"
  printf '#!/bin/sh\\nexit 0\\n' > "$UV_PROJECT_ENVIRONMENT/bin/python"
  chmod +x "$UV_PROJECT_ENVIRONMENT/bin/python"
  printf '#!%s/bin/python\\n' "$UV_PROJECT_ENVIRONMENT" > "$UV_PROJECT_ENVIRONMENT/bin/uvicorn"
  chmod +x "$UV_PROJECT_ENVIRONMENT/bin/uvicorn"
  exit 0
fi
if [[ ${{1:-}} == cache ]]; then
  exit 0
fi
exit 0
""",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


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


def make_remote_repository(tmp_path: Path) -> tuple[Path, str]:
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "app").mkdir()
    (remote / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (remote / "uv.lock").write_text("", encoding="utf-8")
    (remote / "app" / "main.py").write_text("", encoding="utf-8")
    (remote / ".python-version").write_text("3.12\n", encoding="utf-8")
    run_git(remote, "init", "--quiet")
    run_git(remote, "config", "user.email", "test@example.com")
    run_git(remote, "config", "user.name", "Test")
    run_git(remote, "add", ".")
    run_git(remote, "commit", "--quiet", "-m", "initial")
    return remote, run_git(remote, "rev-parse", "HEAD")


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
            "UV_BIN": str(uv),
            "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
            "PREPARE_MIN_FREE_MB": "0",
            "DEPLOY_USER": os.environ.get("USER", "janek"),
        }
    )
    return environment


def test_prepare_release_is_immutable_and_idempotent(tmp_path):
    remote, sha = make_remote_repository(tmp_path)
    uv = fake_uv(tmp_path / "uv")
    environment = prepare_environment(tmp_path, remote, uv)
    result = run(["bash", str(SCRIPTS / "prepare-release.sh"), sha], env=environment)
    assert result.returncode == 0, result.stderr
    release = Path(environment["RELEASES_DIR"]) / sha
    assert (release / ".release-sha").read_text(encoding="utf-8").strip() == sha
    assert not (release / ".preparing").exists()
    assert not (release / ".git").exists()
    assert not (release / ".source").exists()
    assert (release / "app" / "main.py").exists()
    assert (
        (release / ".venv" / "bin" / "uvicorn")
        .read_text(encoding="utf-8")
        .startswith(f"#!{release}/.venv/bin/python")
    )

    second = run(["bash", str(SCRIPTS / "prepare-release.sh"), sha], env=environment)
    assert second.returncode == 0
    assert "already prepared" in second.stdout


def test_prepare_release_rejects_invalid_sha(tmp_path):
    remote, _sha = make_remote_repository(tmp_path)
    uv = fake_uv(tmp_path / "uv")
    environment = prepare_environment(tmp_path, remote, uv)
    result = run(["bash", str(SCRIPTS / "prepare-release.sh"), "not-a-sha"], env=environment)
    assert result.returncode != 0
    assert "invalid release SHA" in result.stderr


def test_prepare_release_removes_failed_release(tmp_path):
    remote, _sha = make_remote_repository(tmp_path)
    uv = fake_uv(tmp_path / "uv", fail=True)
    environment = prepare_environment(tmp_path, remote, uv)
    result = run(["bash", str(SCRIPTS / "prepare-release.sh"), _sha], env=environment)
    assert result.returncode != 0
    assert not (Path(environment["RELEASES_DIR"]) / _sha).exists()


def test_prepare_release_rejects_missing_required_file(tmp_path):
    remote, _sha = make_remote_repository(tmp_path)
    (remote / "app" / "main.py").unlink()
    run_git(remote, "add", "-A")
    run_git(remote, "commit", "--quiet", "-m", "remove main")
    bad_sha = run_git(remote, "rev-parse", "HEAD")
    uv = fake_uv(tmp_path / "uv")
    environment = prepare_environment(tmp_path, remote, uv)
    result = run(["bash", str(SCRIPTS / "prepare-release.sh"), bad_sha], env=environment)
    assert result.returncode != 0
    assert "missing app/main.py" in result.stderr
    assert not (Path(environment["RELEASES_DIR"]) / bad_sha).exists()


def test_prepare_release_fails_before_fetch_when_disk_check_fails(tmp_path):
    remote, sha = make_remote_repository(tmp_path)
    uv = fake_uv(tmp_path / "uv")
    environment = prepare_environment(tmp_path, remote, uv)
    environment["PREPARE_MIN_FREE_MB"] = "99999999"
    result = run(["bash", str(SCRIPTS / "prepare-release.sh"), sha], env=environment)
    assert result.returncode != 0
    assert "insufficient free space" in result.stderr
    assert not (Path(environment["RELEASES_DIR"]) / sha).exists()


class ActivationFixture:
    def __init__(
        self, tmp_path: Path, releases: list[str], current: str | None, *, db: bool = True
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
                "FLOCK": shutil.which("flock") or "/usr/bin/flock",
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
        return run(
            ["bash", str(SCRIPTS / "activate-release.sh"), *arguments],
            env=self.env,
            timeout=20,
        )

    def state_text(self) -> str:
        return self.state.read_text(encoding="utf-8")

    def current_sha(self) -> str | None:
        if not self.current.is_symlink():
            return None
        return self.current.resolve().name


def start_sleeper(directory: Path, pid_file: Path) -> subprocess.Popen[bytes]:
    process = subprocess.Popen(
        ["bash", "-c", f'cd "{directory}" && exec sleep 30'],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pid_file.write_text(f"{process.pid}\n", encoding="utf-8")
    return process


def test_activation_success_switches_release_backs_up_and_prunes(tmp_path):
    previous = "a" * 40
    candidate = "b" * 40
    extras = ["c" * 40, "d" * 40, "e" * 40]
    fixture = ActivationFixture(tmp_path, [previous, candidate, *extras], previous)
    fixture.env["SKIP_IDENTITY_CHECK"] = "0"
    sleeper = start_sleeper(fixture.releases / candidate, fixture.main_pid)
    try:
        result = fixture.run(candidate)
        assert result.returncode == 0, result.stderr
        assert fixture.current_sha() == candidate
        assert "STATUS=idle" in fixture.state_text()
        assert f"ACTIVE={candidate}" in fixture.state_text()
        assert f"PREVIOUS={previous}" in fixture.state_text()
        assert fixture.marker.exists()
        assert list(fixture.backups.glob("weather-*-predeploy.sqlite3"))
        assert fixture.releases.joinpath(previous).exists()
        assert fixture.releases.joinpath(candidate).exists()
        assert len([path for path in fixture.releases.iterdir() if path.is_dir()]) <= 4
        assert "restart" in fixture.systemctl_log.read_text(encoding="utf-8")
    finally:
        sleeper.terminate()
        sleeper.wait(timeout=5)


def test_activation_rolls_back_when_candidate_is_not_ready(tmp_path):
    previous = "a" * 40
    candidate = "b" * 40
    fixture = ActivationFixture(tmp_path, [previous, candidate], previous)
    fixture.ready_fail.write_text("fail", encoding="utf-8")
    result = fixture.run(candidate)
    assert result.returncode == 1
    assert fixture.current_sha() == previous
    assert "STATUS=rolled_back" in fixture.state_text()
    log = fixture.systemctl_log.read_text(encoding="utf-8")
    assert log.count("restart") >= 2
    assert "rollback" in result.stdout


def test_first_deployment_failure_stops_service_and_keeps_candidate(tmp_path):
    candidate = "b" * 40
    fixture = ActivationFixture(tmp_path, [candidate], None, db=False)
    fixture.ready_fail.write_text("fail", encoding="utf-8")
    result = fixture.run(candidate)
    assert result.returncode == 1
    assert fixture.current_sha() == candidate
    assert "STATUS=failed" in fixture.state_text()
    assert "first deployment failed" in result.stdout
    assert "stop" in fixture.systemctl_log.read_text(encoding="utf-8")


def test_missing_database_after_establishment_aborts_before_switch(tmp_path):
    previous = "a" * 40
    candidate = "b" * 40
    fixture = ActivationFixture(tmp_path, [previous, candidate], previous, db=False)
    fixture.marker.parent.mkdir(parents=True)
    fixture.marker.write_text("established\n", encoding="utf-8")
    result = fixture.run(candidate)
    assert result.returncode != 0
    assert "expected database is missing" in result.stderr
    assert fixture.current_sha() == previous
    log = (
        fixture.systemctl_log.read_text(encoding="utf-8") if fixture.systemctl_log.exists() else ""
    )
    assert "restart" not in log


def test_failed_predeployment_backup_does_not_switch(tmp_path):
    previous = "a" * 40
    candidate = "b" * 40
    fixture = ActivationFixture(tmp_path, [previous, candidate], previous)
    broken = tmp_path / "broken-database-tool"
    broken.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    broken.chmod(0o755)
    fixture.env["DATABASE_TOOL"] = str(broken)
    result = fixture.run(candidate)
    assert result.returncode != 0
    assert "pre-deployment backup failed" in result.stderr
    assert fixture.current_sha() == previous
    log = (
        fixture.systemctl_log.read_text(encoding="utf-8") if fixture.systemctl_log.exists() else ""
    )
    assert "restart" not in log


def test_activation_rejects_concurrent_lock(tmp_path):
    previous = "a" * 40
    candidate = "b" * 40
    fixture = ActivationFixture(tmp_path, [previous, candidate], previous)
    descriptor = os.open(fixture.lock, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    try:
        result = fixture.run(candidate)
        assert result.returncode != 0
        assert "another deployment or restore is running" in result.stderr
        assert fixture.current_sha() == previous
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def test_repeated_activation_of_current_release_is_a_noop(tmp_path):
    candidate = "b" * 40
    fixture = ActivationFixture(tmp_path, [candidate], candidate)
    result = fixture.run(candidate)
    assert result.returncode == 0
    assert "already active" in result.stdout
    assert not fixture.systemctl_log.exists()


def test_rollback_command_uses_recorded_previous_release(tmp_path):
    previous = "a" * 40
    candidate = "b" * 40
    fixture = ActivationFixture(tmp_path, [previous, candidate], candidate)
    fixture.state.write_text(
        "\n".join(
            [
                "STATUS=idle",
                f"ACTIVE={candidate}",
                f"PREVIOUS={previous}",
                f"TARGET={candidate}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    result = run(
        ["bash", str(SCRIPTS / "rollback-release.sh"), "previous"],
        env=fixture.env,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert fixture.current_sha() == previous
    assert "STATUS=idle" in fixture.state_text()
    assert f"ACTIVE={previous}" in fixture.state_text()
