#!/bin/bash
set -euo pipefail
echo "before the loop"
# Run after the last file is closed. Waits until rclone shows nothing queued
# and nothing uploading on every answer for 10 seconds in a row.
# Needs bash with EPOCHREALTIME, curl, jq, and rclone started with --rc.
url=http://localhost:5572/vfs/stats
limit=600            # give up after this many seconds
hold_us=10000000   # how long both counters must read zero
gap_us=500000      # a longer gap between answers starts again
start=
last=
end=$(( SECONDS + limit ))
while :; do
  if (( SECONDS >= end )); then echo "rclone did not finish in time" >&2; exit 1; fi
  zero=$(curl -s --max-time 0.5 -X POST "$url" |
    jq '.diskCache | .uploadsQueued == 0 and .uploadsInProgress == 0') || zero=
  now=${EPOCHREALTIME/[.,]/}
  if [[ $zero != true ]]; then
    start=                  # busy, failed, slow or a counter missing
  elif [[ -z $start ]] || (( now - last > gap_us )); then
    start=$now
  elif (( now - start >= hold_us )); then
    break
  fi
  last=$now
  sleep 0.1
done
echo "after the loop: it finished"
