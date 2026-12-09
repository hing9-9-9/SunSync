#!/usr/bin/env bash
# Copies the live database consistently (it runs in WAL mode, so a plain file copy can be broken).
# Keeps the newest SUNSYNC_BACKUP_KEEP copies (default 5). Run by sunsync-backup.timer as root.
# Old copies are removed BEFORE the new one is written, and nothing is written when the disk
# would not hold the copy, so the backup can never be what fills the disk.
set -euo pipefail
umask 077

DB=${SUNSYNC_DB_FILE:-/var/lib/sunsync/sunsync.db}
DEST=${SUNSYNC_BACKUP_DIR:-/var/lib/sunsync/backups}
PYTHON=${SUNSYNC_PYTHON:-/opt/sunsync/.venv/bin/python}
KEEP=${SUNSYNC_BACKUP_KEEP:-5}

case "$KEEP" in
  ''|*[!0-9]*|0) echo "SUNSYNC_BACKUP_KEEP must be a whole number of at least 1, got '$KEEP'" >&2; exit 2 ;;
esac

mkdir -p "$DEST"

# Leftovers of an interrupted run: temporary files, SQLite journals, empty copies.
rm -f -- "$DEST"/*.tmp "$DEST"/*.db-journal
find "$DEST" -maxdepth 1 -name 'sunsync-*.db' -size 0 -delete

# Make room first: keep KEEP-1 copies so that KEEP exist once the new one is written.
{ ls -1t "$DEST"/sunsync-*.db 2>/dev/null || true; } | tail -n +"$KEEP" | xargs -r rm --

# Refuse to start when the free space is below 1.5 times the database size (the WAL file counts).
need=$(( ( $(stat -c %s "$DB") + $(stat -c %s "$DB-wal" 2>/dev/null || echo 0) ) * 3 / 2 ))
free=$(df --output=avail -B1 "$DEST" | tail -n 1 | tr -d ' ')
if [ "$free" -lt "$need" ]; then
  echo "Backup skipped: $free bytes free, $need bytes needed. Free disk space first." >&2
  exit 1
fi

STAMP=$(date -u +%Y%m%dT%H%M%SZ)
TMP="$DEST/sunsync-$STAMP.db.tmp"
TARGET="$DEST/sunsync-$STAMP.db"
trap 'rm -f -- "$TMP" "$TMP-journal"' EXIT

"$PYTHON" - "$DB" "$TMP" <<'PY'
import sqlite3
import sys

source = sqlite3.connect(sys.argv[1])
target = sqlite3.connect(sys.argv[2])
with target:
    source.backup(target)
target.close()
source.close()
PY
mv -- "$TMP" "$TARGET"
echo "Backed up to $TARGET"
