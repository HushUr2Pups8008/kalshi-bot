#!/bin/bash
# Paper-only liquidity-incentive quoter. Public GET only.
# Does not start the trading process and does not read credentials.
# LIVE_TRADING_ENABLED is forced false.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT"
export LIVE_TRADING_ENABLED=false

if [[ -x "$ROOT/.venv/bin/python" ]]; then
  "$ROOT/.venv/bin/python" "$ROOT/scripts/rotate_launchd_logs.py" \
    "$ROOT/logs/app/lip_paper.launchd.stdout.log" \
    "$ROOT/logs/app/lip_paper.launchd.stderr.log" || true
fi

PY="$ROOT/.venv/bin/python"
SCRIPT="$ROOT/scripts/lip_paper_quoter.py"
if [[ "$(uname -s)" == "Darwin" && -x /usr/bin/caffeinate ]]; then
  exec /usr/bin/caffeinate -dimsu "$PY" "$SCRIPT" "$@"
fi
exec "$PY" "$SCRIPT" "$@"
