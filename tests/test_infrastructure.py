from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SYSTEMD = ROOT / "deploy" / "systemd"
SCRIPTS = ROOT / "deploy" / "scripts"


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_app_service_is_single_process_hardened_and_uses_persistent_data():
    unit = read(SYSTEMD / "bielsko-weather.service")
    assert "User=bielsko-weather" in unit
    assert "Group=bielsko-weather" in unit
    assert "WorkingDirectory=/opt/bielsko-weather/current" in unit
    assert "EnvironmentFile=/etc/bielsko-weather/environment" in unit
    assert "--workers 1" in unit
    assert "--no-access-log" in unit
    assert "--no-server-header" in unit
    assert "--reload" not in unit
    assert "${BIELSKO_WEATHER_HOST}" in unit
    assert "${BIELSKO_WEATHER_PORT}" in unit
    assert "Restart=on-failure" in unit
    assert "StartLimitIntervalSec=300" in unit
    assert "StartLimitBurst=5" in unit
    assert "StateDirectory=bielsko-weather" in unit
    for directive in (
        "NoNewPrivileges=true",
        "PrivateTmp=true",
        "ProtectSystem=strict",
        "ProtectHome=true",
        "PrivateDevices=true",
        "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX",
        "CapabilityBoundingSet=",
    ):
        assert directive in unit


def test_backup_and_health_units_are_bounded():
    backup = read(SYSTEMD / "bielsko-weather-backup.service")
    assert "User=bielsko-weather" in backup
    assert "database.py backup" in backup
    assert "--kind daily" in backup
    assert "--retain-daily 7" in backup
    assert "--retain-predeploy 3" in backup
    assert "--retain-manual 5" in backup
    assert "ProtectSystem=strict" in backup
    assert "ReadWritePaths=/var/lib/bielsko-weather /var/backups/bielsko-weather" in backup

    backup_timer = read(SYSTEMD / "bielsko-weather-backup.timer")
    assert "Persistent=true" in backup_timer
    assert "OnCalendar=" in backup_timer
    assert "RandomizedDelaySec=" in backup_timer

    health = read(SYSTEMD / "bielsko-weather-healthcheck.service")
    assert "healthcheck.py" in health
    assert "User=root" in health
    assert "StateDirectory=bielsko-weather-health" in health
    assert "ProtectSystem=strict" in health

    health_timer = read(SYSTEMD / "bielsko-weather-healthcheck.timer")
    assert "OnBootSec=3min" in health_timer
    assert "OnUnitActiveSec=5min" in health_timer


def test_environment_example_has_expected_keys_and_no_secrets():
    content = read(ROOT / "deploy" / "environment.example")
    assert "BIELSKO_WEATHER_DB_PATH=/var/lib/bielsko-weather/weather.sqlite3" in content
    assert "BIELSKO_WEATHER_HOST=127.0.0.1" in content
    assert "BIELSKO_WEATHER_PORT=18080" in content
    for forbidden in ("PASSWORD", "TOKEN", "PRIVATE_KEY", "SECRET"):
        assert forbidden not in content


def test_nginx_template_preserves_application_headers_and_limits_requests():
    template = read(ROOT / "deploy" / "nginx" / "bielsko-weather.conf.template")
    assert "listen [::]:__PUBLIC_PORT__ default_server;" in template
    assert "server_name __PUBLIC_HOST__;" in template
    assert "proxy_pass http://127.0.0.1:__INTERNAL_PORT__;" in template
    assert "access_log off;" in template
    assert "client_max_body_size 16k;" in template
    assert "limit_except GET HEAD" in template
    assert 'proxy_set_header X-Forwarded-For "";' in template
    assert 'proxy_set_header X-Forwarded-Proto "";' in template
    assert 'proxy_set_header X-Real-IP "";' in template
    assert "add_header Content-Security-Policy" not in template
    assert "Strict-Transport-Security" not in template


def test_scripts_are_executable_and_have_no_unsafe_patterns():
    scripts = sorted(SCRIPTS.glob("*.sh"))
    assert scripts
    for script in scripts:
        assert os.access(script, os.X_OK), script
    text = "\n".join(read(path) for path in scripts)
    assert "StrictHostKeyChecking=no" not in text
    assert "ssh-keyscan" not in text
    assert "eval " not in text
    assert "chmod 777" not in text


