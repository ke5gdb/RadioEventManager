#!/usr/bin/env bash
# RadioEventManager -- Raspberry Pi installer / upgrader.
#
#   sudo bash deploy/pi/install.sh [--mdns] [--hostname NAME] [--direwolf] [--no-backup-cron]
#
# Run it from a copy of the repository on the Pi. Safe to re-run: re-running upgrades the
# code and dependencies, backs up the database, applies migrations and restarts the service.
#
# Layout:
#   /opt/rem            application code + virtualenv (/opt/rem/.venv), owned by root
#   /var/lib/rem        data: rem.db, tiles/, backups/  (home of the `rem` system user)
#   /etc/rem/rem.env    REM_* settings (root:rem 0640)
#   /usr/local/bin/rem  wrapper that runs the CLI as `rem` with those settings
#
# See docs/pi-setup.md for the full walkthrough.
set -euo pipefail

APP_USER=rem
APP_DIR=/opt/rem
DATA_DIR=/var/lib/rem
ETC_DIR=/etc/rem
ENV_FILE=$ETC_DIR/rem.env
UNIT_DIR=/etc/systemd/system
PORT=8080

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SRC_DIR=$(cd "$SCRIPT_DIR/../.." && pwd)

WITH_MDNS=0
WITH_DIREWOLF=0
WITH_BACKUP_CRON=1
NEW_HOSTNAME=""

usage() {
    cat <<EOF
Usage: sudo bash $0 [options]

  --mdns             install avahi-daemon and advertise the web UI over mDNS
  --hostname NAME    set the Pi's hostname (implies --mdns); "rem" gives http://rem.local:$PORT
  --direwolf         install Direwolf with an example receive-only config and systemd unit
  --no-backup-cron   don't install the 15-minute SQLite backup cron job
  -h, --help         show this help
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --mdns) WITH_MDNS=1 ;;
        --hostname)
            [ $# -ge 2 ] || { echo "--hostname needs a value" >&2; exit 2; }
            NEW_HOSTNAME=$2
            WITH_MDNS=1
            shift
            ;;
        --hostname=*)
            NEW_HOSTNAME=${1#--hostname=}
            WITH_MDNS=1
            ;;
        --direwolf) WITH_DIREWOLF=1 ;;
        --no-backup-cron) WITH_BACKUP_CRON=0 ;;
        -h | --help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

log() { printf '\n==> %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# Copy a text file into place with LF line endings (the repo may have been copied from
# Windows), then set owner and mode.
install_text() { # src dest mode [owner:group]
    local src=$1 dest=$2 mode=$3 owner=${4:-root:root}
    local tmp
    tmp=$(mktemp)
    sed 's/\r$//' "$src" >"$tmp"
    install -m "$mode" -o "${owner%%:*}" -g "${owner##*:}" "$tmp" "$dest"
    rm -f "$tmp"
}

# --- Preflight ----------------------------------------------------------------
[ "$(id -u)" -eq 0 ] || die "run as root: sudo bash $0"
[ -f "$SRC_DIR/pyproject.toml" ] && [ -d "$SRC_DIR/rem" ] ||
    die "can't find the repository root (expected it at $SRC_DIR)"
command -v apt-get >/dev/null || die "this installer expects Raspberry Pi OS / Debian (apt-get)"
command -v systemctl >/dev/null || die "systemd is required"
if [ -n "$NEW_HOSTNAME" ] && ! [[ $NEW_HOSTNAME =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]]; then
    die "invalid hostname '$NEW_HOSTNAME' (lowercase letters, digits and '-')"
fi
case "$(uname -m)" in
    aarch64 | x86_64) ;;
    *) warn "$(uname -m) detected. Use 64-bit Raspberry Pi OS; some Python packages have no 32-bit ARM wheels and would need compiling." ;;
esac

FIRST_INSTALL=0
[ -f "$DATA_DIR/rem.db" ] || FIRST_INSTALL=1

# --- Packages -----------------------------------------------------------------
log "Installing system packages"
pkgs=(python3 ca-certificates curl rsync sqlite3 gzip cron)
[ "$WITH_MDNS" -eq 1 ] && pkgs+=(avahi-daemon)
[ "$WITH_DIREWOLF" -eq 1 ] && pkgs+=(direwolf)
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends "${pkgs[@]}"

