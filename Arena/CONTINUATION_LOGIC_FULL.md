# Continuation Simple / WaveTrend logic-health contract

This contract applies to `research_continuation.py`, the Continuation-only monitor in
`research_backtest.py`, the timestamped quote wrapper in `research_data.py`, and the
Continuation routes/browser workflow. Paper Trading and Live Trading are reference
implementations only; this feature does not call their state machines or write their files.

## Scope and durable authority

- LTP-driven entries/exits are enabled only for **Simple strategy with WaveTrend as the
  sole selected signal source**. Other Backtest/Continuation modes retain their existing
  recalculated presentation and return `ltp_supported: false`.
- `Arena/data/research/continuation_ledger.json` is the authoritative simulated ledger.
  It is separate from Paper Trading, order-preview messages, and broker activity. Arena has
  no broker route in this workflow.
- A ledger context identifies symbol, interval, WT parameters/pending rule, buffer/wait,
  candle source and F&O signal semantics. Rolling period and risk-setting edits do not
  intentionally discard an open ledger. Initial capital is used only when a context is
  first created.
- The initial full scan adopts the backtest's exact **pre-EOD** cash, recovery state and
  open position. The backtest EOD close is a valuation, never an actual Continuation exit.
- Commits are atomic (temporary file, flush/fsync, replace). A failed save restores the
  previous in-memory state, keeps the previous file, reports a persistence error, and the
  route stops further LTP processing. Corrupt/unknown storage fails closed.

## Timing diagnostics and visible-tab resume (non-authoritative)

- `quote_response_at_utc` records the actual quote-wrapper response time for diagnostics. The
  legacy `quote_received_at` remains the request-start value used by existing fill timestamps;
  adding diagnostics does not change fill prices, fill times, quote-age classification or duplicates.
- A successful fresh `ContinuationEngine.tick` returns `committed_at_utc` only after the atomic
  ledger commit. Duplicate, stale and out-of-order quotes have no new commit timestamp.
- Order-preview POST returns `saved_at_utc` after its atomic JSON replace. Paper-preview tick
  responses separately report messages newly processed by that tick, their processing time and
  actual simulated fill time, if any. Recovered history is not misreported as a new fill.
- The browser displays these source/server times and stage deltas under Paper Positions/Orders.
  They are diagnostics, not broker timestamps or execution guarantees.
- Returning to a visible browser tab requests an immediate LTP poll only when polling is enabled,
  no reset hold/full scan/other quote is active, and an applied monitor exists. Existing stale,
  duplicate, Stop, generation and overlap guards still decide whether any state may change.

## Explicit empty reset and separate Backtest resync

- An explicit **Reset / Resync target** dropdown lists every configured active symbol+TF.
  **Common reset** uses that selected context's persisted config, never the first watchlist row
  or stale quick settings; its button and confirmation name that target. This remains unambiguous
  in aggregate view (for example, selecting `^NSEI · 1m` while quick settings show `HAL.NS`). It
  atomically deletes only that context, invalidates in-flight scan/LTP commits, clears cached
  results, and retains a visible `RESET EMPTY · symbol · TF` placeholder with no trades/signals.
  Other symbol ledgers stay intact. It does not run a Backtest. Any portfolio reset hold blocks
  all timer scans, LTP polls and reload auto-resume—even when quick settings name another symbol—
  while retaining enabled checkbox preferences and independent Paper Preview state. Scan now,
  Apply or explicit re-enable releases that hold; only then can contexts be created again. Paper
  Positions/Orders, the pending JSON queue and Paper Trading are unchanged. A failed atomic
  commit retains the previous ledger and reports failure rather than claiming an empty reset.
- **Select all · N symbol+TF contexts** is a Common-reset-only target. The browser sends one
  `reset_all` request containing each listed row's exact persisted config. `reset_contexts`
  validates 1–50 unique symbol+TF targets, deep-copies the ledger, removes only those context
  keys, and makes one atomic commit. A save failure leaves every selected ledger and the prior
  file intact; a no-op performs no write. Unlisted on-disk contexts are never implicitly cleared.
  Backtest Resync requires a single explicit target. The route invalidates all in-flight work once
  and returns per-target results plus requested/removed counts.
