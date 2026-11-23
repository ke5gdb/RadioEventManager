#!/bin/sh
# Installed as /usr/local/bin/rem by deploy/pi/install.sh.
# Runs the `rem` CLI as the rem user with the service's settings (/etc/rem/rem.env), e.g.
#   sudo rem create-user --callsign W1XYZ --role admin
#   sudo rem init-db
#   sudo rem simulate --event 2        (stop rem.service first: it uses the same port)
set -eu

REM_USER=rem
REM_HOME=/var/lib/rem
REM_ENV=/etc/rem/rem.env
REM_BIN=/opt/rem/.venv/bin/rem

if [ "$(id -un)" != "$REM_USER" ]; then
    if [ "$(id -u)" -eq 0 ]; then
        exec runuser -u "$REM_USER" -- "$0" "$@"
    fi
    exec sudo -u "$REM_USER" -- "$0" "$@"
fi

if [ -r "$REM_ENV" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$REM_ENV"
    set +a
else
    echo "warning: cannot read $REM_ENV; using built-in defaults" >&2
fi

cd "$REM_HOME"
exec "$REM_BIN" "$@"
