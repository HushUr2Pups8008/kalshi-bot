# Shutdown status — December 2026

The Kalshi bot is retired. It ran for about a year (paper from spring 2026, a small live
politics desk from late summer) and never showed a durable, repeatable edge. This file is
the final status: what happened, what was tried, the one lead still worth a look, and how
to bring the bot back if that ever makes sense.

## State at shutdown (checked 2026-12-08 UTC)

| Item | State |
|---|---|
| Kalshi cash | $55.38, left in the account for the owner to withdraw |
| Open positions | 0 |
| Resting orders | 0 |
| Last real fill | 2026-11-11, KXTRUMPACT-26NOV08-T6 YES buy |
| Live net result | about -$14 after Grok (xAI) API costs |
| Last version on `main` | see `VERSION` (0.37.x line) |

### Machine state (Mac Studio)

On 2026-12-08 every job below was disabled (`launchctl disable gui/501/<label>`) and
unloaded (`launchctl bootout`). Nothing was deleted: the plists stay in
`~/Library/LaunchAgents/`, so a restart is two commands per job (see below). After the
shutdown, `launchctl list` showed no Kalshi jobs and no bot processes were running.

| Label | What it did | Schedule |
|---|---|---|
| `com.jake.kalshi-bot-politics` | `scripts/start_politics_paper.sh` → `main.py`. **Live desk**: the script exports `LIVE_TRADING_ENABLED=true` and `EVENT_NEWS_LIVE_ALLOW=true`, overriding `.env` | KeepAlive |
| `com.jake.kalshi-grok-paper` | `scripts/start_grok_paper.sh` → Grok paper sidecar | KeepAlive |
| `com.jake.kalshi-lip-paper` | `scripts/start_lip_paper.sh` → paper Liquidity Incentive quoter (KXTRUMPACT, KXEOWEEK) | KeepAlive |
| `com.kalshi.governance.fast` | `python -m governance --cadence fast --llm qwen` | every 2 h |
| `com.kalshi.governance.deep` | `python -m governance --cadence deep --llm qwen` | daily 09:00 |
| `com.kalshi.db-backup` | `scripts/db_snapshot_backup.sh` | daily 06:00 |
| `com.jake.kalshi-bothealth` | `scripts/bothealth_launchd.sh --daily-review` | daily 05:00 |
| `com.jake.kalshi-live-fill-log` | `scripts/copy_live_fill_log.py` | daily 06:05 |
| `com.jake.kalshi-match-feedback-aggregator` | `python -m scripts.match_feedback_aggregator` | 4× daily |
| `com.jake.kalshi-bot` | old single-bot `main.py` under caffeinate | was not loaded; now also disabled |

Nothing bot-related lived in `/Library/LaunchAgents`, `/Library/LaunchDaemons`, cron, tmux,
or screen. Ollama (`qwen2.5:7b`, `qwen3:14b`) was used only by the bot's governance and
signal paths. It was quit at shutdown; its models were kept (about 14 GB in `~/.ollama`).
Ollama's own "open at login" item is managed by the Ollama app and must be switched off in
System Settings → General → Login Items, or Ollama starts again at the next login.

### Grok / xAI

The bot read `XAI_API_KEY` from `.env` (line 8, written `XAI_API_KEY =` with a space).
At shutdown the value was blanked in the local `.env` (which is gitignored), so a restarted
job would have no key. Removing it from the machine does **not** stop billing: the key
must be revoked, and auto top-up or billing turned off, in the xAI console by the account
owner.

## Why it was shut down

After about a year there was no strategy with positive expected value after fees that
held up out of sample:

- **News → LLM taker signals** (the original design) lost after Kalshi taker fees. Replay
  cycles 12–16 found no positive-EV slice; early paper P&L was -$7.50 on the only trades
  that resolved, all wrong-direction.
- **Grok as a live veto / edge source** cost more in API spend than it saved.
- **Mispricing scan** across open Kalshi markets found nothing actionable.
- **Liquidity Incentive (LIP) quoting**: reward replay was negative once realistic fills
  and the maker fee were modeled.
- Volume was the other wall: once the readiness gate stopped binding in May 2026, too few
  news items matched a tradeable market to build a sample.

## What was tried (short list)

- Keyword + LLM news matching against ~9k Kalshi series, with readiness gates G1–G4 and a
  regime classifier (`analysis/`, `tasks/trade_readiness_gate.py`).
- Local governance LLM (qwen via Ollama) that disabled bad news sources (`governance/`).
- Kelly sizing with dynamic caps, same-signal guards, atomic bankroll resolution.
- Edge replay / counterfactual scorer (`scripts/edge_replay/`) and the IC §16 replay gate.
- Event-news desk on politics series with Grok veto, fee-net paper accounting, and a
  maker-versus-taker paper log.
- Count models for KXTRUMPACT / KXEOWEEK from White House feeds, plus Truth Social counts.
- Paper LIP quoter and a tiny double-opt-in live LIP quoter.
- Polymarket US paper engine.

Full history: `docs/profit_path_debt_log.md` and `CHANGELOG.md`.

## Best remaining lead

**KXTRUMPACT count model.** Pricing "how many executive actions this week" markets from a
running count of published actions is the only idea that was never cleanly disproven. It
stalled on data, not on results: the Truth Social Factbase feed it leaned on has returned
404 since 2026-11-17, and the sample of resolved weeks was too small to judge. If it is
ever revisited, start with a reliable count source and a paper-only backtest over many
resolved weeks before any live order.

## How to restart

1. Recreate the venv if needed (`brew install python@3.14`, then reinstall requirements).
2. Start Ollama if governance is wanted (`open -a Ollama`).
3. If Grok is wanted, create a new xAI key and put it on the `XAI_API_KEY=` line in `.env`.
4. Re-enable and load a job (example for the paper LIP quoter):

   ```bash
   launchctl enable gui/501/com.jake.kalshi-lip-paper
   launchctl bootstrap gui/501 ~/Library/LaunchAgents/com.jake.kalshi-lip-paper.plist
   ```

5. **Before loading `com.jake.kalshi-bot-politics`**, read `scripts/start_politics_paper.sh`:
   it turns live trading on regardless of `.env`. Set `LIVE_TRADING_ENABLED=false` there
   unless real orders are intended.