- **Resync from Backtest · repopulates blocks** is a separate confirmed recovery command using
  the same explicit target. Its portfolio request includes only rows matching both that symbol
  and timeframe. It intentionally replaces that exact context with recalculated Backtest cash,
  closed trades and exact pre-EOD open position, retaining a compact `last_resync` audit. These are
  hypothetical Backtest fills, not recovery of LTP executions missed while the symbol was inactive.
- Default display order is latest activity first for Trades (an open flip wins a same-time tie
  against its closed leg) and newest valid signal first for In Process. Explicit header sorts
  remain available and are restored to these defaults by either reset or resync.
- Automatic symbol-switch resync and the reconciliation-warning UI block are removed. Internal
  recalculation diagnostics never decide whether an LTP signal may enter, exit or flip.
- Resync flags are request-only commands, stripped before calculating/storing applied strategy
  settings. Stop/reset invalidates an in-flight resync exactly like any other full scan.

## Signals and eligibility

- Only closed strategy bars create WT crosses. A bar is closed when its start plus the
  selected interval is at or before the scan time. The latest row is dropped only while
  that end time is still in the future. If Yahoo has not supplied the next forming row,
  an already-ended latest row remains eligible; the expected next bar start is used for
  forming-bar volume and quote expiry. Thus an 18:00 1m signal is visible at 18:01 both
  with and without an 18:01 Yahoo row, but remains hidden at 18:00:59. Unknown intervals
  fail closed. This boundary rule is symbol-independent (Forex, NSE and US shares alike).
- `every`, `same_dir`, and `any_dir` follow the backtest detector's order: previous
  pendings trigger/expire before a fresh cross on that bar is added. `every` retains all
  eligible crosses, not merely the newest cross per direction.
- A live pending trigger is strict: BUY requires `LTP > level + buffer`; SELL requires
  `LTP < level - buffer`. Equality does not trigger.
- WT-extreme, HTF and RSI gates are calculated by the full scan. A filtered event cannot
  enter, opposite-exit or flip.
- Volume uses the backtest rolling formula: closed-bar seed plus current forming-bar
  volume, divided by lookback. Complete timestamped 1m coverage from the forming bar's
  start is mandatory. Missing/partial volume blocks the signal **without consuming it**;
  low complete volume consumes it as filtered. A new quote/scan is required to reconsider
  a blocked signal.
- Once a quote reaches a later strategy bar (`quote_expires_at`), the browser requests newer
  closed candles, including when a duplicate response omits the explicit stale flag. This is a
  refresh request, **not an eligibility gate**: every valid LTP tick still evaluates the latest
  available pending/historical signal levels and immediately applies crossed entries, opposite
  exits or flips. Only an unavailable/unusable monitor suppresses WT signal actions; fixed,
  trailing and target price exits remain active as before. Timer-driven recurring scans remain
  optional, while newly formed WT crosses still require new closed-bar data.
- A successful full scan's own valid quote is also an engine processing tick, not display-only.
  An already-crossed eligible signal can therefore enter/exit/flip in that scan response rather
  than being missed when the next browser poll arrives after monitor expiry. If that quote was
  already applied to the previous monitor, the new monitor is still evaluated once; only an
  unchanged monitor plus identical quote is suppressed, so true duplicates cannot repeat fills.
- A pending signal is consumed once its eligible level breaks, including side-blocked,
  position-blocked, filtered, no-cash, and additional same-tick crossings. This prevents
  delayed duplicate entries. A signal entered or adopted from history cannot be entered again.

## Fill and exit rules

The implementation calls the existing backtest helpers for integer sizing, normal/recovery
targets, recovery pending, and trailing stops.

1. Update best price from the fresh LTP.
2. Fixed stop.
3. Trailing stop.
4. Normal or recovery target.
5. Opposite eligible WT signal, when `Exit on opposite signal` is enabled.
6. Entry or flip.

Normal pending entries use `trigger level ± buffer`, then configured entry slippage and
commission. Opposite exit and flip use the same opposite trigger level on one tick. Side
mode blocks the reverse entry but does not block an allowed opposite exit. One controlled
signal action is taken per tick; other crossed pendings are consumed.

