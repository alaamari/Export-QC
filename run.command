#!/bin/bash
set -e
cd "$(dirname "$0")"
python3 app.py &
server_pid=$!
cleanup() { kill "$server_pid" 2>/dev/null || true; }
trap cleanup EXIT INT TERM
for attempt in {1..40}; do
  if curl --silent --fail http://127.0.0.1:8765/ >/dev/null; then
    open -a "Google Chrome" http://127.0.0.1:8765/ || open -a "Safari" http://127.0.0.1:8765/ || true
    break
  fi
  sleep 0.25
done
wait "$server_pid"
