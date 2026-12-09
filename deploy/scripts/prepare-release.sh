#!/usr/bin/env bash
# Prepare an immutable release from an exact, tested Git commit.
# Runs as the unprivileged deployment user; never touches the active release.

set -Eeuo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd)
if [[ -r $SCRIPT_DIR/common.sh ]]; then
    # shellcheck source=/dev/null
    source "$SCRIPT_DIR/common.sh"
else
    # shellcheck source=/dev/null
    source /usr/local/lib/bielsko-weather/common.sh
fi

if [[ ${1:-} == --help || $# -ne 1 ]]; then
    printf 'usage: %s <40-character-git-sha>\n' "$(basename -- "$0")" >&2
    exit 2
fi
sha=$1
validate_sha "$sha"

if [[ ${BIELSKO_WEATHER_TESTING:-0} != 1 ]]; then
    [[ ${EUID:-$(id -u)} -ne 0 ]] || die "run release preparation as $DEPLOY_USER, not root"
    [[ $(id -un) == "$DEPLOY_USER" ]] || die "run release preparation as $DEPLOY_USER"
    REPO_URL=https://github.com/janmrow/bielsko-weather.git
else
    REPO_URL=${BIELSKO_WEATHER_REPO_URL:-$REPO_URL}
fi

require_cmd git
require_cmd tar
require_cmd find
require_cmd timeout
require_cmd "$UV_BIN"
[[ -d $RELEASES_DIR && -w $RELEASES_DIR ]] || die "release directory is not writable: $RELEASES_DIR"
[[ ! -L $RELEASES_DIR ]] || die "release directory must not be a symlink"

release_dir=$(release_dir_for "$sha")
[[ $release_dir == "$RELEASES_DIR/$sha" ]] || die "unsafe release path"

umask 022
exec 8>"$RELEASES_DIR/.prepare.lock"
"$FLOCK" -w "${PREPARE_LOCK_WAIT:-600}" 8 || die "another release preparation is running"

if [[ -d $release_dir && ! -L $release_dir ]] \
    && [[ -f $release_dir/.release-sha ]] \
    && [[ $(cat "$release_dir/.release-sha") == "$sha" ]] \
    && [[ ! -e $release_dir/.preparing ]] \
    && [[ -x $release_dir/.venv/bin/uvicorn ]]; then
    log "release $sha is already prepared"
    exit 0
fi

if [[ -e $release_dir ]]; then
    [[ -d $release_dir && ! -L $release_dir ]] || die "release path is not a directory: $release_dir"
    current_target=$(readlink -f -- "${CURRENT_LINK:-$APP_ROOT/current}" 2>/dev/null || true)
    if [[ -n $current_target && $release_dir == "$current_target" ]]; then
        die "release $sha is active but incomplete; refusing to remove the running release"
    fi
    log "removing incomplete release $sha"
    rm -rf -- "$release_dir"
fi

require_free_mb "$RELEASES_DIR" "${PREPARE_MIN_FREE_MB:-512}"
mkdir -p "$release_dir"
status=0
trap 'status=$?; trap - EXIT; if (( status != 0 )); then log "release preparation failed for $sha"; rm -rf -- "$release_dir"; fi; exit "$status"' EXIT
touch "$release_dir/.preparing"

log "fetching $sha from $REPO_URL"
git init --quiet "$release_dir/.source"
git -C "$release_dir/.source" remote add origin "$REPO_URL"
GIT_TERMINAL_PROMPT=0 timeout "${GIT_FETCH_TIMEOUT_SECONDS:-300}" \
    git -C "$release_dir/.source" fetch --quiet --depth=1 origin "$sha"
git -C "$release_dir/.source" checkout --quiet --detach FETCH_HEAD
fetched=$(git -C "$release_dir/.source" rev-parse HEAD)
[[ $fetched == "$sha" ]] || die "fetched revision $fetched does not match $sha"

git -C "$release_dir/.source" archive --format=tar HEAD | tar -x -C "$release_dir"
rm -rf -- "$release_dir/.source"

if find "$release_dir" -type l -print -quit | grep -q .; then
    die "release source contains symbolic links"
fi
for required in pyproject.toml uv.lock app/main.py .python-version; do
    [[ -f $release_dir/$required ]] || die "release is missing $required"
done

log "installing locked runtime dependencies"
(
    cd "$release_dir"
    export UV_CACHE_DIR="${UV_CACHE_DIR:-/var/cache/bielsko-weather/uv}"
    export UV_PROJECT_ENVIRONMENT="$release_dir/.venv"
    export UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-/opt/bielsko-weather/python}"
    timeout "${UV_SYNC_TIMEOUT_SECONDS:-900}" \
        "$UV_BIN" sync --locked --no-dev --python 3.12
    "$release_dir/.venv/bin/python" -c '
import sys
if sys.version_info[:2] != (3, 12):
    raise SystemExit(f"expected Python 3.12, got {sys.version}")
import app.main  # noqa: F401
'
)

[[ -x $release_dir/.venv/bin/uvicorn ]] || die "release has no uvicorn executable"
head -n 1 "$release_dir/.venv/bin/uvicorn" | grep -Fq "$release_dir/.venv/bin/python" \
    || die "uvicorn entry point does not point into the release"

rm -f -- "$release_dir/.preparing"
printf '%s\n' "$sha" > "$release_dir/.release-sha.tmp"
mv -f -- "$release_dir/.release-sha.tmp" "$release_dir/.release-sha"
trap - EXIT
"$UV_BIN" cache prune >/dev/null 2>&1 || log "warning: uv cache prune failed"
log "release $sha prepared at $release_dir"