`Check already-triggered distance` affects only the newest historical break supplied by
the full scan. With the option enabled and `abs(LTP - level) / level * 100 <= Max difference %`,
a flat ledger enters at current LTP (market now), plus slippage/commission. If the ledger has
an opposite open position and `Exit on opposite signal` is enabled, the same eligible historical
break exits and flips on that processing tick as `already_triggered_flip`; both legs use current
LTP, never the old breakout price, even if price has returned across the level. Side mode blocks
only the reverse entry, not the allowed opposite exit. Off, outside-limit, filtered,
already-consumed, same-side-position, opposite-exit-disabled, and immediately-after-price-exit
cases do not create a historical-break action.

Closed trades retain exact entry/exit prices and costs for health math, plus display-rounded
prices, signal identity, entry kind, rule price, quote time and origin. Open P&L is an
estimate at the last accepted quote (or scan close before a quote), including estimated
exit commission but no hypothetical exit slippage.

The dashboard's **P&L by entry origin** tile reports Backtest and Continuation combined
P&L (realised plus estimated open) for this persistent Trades ledger. Its hover details
separate realised and estimated-open amounts. `origin="backtest"` includes adopted history
and Backtest-open positions even when an LTP rule later closes them; `origin="ltp"` is
shown as Continuation. The two combined amounts reconcile with the existing Realised P&L
and Estimated open P&L tiles. This attribution does not include the independent JSON Paper
Preview or Paper Trading simulations and does not affect fills or ledger accounting.

## Quote, duplicate and Stop rules

- A tradable quote must have a positive finite price and a trustworthy 1m source timestamp.
- Age must be between -30 seconds and 180 seconds relative to receipt. Stale, future,
  unknown-time, unavailable and malformed quotes may be displayed with a warning but do
  not mutate the ledger.
- Exact `(source time, price)` duplicates are ignored across polls and restarts only when the
  monitor fingerprint is also unchanged. A full scan that installs new signal levels gives that
  same quote one processing pass against the new monitor; subsequent identical ticks are ignored.
  An older source time remains out of order and blocked. A newer price on the same forming 1m
  bar is allowed. Signal-state deduplication still prevents repeated fills during the new-monitor pass.
- Full scans and LTP polls share the Yahoo fetch lock. They do not calculate/commit ledger
  transitions concurrently.
- Stop increments a server epoch and clears active context without waiting for Yahoo.
  Browser timers and requests are aborted as well. A delayed scan/poll must pass epoch and
  context checks before quote follow-up work and again before commit. A stopped response
  cannot render or persist its stale result in the browser.
- An explicit new full scan starts a new active context. Server restart does not auto-start
  polling; `/restore` only reads the persisted result.

## Symbol manager and scan-time quote refresh

- Continuation symbols is a collapsible manager. Its one-line header stays outside the hidden region and states the
  row count, the locked count, how many rows will scan, and an unsaved-edit marker derived from the draft signature
  versus the last saved/restored signature. Exchange, TF, Google Sheet import, Lock/Unlock/Remove and Save stay inside
  the workspace, so the collapsed view cannot hide the scan button, progress text or active-set state.
- Starting a portfolio scan collapses the manager (persisted for reloads). This is presentation only and does not
  change the requested rows.
- After a completed scan the browser issues exactly one read-only `PORTFOLIO/LTP` request for the symbols that just
  scanned and re-renders the returned ledger views, so the LTP and status columns reflect a live quote instead of the
  scan-time one. It deliberately skips the JSON/Paper hooks: a display refresh must never create fills, resend
  messages or change the pending queue. Quote freshness, deduplication, out-of-order rejection and monitor-stale
  refresh logic are unchanged, and all of them still apply to this request.

## Per-symbol settings

- A watchlist row may carry `overrides`. `_continuation_portfolio_configs` merges them over the shared config for that
  row only, then forces `symbol`/`interval` from the row itself. Keys outside `CONTINUATION_OVERRIDE_KEYS` are rejected
  with a clear error, so a row can never inject an unknown strategy field, and identity keys can never redirect another
  symbol or timeframe. Non-object `overrides` and oversized payloads are rejected the same way.
