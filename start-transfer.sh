#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

PYTHON="$SCRIPT_DIR/.venv/bin/python"
if [[ ! -x "$PYTHON" ]]; then
  echo "Python environment .venv is missing. See README.md." >&2
  exit 1
fi

DATA_DIR="$SCRIPT_DIR/data"
mkdir -p "$DATA_DIR"

TIMESTAMP="$("$PYTHON" -c "from datetime import datetime; print(datetime.now().strftime('%Y%m%d-%H%M%S-%f')[:-3])")"
LOG="$DATA_DIR/transfer-${TIMESTAMP}.log"

RUNNER=("$PYTHON" -u -m music_transfer transfer-songs)
if [[ $# -gt 0 ]]; then
  RUNNER+=("$@")
fi
if command -v caffeinate >/dev/null 2>&1; then
  RUNNER=(caffeinate -i "${RUNNER[@]}")
fi

echo "Run log: $LOG" | tee -a "$LOG"
set +e
"${RUNNER[@]}" 2>&1 | tee -a "$LOG"
RESULT=${PIPESTATUS[0]}
set -e
echo "Exit code: $RESULT" | tee -a "$LOG"
exit "$RESULT"
