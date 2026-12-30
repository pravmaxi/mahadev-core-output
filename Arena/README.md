# Arena Trading

A standalone app with Paper Trading and Live Trading tabs on one server. Both are **paper simulations**; Live Trading does not place real broker orders. The two engines have independent in-memory state, allocations, positions and trades. The Google Sheet output belongs to Live Trading. Saved symbol presets are shared.

## Start on Mac

Copy the **entire Arena folder**, not just the two engines or HTML files. It includes the existing strategy, data, indicator, and Google Sheets modules. In Terminal:

```sh
cd "/path/to/Arena"
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
caffeinate -i python app.py
```

Open http://localhost:8020/ and use the tabs. If port 8020 is already in use, stop the old Paper Live server first, or run `ARENA_PORT=8030 caffeinate -i python app.py` and open port 8030. VS Code isn't required.

On first use, configure and save each tab's settings and allocations. The browser stores the tabs' settings separately. The new `Arena/data` folder starts empty: no old paper positions or allocations are automatically transferred. **Don't run old and new instances for the same trading account/strategy without checking their independent positions.**

## Google Sheet

The Live Trading tab is a simulation, not a broker connection. Install the requirements above; share your sheet with the Google service account as Editor. The old default credentials path is `../Json/automation-project-429417-c51140fdff86.json`, relative to the Arena folder. If your credentials are elsewhere, before starting the server set:

```sh
export ARENA_GOOGLE_CREDENTIALS="/absolute/path/to/service-account.json"
```

Enter the spreadsheet name on Live Trading, save settings, and use **Test write**. The positions tab is cleared and rewritten: use a dedicated tab. Keep credentials private and out of Git.

## Important limits

- The full scan runs in the server while started, but **fast LTP polling runs from the open browser page**. Switching tabs or closing the browser page stops that page's fast polling; the slower full scan continues. To use fast polling for both, keep each page open in its own browser tab. Browser background throttling may still delay it. This is existing behavior, not a 24/7 guarantee.
- Stop each engine from its own tab. Restarting the server does not automatically restart scanning. This app is not ready for unattended real trading.
- This server has no login. Do not expose it publicly. It uses Flask's development server; use only on a trusted network.
- Google Sheets output is best effort, not a broker-grade order ledger. Check the queue/status and sheet yourself. Don't use it for unattended real orders.

## Scanner, Backtest and Continuation

The Scanner and Backtest tabs are adapted from the Mahadev web pages. They run on the same Arena port under `/research/`. The copied backtest strategy and indicator calculations remain separate from Paper/Live; no broker or order-execution APIs are exposed by these pages. Google Sheet reads and optional result writes use Arena's Google credentials (`ARENA_GOOGLE_CREDENTIALS`). The scanner's trigger state is stored separately in `Arena/data/research/`; old Mahadev scanner state, watchlists, browser presets and prior results are not automatically migrated. Its watchlist, if used, is `Arena/data/research/watchlist.json`.

Continuation **Simple + WaveTrend only** has a separate persistent simulation ledger at `Arena/data/research/continuation_ledger.json`. After a successful full scan, eligible timestamped LTP crossings can enter, exit or flip its simulated position without waiting for another scan. The ledger preserves the initial backtest open position, suppresses duplicate signals/quotes, survives server restarts, and flags recalculated-backtest disagreements instead of silently rewriting LTP trades. Stop invalidates in-flight scan/poll commits. Stale, unknown-time, unavailable, duplicate and out-of-order quotes do not create trades. No real orders are placed and Paper Trading files/logic are not used.

Keep the Continuation browser tab open for its browser-driven polling. A server restart restores the ledger on demand but does not automatically resume polling; run a full scan to activate it. Closed candles are determined by their actual interval end time, not by whether Yahoo has already returned the next row: a completed 18:00 1m candle is therefore eligible at 18:01 even if 18:01 is absent, while it remains excluded before 18:01. This rule is shared by Forex, NSE and US symbols. See `CONTINUATION_LOGIC.md` for exact fill, volume-filter, reconciliation, Stop and logic-health rules.

The optional Continuation **JSON Paper Positions / Paper Orders** preview is a third, independent simulation: it consumes only the selected symbol's simulated Trades messages from `order_preview_messages.json`. At startup choose **Only new signals** (retain and ignore the existing queue) or **Process existing signals** (consume eligible existing messages oldest-first). Other symbols remain pending. Entry and matching full-position exit fills use the positive LTP supplied for their processing tick, never a historical `simulated_price`; missing, stale, unconfirmed or invalid LTP does not consume messages. Filled and rejected outcomes move to `processed_order_list.json`, with IDs retained to prevent duplicate fills and recover interrupted file writes. Paper positions, open/unrealized and closed/realized P&amp;L, orders, closed positions and message audits are shown separately from both the persistent ledger and the Paper Trading tab. These are hypothetical records, not broker orders or confirmations.

## Tests

From this folder, with the virtual environment active:

```sh
python -m unittest discover -v
```

The Continuation workflow tests use temporary ledgers and mocked market data, including entries, exits/flips, already-triggered limits, duplicate polls, Stop races, restart, stale/unavailable prices, exact 1m candle-boundary handling with/without the next Yahoo row, and full-scan reconciliation.

Yahoo requests are serialized across Scanner/Backtest and Paper/Live to avoid yfinance collisions, so concurrent research runs can delay prices or scans. Paper's Stop does not stop independent Scanner/Backtest jobs; stop those separately. As in Mahadev, a Scanner Stop may wait for its current Yahoo download to return. Navigating away from a Paper/Live tab also stops that page's browser-driven fast LTP polling; keep it open in a separate browser tab if needed.



lsof -ti :8020 | xargs kill -9

4b>5>6>7>8