- There is no second settings form. Per-symbol editing reuses the existing left-hand signal-settings panel and its own
  **✓ Apply changed settings** button, so every dropdown, radio, indicator toggle and parameter the panel already
  offers is available — nothing has to be typed by hand and no option is missing.
- A row's **⚙** button, or a symbol name in an aggregate Trades row, calls `continuationOpenSymbolInPanel(symbol)`. That
  resolves the row's shared+override config, loads it into the left panel and marks the panel as editing that one
  symbol; clicking either entry point while the manager is collapsed reveals it. Opening is read-only — it never edits,
  scans or resyncs anything.
- Pressing the panel's Apply button while a symbol is selected
  (`continuationApplyToSymbol()` → `continuationPanelDiffOverrides()`) writes only the keys whose value differs from the
  config the panel was opened with, limited to `CONTINUATION_ROW_OVERRIDE_KEYS`. An empty diff deletes the row's
  `overrides` entirely, so re-matching the shared values returns a row to "shared" instead of pinning a copy. Other
  rows are never touched, and no scan is triggered; the change reaches the ledger on the next scan or via Scan now.
  Outside per-symbol mode the same button keeps its original meaning and applies the shared config to the panel.
- The banner reads `Editing <SYMBOL> only · N custom setting(s) · Apply saves to this symbol` and confirms with
  `Applied to <SYMBOL> only · N custom setting(s) · Scan now to use it`. Its **✓ Done** control reloads the shared
  config into the panel and clears the selection.
- The panel's Apply button names its target while a symbol is loaded — `✓ Apply to <SYMBOL> only` — and it is never
  disabled by a portfolio scan. A long 31-symbol pass used to grey it out, which looked like the save control had
  disappeared. Apply only writes settings; it never starts a scan.
- Applying confirms itself. The status line becomes `✓ Saved to <SYMBOL> only · N custom setting(s) · other symbols
  unchanged · Scan now to use it`, and that line is kept for as long as the symbol is loaded even though the shared
  `updateAppliedStatus` pass would otherwise rewrite it with "Changes not applied" — the earlier wording made a
  successful per-symbol apply look like a no-op.
- Sizing is explicit. `fixed` means a rupee amount per trade, `qty` means the Quantity box, `pct` means a share of
  capital; the two inputs that are not in force are dimmed and a readout states the effective quantity. Typing a
  quantity while `fixed` is selected is honoured by switching only that symbol to `qty`; if that quantity edit is mixed
  with other changes the ignored keys are dropped and the confirmation says so instead of silently storing a value the
  run would ignore.
- The client's `CONTINUATION_ROW_OVERRIDE_KEYS` list covers every key the server accepts, so a recovery, trailing,
  filter, indicator or parameter edit made in the panel is actually carried. Changing signal identity
  (`indicators`/`params`/`heikin_ashi`/`wt_pending_rule`/`strategy_mode`) additionally warns that the symbol's history
  must be rebuilt by a rescan.
- Overrides are persisted with the saved watchlist rows, so Save locked rows and a browser reset restore them. They are
  still per symbol+TF: the shared panel config remains the default and the strategy/indicator identity is unchanged, so
  moving a symbol between configs never silently merges two ledgers.
- The symbol manager is never collapsed automatically. It opens and closes only from the user's own
  **▲ Hide symbol manager / ▼ Open symbol manager (N)** button, and collapsing persists across reloads; a scan that
  finishes while settings are open or being edited leaves the workspace exactly as the user left it.

## Adding symbols while a scan runs

- A scan is a snapshot: `runContinuationPortfolio` reads `continuationRowsForRun()` once, so rows added
  while it is in flight join the **next** scan. That is deliberate — a running request cannot gain symbols
  half-way through — and the panel reports it: `continuationReportPendingSymbols()` states
  `<n> of <total> symbol(s) have no result yet and will run on Scan now`, and the Active symbols card becomes
  `Active symbols (2/32 scanned)` until every scheduled row has an answer.
- Symbols run one at a time, server-side and sequentially, so a freshly added list of 31 symbols takes a long
  first pass. Their rows only appear in In Process/Trades once each has been answered.
