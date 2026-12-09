#!/usr/bin/env bash
# Authorized, repeatable initial bootstrap for Bielsko Weather on Mikrus.
# Run as root from a checked-out repository. It does not start the application.

set -Eeuo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd)
# shellcheck source=/dev/null
source "$SCRIPT_DIR/common.sh"
DEPLOY_DIR=$(dirname -- "$SCRIPT_DIR")
STAGE_DIR=$(mktemp -d "${TMPDIR:-/tmp}/bielsko-weather-bootstrap.XXXXXX")
trap 'rm -rf -- "$STAGE_DIR"' EXIT

PUBLIC_HOST=""
PUBLIC_PORT=""
INTERNAL_PORT=18080
DEPLOY_PUBKEY=""
SKIP_PROXY=0
UV_VERSION=0.12.15

usage() {
    cat >&2 <<EOF
usage: $0 --public-host HOST --public-port PORT [options]

Required:
  --public-host HOST       Managed Mikrus subdomain (for example weather.example)
  --public-port PORT       Assigned public IPv6 port used by the Mikrus proxy

Options:
  --internal-port PORT     Loopback Uvicorn port (default: 18080)
  --deploy-pubkey FILE     Public SSH key for $DEPLOY_USER
  --skip-proxy             Do not install or edit Nginx; configure a proxy manually
  --uv-version VERSION     uv version to install if missing (default: $UV_VERSION)
EOF
    exit 2
}

while [[ $# -gt 0 ]]; do
    case $1 in
        --public-host) PUBLIC_HOST=${2:-}; shift 2 ;;
        --public-port) PUBLIC_PORT=${2:-}; shift 2 ;;
        --internal-port) INTERNAL_PORT=${2:-}; shift 2 ;;
        --deploy-pubkey) DEPLOY_PUBKEY=${2:-}; shift 2 ;;
        --skip-proxy) SKIP_PROXY=1; shift ;;
        --uv-version) UV_VERSION=${2:-}; shift 2 ;;
        --help) usage ;;
        *) usage ;;
    esac
done

require_root
validate_hostname "$PUBLIC_HOST"
validate_port "$PUBLIC_PORT"
validate_port "$INTERNAL_PORT"
[[ $PUBLIC_PORT != "$INTERNAL_PORT" ]] || die "public and internal ports must differ"
[[ $UV_VERSION =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "invalid uv version: $UV_VERSION"

for command in systemctl systemd-run ss df install useradd groupadd runuser visudo curl git tar \
    find mktemp getent sed awk grep ln touch chmod chown timeout ssh-keygen; do
    require_cmd "$command"
done

os_id=$(sed -n 's/^ID=//p' /etc/os-release 2>/dev/null | tr -d '"')
case $os_id in
    ubuntu|debian) ;;
    *) die "unsupported distribution: ${os_id:-unknown}; expected Ubuntu or Debian" ;;
esac
systemctl --version >/dev/null 2>&1 || die "systemd is required"
systemd-run --quiet --collect --wait --unit="bielsko-weather-probe-$$" /bin/true \
    || die "systemd transient units (systemd-run --wait) are required for safe activation"
require_free_mb /opt 1024

port_listening() {
    ss -H -ltn 2>/dev/null | awk '{ print $4 }' | grep -Eq "[:.]${1}$"
}

if port_listening "$PUBLIC_PORT"; then
    if [[ -f /etc/nginx/sites-available/bielsko-weather ]] \
        && grep -q 'Managed by deploy/scripts/bootstrap.sh' /etc/nginx/sites-available/bielsko-weather; then
        log "public port $PUBLIC_PORT is already served by the managed Nginx site"
    else
        die "public port $PUBLIC_PORT is already in use by another service"
    fi
fi
if port_listening "$INTERNAL_PORT"; then
    if systemctl is-active --quiet "$SERVICE_NAME" \
        && [[ -r $ENV_FILE ]] \
        && grep -q "^BIELSKO_WEATHER_PORT=$INTERNAL_PORT$" "$ENV_FILE"; then
        log "internal port $INTERNAL_PORT is used by the existing $SERVICE_NAME service"
    else
        die "internal port $INTERNAL_PORT is already in use"
    fi
fi

if ! getent group "$SERVICE_GROUP" >/dev/null; then
    groupadd --system "$SERVICE_GROUP"
fi
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --gid "$SERVICE_GROUP" --home-dir "$DATA_DIR" \
        --shell /usr/sbin/nologin --no-create-home "$SERVICE_USER"
fi
if ! id -u "$DEPLOY_USER" >/dev/null 2>&1; then
    useradd --create-home --shell /bin/bash --user-group "$DEPLOY_USER"
fi
if id -nG "$DEPLOY_USER" | tr ' ' '\n' | grep -Eq '^(sudo|wheel|admin|root)$'; then
    die "$DEPLOY_USER belongs to an administrative group; it must be a dedicated unprivileged user"