def test_workflow_deploys_only_verified_main_to_protected_environment():
    workflow = read(ROOT / ".github" / "workflows" / "ci.yml")
    assert "pull_request_target" not in workflow
    assert "permissions:\n  contents: read" in workflow
    assert "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in workflow
    assert "shellcheck -x deploy/scripts/*.sh" in workflow
    assert "persist-credentials: false" in workflow
    assert "StrictHostKeyChecking=yes" in workflow
    assert "StrictHostKeyChecking=no" not in workflow
    assert "ssh-keyscan" not in workflow
    activate = read(SCRIPTS / "activate-release.sh")
    assert "chown -Rh root:root" in activate
    assert "chmod -R go-w" in activate
    bootstrap = read(SCRIPTS / "bootstrap.sh")
    assert 'chown -Rh root:root "$APP_ROOT/python"' in bootstrap
    assert 'chmod -R go-w "$APP_ROOT/python"' in bootstrap
    assert 'install -d -o root -g "$DEPLOY_GROUP" -m 1775 "$RELEASES_DIR"' in bootstrap

    deploy_index = workflow.index("\n  deploy:\n")
    checks = workflow[:deploy_index]
    deploy = workflow[deploy_index:]
    assert "${{ secrets." not in checks
    assert "environment:\n      name: production" in deploy
    assert "needs: checks" in deploy
    assert "group: production-deploy" in deploy
    assert "cancel-in-progress: false" in deploy
    assert "github.event_name == 'push'" in deploy
    assert "github.ref == 'refs/heads/main'" in deploy
    assert "vars.DEPLOY_ENABLED == 'true'" in deploy
    assert "git ls-remote" in deploy
    assert "bielsko-weather-prepare" in deploy
    assert "sudo -n /usr/local/sbin/bielsko-weather-activate" in deploy
    assert "deploy/scripts/smoke_test.py" in deploy

    for match in re.finditer(r"uses:\s+([^\s#]+)", workflow):
        reference = match.group(1)
        if reference.startswith("./"):
            continue
        assert "@" in reference
        version = reference.rsplit("@", 1)[1]
        assert re.fullmatch(r"[0-9a-f]{40}", version), reference


def test_manually_runnable_systemd_units_verify(tmp_path):
    systemd_analyze = shutil.which("systemd-analyze")
    if systemd_analyze is None:
        pytest.skip("systemd-analyze is not available")
    environment = tmp_path / "environment"
    environment.write_text(
        "BIELSKO_WEATHER_DB_PATH=/tmp/weather.sqlite3\n"
        "BIELSKO_WEATHER_HOST=127.0.0.1\n"
        "BIELSKO_WEATHER_PORT=18080\n",
        encoding="utf-8",
    )
    for unit in sorted(SYSTEMD.glob("*.service")) + sorted(SYSTEMD.glob("*.timer")):
        text = read(unit)
        text = re.sub(r"^ExecStart=.*$", "ExecStart=/bin/true", text, flags=re.MULTILINE)
        text = re.sub(r"^WorkingDirectory=.*$", "WorkingDirectory=/tmp", text, flags=re.MULTILINE)
        text = re.sub(
            r"^EnvironmentFile=.*$",
            f"EnvironmentFile={environment}",
            text,
            flags=re.MULTILINE,
        )
        text = re.sub(r"^User=.*$", "User=root", text, flags=re.MULTILINE)
        text = re.sub(r"^Group=.*$", "Group=root", text, flags=re.MULTILINE)
        text = re.sub(
            r"^StateDirectory=.*$",
            "StateDirectory=bielsko-weather-verify",
            text,
            flags=re.MULTILINE,
        )
        text = re.sub(r"^ReadWritePaths=.*$", "ReadWritePaths=/tmp", text, flags=re.MULTILINE)
        (tmp_path / unit.name).write_text(text, encoding="utf-8")
    result = subprocess.run(
        [
            systemd_analyze,
            "verify",
            *sorted(str(path) for path in tmp_path.glob("*.service")),
            *sorted(str(path) for path in tmp_path.glob("*.timer")),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_nginx_template_syntax_with_real_binary(tmp_path):
    nginx = os.environ.get("NGINX_BIN") or shutil.which("nginx")
    if not nginx:
        pytest.skip("nginx is not available; syntax is verified on the target server")
    port = 18443
    site = tmp_path / "site.conf"
    site.write_text(
        read(ROOT / "deploy" / "nginx" / "bielsko-weather.conf.template")
        .replace("__PUBLIC_PORT__", str(port))
        .replace("__PUBLIC_HOST__", "weather.example.test")
        .replace("__INTERNAL_PORT__", "18080")
        .replace("/var/log/nginx/bielsko-weather-error.log", str(tmp_path / "error.log")),
        encoding="utf-8",
    )
    (tmp_path / "logs").mkdir()
    (tmp_path / "temp").mkdir()
    (tmp_path / "conf").mkdir()
    (tmp_path / "conf" / "nginx.conf").write_text(
        f"""
worker_processes 1;
error_log {tmp_path / "logs" / "error.log"} warn;
pid {tmp_path / "logs" / "nginx.pid"};
events {{ worker_connections 64; }}
http {{
    default_type application/octet-stream;
    access_log off;
    client_body_temp_path {tmp_path / "temp" / "client_body"};
    proxy_temp_path {tmp_path / "temp" / "proxy"};
    fastcgi_temp_path {tmp_path / "temp" / "fastcgi"};
    uwsgi_temp_path {tmp_path / "temp" / "uwsgi"};
    scgi_temp_path {tmp_path / "temp" / "scgi"};
    include {site};
}}
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [nginx, "-p", str(tmp_path), "-c", "conf/nginx.conf", "-t"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