- A scan never applies the panel. While a symbol is loaded in the panel, neither the button nor the automatic
  timer calls `applyContinuationSettings`, so a background scan cannot commit — or erase — that symbol's
  overrides. If no shared config has ever been applied, the scan applies the shared config explicitly with the
  per-symbol selection temporarily cleared, then restores the banner.
- A spot re-quote (`refreshing = true`, used for one stale symbol) does not reschedule the full scan.
  `continuationNextFullScanAt` keeps the pending deadline, which is only reset when a full scan actually starts;
  before this, every poll restarted the interval and the full scan could be postponed indefinitely.

## One-pass candle prefetch

- A portfolio scan used to fetch one symbol at a time — 31 sequential Yahoo requests, ~10-15s each, ~8 minutes for
  1m/5d — even though recomputing the WaveTrend ledger over the returned bars takes well under a second. `download()`
  has no cache, so every pass re-downloaded the same history.
- `_continuation_prefetch_candles(configs)` now groups the active rows by `(interval, period)` and issues **one**
  `download_batch` per group, handing each backtest the frame through `_api_backtest_run_impl(..., df_override=...)`.
  The bars, the indicators and the ledger are unchanged: only the transport is.
- Nothing is ever skipped. Any symbol the basket does not return is retried individually, and if that also fails the
  symbol still appears in `results` with its own error. The response and progress route carry
  `prefetch: {batch, retry, cache, missing}`; `missing` is the authoritative list of symbols without data.
- `_CANDLE_CACHE` keeps each symbol's rows for 45 seconds, so a scan that follows another scan inside that window makes
  **no** Yahoo request at all. The cache is process-local and keyed by symbol+interval+period.
- This is deliberately the whole optimisation: periodic scans still recompute the ledger from real candles, so profit
  target, stop and pending levels can never drift from the "Recalculated Backtest" view.

## Where a portfolio scan spends its time

Three separate sequential costs were removed; the strategy math itself is unchanged.

1. **Candles** — `_continuation_prefetch_candles` fetches every active symbol in one `download_batch` per
   `(interval, period)` and hands each run a `df_override` (see "One-pass candle prefetch").
2. **Quotes** — `_continuation_prefetch_quotes` + `research_data.get_live_quotes` fetch every symbol's timestamped 1m
   quote from **one** multi-symbol request, with the same last-usable-close, timestamp, forming-bar volume and
   `volume_complete` semantics as the single-symbol path. `_continuation_quote` is now the single-symbol fetch plus
   `_continuation_quote_validate`, and `_continuation_quote_from_raw` validates a batched quote through the identical
   code path, so tradability rules cannot diverge. Anything the batch cannot quote falls back per symbol.
3. **Local compute** — two per-bar pandas lookups dominated the remainder and were replaced without changing any number:
   `indicators.common.heikin_ashi` iterated a float recurrence on a list instead of `ha.loc[index, "Open"]` per bar
   (≈310ms → ≈0.5ms for 1,950 bars, exactly equal output), and `research_backtest`'s `candles_out` assembly reads column
   arrays instead of four `df[col].iloc[i]` calls per bar.

`live_engine._fast_math_ok()` and `paper_engine` verify Heikin-Ashi and WaveTrend equality at runtime, so a future
optimisation that changes a value shows up immediately; the `common:heikin_ashi` fingerprint was restamped in both
`HEALTH_REVIEWED` tables after the change was proven exactly equal (and a closed-form geometric expansion that differed
in the last bit was rejected for that reason).

## Scan progress and timing

- A portfolio scan is a single long POST, so the page cannot infer progress from it. `GET
  /research/api/continuation/portfolio/progress` reports `{busy, done, requested, current, current_symbol, elapsed,
  failed, finished, total_seconds}` from `CONTINUATION_PORTFOLIO_PROGRESS`, updated under the state lock before each
  symbol and after each one. The page polls it every second while a scan runs.
- The scan line shows `Scanning 12/31 symbols · 3m 20s elapsed · now: AAPL (12) · ≈ 15.0s per symbol · ≈ 4m 45s left`,
  and on completion `Last scan: 31/31 symbols in 7m 45s` with the per-symbol average. This is what turns a spinner of
  unknown duration into a measurable pass; 31 symbols at ~15s each is roughly 8 minutes, which is normal, not a hang.
