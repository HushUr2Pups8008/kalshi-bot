#!/bin/bash
# Paper-only Grok sidecar. Does not start the trading process.
# Does not use the politics lock, the politics database, or the freeze label.
# LIVE_TRADING_ENABLED is forced false. Order POST and DELETE raise in this
# process. Do not export these flags from scripts/start_politics_paper.sh.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT"
if [[ -x "$ROOT/.venv/bin/python" ]]; then
  "$ROOT/.venv/bin/python" "$ROOT/scripts/rotate_launchd_logs.py" \
    "$ROOT/logs/app/grok_paper.launchd.stdout.log" \
    "$ROOT/logs/app/grok_paper.launchd.stderr.log" || true
fi

export LIVE_TRADING_ENABLED=false
# Public paper scan only. The blend runtime and live trading stay off.
export POLYMARKET_US_ENABLED=false
export POLYMARKET_US_LIVE_TRADING_ENABLED=false
export KALSHI_GROK_PAPER_SIDECAR=true
export PAPER_COHORT_ID=kalshi-event-news-20260820
export BOT_RUNTIME_LOCK_NAME=bot_runtime.kalshi-grok-paper.lock
export EVENT_NEWS_GROK_EDGE_SCAN=true
export EVENT_NEWS_GROK_EXIT_WATCH=true
export EVENT_NEWS_GROK_GROUNDING=true
export EVENT_NEWS_GROK_KALSHI_SERIES=false
export GROK_DAILY_USD_CAP=3
# Paid paper calls are paused. The sidecar pins its own cap to $0 while this
# is true; free scans keep running. The live veto is in the politics process
# and does not read this. Set GROK_PAPER_PAUSED=false in the plist to resume.
export GROK_PAPER_PAUSED="${GROK_PAPER_PAUSED:-true}"

PY="$ROOT/.venv/bin/python"
SCRIPT="$ROOT/scripts/grok_paper_sidecar.py"
if [[ "$(uname -s)" == "Darwin" && -x /usr/bin/caffeinate ]]; then
  exec /usr/bin/caffeinate -dimsu "$PY" "$SCRIPT" "$@"
fi
exec "$PY" "$SCRIPT" "$@"
