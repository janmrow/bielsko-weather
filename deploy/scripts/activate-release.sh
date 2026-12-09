#!/usr/bin/env bash
# Activate a prepared release, or roll back to a retained release.
# This script is installed root-owned and is the only privileged deployment step.

set -Eeuo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd)
if [[ -r $SCRIPT_DIR/common.sh ]]; then
    # shellcheck source=/dev/null
    source "$SCRIPT_DIR/common.sh"
else
    # shellcheck source=/dev/null
    source /usr/local/lib/bielsko-weather/common.sh
fi

usage() {
    cat >&2 <<EOF
usage: $(basename -- "$0") <40-character-git-sha>
       $(basename -- "$0") --rollback previous|<40-character-git-sha>
EOF
    exit 2
}

if [[ ${1:-} == --help ]]; then
    usage
fi

if [[ ${BIELSKO_WEATHER_TESTING:-0} != 1 ]]; then
    require_root
fi
if maybe_run_detached "$@"; then
    exit 0
fi

mode=deploy
if [[ ${1:-} == --rollback ]]; then
    mode=rollback
    shift
    [[ $# -le 1 ]] || usage
    target=${1:-previous}
else
    [[ $# -eq 1 ]] || usage
    target=$1
fi
if [[ $mode == rollback && ( -z $target || $target == previous ) ]]; then
    target=$(read_deploy_state PREVIOUS || true)
    [[ -n $target ]] || die "no previous release is recorded in $DEPLOY_STATE_FILE"
fi
validate_sha "$target"

load_environment
require_env BIELSKO_WEATHER_DB_PATH BIELSKO_WEATHER_HOST BIELSKO_WEATHER_PORT
validate_loopback "$BIELSKO_WEATHER_HOST"
validate_port "$BIELSKO_WEATHER_PORT"
DB_PATH=$BIELSKO_WEATHER_DB_PATH
[[ $DB_PATH == /* ]] || die "BIELSKO_WEATHER_DB_PATH must be absolute"
BASE_URL=$(internal_url)
DATABASE_TOOL=${DATABASE_TOOL:-$LIB_DIR/database.py}
SMOKE_SCRIPT=${SMOKE_SCRIPT:-$LIB_DIR/smoke_test.py}

require_cmd "$SYSTEMCTL"
require_cmd "$FLOCK"
require_cmd "$CURL"
require_cmd "$PYTHON"
require_cmd readlink
require_cmd find
require_cmd sort
require_cmd install
require_cmd touch

release_dir=$(release_dir_for "$target")
[[ $release_dir == "$RELEASES_DIR/$target" ]] || die "unsafe release path"
[[ -d $release_dir && ! -L $release_dir ]] || die "release directory is missing: $release_dir"
[[ -f $release_dir/.release-sha ]] || die "release has no .release-sha marker"
[[ $(cat "$release_dir/.release-sha") == "$target" ]] || die "release identity does not match $target"
[[ ! -e $release_dir/.preparing ]] || die "release is still being prepared"
[[ -x $release_dir/.venv/bin/uvicorn ]] || die "release has no uvicorn executable"
[[ -f $release_dir/app/main.py && -f $release_dir/uv.lock ]] || die "release is incomplete"

[[ -d $DATA_DIR ]] || die "data directory is missing: $DATA_DIR (run bootstrap first)"
mkdir -p "$APP_ROOT"
exec 9>"$LOCK_FILE"
"$FLOCK" -w "${DEPLOY_LOCK_WAIT:-120}" 9 || die "another deployment or restore is running"

previous=$(current_release_sha 2>/dev/null || true)
old_previous=$(read_deploy_state PREVIOUS 2>/dev/null || true)
[[ $old_previous == "$previous" ]] && old_previous=""

smoke() {
    "$PYTHON" "$SMOKE_SCRIPT" --base-url "$BASE_URL" --mode local
}

verify_process() {
    local expected=$1
    if [[ ${BIELSKO_WEATHER_TESTING:-0} == 1 && ${SKIP_IDENTITY_CHECK:-0} == 1 ]]; then
        return 0
    fi
    verify_process_release "$expected"
}

if [[ $mode == deploy && -n $previous && $target == "$previous" ]]; then
    if READY_TIMEOUT_SECONDS=15 wait_ready \
        && verify_process "$(release_dir_for "$target")" \
        && smoke; then
        log "release $target is already active and healthy"
        write_deploy_state idle "$target" "$old_previous" "$target"
        exit 0
    fi
    log "release $target is current but not healthy; re-activating it"
    previous=$old_previous
    old_previous=""
fi
if [[ $mode == rollback && -n $previous && $target == "$previous" ]]; then
    die "rollback target is already active"
fi

run_as_service test -w "$DATA_DIR" || die "data directory is not writable by $SERVICE_USER"

if [[ -e $DB_PATH ]]; then
    [[ -f $DB_PATH && -s $DB_PATH ]] \
        || die "database exists but is not a non-empty regular file: $DB_PATH"
    run_as_service test -w "$DB_PATH" \
        || die "database is not writable by $SERVICE_USER: $DB_PATH"
elif [[ -n $previous || -f $DB_MARKER ]]; then
    die "expected database is missing: $DB_PATH; refusing to initialize an empty database"
else
    log "first deployment: database will be created at $DB_PATH"
fi

if [[ -f $DB_PATH ]]; then
    install -d -o "$SERVICE_USER" -g "$SERVICE_GROUP" -m 0700 "$BACKUP_DIR"
    require_free_mb "$BACKUP_DIR" 256
    log "creating a verified pre-deployment backup"
    run_as_service "$PYTHON" "$DATABASE_TOOL" backup \
        --database "$DB_PATH" \
        --destination-dir "$BACKUP_DIR" \
        --kind predeploy \
        --retain-daily 7 \
        --retain-predeploy 3 \
        --retain-manual 5 \
        || die "pre-deployment backup failed; active release was not changed"
fi

require_free_mb "$APP_ROOT" "$MIN_FREE_MB"
require_free_mb "$DATA_DIR" "$MIN_FREE_MB"

if [[ ${BIELSKO_WEATHER_TESTING:-0} != 1 ]]; then
    log "making release $target root-owned and non-writable by the deploy user"
    chown -Rh root:root "$release_dir" || die "cannot protect release ownership"
    chmod -R go-w "$release_dir" || die "cannot remove group/other write access"
fi

SWITCHED=0
HANDLING=0
TARGET_DIR=$release_dir
PREVIOUS_DIR=""
[[ -n $previous ]] && PREVIOUS_DIR=$(release_dir_for "$previous")

handle_failure() {
    local reason=$1 current
    (( HANDLING == 0 )) || exit 2
    HANDLING=1
    set +e
    log "activation failed: $reason"
    "$SYSTEMCTL" status --no-pager -n 20 "$SERVICE_NAME" 2>&1 || true
    if command -v journalctl >/dev/null 2>&1; then
        journalctl -u "$SERVICE_NAME" -n 40 --no-pager 2>&1 || true
    fi

    if [[ -n $previous && -n $PREVIOUS_DIR ]]; then
        if [[ ! -d $PREVIOUS_DIR ]]; then
            log "previous release $previous is missing; leaving current service for diagnosis"
            write_deploy_state failed "$(current_release_sha 2>/dev/null || true)" \
                "$old_previous" "$target" || true
            exit 2
        fi
        log "rolling back to $previous"
        if ! atomic_symlink "releases/$previous" "$CURRENT_LINK"; then
            current=$(current_release_sha 2>/dev/null || true)
            write_deploy_state failed "$current" "$old_previous" "$target" || true
            log "cannot restore the previous symlink; manual intervention required"
            exit 2
        fi
        "$SYSTEMCTL" reset-failed "$SERVICE_NAME" >/dev/null 2>&1 || true
        "$SYSTEMCTL" restart "$SERVICE_NAME" || true
        if wait_ready && verify_process "$PREVIOUS_DIR" && smoke; then
            write_deploy_state rolled_back "$previous" "$old_previous" "$target" || true
            log "rollback to $previous succeeded; deployment of $target failed"
            exit 1
        fi
        write_deploy_state failed "$previous" "$old_previous" "$target" || true
        log "rollback to $previous did not become healthy; service left running for diagnosis"
        exit 2
    fi

    "$SYSTEMCTL" stop "$SERVICE_NAME" || true
    current=$(current_release_sha 2>/dev/null || true)
    write_deploy_state failed "$current" "" "$target" || true
    log "first deployment failed; service stopped; manual intervention required"
    exit 1
}

on_interrupt() {
    if (( SWITCHED == 1 )); then
        handle_failure "interrupted by signal"
    fi
    exit 130
}
trap on_interrupt INT TERM HUP

SWITCHED=1
write_deploy_state activating "$previous" "$old_previous" "$target"
log "activating $target (previous: ${previous:-none})"
if ! atomic_symlink "releases/$target" "$CURRENT_LINK"; then
    handle_failure "cannot activate the candidate symlink"
fi

"$SYSTEMCTL" reset-failed "$SERVICE_NAME" >/dev/null 2>&1 || true
if ! "$SYSTEMCTL" restart "$SERVICE_NAME"; then
    handle_failure "service restart failed"
fi
if ! wait_ready; then
    handle_failure "local readiness timed out"
fi
if ! verify_process "$TARGET_DIR"; then
    handle_failure "running process does not use the candidate release"
fi
if ! smoke; then
    handle_failure "local smoke test failed"
fi

trap - INT TERM HUP
write_deploy_state idle "$target" "$previous" "$target"
marker_dir=$(dirname -- "$DB_MARKER")
install -d -m 0755 "$marker_dir"
if [[ -f $DB_PATH ]]; then
    touch "$DB_MARKER"
    chmod 0644 "$DB_MARKER"
else
    log "warning: database was not created after activation; marker not written"
fi
"$SYSTEMCTL" enable "$SERVICE_NAME" >/dev/null 2>&1 \
    || log "warning: could not enable $SERVICE_NAME at boot"
"$SYSTEMCTL" enable --now bielsko-weather-backup.timer bielsko-weather-healthcheck.timer \
    >/dev/null 2>&1 || log "warning: could not enable backup/health timers"
cleanup_releases
log "release $target activated; local readiness and smoke checks passed"