- **Last successful scan (device time)** shows the finish time of the last completed portfolio scan, next to
  **took:** the server-measured duration and per-symbol average. Both are refreshed from the progress route, so the
  figure is the engine's own timing rather than the browser's round trip.

## Active symbol set versus persisted ledgers

- The Continuation symbols panel is authoritative for what the aggregate blocks show. `continuationPanelKeys()`
  derives the active `SYMBOL|TF` pairs from the rows that would run (locked rows when any lock is used, otherwise all
  rows). `continuationPortfolioEntries()` filters the in-memory results by that set, so a symbol removed while a scan
  runs cannot keep appearing in In Process, Trades, All signals or the cards.
- Every panel mutation (row remove, lock toggle, Lock all, Unlock all, Remove unlocked) calls
  `continuationSymbolsChanged()`, which prunes the stale result and re-renders the aggregate blocks immediately, even
  while the manager is collapsed. A completed scan and a page restore also prune, so a response that still contains a
  removed context cannot resurrect it.
- `null` panel state means "not initialised, do not filter"; an empty panel means no aggregate symbols. This prevents
  the original bug where an empty list silently fell back to showing everything.
- This is client-side visibility only. The persisted server ledger stays on disk so a re-added symbol restores its own
  history; deleting it remains the explicit Common reset action. No entry, exit, reconciliation or dedup rule changes.

## Paper table disclosures

- Paper positions, Paper orders and Closed paper positions are three independent `<details>` sections, each with its
  own show/hide summary and a live row count in the heading. Each stores its own open/closed state under
  `continuation_paper_section_<name>_open_v1`, so collapsing one never hides or reopens the others, and the states
  survive a reload. Rendering never reloads a table that is collapsed; it keeps the rows already returned by the API.

## Fill-price precision

- `_price_out` formats displayed fill prices for the persistent ledger: six decimals below 100 and two decimals at or
  above 100. Forex values such as 1.079914 and 0.854184 therefore match the In Process LTP instead of being rounded
  to 1.08 / 0.85, which erased the level. The unrounded value is still stored as `entry_exact`/`exit_exact`, and the
  P&L math (including `_price_out`-independent rounding of `pnl`, `pnl_pct`, `capital_used`) is unchanged. Only the
  presentation of `entry_px`, `exit_px` and `entries_detail[].px` uses this helper; no entry, exit, sizing,
  deduplication or reconciliation decision reads it.

## Closed Paper position table

- Closed Paper positions are a table, one row per closed position, newest first: exit time (IST), symbol, side,
  quantity, entry price, entry time (IST), exit price, realized P&L ₹, P&L % computed from entry notional, and the
  result/reason. Side and P&L are coloured by direction, and an empty history shows one clear empty row.
- The original one-line sentence per position is retained under **Closed paper detail · show / hide**; it is
  display-only. Paper fills, deduplication, reset behaviour and the persistent ledger are unaffected.

## In Process decision transparency

- Each displayed signal carries the persistent ledger's own `signal_state` (`open`, `closed`, `consumed`,
  `filtered`, `filtered_volume`, `side_block`, `no_cash`) plus `signal_state_at`. It is read from
  `signal_states` while building the view, so the browser never has to infer why Trades stayed unchanged.
- A terminal engine state overrides the locally computed row text and clears the potential-order text, so an
  already-consumed level cannot keep showing an actionable **SELL MARKET**. Entry/exit rules, fill prices,
  deduplication, and the persistent-versus-Backtest split are unchanged; only the explanation is derived.
- A quote whose `ltp_status` is not `ok` is non-tradable. Such a row never renders as **Level crossed**; it shows
  `Quote stale|unknown_time|invalid_time|unavailable · waiting for a fresh quote` (or
  `level crossed but not tradable` when the displayed price is past the threshold).
- The already-triggered market rule keeps its own wording: **Market now · within Max difference N%**. It is
  distinct from a normal breakout and is still gated by `Check already-triggered distance`.
- A row uses the config the ledger actually ran with (`applied_cfg` echoed by the server). Page restore no longer
  overwrites those settings with the current panel values, and rows without `strategy_mode` are treated as the
  single-position Simple mode they belong to instead of implying an extra entry.
