#!/bin/sh
# Check Python, the Pi CLI, model endpoints, and the PiToresk port.
cd "$(dirname "$0")" || exit 1
PYTHON="$(command -v python3 || command -v python)"
if [ -z "$PYTHON" ]; then
  echo "Python 3.9 or newer is required, but python3 was not found." >&2
  exit 1
fi
exec "$PYTHON" ./pibot_check.py "$@"
