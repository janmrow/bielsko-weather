#!/usr/bin/env bash
# Shared helpers for Bielsko Weather deployment scripts.
# This file is sourced by the scripts; it does not perform work on its own.

APP_ROOT=${APP_ROOT:-/opt/bielsko-weather}
RELEASES_DIR=${RELEASES_DIR:-$APP_ROOT/releases}
CURRENT_LINK=${CURRENT_LINK:-$APP_ROOT/current}
DATA_DIR=${DATA_DIR:-/var/lib/bielsko-weather}
DB_PATH=${DB_PATH:-${BIELSKO_WEATHER_DB_PATH:-$DATA_DIR/weather.sqlite3}}
BACKUP_DIR=${BACKUP_DIR:-/var/backups/bielsko-weather}
ENV_FILE=${ENV_FILE:-/etc/bielsko-weather/environment}
LIB_DIR=${LIB_DIR:-/usr/local/lib/bielsko-weather}
STATE_DIR=${STATE_DIR:-/var/lib/bielsko-weather-health}
DEPLOY_STATE_FILE=${DEPLOY_STATE_FILE:-$DATA_DIR/deploy-state}
DB_MARKER=${DB_MARKER:-/etc/bielsko-weather/db-established}
LOCK_FILE=${LOCK_FILE:-$DATA_DIR/deploy.lock}
MAINTENANCE_FILE=${MAINTENANCE_FILE:-/etc/bielsko-weather/maintenance}
SERVICE_NAME=${SERVICE_NAME:-bielsko-weather}
SERVICE_USER=${SERVICE_USER:-bielsko-weather}
SERVICE_GROUP=${SERVICE_GROUP:-bielsko-weather}
DEPLOY_USER=${DEPLOY_USER:-bielsko-deploy}
REPO_URL=${REPO_URL:-https://github.com/janmrow/bielsko-weather.git}
UV_BIN=${UV_BIN:-/usr/local/bin/uv}
SYSTEMCTL=${SYSTEMCTL:-systemctl}
FLOCK=${FLOCK:-flock}
RUNUSER=${RUNUSER:-runuser}
CURL=${CURL:-curl}
PYTHON=${PYTHON:-/usr/bin/python3}
READY_TIMEOUT_SECONDS=${READY_TIMEOUT_SECONDS:-90}
READY_INTERVAL_SECONDS=${READY_INTERVAL_SECONDS:-2}
MIN_FREE_MB=${MIN_FREE_MB:-256}

log() {
    local message=$*
    printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$message"
}

die() {
    log "ERROR: $*" >&2
    exit 1
}

require_root() {
    [[ ${EUID:-$(id -u)} -eq 0 ]] || die "this command must run as root"
}

require_cmd() {
    command -v -- "$1" >/dev/null 2>&1 || die "required command not found: $1"
}

validate_sha() {
    [[ ${1:-} =~ ^[0-9a-f]{40}$ ]] || die "invalid release SHA: ${1:-<empty>}"
}

validate_port() {
    local port=${1:-}
    [[ $port =~ ^[0-9]+$ ]] || die "invalid port: ${port:-<empty>}"
    (( port >= 1 && port <= 65535 )) || die "port out of range: $port"
}

validate_hostname() {
    local host=${1:-}
    [[ $host =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] \
        || die "invalid hostname: ${host:-<empty>}"
}

validate_loopback() {
    local host=${1:-}
    [[ $host == 127.0.0.1 ]] \
        || die "internal bind address must be 127.0.0.1: $host"
}

release_dir_for() {
    printf '%s/%s' "$RELEASES_DIR" "$1"
}

free_mb() {
    df -Pk -- "$1" | awk 'NR == 2 { print int($4 / 1024) }'
}

require_free_mb() {
    local path=$1 minimum=$2 available
    available=$(free_mb "$path")
    [[ $available =~ ^[0-9]+$ ]] || die "cannot determine free space for $path"
    (( available >= minimum )) \
        || die "insufficient free space on $path: ${available} MB < ${minimum} MB"
}

load_environment() {
    [[ -r $ENV_FILE ]] || die "environment file not readable: $ENV_FILE"
    local key value
    while IFS='=' read -r key value; do
        [[ -z $key || $key == \#* ]] && continue
        [[ $key =~ ^[A-Z][A-Z0-9_]*$ ]] || die "invalid environment key: $key"
        declare -gx "$key=$value"
    done < "$ENV_FILE"
}

require_env() {
    local name
    for name in "$@"; do
        [[ -n ${!name:-} ]] || die "missing required environment value: $name"
    done
}

internal_url() {
    printf 'http://%s:%s' "${BIELSKO_WEATHER_HOST:?}" "${BIELSKO_WEATHER_PORT:?}"
}

http_code() {
    local url=$1
    "$CURL" --silent --show-error --max-time 5 --output /dev/null \
        --write-out '%{http_code}' "$url" 2>/dev/null || true
}

ready_storage_ok() {
    local payload
    payload=$("$CURL" --silent --show-error --fail --max-time 5 \
        "$(internal_url)/readyz" 2>/dev/null) || return 1
    printf '%s' "$payload" | "$PYTHON" -c '
import json
import sys

try:
    data = json.load(sys.stdin)
except Exception:
    raise SystemExit(1)

checks = data.get("checks")
if not isinstance(checks, dict):
    raise SystemExit(1)
storage = checks.get("storage")
if not isinstance(storage, dict):
    raise SystemExit(1)
if storage.get("weather") != "ok" or storage.get("air_quality") != "ok":
    raise SystemExit(1)
if data.get("status") not in {"ready", "degraded"}:
    raise SystemExit(1)
collector = checks.get("collector")
if not isinstance(collector, dict) or not collector:
    raise SystemExit(1)
if any(state != "running" for state in collector.values()):
    raise SystemExit(1)
raise SystemExit(0)
'
}

wait_ready() {
    local deadline=$((SECONDS + READY_TIMEOUT_SECONDS))
    while (( SECONDS < deadline )); do
        if [[ $(http_code "$(internal_url)/healthz") == 200 ]] \
            && [[ $(http_code "$(internal_url)/readyz") == 200 ]] \
            && ready_storage_ok; then
            return 0
        fi
        sleep "$READY_INTERVAL_SECONDS"
    done
    return 1
}

service_main_pid() {
    "$SYSTEMCTL" show -p MainPID --value "$SERVICE_NAME" 2>/dev/null || true
}

verify_process_release() {
    local expected=$1 pid cwd
    pid=$(service_main_pid)
    [[ $pid =~ ^[0-9]+$ ]] && (( pid > 0 )) || return 1
    cwd=$(readlink -f -- "/proc/$pid/cwd" 2>/dev/null) || return 1
    [[ $cwd == "$expected" ]]
}

current_release_sha() {
    local resolved
    [[ -L $CURRENT_LINK ]] || return 1
    resolved=$(readlink -f -- "$CURRENT_LINK") || return 1
    [[ $resolved == "$RELEASES_DIR"/* ]] || return 1
    basename -- "$resolved"
}

atomic_symlink() {
    local target=$1 link=$2 temporary
    temporary="${link}.new.$$"
    ln -s -- "$target" "$temporary" || {
        log "ERROR: cannot create symlink: $temporary"
        return 1
    }
    mv -Tf -- "$temporary" "$link" || {
        log "ERROR: cannot activate symlink: $link"
        return 1
    }
}

write_deploy_state() {
    local status=$1 active=$2 previous=$3 target=${4:-} temporary
    temporary="${DEPLOY_STATE_FILE}.tmp.$$"
    umask 077
    {
        printf 'STATUS=%s\n' "$status"
        printf 'ACTIVE=%s\n' "$active"
        printf 'PREVIOUS=%s\n' "$previous"
        printf 'TARGET=%s\n' "$target"
        printf 'UPDATED_AT=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    } > "$temporary"
    mv -f -- "$temporary" "$DEPLOY_STATE_FILE"
}

read_deploy_state() {
    local key=$1
    [[ -r $DEPLOY_STATE_FILE ]] || return 1
    sed -n "s/^${key}=//p" "$DEPLOY_STATE_FILE" | head -n 1
}

cleanup_releases() {
    local active previous keep_extra=2 kept=0 sha protected
    active=$(current_release_sha 2>/dev/null || true)
    if [[ -z $active ]]; then
        log "warning: active release is unknown; skipping release cleanup"
        return 0
    fi
    previous=$(read_deploy_state PREVIOUS 2>/dev/null || true)
    while read -r _ sha; do
        [[ -n $sha ]] || continue
        [[ $sha =~ ^[0-9a-f]{40}$ ]] || continue
        protected=0
        [[ $sha == "$active" || $sha == "$previous" ]] && protected=1
        if (( protected == 1 || kept < keep_extra )); then
            (( protected == 0 )) && kept=$((kept + 1))
            continue
        fi
        [[ -d $RELEASES_DIR/$sha && ! -L $RELEASES_DIR/$sha ]] || continue
        [[ -e $RELEASES_DIR/$sha/.preparing ]] && continue
        log "removing obsolete release $sha"
        rm -rf -- "${RELEASES_DIR:?}/$sha"
    done < <(find "$RELEASES_DIR" -mindepth 1 -maxdepth 1 -type d \
        -name '[0-9a-f]*' -printf '%T@ %f\n' 2>/dev/null | sort -rn)
}

run_as_service() {
    if [[ ${BIELSKO_WEATHER_TESTING:-0} == 1 ]]; then
        "$@"
    else
        "$RUNUSER" -u "$SERVICE_USER" -- "$@"
    fi
}

maybe_run_detached() {
    local unit
    if [[ ${BIELSKO_WEATHER_NO_DETACH:-0} == 1 || -n ${INVOCATION_ID:-} ]]; then
        return 1
    fi
    command -v systemd-run >/dev/null 2>&1 || return 1
    command -v systemctl >/dev/null 2>&1 || return 1
    unit="bielsko-weather-$(basename -- "$0" .sh)-$(date +%s)-$$"
    log "starting $unit as a transient systemd unit"
    exec systemd-run --quiet --collect --wait --unit="$unit" \
        --property=Type=oneshot \
        --property=StandardOutput=journal \
        --property=StandardError=journal \
        -- "$0" "$@"
}
