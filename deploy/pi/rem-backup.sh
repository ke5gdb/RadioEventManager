#!/bin/sh
# Online SQLite backup of the RadioEventManager database.
# Installed as /usr/local/sbin/rem-backup and run from /etc/cron.d/rem-backup as the rem user.
#
# Uses `sqlite3 .backup` (the SQLite online backup API), which is safe while rem.service is
# running in WAL mode. Writes gzip'd, timestamped copies and prunes old ones.
#
# Environment overrides:
#   DB_PATH     database file (default: from REM_DATABASE_URL in /etc/rem/rem.env,
#               else /var/lib/rem/rem.db)
#   BACKUP_DIR  where copies go (default /var/lib/rem/backups)
#   KEEP_DAYS   delete copies older than this many days (default 3)
set -eu

REM_ENV=/etc/rem/rem.env
BACKUP_DIR=${BACKUP_DIR:-/var/lib/rem/backups}
KEEP_DAYS=${KEEP_DAYS:-3}

if [ -z "${DB_PATH:-}" ] && [ -r "$REM_ENV" ]; then
    # REM_DATABASE_URL=sqlite:////var/lib/rem/rem.db -> /var/lib/rem/rem.db
    DB_PATH=$(sed -n "s|^REM_DATABASE_URL=['\"]\{0,1\}sqlite:///\([^'\"]*\)['\"]\{0,1\}[[:space:]]*$|\1|p" "$REM_ENV" | tail -n 1)
fi
DB_PATH=${DB_PATH:-/var/lib/rem/rem.db}

if [ ! -f "$DB_PATH" ]; then
    echo "rem-backup: no database at $DB_PATH, nothing to do" >&2
    exit 0
fi

umask 027
mkdir -p "$BACKUP_DIR"
ts=$(date -u +%Y%m%dT%H%M%SZ)
tmp="$BACKUP_DIR/.rem-$ts.db"
out="$BACKUP_DIR/rem-$ts.db.gz"
trap 'rm -f "$tmp" "$out.part"' EXIT

sqlite3 -bail -cmd ".timeout 10000" "$DB_PATH" ".backup '$tmp'"
check=$(sqlite3 "$tmp" "PRAGMA quick_check;")
if [ "$check" != "ok" ]; then
    echo "rem-backup: quick_check failed on $tmp: $check" >&2
    exit 1
fi
gzip -c "$tmp" >"$out.part"
mv "$out.part" "$out"

find "$BACKUP_DIR" -maxdepth 1 -name 'rem-*.db.gz' -mmin +"$((KEEP_DAYS * 1440))" -delete
