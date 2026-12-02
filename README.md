# NSE F&O Intelligent Signal Alert Bot

Alert-only Python 3.11 service. It does not contain an order placement, modification, or cancellation client.

## Strategies

The two established modules remain active:

* **ORB + GAP**: uses the actual 09:15 regular-session open and a completed 5/10/15-minute opening range. The default range is 15 minutes (09:15–09:30 IST); entries are completed 5-minute closes through the range boundary, cutoff 11:30 IST. A directional gap is classified at 1%, 2%, and 3%. VWAP/RVOL contribute optional context to alert quality.
* **Momentum Explosion**: completed 5-minute candles with EMA 9/21 alignment and a close beyond the prior 10-candle high/low; ADX must be at least 18 and RVOL at least 1.5. A 0–100 score (default minimum 75) incorporates EMA position, ADX, RSI, MACD histogram, VWAP alignment, RVOL strength, ATR expansion and candle quality. Completed 15-minute EMA/ADX context is advisory metadata.

A separate seven-module suite is implemented and remains opt-in by default (ENABLE_SIGNAL_SUITE=false) until out-of-sample validation is completed:

* **BIG_MOMENTUM** — EMA 9/21, VWAP, ADX, RSI, MACD and relative volume.
* **VOLUME_BREAKOUT** — prior 20-bar support/resistance breakout with trend, VWAP, ADX and relative-volume confirmation.
* **BREAKOUT_RETEST** — breakout boundary retest and directional continuation.
* **TREND_CONTINUATION** — EMA/VWAP trend and directional candle continuation.
* **PULLBACK_RECOVERY** — recovery/rejection around the fast EMA within the prevailing trend.
* **VWAP_RECLAIM** — VWAP reclaim/breakdown with EMA and ADX alignment.
* **MTF_TREND_ALIGNMENT** — 5-minute setup aligned with completed 15-minute EMA/ADX trend.

All seven use completed 5-minute candles and require recent, completed, directionally aligned 1-minute confirmation. They have independent cooldowns and module identifiers. Do not enable them in production until historical out-of-sample and paper-session validation has been reviewed.

The coordinator preserves same-direction confluence and marks opposite-direction same-day signals as conflicts; it does not silently suppress them.

## Safety and execution model

The bot monitors underlying instruments. The **Call/Put** label is the directional bias on the underlying. When enabled and the Upstox APIs return valid data, the alert may include a nearest-ATM CE/PE contract quote selected from the option chain using spread, volume and open-interest filters. This is quote context only—not an order or a promise of execution. Entry, SL, TP1 and TP2 remain underlying price levels, never option-premium targets. If option lookup fails, the underlying signal can still be reported with options context marked unavailable. A signal is rejected when a valid structural stop cannot be calculated. Targets default to 1R and 2R. Telegram delivery uses a persistent, fenced outbox with audited attempts. No broker order endpoint is called anywhere in the project. The service is signal-only: it never places, modifies, or cancels orders.

## Installation

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Set `UPSTOX_ACCESS_TOKEN` (Upstox Analytics Token), Telegram credentials and `DATABASE_URL` (Neon PostgreSQL with SSL). For local isolated tests SQLite can be used, but Render deployment requires Neon.

## Upstox market data and reconnect recovery

The project uses the documented V3 authorize endpoint and a strict V3 Protobuf wire decoder. The decoder follows the published MarketDataFeedV3.proto field numbers for LTPC, full-feed and market_info packets, including segment, CAS and pre-open status maps. Strategy callbacks are allowed only when the instrument's segment is explicitly NORMAL_OPEN; pre-open, closing, CAS, closed and unknown states are blocked. Readiness also fails when a subscribed instrument's segment has no known market-status entry. The WebSocket manager reconnects with exponential backoff, restores subscriptions in batches, and tracks per-instrument live freshness. V3 subscription capacity is subject to the Upstox account's published limits.

