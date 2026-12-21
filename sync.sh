#!/bin/sh
# Exit 0 when another sync already holds the lock so a later slot does not download again.
flock -n -E 75 /tmp/download.lock python /app/run_sync.py
status=$?
if [ "$status" -eq 75 ]; then
  echo "Sync already running; leaving the existing run in place"
  exit 0
fi
exit "$status"
