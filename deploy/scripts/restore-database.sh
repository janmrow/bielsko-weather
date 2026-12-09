#!/usr/bin/env bash
# Restore a verified local backup. Deliberate operator action only.

set -Eeuo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd)
if [[ -r $SCRIPT_DIR/common.sh ]]; then
    # shellcheck source=/dev/null
    source "$SCRIPT_DIR/common.sh"
else
    # shellcheck source=/dev/null
    source /usr/local/lib/bielsko-weather/common.sh
fi

if [[ ${1:-} == --help ]]; then
    cat >&2 <<EOF
usage: $(basename -- "$0") <backup-file-inside-$BACKUP_DIR>
EOF
    exit 2
fi
[[ $# -eq 1 ]] || {
    printf 'usage: %s <backup-file>\n' "$(basename -- "$0")" >&2
    exit 2
}
backup=$1

if [[ ${BIELSKO_WEATHER_TESTING:-0} != 1 ]]; then
    require_root
fi
if maybe_run_detached "$@"; then
    exit 0
fi

load_environment
require_env BIELSKO_WEATHER_DB_PATH BIELSKO_WEATHER_HOST BIELSKO_WEATHER_PORT
validate_loopback "$BIELSKO_WEATHER_HOST"
validate_port "$BIELSKO_WEATHER_PORT"
DB_PATH=$BIELSKO_WEATHER_DB_PATH
[[ $DB_PATH == /* ]] || die "BIELSKO_WEATHER_DB_PATH must be absolute"
DATABASE_TOOL=${DATABASE_TOOL:-$LIB_DIR/database.py}
SMOKE_SCRIPT=${SMOKE_SCRIPT:-$LIB_DIR/smoke_test.py}

exec "$PYTHON" "$DATABASE_TOOL" restore \
    --backup "$backup" \
    --database "$DB_PATH" \
    --backup-dir "$BACKUP_DIR" \
    --quarantine-dir "$(dirname -- "$DB_PATH")/recovery" \
    --service "$SERVICE_NAME" \
    --health-url "$(internal_url)" \
    --lock-file "$LOCK_FILE" \
    --owner "$SERVICE_USER" \
    --group "$SERVICE_GROUP" \
    --smoke-script "$SMOKE_SCRIPT" \
    --systemctl "$SYSTEMCTL"