Before each WebSocket connection is authorized and subscriptions are restored, the runtime performs bounded historical repair for completed 5-minute candles and, when the seven-module suite is enabled or 1-minute history is already retained, 1-minute candles. It validates timestamps, alignment, session boundaries, OHLCV and duplicates; merges by candle timestamp; and blocks a symbol from signal processing if repair fails. Repaired historical bars rebuild indicator history but are not replayed into strategies, so reconnect repair does not create retroactive alerts. This behavior is covered by automated regression tests, but still requires verification against the user's authorized live Upstox account.

Historical candle APIs are V3 (minutes/1, etc.). Upstox V3 minute history has request-window limits; backfill callers must chunk requests rather than ask for an unlimited range.

## F&O eligible symbols and instrument mapping

`config/fno_eligible_symbols.txt` currently contains 218 individual-security symbols. Its checked-in header records the NSE `fo_mktlots.csv` / `qtyfreeze.csv` base snapshot dated 2026-11-23, reconciled with NSE circulars NSE/FAOP/77353 (add ACUTAAS/APARINDS) and NSE/FAOP/76497 (remove IEX/IREDA), effective 2026-11-25. This is a reviewed input list, not independent proof that every symbol remains eligible for a later trading date. Before a release, cross-check it against the official NSE daily F&O contract file for the intended trading date. Do not infer eligibility from the Upstox instrument master alone.

At application startup, the bot downloads the Upstox NSE BOD instrument master using `UPSTOX_ACCESS_TOKEN` and maps the reviewed 218 symbols to their NSE_EQ instrument keys, plus NIFTY and BANKNIFTY index keys. Startup fails closed if the token is missing, any reviewed symbol cannot be resolved, or the resulting universe fails strict validation. The validated snapshot is written to `UNIVERSE_PATH` (default `config/nse_fno_universe.json`). The Upstox BOD file is an instrument catalogue, not the source of F&O eligibility; the reviewed symbol file remains the eligibility filter.

You can run the same bootstrap explicitly to inspect the generated mapping before committing a reviewed snapshot:

```bash
python scripts/bootstrap_universe.py
```

The runtime validator requires exactly 218 unique NSE_EQ stocks plus the two required NSE_INDEX records, with unique instrument keys and consistent snapshot metadata. The checked-in `config/nse_fno_universe.json` is currently an index-only bootstrap placeholder; it is not a valid production universe and must not be used as evidence of successful stock mapping. The runtime must regenerate and validate the complete mapping before starting.

## Database and deployment

Database schema is managed by ordered, checksummed PostgreSQL migrations in `app/database/migrations/`. Before starting a new deployment or applying a schema update, run `python -m scripts.migrate` with the intended Neon `DATABASE_URL` (SSL required). App startup only verifies the migration ledger and refuses to initialize the trading runtime if migrations are missing or have changed. It does not run DDL automatically.

Render settings:

* Build: `pip install -r requirements.txt`
* Start: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
* Render liveness health check: `/live`
* Runtime health details: `/health` and `/status`
* Readiness: `/ready`

Set all variables from `.env.example` in Render. `/ready` returns HTTP 503 until the database, runtime, full validated universe, and feed are ready. `/health` reports database, runtime, feed and stale-instrument details. `/ping` is keepalive only and never sends a Telegram message.

## Backtesting

Legacy 5-minute modules:
- python scripts/run_backtest.py --input path/to/5m.csv --symbol RELIANCE --module MOMENTUM_EXPLOSION --out reports/
- python scripts/run_backtest.py --input path/to/5m.csv --symbol RELIANCE --module ORB_GAP --out reports/

Seven-module suite (requires both timeframes):
- python scripts/run_backtest.py --input path/to/5m.csv --input-1m path/to/1m.csv --symbol RELIANCE --module SIGNAL_SUITE --out reports/

