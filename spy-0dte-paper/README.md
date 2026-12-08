# SPY 0DTE paper

Simulated paper research for SPY zero-day debit verticals. Every order is an internal virtual combo. There is no live order route, no brokerage key for trading, and no live-trading toggle.

This is not a profitability claim. Demo and replay fills are labeled simulated. A synthetic bid/ask built from two option legs is not a verified combo quote.

## Brody default (`config_version` `brody-1`)

These values are the engine default. They replace the earlier experimental width list, 30-second hold, fixed trade count, and locked stop.

| Setting | Default |
| --- | --- |
| Underlying | SPY |
| Expiration | 0DTE, the current NYSE session date in America/New_York |
| Spread | Call and put debit verticals. One combo at a time. Quantity 1. |
| Width | Dynamic. Any whole-dollar vertical inside ±$5 of spot. Not a fixed 1/2/3/5 list. |
| Entry | Slightly above the bid (`bid_plus_one_tick`). `passive_bid` is the other entry. Midpoint is a paused research edit only. |
| Initial exit | The synthetic ask recorded when the entry was submitted, or higher. The ask on the later fill print is not the target. |
| Minimum expected gross | $5 per spread. A candidate is rejected when expected gross is less than or equal to round-trip fees plus $5. At the $0.65/leg/side fee that hurdle is $7.60. |
| Maximum hold | 60 minutes. The clock then replaces the ask exit with a conservative bid liquidation. That snapshot does not fill. |
| Monitoring | Continuous. Every fresh snapshot is scanned (`scanner_interval_ms` 0). |
| Order evaluation | Every quote is checked on arrival, so the 150 ms ack and later-quote rule still applies. A 1 second timer is the heartbeat when no quote arrived. |
| Stop | Off. A stop distance is an uncalibrated experiment (`stop_experiment_ticks`). It is journaled `STOP_EXPERIMENT` with `calibrated: false`. It is not the initial exit. |
| Overnight | Never. Flatten is 30 minutes before the session close. An expired open 0DTE is `CRITICAL_UNRESOLVED_0DTE`, not a close. |
| Frequency | As opportunities arise. `max_trades` cannot be set. |
| Cash | $1,000 virtual, not compounded. |
| Orders | Paper only. |

Other limits that were not overridden: debit $0.10–$2.00, quoted combo width at least $0.04, max position risk $100, max daily loss $25, three consecutive losses, quote age 1 second, leg skew 500 ms, entry timeout 3 seconds, ack delay 150 ms, cooldown 1 second, first entry 15 minutes after the open, last entry 45 minutes before the close. The fill model is conservative trade-through. Optimistic touch stays off and is excluded from validated results. The calibrated passive model is not calibrated, so it does not fill.

Expected gross is `(recorded ask − entry limit) × 100 × quantity`. Equal to the hurdle is a reject (`TARGET_LEQ_FEES_PLUS_MIN_GROSS`). The engine does not invent a higher exit to pass the filter.

The classic 1.20/1.23 by 0.75/0.77 book (synthetic 0.43/0.48) is an accounting identity, not a default trade. Open at 0.44 and close at 0.49 is +$2.40 after $2.60 of fees. Close at 0.39 is −$7.60. A bid-plus-one entry on that book expects $4.00 gross and is rejected.

## Run locally

Python 3.11+ and Node 18+. This checkout was exercised with Python 3.12.3 and Node 22.

```bash
cd spy-0dte-paper/backend
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests -q
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

In another terminal:

```bash
cd spy-0dte-paper/frontend
npm ci
npm run dev
```

Open http://127.0.0.1:5173 . `scripts/dev.sh` starts both. On Windows, `scripts/windows/dev.ps1` does the same into a local venv, and `scripts/windows/start.ps1` starts the API only. None of these install packages globally.

Copy `.env.example` to `.env` if you want a data token. Leave `ROBINHOOD_MCP_TOKEN` empty to stay on the demo feed. The dashboard banner says `DEMO — SYNTHETIC DATA — SIMULATED PAPER`. The demo clock is anchored and is not exchange time.

## Market data

Robinhood is read-only. The official endpoint is https://agent.robinhood.com/mcp/trading . Onboarding and the trading-agent boundary are described at https://robinhood.com/us/en/support/articles/onboarding-an-external-agent/ and https://robinhood.com/us/en/support/articles/trading-with-your-agent/ .

The process allowlist is `get_equity_quotes`, `get_option_chains`, `get_option_instruments`, and `get_option_quotes`. Schemas come from `tools/list` at runtime. A call is refused if the discovered schema does not name those arguments. `get_equity_price_book` and `get_equity_historicals` may be called and a failure there is not fatal. Place, review, cancel, exercise, and transfer names are rejected before any HTTP call.

The desktop process starts in live mode. With no `ROBINHOOD_MCP_TOKEN`, it uses Robinhood's published localhost OAuth flow: dynamic client registration, PKCE S256, and a 127.0.0.1 callback. The banner stays `DATA INSUFFICIENT — LIVE PAPER DISARMED — AUTH_REQUIRED` (or `AUTH_WAITING` while the sign-in page is open) until that finishes. Tokens are stored in `data/robinhood-oauth.json` with mode 0600 and are not sent to the browser or the logs. On Windows, an optional Credential Manager entry is still checked when the env token is unset (`keyring` is not a required dependency).

When real quotes arrive, the banner is `LIVE DATA — SIMULATED PAPER`. Entries stay disarmed when the session is closed, quotes are stale, or the capability check fails, and the banner names that reason. The synthetic feed runs only after an explicit switch to demo mode (`SPY_PAPER_MODE=demo` or the demo control). It is not the default.

## Session clock

Regular hours 09:30–16:00 America/New_York. Early close days in the static 2025–2027 list flatten on the 13:00 close (last entry 12:15, flatten 12:30). July 3, 2026 is a full closure in that list. The list is not a live exchange feed.

## What was not built

- No Windows installer. `scripts/windows/build.ps1` stops and says so when PyInstaller or Cargo is missing. `src-tauri/` is a Tauri v2 sidecar plan (https://v2.tauri.app/develop/sidecar/) and was not compiled.
- Live Robinhood auth was not configured for this app. Live paper stays disarmed until a token and a passing regular-hours capability check exist.
- The stop distance is not calibrated. Ranking has no probability model.
- Validated round trips require the conservative model and a Robinhood-labeled source. Demo and replay never count as validated.