fi
DEPLOY_HOME=$(getent passwd "$DEPLOY_USER" | cut -d: -f6)
DEPLOY_GROUP=$(id -gn "$DEPLOY_USER")
DEPLOY_SHELL=$(getent passwd "$DEPLOY_USER" | cut -d: -f7)
[[ -n $DEPLOY_HOME && -d $DEPLOY_HOME ]] || die "cannot determine home directory for $DEPLOY_USER"
case $DEPLOY_SHELL in
    */bash|*/sh) ;;
    *) die "$DEPLOY_USER has an unusable login shell: $DEPLOY_SHELL" ;;
esac

# shellcheck disable=SC2153
for directory in "$APP_ROOT" "$RELEASES_DIR" "$DATA_DIR" "$BACKUP_DIR" \
    "$(dirname -- "$ENV_FILE")" "$STATE_DIR" /var/cache/bielsko-weather "$LIB_DIR"; do
    [[ ! -L $directory ]] || die "managed directory must not be a symlink: $directory"
done
install -d -o root -g root -m 0755 "$APP_ROOT"
# Group write lets the deploy user create candidates; the sticky bit plus root
# ownership prevents renaming or deleting root-owned activated releases.
install -d -o root -g "$DEPLOY_GROUP" -m 1775 "$RELEASES_DIR"
if [[ ! -d $APP_ROOT/python ]]; then
    install -d -o "$DEPLOY_USER" -g "$DEPLOY_GROUP" -m 0755 "$APP_ROOT/python"
fi
install -d -o "$SERVICE_USER" -g "$SERVICE_GROUP" -m 0700 "$DATA_DIR"
install -d -o "$SERVICE_USER" -g "$SERVICE_GROUP" -m 0700 "$BACKUP_DIR"
install -d -o root -g root -m 0755 "$(dirname -- "$ENV_FILE")"
install -d -o root -g root -m 0700 "$STATE_DIR"
install -d -o root -g root -m 0755 /var/cache/bielsko-weather
install -d -o "$DEPLOY_USER" -g "$DEPLOY_GROUP" -m 0750 /var/cache/bielsko-weather/uv
install -d -o root -g root -m 0755 "$LIB_DIR"

if [[ ! -f $ENV_FILE ]]; then
    {
        printf 'BIELSKO_WEATHER_DB_PATH=%s\n' "$DB_PATH"
        printf 'BIELSKO_WEATHER_HOST=127.0.0.1\n'
        printf 'BIELSKO_WEATHER_PORT=%s\n' "$INTERNAL_PORT"
        printf 'BIELSKO_WEATHER_PUBLIC_URL=https://%s\n' "$PUBLIC_HOST"
    } > "$STAGE_DIR/environment"
    install -o root -g "$SERVICE_GROUP" -m 0640 "$STAGE_DIR/environment" "$ENV_FILE"
    log "created $ENV_FILE"
