#!/usr/bin/env bash
# stream_status.sh — imprime el último estado del runner de stream.
set -uo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROYECTO="$(cd "${SCRIPT_DIR}/.." && pwd)"
export PYTHONPATH="${PROYECTO}${PYTHONPATH:+:${PYTHONPATH}}"
exec "${PROYECTO}/motor/venv/bin/python" -m motor.stream_runner --status \
  --status-file "${PROYECTO}/motor/logs/stream_status.json"
