#!/bin/bash
# Daily BETTV sync: scrape on this host, then upload only bettv.json to the web server.
# Override BETTV_PYTHON / BETTV_DATA_DIR / BETTV_LOG in the environment or repository .env
# loaded by the Python process. This wrapper only needs BETTV_PYTHON/BETTV_LOG for logging.
set -u
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT" || exit 1

PY="${BETTV_PYTHON:-$ROOT/python-venv/bin/python}"
if [ ! -x "$PY" ]; then
    PY="python3"
fi

DATA_DIR="${BETTV_DATA_DIR:-$ROOT/bettv-data}"
LOG="${BETTV_LOG:-$DATA_DIR/run.log}"
mkdir -p "$DATA_DIR"

{
    echo "=== Begin $(date '+%Y-%m-%dT%H:%M:%S%z') ==="
    "$PY" -m bettv run "$@"
    rc=$?
    echo "=== End $(date '+%Y-%m-%dT%H:%M:%S%z') status=$rc ==="
    exit "$rc"
} >> "$LOG" 2>&1