- A same-side open position remains a deliberate no-entry state: Simple mode holds one position per symbol+TF,
  so an opposite-direction market-now signal exits/flips only when it is the selected opposite signal.

## JSON-paper baseline validity

- The first scan's adopted `backtest_open` position establishes a Trades baseline, not a JSON-paper
  entry. Its later exit message carries `valid: false`, `validity: "invalid"`, its `entry_kind`,
  and the reason that no JSON-paper entry exists. A newly generated baseline open is marked the
  same way. Genuine LTP-derived entries and exits carry `valid: true`, `validity: "valid"`.
- The browser Trades-preview session is retained across reloads and the durable baseline remains
  authoritative across session IDs. Only an explicit Live trade/Trades JSON enable-disable
  transition sends `reset_trades_baseline`, preserving first-scan baseline semantics on purpose.
- Recovery for the former reload-baseline bug runs only on a non-reset session change with Paper
  Preview enabled. If the baseline was already overwritten, it matches the actual Paper entry
  order's `signal_or_exit_time` and side to exactly one ledger closed trade, then emits that exit
  and/or the current open as needed. It never replays unrelated closed history, does not directly
  mutate Paper state, retains baseline validity rules, and uses the same message IDs/deduplication.
- Paper Preview consumes an invalid message only as an audit move: processed ID plus `SKIPPED`
  record and reason. It does not inspect/mutate the paper position, append a Paper Order, or create
  a zero-P&L close. The same atomic processed-file/queue recovery rules apply. Valid messages keep
  the existing current-LTP fill behavior; legacy messages without validity metadata are unchanged.
- **Paper trade · preview defaults on** after browser refresh, Common reset, preview-message reset
  and Paper Preview reset when applied Simple settings, Live trade and Trades JSON prerequisites
  are present. Automatic starts call the existing start operation with `new_only` unconditionally,
  never `process_existing`, so the pending backlog stays ignored. No confirmation loop is shown for
  this explicit default. A deliberate manual Stop records a local opt-out and remains stopped across
  those operations until a confirmed manual Start clears it. Missing prerequisites cannot show a
  checked/running preview. Common reset does not clear Paper positions, orders or pending JSON.
- **Reset preview messages** clears pending messages, processed message JSON, audits and dedup IDs
  under the same paper→pending lock order as a processing tick. Paper Positions/Orders, closed-P&L
  history and enabled/stopped state are preserved. Incrementing the paper generation prevents old
  processed records from merging back; the UI refreshes both JSON viewers immediately.

## Full-scan reconciliation

The recalculated backtest is comparison/input data, not permission to rewrite LTP history.
Matching initial/historical trades are retained. New, non-conflicting history after the
previous scan can be carried forward. A new recalculated open is adopted only while the
persistent ledger is flat, the signal is unconsumed, and configured size is affordable.

For diagnosis, `_combined` also returns a deep-copied `backtest_trades` presentation sequence
before replacing the normal `trades` view with persistent-ledger trades. The expanded Trades
**History source** selector chooses **Persistent ledger** (actual simulated LTP/Backtest-adopted
fills used by Continuation) or **Recalculated Backtest** (all latest recalculated hypothetical
entries/exits, including intermediate trades absent from the ledger). The latter is read-only:
it is not stored in the session, does not reconcile/resync/adopt positions, cannot fabricate an
LTP fill, and is never the normal aggregate, JSON-preview or Paper-processing trade source.
Changing the selector is a browser rendering operation only. Persistent P&L cards and all LTP
entry/exit safeguards continue to use the authoritative ledger.

Entry mismatches, unexpected history revisions, a recalculated close while the ledger is
open, a recalculated open after an LTP close, exit mismatches, overlapping positions,
removed history, and unconfirmed LTP trades create reconciliation records. The persistent
entry/exit remains authoritative. Rolling history outside the new scan range is not an
error. Repeated issues retain first/last-seen counts; resolved issues move to history.

## Logic-health review procedure

When changing anything that decides eligibility, entry, exit, fill, quantity, persistence,
quote acceptance, Stop, or reconciliation:

