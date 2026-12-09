#!/usr/bin/env bash
# Deploys main when it has new commits. Started every 15 minutes by sunsync-autoupdate.timer as root.
# It does nothing unless the switch file exists: remove /etc/sunsync/autoupdate to freeze the server.
set -euo pipefail

ROOT=${SUNSYNC_ROOT:-/opt/sunsync}
STATE=${SUNSYNC_STATE_DIR:-/var/lib/sunsync}
SWITCH=${SUNSYNC_AUTOUPDATE_SWITCH:-/etc/sunsync/autoupdate}
UPDATE=${SUNSYNC_UPDATE_SCRIPT:-$ROOT/deploy/update.sh}

[ -f "$SWITCH" ] || exit 0

cd "$ROOT"
git fetch --quiet origin main
TARGET=$(git rev-parse origin/main)

# Skip a commit that is already deployed, and a commit whose deployment failed.
[ "$TARGET" = "$(cat "$STATE/deployed-commit" 2>/dev/null || true)" ] && exit 0
[ "$TARGET" = "$(cat "$STATE/failed-commit" 2>/dev/null || true)" ] && exit 0

echo "Deploying $TARGET"
# A backup is taken only when a deployment really starts, and not again within
# SUNSYNC_BACKUP_MIN_AGE_MINUTES of the newest copy (retries must not pile up copies).
BACKUPS=${SUNSYNC_BACKUP_DIR:-$STATE/backups}
MIN_AGE=${SUNSYNC_BACKUP_MIN_AGE_MINUTES:-360}
if [ -z "$(find "$BACKUPS" -maxdepth 1 -name 'sunsync-*.db' -mmin "-$MIN_AGE" 2>/dev/null)" ]; then
  systemctl start sunsync-backup.service
else
  echo "A backup newer than $MIN_AGE minutes exists; not taking another one"
fi
if "$UPDATE"; then
  rm -f "$STATE/failed-commit"
else
  echo "$TARGET" > "$STATE/failed-commit"
  echo "Deployment of $TARGET failed; it is not tried again until main changes" >&2
  exit 1
fi