CSV files must contain timestamp,open,high,low,close,volume. Naive timestamps are interpreted in Asia/Kolkata by default; timezone-aware timestamps are converted to UTC. The loader rejects duplicate timestamps, non-finite values, negative volume and invalid OHLC bounds. Reports include trade-level results, overall metrics, per-module metrics, symbol summaries and monthly summaries. The simulator does not carry intraday positions across NSE sessions and uses conservative same-bar stop/target handling. Signal Suite replay treats its seven modules as one combined underlying portfolio and permits at most one open position per symbol; completed 1-minute candle boundaries are precomputed for efficient, leakage-safe confirmation.

The historical V3 API limits 1-minute interval retrieval to bounded windows; collect and archive data in chunks. The included backtester simulates the underlying price, not historical option premiums. Never use the same data for parameter selection and final out-of-sample reporting.

## Known limitations / production gate

* The 218-symbol eligibility file is based on user-provided NSE files dated 2026-11-23 and must be checked against the official current NSE eligible-underlying list for the intended trading date.
* The checked-in instrument mapping is only an index placeholder. A valid Upstox Analytics Token and a successful BOD mapping run are required to generate the complete 218-stock + 2-index universe. This has not been live-verified in this repository session.
* The V3 Protobuf decoder now includes market-info/CAS/pre-open decoding and synthetic regression coverage, not a sanitized packet capture from the user's authorized live Upstox account. Validate LTPC, full-feed, market-state transitions, exchange timestamps, subscriptions and repair against that account before enabling production alerts.
* Option-chain resolution is a live quote-context feature only. It has synthetic response tests but has not been validated against the user's authorized Upstox account or current option-chain entitlements. Historical option premiums are not included in the backtest.
* CI uses ephemeral PostgreSQL 16. An isolated Neon staging database migration/restore rehearsal has not been performed.
* No Render staging deployment, paper-market soak, or Telegram live-delivery validation has been performed. PR #43 was a documentation-only merge on 2026-11-29 and automatically triggered Render deployment `dep-dc68mce0tbcc73f0q0a0`; it did not change application code. No Render health-check setting, plan, secret, environment variable, or manual restart was changed.
* Telegram API at-least-once delivery cannot mathematically guarantee exactly-once semantics across a process crash after Telegram accepts a message but before the DB records success. The outbox prevents duplicate concurrent leases and retries bounded failures.
* The included backtester supports ORB_GAP, MOMENTUM_EXPLOSION and the opt-in SIGNAL_SUITE, chronological completed 5-minute bars, 1-minute confirmation for the suite, slippage, brokerage/other flat costs, conservative stop/target ambiguity, TP1/breakeven, trailing logic and same-session exits. Taxes/exchange charges are supplied as a configurable flat cost input rather than calculated from the latest statutory schedule; add the applicable contract-note charges for reliable net P&L.
* No strategy can guarantee win rate or profitability. Paper trade and validate out-of-sample before relying on alerts.

See [Post-merge release gates](docs/architecture/POST_MERGE_RELEASE_GATES_2026-11-26.md) for current status and the staging-only acceptance checklist.

## Tests and verified build

```bash
pytest -q
python -m compileall -q app scripts tests
```

PR #25 merged the automatic reconnect candle-gap repair. Its PR CI passed 128 tests, Python compile checks and PostgreSQL 16 service initialization. The post-merge main-branch CI run #48 for commit `35abfeab75c42b40bb58588655292572bacbac12` also completed successfully: all test and compile steps passed.

Tests are deterministic and do not call live APIs. Neon connectivity, Upstox authorization/feed, Render deployment, and Telegram delivery have not been live-tested because no credentials or staging account access were supplied. Do not infer production readiness from CI alone.


## Non-live remediation and operations

See [Non-live remediation and operations checklist](docs/ops/NON_LIVE_REMEDIATION_2026-11-30.md) for the current Render/Neon safety boundaries, non-live operational steps, and explicitly deferred live-market gates. This checklist does not authorize a merge, deployment, paid Render plan change, production database mutation, or live trading.
