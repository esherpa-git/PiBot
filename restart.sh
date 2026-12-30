#!/bin/sh
# Restart the PiToresk server. Called by the Restart PiToresk button (POST /api/pibot/restart).
cd "$(dirname "$0")" || exit 1

PORT="${PIBOT_PORT:-8760}"
HOST="${PIBOT_HOST:-127.0.0.1}"
PYTHON="$(command -v python3 || command -v python)"
if [ -z "$PYTHON" ]; then
  echo "python3 was not found on PATH." >&2
  exit 1
fi

# Find running PiToresk servers with POSIX ps rather than pgrep.
# pgrep excludes its own ancestors by default, and this script is a child of
# server.py when started from the UI button, so pgrep would miss the live server.
pibot_pids() {
  ps -A -o pid= -o args= | awk -v root="$(pwd)" -v port="$PORT" '
    $0 ~ /[s]erver\.py/ && (index($0, root "/server.py") || $0 ~ /[[:space:]]server\.py/ || $0 ~ /\/server\.py/) {
      if ($0 ~ ("--port[ =]" port) || $0 !~ /--port/) print $1
    }
  '
}

# Give the HTTP 202 response time to reach the browser.
sleep 1

pids=$(pibot_pids)
if [ -n "$pids" ]; then
  kill $pids 2>/dev/null || true
  n=0
  while [ "$n" -lt 4 ]; do
    sleep 1
    [ -z "$(pibot_pids)" ] && break
    n=$((n + 1))
  done
  for p in $pids; do
    kill -0 "$p" 2>/dev/null && kill -9 "$p" 2>/dev/null
  done
fi

n=0
while [ "$n" -lt 20 ]; do
  [ -z "$(pibot_pids)" ] && break
  sleep 1
  n=$((n + 1))
done

set -- --host "$HOST" --port "$PORT"
if [ -n "$PIBOT_CONFIG" ]; then
  set -- "$@" --config "$PIBOT_CONFIG"
fi
if [ -n "$PIBOT_DATA_DIR" ]; then
  set -- "$@" --data-dir "$PIBOT_DATA_DIR"
fi

nohup "$PYTHON" "$(pwd)/server.py" "$@" >> pibot-server.log 2>&1 < /dev/null &
exit 0
