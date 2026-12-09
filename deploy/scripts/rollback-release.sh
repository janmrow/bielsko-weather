#!/usr/bin/env bash
# Select a retained known-good release. Uses the same lock and checks as
# deployment; a pre-rollback database backup is created when data exists.

set -Eeuo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd)
activate=/usr/local/sbin/bielsko-weather-activate
if [[ ! -x $activate ]]; then
    activate="$SCRIPT_DIR/activate-release.sh"
fi
exec "$activate" --rollback "$@"