python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' ||
    die "Python 3.11+ is required (found $(python3 -V 2>&1)). Use Raspberry Pi OS Bookworm or newer."

if ! command -v uv >/dev/null; then
    log "Installing uv to /usr/local/bin"
    curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
fi
UV=$(command -v uv || echo /usr/local/bin/uv)
[ -x "$UV" ] || die "uv installation failed"

# --- User and directories -----------------------------------------------------
log "Creating user '$APP_USER' and directories"
if ! id -u "$APP_USER" >/dev/null 2>&1; then
    useradd --system --user-group --home-dir "$DATA_DIR" --no-create-home \
        --shell /usr/sbin/nologin --comment "RadioEventManager" "$APP_USER"
fi
install -d -m 0755 -o root -g root "$APP_DIR"
install -d -m 0750 -o "$APP_USER" -g "$APP_USER" "$DATA_DIR" "$DATA_DIR/tiles" "$DATA_DIR/backups"
install -d -m 0750 -o root -g "$APP_USER" "$ETC_DIR"

# --- Application code and virtualenv ------------------------------------------
if [ "$SRC_DIR" != "$APP_DIR" ]; then
    log "Copying application from $SRC_DIR to $APP_DIR"
    # /.venv/ is excluded (not copied) and protected (not deleted); other excluded paths that
    # exist only in $APP_DIR (stale __pycache__ etc.) are removed.
    rsync -a --delete --delete-excluded --chown=root:root \
        --filter 'P /.venv/' \
        --exclude '/.venv/' --exclude '/data/' --exclude '/.env' \
        --exclude '/reference info/' --exclude '/tests/' --exclude '/.git/' \
        --exclude '/.claude/' --exclude '.pytest_cache/' --exclude '.ruff_cache/' \
        --exclude '__pycache__/' --exclude '*.pyc' \
        "$SRC_DIR/" "$APP_DIR/"
fi

log "Installing Python dependencies into $APP_DIR/.venv"
(
    cd "$APP_DIR"
    UV_PYTHON_DOWNLOADS=never "$UV" sync --frozen --no-dev --compile-bytecode \
        --python "$(command -v python3)"
)
"$APP_DIR/.venv/bin/python" -m compileall -q "$APP_DIR/rem" "$APP_DIR/rem_shared" >/dev/null || true

# --- Settings and wrapper -----------------------------------------------------
if [ ! -f "$ENV_FILE" ]; then
    log "Writing $ENV_FILE (with a new random REM_SECRET_KEY)"
    secret=$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')
    tmp=$(mktemp)
    sed -e 's/\r$//' -e "s|@SECRET_KEY@|$secret|" "$SCRIPT_DIR/rem.env.example" >"$tmp"
    install -m 0640 -o root -g "$APP_USER" "$tmp" "$ENV_FILE"
    rm -f "$tmp"
else
    log "Keeping existing $ENV_FILE"
    chown root:"$APP_USER" "$ENV_FILE"
    chmod 0640 "$ENV_FILE"
fi

install_text "$SCRIPT_DIR/rem-wrapper.sh" /usr/local/bin/rem 0755

# --- Database -----------------------------------------------------------------
log "Installing systemd unit"
install_text "$SCRIPT_DIR/rem.service" "$UNIT_DIR/rem.service" 0644
systemctl daemon-reload

was_running=0
if systemctl is-active --quiet rem.service; then
    was_running=1
    log "Stopping rem.service for the upgrade"
    systemctl stop rem.service
fi

install_text "$SCRIPT_DIR/rem-backup.sh" /usr/local/sbin/rem-backup 0755
if [ "$FIRST_INSTALL" -eq 0 ]; then
    log "Backing up the database before migrating"
    runuser -u "$APP_USER" -- /usr/local/sbin/rem-backup ||
        die "pre-upgrade backup failed, so nothing was migrated. rem.service is stopped; fix the problem and re-run, or start it with: sudo systemctl start rem"
fi

log "Creating/upgrading the database"
/usr/local/bin/rem init-db