1. Update `ENTRY_KINDS`, `EXIT_REASONS`, `SETTINGS_KNOWN`, and `HEALTH_CODES` in
   `research_continuation.py` as applicable.
2. Update this contract and add/change tests in `test_continuation_ltp.py` and
   `test_research_continuation.py`.
3. Run the complete Arena test suite and the browser/API workflow checks.
4. Review the diff, then restamp `HEALTH_REVIEWED` from `logic_fingerprints()`:

   ```sh
   cd /path/to/Arena
   .venv/bin/python - <<'PY'
   from research_continuation import logic_fingerprints
   for name, fingerprint in logic_fingerprints().items():
       print(f"    {name!r}: {fingerprint!r},")
   PY
   ```

`HEALTH_REVIEWED` covers entry/adoption, sizing/costs, price exits/trailing, pending-signal
aging, quote retrieval, comparison preservation, ledger loading, atomic commits and the
public reconcile/tick paths. It was stamped on 2026-12-02 after focused workflows and the
old-engine comparison passed. After a later change to any fingerprinted function, remove
its old digest, review the change, rerun all tests and browser workflows, then restamp.

`ContinuationEngine.logic_health()` reports unreviewed function fingerprints as
`logic_changed`; it also checks persistence, repeated signals, side violations, unknown
entry/exit rules, exact P&L math and active reconciliation. An empty health result is
required for the contract test. Reconciliation warnings are intentionally visible health,
not silently repaired trades.

## Multi-symbol portfolio and JSON Paper positions

The Continuation watchlist is stored separately in `continuation_symbols.json`. Manual rows
use the selected Exchange and TF; Google Sheet import uses the same suffix rules. Each row has
Exchange and TF dropdowns. Common Exchange/TF controls update all local rows only on explicit
Apply, preserve locks, normalize known suffixes without duplication, leave Yahoo `^` indexes
unchanged, and reject duplicate-producing changes. The selected exchange is independent row
metadata persisted by the watchlist API; it does not enter the strategy config or ledger key.
Thus `^NSEI` can remain NSE-selected while its Yahoo symbol stays `^NSEI`. Indian index defaults
are inferred for legacy rows, and explicit metadata overrides inference. A symbol may appear
only once, with one TF, and Save persists locked rows only. Locked rows select the
active set when any lock is used. Other strategy/risk settings are shared, then cloned into
an independent context for each symbol+TF. The portfolio run, restore and LTP routes iterate
these contexts sequentially under the existing Yahoo fetch lock. A failure or stale quote in
one context does not rewrite another context; Stop invalidates the complete active set.

Aggregate In Process rows include every active monitor. Expanded and aggregate views share
one potential-order/status calculation: an existing same-side Simple position suppresses a
second potential entry (`—` plus waiting-for-exit status), while opposite-side/flip and
already-triggered rules retain the original behavior. Trades and All Signals have two view
scopes, chosen by the always-visible **Show** selector above the Trades block and persisted as
`continuation_history_scope`. **Latest trade + signal per symbol (compact)** reduces each table
to the latest open-or-closed trade and latest signal per symbol. **Every trade + signal for
every symbol (full)** keeps every row from every active context, sorted newest first, instead of
calling `continuationLatestBySymbol`. Both scopes use the same Symbol/TF columns and the same
row-click handler. Expanding a row renders the existing full history for that context only,
including its complete signal list — the expanded branch calls `renderEvents` with that
context's decorated events, so the block is never empty. Both are view scopes, not deletions of
durable history.

JSON Paper state version 3 stores `positions[symbol]` and a same-tick quote map. It migrates a
legacy single `position`, retains order/closed/audit history and all deduplication IDs, and
keeps the legacy response field only as a compatibility alias when it is unambiguous. OPEN
looks up only the message symbol; EXIT closes only that symbol's actual position and quantity.
A message can fill only when the current request includes a valid positive quote for its own
symbol. Missing/invalid quotes leave those messages pending and never substitute another
symbol's price or a prior-tick quote. Later quote-only polls retry those pending messages even
when no new Trades JSON is generated. Unrealized P&L is valued per symbol and summed for the
summary. Queue ordering, invalid-baseline skips, reset generations and atomic processed-ID
recovery remain global and unchanged.
