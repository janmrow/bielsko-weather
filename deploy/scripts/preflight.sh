#!/usr/bin/env bash
# Read-only production preflight. Run as root on the Mikrus server.
# It does not install, restart or modify anything.

set -uo pipefail

section() {
    printf '\n== %s ==\n' "$*"
}

run() {
    "$@" 2>&1 || true
}

have() {
    command -v -- "$1" >/dev/null 2>&1
}

section "Identity"
run date -u
run hostname
run uname -a
if have systemd-detect-virt; then
    run systemd-detect-virt
fi

section "Operating system"
if [[ -r /etc/os-release ]]; then
    # shellcheck disable=SC1091
    run grep -E '^(PRETTY_NAME|VERSION_ID|ID)=' /etc/os-release
fi
run getconf LONG_BIT

section "CPU, memory and swap"
if have nproc; then
    printf 'CPU count: %s\n' "$(nproc)"
fi
run free -m
if have swapon; then
    run swapon --show
fi

section "Disk and inodes"
run df -h / /opt /var /var/backups
run df -i / /opt /var
run du -sh /opt /var/lib /var/backups 2>/dev/null

section "systemd"
if have systemctl; then
    run systemctl --version
    printf 'system state: %s\n' "$(systemctl is-system-running 2>/dev/null || true)"
else
    echo "systemctl not found"
fi

section "Running services"
if have systemctl; then
    systemctl list-units --type=service --state=running --no-pager --no-legend | head -60 || true
fi

section "Listening ports"
if have ss; then
    run ss -ltn
    run ss -lun
else
    echo "ss not found"
fi

section "Reverse proxies"
for proxy in nginx apache2 caddy; do
    if have "$proxy"; then
        printf '%s: %s\n' "$proxy" "$(command -v "$proxy")"
        "$proxy" -v 2>&1 || true
    fi
done
if have systemctl; then
    for unit in nginx apache2 caddy; do
        printf '%s active: %s\n' "$unit" "$(systemctl is-active "$unit" 2>/dev/null || true)"
    done
fi

section "Python and uv"
have python3 && python3 --version
have python3.12 && python3.12 --version
for candidate in /usr/local/bin/uv /usr/bin/uv; do
    if [[ -x $candidate ]]; then
        "$candidate" --version 2>&1 || true
    fi
done
if id bielsko-deploy >/dev/null 2>&1 && have runuser; then
    runuser -u bielsko-deploy -- bash -lc 'command -v uv && uv --version' 2>&1 || true
    runuser -u bielsko-deploy -- bash -lc 'command -v python3.12 || true' 2>&1 || true
fi

section "Network addresses"
if have ip; then
    run ip -brief address
    run ip -6 addr show scope global
else
    echo "ip not found"
fi

section "Firewall"
if have ufw; then
    run ufw status verbose
fi
if have nft; then
    run nft list ruleset
fi
if have iptables; then
    iptables -S 2>&1 | head -40 || true
fi

section "Existing backups, timers and cron"
run ls -ld /var/backups 2>/dev/null
if have systemctl; then
    systemctl list-timers --all --no-pager || true
fi
if have crontab; then
    crontab -l 2>&1 | head -40 || true
fi
run ls -la /etc/cron.d 2>/dev/null

section "Account and SSH listeners"
run getent passwd bielsko-weather
run getent passwd bielsko-deploy
if have ss; then
    ss -ltnp 2>/dev/null | grep -E 'sshd|:22\b' || true
fi

section "Capacity warnings"
available_mb=$(df -Pk /opt 2>/dev/null | awk 'NR == 2 { print int($4 / 1024) }')
if [[ $available_mb =~ ^[0-9]+$ ]]; then
    printf 'Free space on /opt: %s MB\n' "$available_mb"
    (( available_mb < 2048 )) && echo "WARNING: less than 2 GB free on /opt"
fi
mem_available=$(awk '/MemAvailable/ { print int($2 / 1024) }' /proc/meminfo 2>/dev/null || true)
if [[ $mem_available =~ ^[0-9]+$ ]]; then
    printf 'MemAvailable: %s MB\n' "$mem_available"
    (( mem_available < 256 )) && echo "WARNING: less than 256 MB available memory"
fi
if have df; then
    df -i /opt | awk 'NR == 2 && $5+0 > 80 { print "WARNING: inode use above 80% on /opt" }'
fi
if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
    echo "WARNING: not running as root; firewall and some service details may be incomplete"
fi

printf '\nPreflight complete. No changes were made.\n'