# --- Backups ------------------------------------------------------------------
if [ "$WITH_BACKUP_CRON" -eq 1 ]; then
    log "Installing backup cron job (/etc/cron.d/rem-backup, every 15 min)"
    install_text "$SCRIPT_DIR/rem-backup.cron" /etc/cron.d/rem-backup 0644
    systemctl enable --now cron.service >/dev/null 2>&1 || true
fi

# --- mDNS ---------------------------------------------------------------------
if [ "$WITH_MDNS" -eq 1 ]; then
    if [ -n "$NEW_HOSTNAME" ] && [ "$(hostname)" != "$NEW_HOSTNAME" ]; then
        log "Setting hostname to $NEW_HOSTNAME"
        if command -v raspi-config >/dev/null; then
            raspi-config nonint do_hostname "$NEW_HOSTNAME"
        else
            hostnamectl set-hostname "$NEW_HOSTNAME"
        fi
        hostname "$NEW_HOSTNAME" 2>/dev/null || true
        if grep -q '^127\.0\.1\.1' /etc/hosts; then
            sed -i "s/^127\.0\.1\.1.*/127.0.1.1\t$NEW_HOSTNAME/" /etc/hosts
        else
            printf '127.0.1.1\t%s\n' "$NEW_HOSTNAME" >>/etc/hosts
        fi
    fi
    log "Advertising the web UI over mDNS"
    install -d -m 0755 /etc/avahi/services
    install_text "$SCRIPT_DIR/avahi-rem-http.service" /etc/avahi/services/rem-http.service 0644
    systemctl enable avahi-daemon.service >/dev/null 2>&1 || true
    systemctl restart avahi-daemon.service || warn "could not restart avahi-daemon"
fi

# --- Direwolf (optional) ------------------------------------------------------
DIREWOLF_NEEDS_CONFIG=0
if [ "$WITH_DIREWOLF" -eq 1 ]; then
    log "Setting up Direwolf"
    if ! id -u direwolf >/dev/null 2>&1; then
        useradd --system --gid audio --no-create-home --home-dir /nonexistent \
            --shell /usr/sbin/nologin --comment "Direwolf APRS modem" direwolf
    fi
    if [ ! -f /etc/direwolf.conf ]; then
        install_text "$SCRIPT_DIR/direwolf.conf.example" /etc/direwolf.conf 0644
        DIREWOLF_NEEDS_CONFIG=1
    fi
    install_text "$SCRIPT_DIR/direwolf.service" "$UNIT_DIR/direwolf.service" 0644
    systemctl daemon-reload
    systemctl enable direwolf.service
    if [ "$DIREWOLF_NEEDS_CONFIG" -eq 0 ]; then
        systemctl restart direwolf.service || warn "direwolf failed to start; see journalctl -u direwolf"
    fi
fi

# --- Start --------------------------------------------------------------------
log "Starting rem.service"
systemctl enable rem.service
systemctl restart rem.service

ok=0
for _ in $(seq 1 20); do
    if curl -fsS "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
        ok=1
        break
    fi
    sleep 1
done
[ "$ok" -eq 1 ] || warn "the server did not answer on port $PORT yet; check: journalctl -u rem -e"

# --- Summary ------------------------------------------------------------------
host=$(hostname)
ips=$(hostname -I 2>/dev/null || true)
echo
echo "RadioEventManager is installed."
echo "  Service:   systemctl status rem      Logs: journalctl -u rem -f"
echo "  Settings:  $ENV_FILE  (then: sudo systemctl restart rem)"
echo "  Data:      $DATA_DIR   Backups: $DATA_DIR/backups"
for ip in $ips; do
    case "$ip" in *:*) continue ;; esac
    echo "  Browse:    http://$ip:$PORT/"
done
[ "$WITH_MDNS" -eq 1 ] && echo "  Browse:    http://$host.local:$PORT/"
if [ "$FIRST_INSTALL" -eq 1 ]; then
    echo
    echo "Next: create the first admin account:"
    echo "  sudo rem create-user --callsign YOURCALL --role admin"
fi
if [ "$DIREWOLF_NEEDS_CONFIG" -eq 1 ]; then
    echo
    echo "Direwolf: edit /etc/direwolf.conf (MYCALL, ADEVICE), then: sudo systemctl start direwolf"
fi
[ "$was_running" -eq 1 ] && echo && echo "Upgrade complete."
exit 0
