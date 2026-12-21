#!/bin/sh
set -eu

python -c 'from run_sync import assert_credentials; assert_credentials()'

echo "Starting initial sync"
if ! /app/sync.sh; then
  echo "Initial sync failed; cron will retry" >&2
fi

exec supercronic /app/crontab