else
    load_environment
    require_env BIELSKO_WEATHER_DB_PATH BIELSKO_WEATHER_HOST BIELSKO_WEATHER_PORT
    validate_loopback "$BIELSKO_WEATHER_HOST"
    validate_port "$BIELSKO_WEATHER_PORT"
    [[ $BIELSKO_WEATHER_PORT == "$INTERNAL_PORT" ]] \
        || die "existing $ENV_FILE uses port $BIELSKO_WEATHER_PORT, not $INTERNAL_PORT"
    chown root:"$SERVICE_GROUP" "$ENV_FILE"
    chmod 0640 "$ENV_FILE"
    DB_PATH=$BIELSKO_WEATHER_DB_PATH
    [[ $DB_PATH == /* ]] || die "BIELSKO_WEATHER_DB_PATH must be absolute"
    log "preserved existing $ENV_FILE"
fi

if [[ ! -x $UV_BIN ]]; then
    log "installing uv $UV_VERSION into /usr/local/bin"
    curl --fail --silent --show-error --location \
        --connect-timeout 15 --max-time 300 \
        "https://astral.sh/uv/${UV_VERSION}/install.sh" \
        --output "$STAGE_DIR/uv-install.sh"
    [[ -s $STAGE_DIR/uv-install.sh ]] || die "empty uv installer"
    env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh "$STAGE_DIR/uv-install.sh"
fi
[[ -x $UV_BIN ]] || die "uv is not executable: $UV_BIN"

log "ensuring Python 3.12 is available for $DEPLOY_USER under $APP_ROOT/python"
managed_python=$(runuser -u "$DEPLOY_USER" -- env HOME="$DEPLOY_HOME" \
    UV_CACHE_DIR=/var/cache/bielsko-weather/uv \
    UV_PYTHON_INSTALL_DIR="$APP_ROOT/python" \
    timeout 60 "$UV_BIN" --directory / python find --no-project --managed-python \
    --resolve-links 3.12 2>/dev/null || true)
if [[ $managed_python != "$APP_ROOT/python"/* ]]; then
    chown -Rh "$DEPLOY_USER":"$DEPLOY_GROUP" "$APP_ROOT/python"
    runuser -u "$DEPLOY_USER" -- env HOME="$DEPLOY_HOME" \
        UV_CACHE_DIR=/var/cache/bielsko-weather/uv \
        UV_PYTHON_INSTALL_DIR="$APP_ROOT/python" \
        timeout 600 "$UV_BIN" --directory / python install 3.12
    managed_python=$(runuser -u "$DEPLOY_USER" -- env HOME="$DEPLOY_HOME" \
        UV_CACHE_DIR=/var/cache/bielsko-weather/uv \
        UV_PYTHON_INSTALL_DIR="$APP_ROOT/python" \
        timeout 60 "$UV_BIN" --directory / python find --no-project --managed-python \
        --resolve-links 3.12 2>/dev/null || true)
fi
[[ $managed_python == "$APP_ROOT/python"/* ]] \
    || die "managed Python 3.12 is not installed under $APP_ROOT/python"
chown -Rh root:root "$APP_ROOT/python"
chmod -R go-w "$APP_ROOT/python"

install -o root -g root -m 0755 "$SCRIPT_DIR/database.py" "$LIB_DIR/database.py"
install -o root -g root -m 0755 "$SCRIPT_DIR/healthcheck.py" "$LIB_DIR/healthcheck.py"
install -o root -g root -m 0755 "$SCRIPT_DIR/smoke_test.py" "$LIB_DIR/smoke_test.py"
install -o root -g root -m 0644 "$SCRIPT_DIR/common.sh" "$LIB_DIR/common.sh"
install -o root -g root -m 0755 "$SCRIPT_DIR/prepare-release.sh" /usr/local/bin/bielsko-weather-prepare
install -o root -g root -m 0755 "$SCRIPT_DIR/activate-release.sh" /usr/local/sbin/bielsko-weather-activate
install -o root -g root -m 0755 "$SCRIPT_DIR/rollback-release.sh" /usr/local/sbin/bielsko-weather-rollback
install -o root -g root -m 0755 "$SCRIPT_DIR/restore-database.sh" /usr/local/sbin/bielsko-weather-restore

for unit in bielsko-weather.service bielsko-weather-backup.service \
    bielsko-weather-backup.timer bielsko-weather-healthcheck.service \
    bielsko-weather-healthcheck.timer; do
    install -o root -g root -m 0644 "$DEPLOY_DIR/systemd/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload

cat > "$STAGE_DIR/sudoers" <<EOF
# Managed by deploy/scripts/bootstrap.sh
$DEPLOY_USER ALL=(root) NOPASSWD: /usr/local/sbin/bielsko-weather-activate, /usr/local/sbin/bielsko-weather-rollback, /usr/local/sbin/bielsko-weather-restore
EOF
visudo -cf "$STAGE_DIR/sudoers" >/dev/null || die "generated sudoers fragment is invalid"
install -o root -g root -m 0440 "$STAGE_DIR/sudoers" /etc/sudoers.d/bielsko-weather
visudo -cf /etc/sudoers.d/bielsko-weather >/dev/null \
    || { rm -f /etc/sudoers.d/bielsko-weather; die "installed sudoers fragment is invalid"; }

install -d -o "$DEPLOY_USER" -g "$DEPLOY_GROUP" -m 0700 "$DEPLOY_HOME/.ssh"
if [[ -n $DEPLOY_PUBKEY ]]; then
    [[ -r $DEPLOY_PUBKEY ]] || die "cannot read deployment public key: $DEPLOY_PUBKEY"
    require_cmd ssh-keygen
    ssh-keygen -l -f "$DEPLOY_PUBKEY" >/dev/null || die "invalid SSH public key"
    key=$(head -n 1 "$DEPLOY_PUBKEY")
    key_type=${key%% *}
    key_rest=${key#* }
    key_blob=${key_rest%% *}
    case $key_type in
        ssh-ed25519|ssh-rsa|ecdsa-sha2-*) ;;
        *) die "deployment key must be a plain public key without options" ;;
    esac
    [[ $key_blob =~ ^[A-Za-z0-9+/=]+$ ]] \
        || die "deployment public key has an invalid encoding"
    authorized="$DEPLOY_HOME/.ssh/authorized_keys"
    touch "$authorized"
    if ! grep -Fq -- "$key" "$authorized"; then
        printf 'restrict %s\n' "$key" >> "$authorized"
        log "installed deployment public key for $DEPLOY_USER"
    fi
    chown "$DEPLOY_USER":"$DEPLOY_GROUP" "$authorized"
    chmod 0600 "$authorized"
else
    log "no --deploy-pubkey given; add a dedicated key to $DEPLOY_HOME/.ssh/authorized_keys"
fi

if [[ $SKIP_PROXY -eq 1 ]]; then
    log "skipping Nginx; configure a reverse proxy from [::]:$PUBLIC_PORT to 127.0.0.1:$INTERNAL_PORT"
else
    if command -v nginx >/dev/null 2>&1; then
        log "using existing Nginx"
        nginx_installed=0
    elif command -v apache2 >/dev/null 2>&1 || command -v caddy >/dev/null 2>&1; then
        die "another reverse proxy is installed; use --skip-proxy and integrate it manually"
    else
        log "installing Nginx"
        timeout 900 env DEBIAN_FRONTEND=noninteractive apt-get update
        timeout 900 env DEBIAN_FRONTEND=noninteractive apt-get install -y nginx
        nginx_installed=1
    fi

    site=/etc/nginx/sites-available/bielsko-weather
    enabled=/etc/nginx/sites-enabled/bielsko-weather
    [[ -d /etc/nginx/sites-available && -d /etc/nginx/sites-enabled ]] \
        || die "Nginx sites-available/sites-enabled layout not found"
    if [[ -f $site ]] && ! grep -q 'Managed by deploy/scripts/bootstrap.sh' "$site"; then
        [[ -f $site.bootstrap-backup ]] || cp -a "$site" "$site.bootstrap-backup"
        log "backed up an unrelated $site to $site.bootstrap-backup"
    fi
    sed \
        -e "s|__PUBLIC_PORT__|$PUBLIC_PORT|g" \
        -e "s|__PUBLIC_HOST__|$PUBLIC_HOST|g" \
        -e "s|__INTERNAL_PORT__|$INTERNAL_PORT|g" \
        "$DEPLOY_DIR/nginx/bielsko-weather.conf.template" > "$STAGE_DIR/nginx-site"
    if grep -q '__[A-Z_]*__' "$STAGE_DIR/nginx-site"; then
        die "unrendered placeholder remains in the Nginx configuration"
    fi
    if [[ -f $site ]]; then
        cp -a "$site" "$STAGE_DIR/site.previous"
    fi
    enabled_was_symlink=0
    if [[ -L $enabled ]]; then
        enabled_target=$(readlink -- "$enabled")
        if [[ $enabled_target != "../sites-available/bielsko-weather" \
            && $enabled_target != "$site" ]]; then
            die "refusing to replace unexpected symlink $enabled -> $enabled_target"
        fi
        enabled_was_symlink=1
    elif [[ -e $enabled ]]; then
        die "refusing to replace non-symlink $enabled"
    fi
    install -o root -g root -m 0644 "$STAGE_DIR/nginx-site" "$site"
    ln -sfn ../sites-available/bielsko-weather "$enabled"
    if ! nginx -t; then
        if [[ -f $STAGE_DIR/site.previous ]]; then
            install -o root -g root -m 0644 "$STAGE_DIR/site.previous" "$site"
        else
            rm -f "$site"
        fi
        if [[ $enabled_was_symlink -eq 0 ]]; then
            rm -f "$enabled"
        fi
        die "Nginx configuration test failed; previous site restored"
    fi
    if [[ $nginx_installed -eq 1 ]]; then
        install -d -o root -g root -m 0755 /etc/systemd/system/nginx.service.d
        cat > /etc/systemd/system/nginx.service.d/bielsko-weather-restart.conf <<'EOF'
[Service]
Restart=on-failure
RestartSec=2s
EOF
        systemctl daemon-reload
        systemctl enable nginx >/dev/null 2>&1 || true
    elif ! systemctl cat nginx 2>/dev/null | grep -q '^Restart='; then
        log "warning: existing nginx.service has no automatic restart; not modified (shared server)"
    fi
    if systemctl is-active --quiet nginx; then
        systemctl reload nginx
    else
        systemctl start nginx
    fi
    log "Nginx site installed: $enabled -> 127.0.0.1:$INTERNAL_PORT"
fi

log "bootstrap complete"
printf '\nManaged paths:\n'
printf '  releases: %s\n' "$RELEASES_DIR"
printf '  database: %s\n' "$DB_PATH"
printf '  backups:  %s\n' "$BACKUP_DIR"
printf '  environment: %s\n' "$ENV_FILE"
printf '\nSSH host key fingerprints (verify out-of-band before trusting them):\n'
for key in /etc/ssh/ssh_host_*_key.pub; do
    [[ -r $key ]] || continue
    ssh-keygen -lf "$key"
done
printf '\nNext: configure the Mikrus subdomain for IPv6 port %s, add the GitHub\n' "$PUBLIC_PORT"
printf 'production environment values, then run the first deployment from merged main.\n'
