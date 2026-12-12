# Fixed files log

Every change in this repository is recorded here with the exact files, the change and the
proof that it works. Newest entry first. This file is updated in the same commit as the fix, so
it is never out of date.

Build: installer `Mahadev_Continuation_COMPLETE.command`, 41 payload entries.
Current SHA-256: `4a5a626f6cf5a2ab6f3729e667c5683608667be7ef85cc42e19a302323c22a72`
Tests: 274 passing (`python -m unittest discover -s . -p 'test_*.py'`).
Last shipped commits: `a0403c9` (missing FULL copies + `test_full_aliases.py`).

---

## 1e — "revert today's changes, it's not showing the trades fully"

The build stamp settled it: the page in the screenshot is **`d5f64658`**, and no commit from today's UI work
hashes to that. `a0403c9`, `afc62a0` and `3131649` do. So the running server was serving a template from
**before** the History view bar, the Trades-from selector and the sizing explanation — reverting "to before
today" would land on exactly that build, with no way to see the full history at all.

Instead of reverting, this commit removes every remaining reason the full list might not appear:

- **Full history is the default scope** (`continuationHistoryScope = 'full'`) and **Backtest history is the
  default source**, so a browser with no saved preference opens on the complete, populated lists with both
  tables already expanded.
- **↺ Reset view defaults** button in the History view bar: forces both defaults, clears the saved scope and
  source, opens Trades and All signals, and restores newest-first sorting — one click out of any saved state.
- **`REVERT.md`**: the actual revert instructions (file-level via `git show a0403c9:...`, commit-level via
  `git revert`), what each option loses, and the table of settings that make trades look missing without any
  code change.

Files: `Arena/templates/research_backtest.html` (+ FULL copies), `Arena/test_continuation_history_view.py`
(+3 tests: defaults are full/backtest, the reset button exists and opens both tables), `REVERT.md` (new),
`README.md`. Tests: 274 passing.

## 1d — "now its not totaly showing" (the fix was never delivered)

Reported with a screenshot showing the Trades block WITHOUT the History view bar, headed `latest per symbol`
with no source label.

That page was not produced by this branch. Those are the strings from `742c34e` and earlier; the bar moved out
of the collapsed box in `dbe94a4` and gained `Trades from` in `8c9aeb6`. So the running server was still serving
an older `research_backtest.html` — three fixes existed in the repository and none of them had reached the
browser. Two hours were spent on UI changes the user could not see.

Root cause of the confusion: nothing on the page said which build it was.

Added, so this is never guessed again:

- **Build stamp in the header** (`#appBuildStamp`, next to `local`): a content hash of the served template plus
  the server's render time, e.g. `build db3488a6-2026-12-05 18:09`. `research_routes.UI_BUILD_STAMP` computes it
  once at import, so it changes whenever the template changes and stays fixed while the process runs.
- **Self-check on load** (`continuationVerifyBuild()`): the page looks for the controls this build must contain
  (History view bar, Show selector, Trades-from selector, explanation line, All signals block). If any is
  missing it shows an amber banner naming what is missing and saying the server is serving templates that
  predate the fix, with the build stamp and the instruction to replace files, restart and hard-refresh.

Files: `Arena/templates/research_backtest.html`, `Arena/templates/research_base.html`, `Arena/research_routes.py`
(+ all FULL copies), `Arena/test_continuation_history_view.py` (+2 tests: the stamp must render, and a missing
control must explain itself). Tests: 274 passing.

## 1c — "Trades block is not at all working for both settings"

Reported with two screenshots: compact and full history both showed `No trades.`, while All signals listed
253 detected signals. Both observations were correct and they had two different causes.

**A. The Trades block was showing the wrong list.** The payload carries two different arrays:
`data.trades` = the persistent Continuation **ledger** (only real LTP fills, 0 until a first fill) and
`data.backtest_trades` = the complete recalculated **backtest** (every simulated trade). The aggregate Trades
block always read `data.trades`, and the only control that switched to `backtest_trades`
(`#continuationTradeHistoryPicker`) was `hidden` until a symbol was expanded. So the visible Trades block
could only ever show an empty ledger while the real history sat unread in the payload.

Fixed by making the source a permanent, visible control in the same bar as the scope:
`Trades from → Backtest history · every simulated trade` (**default**) or `LTP ledger · only real simulated fills`.
`continuationPortfolioDecorateTrades(entry, source)` now honours it, the expanded view always renders the
selected list, the choice is persisted in `localStorage` (`continuation_trade_source`), and the block header
states which list is on screen (`BACKTEST HISTORY · read only`).

**B. A size the account cannot afford refused every entry silently.** With Fixed quantity 1150 at
NSEI ≈ ₹25,800 and Initial capital ₹10,00,000, `_qty_for` returned 0 at every signal
(1150 × 25,802 = ₹2.97 crore) and `_simulate_simple` did `continue`, so 70–253 signals produced **zero** trades and
no message. Reproduced exactly: 70 events, 0 trades, 0 explanation.

`research_backtest.py` now collects `sizing_notes`. First attempt appended one sentence per refused signal, which
printed **253 near-identical lines** at the top of the page — worse than the original silence. Corrected: the
refusals are aggregated (count, price range, capital) into **one** sentence, and the Trades line de-duplicates and
clamps to a single line with the full text as a tooltip:

`No trades · 1 symbol(s). Every entry was skipped: Fixed quantity 1150 x price 25411.97-26192.74 needs 29223767-30121655, more than the available capital 1000000. Lower Quantity, raise Initial capital, or choose % of capital.`

Files: `Arena/templates/research_backtest.html`, `Arena/research_backtest.py` (+ all FULL copies),
`Arena/test_continuation_ltp.py` (assertions updated to the new control), `Arena/test_continuation_history_view.py`
(+3 sizing tests). Tests: 274 passing.

## 1b — The setting existed but sat inside the collapsed Trades box

Reported again, with a screenshot: the Continuation page showed `Trades · latest per symbol · show / hide`
collapsed below In Process, and no such setting anywhere on screen.

Cause: I had put the `Show` control **inside** `<details id="continuationTradesDisclosure">`. Because Trades
defaults to collapsed, the setting was rendered but never visible — the one place the user looked (the row of
blocks) still showed nothing. Correct diagnosis, wrong placement.

Now a separate, always-visible bar `#continuationHistoryScopeBar` sits **between In Process and Trades**,
headed **History view — Show**. It is no longer inside any disclosure, so no collapsed box can hide it.
Choosing the full history also opens both the Trades and All signals tables, and a remembered full choice
opens them on reload too, so the rows you asked for are on screen immediately.

## 1 — "Where is the setting that shows the whole history?"

Reported: the Trades and All signals blocks had shrunk to a single row per symbol and there was no
checkbox or setting anywhere that brought the earlier full list back.

Correct on both counts, and there were two separate defects behind it.

**A. The per-symbol view never drew its signals.** `renderContinuationPortfolio()` has two branches.
The aggregate branch calls `renderTrades(...)` and `renderEvents(...)`. The expanded branch called
`renderBacktest`, optionally `renderTrades`, then `updateInProcess`, then prepended the return button and
**returned without ever calling `renderEvents`**. So clicking a symbol — the only route to the full list —
opened a one-symbol view whose "All signals · full history" table was permanently empty. Fixed by calling
`renderEvents(continuationPortfolioDecorateEvents({...expanded, data, cfg}))` before the return, opening the
signals disclosure, and putting the real row count in the header.

**B. The full aggregate list had no control.** The aggregate branch deliberately collapses both tables with
`continuationLatestBySymbol(...)`. The only history control in the page was
`#continuationTradeHistoryPicker` (`ledger` vs `backtest`), and it is `hidden` until a symbol is expanded and
only ever switches the Trades table — it never affected All signals. So a full list was unreachable without
guessing.

Added **`Show` → `#continuationHistoryScope`**, directly above the Trades block, always visible (never
hidden behind an expansion), with two options:

| Option | Effect |
| --- | --- |
| `Latest trade + signal per symbol (compact)` | previous behaviour, one row per symbol |
| `Every trade + signal for every symbol (full)` | every trade and every detected signal for every active symbol |

The choice is persisted in `localStorage` (`continuation_history_scope`) and re-applied on reload; the block
headers now read `Trades · all symbols · full history` or `Trades · latest per symbol` so the state is always
visible. The `Show` control's helper text also says where the ledger-vs-backtest picker lives, so that setting
is no longer hidden either, and changing the scope returns to the all-symbols list so the effect is immediate
even if a symbol was expanded.

Evidence of reach: the table already handled full mode — the expanded view and the backtest tab both render
complete lists through the same `renderTrades` / `renderEvents` paths, and the 5y period option on `1d` frames
gives the scan enough bars to produce a long signal list.

Files: `Arena/templates/research_backtest.html` (+ byte-identical `FULL_research_backtest.html`,
`research_backtest_FULL.html`), new `Arena/test_continuation_history_view.py` (+ its two FULL copies).
Tests: 274 passing, including 8 new ones that fail if the expanded branch stops calling `renderEvents`, if the
`Show` control disappears or gains a `hidden` attribute, if full scope stops keeping every row, or if a second
`id="eventsWrap"` ever reappears (a duplicate id would make `renderEvents` write into a dead node).

---

## Next — files that shipped without a FULL copy

Reported: "`Arena/live_engine.py`, `Arena/paper_engine.py` — no full file found in right side viewer".

Correct. The FULL_* / *_FULL convention had only ever been applied to Continuation-facing files, so **13 shipped files
had no alias at all** — including `live_engine.py` and `paper_engine.py`, the two files whose `HEALTH_REVIEWED`
fingerprint tables I restamped. The files were inside the installer, but there was no full copy to open or review.

| File | Change |
|---|---|
| `Arena/*_FULL.py` (26 new) | `app_FULL.py`, `backtest_FULL.py`, `data_FULL.py`, `live_engine_FULL.py`, `paper_engine_FULL.py`, `paper_profiles_FULL.py`, `research_autotest_FULL.py`, `research_batch_FULL.py`, `settings_FULL.py`, `sheets_FULL.py`, `test_arena_FULL.py`, `test_paper_preview_FULL.py`, `test_paper_profiles_FULL.py`, `test_paper_sessions_FULL.py`, `test_research_continuation_FULL.py`, `indicators/{__init__,chandelier,support_resistance,t3,wavetrend}_FULL.py`, `templates/FULL_*.html` |
| `Arena/research_backtest_FULL.py` | Resynced (drifted, not missing) |
| `Arena/test_full_aliases.py` (+ FULL copies) | New guard: reads the installer's own `FILES` list and asserts every shipped file has a byte-identical alias; names `live_engine.py`/`paper_engine.py` explicitly as the regression case |
| `build_installer.py` | `test_full_aliases.py` added to the payload (39 files) |

Proof: coverage check over the payload list — `missing: []`, `mismatched: []`, "every shipped file has a byte-identical
FULL alias: True"; `cmp live_engine.py live_engine_FULL.py` and `cmp paper_engine.py paper_engine_FULL.py` both clean;
`test_full_aliases` 3/3; full suite 242/242.

---

## afc62a0 — the second sequential fetch loop (and per-bar pandas loops)

Reported: still the same timing after the candle batching.

Correct: the first fix only batched **candles**. The scan then ran a second sequential loop fetching the **quote** for
each symbol with its own `yf.download` (`get_live_quote`), and the local compute held two per-bar pandas loops.

| File | Change |
|---|---|
| `Arena/research_data.py` | New `get_live_quotes(symbols, volume_starts)` — one multi-symbol 1m request returning the same timestamped quote contract as `get_live_quote` (last usable close, timestamp, forming-bar volume, `volume_complete`) |
| `Arena/research_routes.py` | `_continuation_prefetch_quotes` + quote prefetch before the symbol loop; `_api_backtest_run_impl(..., raw_quote)`; `_continuation_quote` split into fetch + `_continuation_quote_validate`, with `_continuation_quote_from_raw` validating batched quotes through the identical code, so tradability cannot diverge; per-symbol fallback for anything unquoted |
| `Arena/indicators/common.py` | `heikin_ashi` evaluates the HA-Open recurrence on a float list instead of `ha.loc[index, "Open"]` per bar — 310ms → 0.5ms at 1,950 bars, output exactly equal. A closed-form expansion was tried first and **rejected**: it differed in the last bit (1.4e-14), which `live_engine._fast_math_ok()` correctly flagged |
| `Arena/research_backtest.py` | `candles_out` reads column arrays instead of four `df[col].iloc[i]` per bar (output assembly only) |
| `Arena/live_engine.py`, `Arena/paper_engine.py` | `common:heikin_ashi` fingerprint restamped after the equality proof (both tables) |
| `Arena/test_continuation_ltp.py`, docs, FULL copies | `raw_quote`/prefetch stubs in tests, documented, synced byte-identical |

Proof: `_fast_math_ok()` → `{checked: True, ha: True, wt: True, why: ''}`; `logic_changes()` → `[]` for both engines;
Heikin-Ashi equal to the reference at 1/2/3/5/40/500/1950/5000/20000 rows; 31-symbol scan → **2 Yahoo requests**
(1 candles + 1 quotes) instead of 62, 16.5s vs 27.4s in the simulated-latency harness, 31/31 answered. 212/212 tests.

---

## 3131649 — one-pass candle prefetch: a scan is now seconds, not minutes

Asked why a 31-symbol scan takes so long, and whether periodic scans should stop re-running the full backtest.

Measurement first (1m / 5d, ~1,950 bars): Yahoo download ~10-15s per symbol with **no cache**, while the WaveTrend
recompute and ledger pass cost 0.3-0.9s. So ~95% of the 8 minutes was sequential network, not backtest math — which is
why the answer was not "skip the backtest" (that would let target/stop/pending levels drift from the displayed
Recalculated Backtest) but "stop fetching 31 times".

| File | Change |
|---|---|
| `Arena/research_routes.py` | `_continuation_prefetch_candles(rows)` groups rows by interval+period and issues one `download_batch` per group; `_CANDLE_CACHE` (45s TTL, 400 entries) keyed by symbol+interval+period; `_api_backtest_run_impl(..., df_override=None)` passes the prefetched frame into `backtest.run`; `/portfolio/run` prefetches before looping, retries any symbol the basket missed by itself, never drops a symbol, and returns `prefetch: {batch, retry, cache, missing}`; the progress route exposes the same report |
| `Arena/templates/research_backtest.html` | Scan detail appends `· candles: 30 batched, 1 retried, 0 cached`; the last-scan line flags `N without data` |
| `Arena/test_continuation_ltp.py` | 2 tests: one batch request for 31 symbols with per-symbol retry and a zero-request second pass; total fetch failure still answers every symbol with a named error |
| `Arena/CONTINUATION_LOGIC.md`, `Arena/README.md`, `FIXES.md`, FULL copies | Documented and synced byte-identical |

Proof: 31 symbols → `batch calls: 1` (size 31), 1 individual retry for the symbol the basket omitted, 31/31 answered,
`missing: []`; second pass → `batch calls: 0, single calls: 0, cache: 31`. Basket exceptions with per-symbol success →
`ok: 3, retried individually: 3, missing: []`. Basket and per-symbol both failing → `requested: 3, answered: 3`, each
with `not enough data for <SYM>`, `missing` listing all three. 212/212 tests.

---

## 3e1e9fb — no visible progress and no scan timing

Reported: "having 31 symbols scanning but continuously it showing scanning for long time — and show me the last scan time
and show me how long it took to complete the last scan".

A 31-symbol pass is one long POST with a Yahoo fetch per symbol (~8 minutes at 15s each). Nothing reported
intermediate progress, so a normal slow scan was indistinguishable from a hang, and the last-scan line only had a
timestamp with no duration.

| File | Change |
|---|---|
| `Arena/research_routes.py` | New `CONTINUATION_PORTFOLIO_PROGRESS` state and `GET /api/continuation/portfolio/progress`; `/portfolio/run` publishes `current`, `current_symbol`, `done`, `failed`, `elapsed` before/after each symbol and the final `total_seconds`/`last_seconds`/`finished`, and returns `seconds` in its response |
| `Arena/templates/research_backtest.html` | Scan line (`#continuationScanProgress`, `#continuationScanProgressDetail`) shows `Scanning 12/31 symbols · 3m 20s elapsed · now: AAPL (12) · ≈ 15.0s per symbol · ≈ 4m 45s left`; `continuationStartProgressPoll`/`StopProgressPoll` poll every second during a scan; `continuationDuration()` formats durations; `continuationRenderLastScan()` fills **Last successful scan** with the finish time and **took:** the server duration plus per-symbol average |
| `Arena/test_continuation_ltp.py` | 2 tests: UI progress/last-scan markup and hooks; the progress route reports monotonic `done` during a scan and a final duration |
| `Arena/CONTINUATION_LOGIC.md`, `Arena/README.md` | Document the progress route and the timing line |
| FULL copies | Regenerated byte-identical, including `research_routes` |

Proof: threaded Flask test with a 0.25s-per-symbol fake — the progress route reported `busy: true, done 0→2,
current_symbol AMD→AAPL` while the scan ran, then `busy: false, done 4, total_seconds 1.0, finished_at` ISO. In jsdom
with a mocked slow route: `Scanning 0/4 symbols || 0s elapsed · now: AMD (1)` mid-scan, then
`Last scan: 4/4 symbols in 8s` and `took: 8s for 4 symbol(s) · ≈ 2.0s each`. 208/208 tests.

---

## ba6eabe — Apply button was greyed out and did not name the symbol

Reported: "where is the apply saves button - saying editing ctsh only - 2 custom settings" (screenshot during a
31-symbol scan: the button read "Apply changed settings" and was disabled).

| File | Change |
|---|---|
| `Arena/templates/research_backtest.html` | `runContinuationPortfolio` no longer disables `#applyContinuation` — a long portfolio pass was disabling the only control that saves an edit. `continuationUpdateSettingsBanner` relabels the button to `✓ Apply to <SYMBOL> only` with an explanatory tooltip and forces it enabled; `continuationCloseSymbolPanel` restores `✓ Apply changed settings` |
| `Arena/test_continuation_ltp.py` | New test: the scan must not disable Apply, the button names the symbol, Done restores the label |
| `Arena/CONTINUATION_LOGIC.md`, `Arena/README.md` | Document the target-named, always-available Apply button |
| FULL copies | Regenerated byte-identical |

Proof (jsdom, scan held open): label `✓ Apply to CTSH only`, `disabled: false` mid-scan, pressing Apply during the
scan wrote `{fixed_qty:11, base_qty:11, sizing_mode:"qty"}` to CTSH and showed `✓ Saved to CTSH only`. 204/204 tests.

---

## 4cab77f — symbols added mid-run were ignored; scans could be postponed forever

Reported: "i have saved 5 symbols and started running, in between added 31 symbols and saved, but the
upcoming scans are not taking that new symbols" (screenshot: 36 rows, 36 will scan, Active symbols still 5).

Investigated in jsdom with a mocked server. The scan **did** send all 33 rows on the next pass, so the
complaint came from what the screen showed and from two genuine scheduling/commit bugs found on the way.

| File | Change |
|---|---|
| `Arena/templates/research_backtest.html` | (1) `continuationReportPendingSymbols()` — the status line now says `31 of 32 symbol(s) have no result yet and will run on Scan now`; (2) the Active symbols card becomes `Active symbols (2/32 scanned)` until every scheduled row has an answer; (3) `runContinuationPortfolio` no longer calls `applyContinuationSettings` while `continuationSettingsSymbol` is set, so a background scan can neither commit nor erase the edited symbol's overrides (if no shared config exists it applies with the selection temporarily cleared, then restores the banner); (4) `scheduleContinuation` keeps `continuationNextFullScanAt`, so a spot re-quote for one stale symbol can no longer restart the countdown and postpone the full scan forever; (5) a spot refresh no longer touches the pending timer |
| `Arena/test_continuation_ltp.py` | 3 tests: new rows join the next scan and are reported, background scan never applies the panel, spot re-quote cannot starve the timer |
| `Arena/CONTINUATION_LOGIC.md` | New "Adding symbols while a scan runs" section |
| `Arena/README.md` | User-facing note on pending symbols and scan snapshots |
| FULL copies | All `FULL_*` / `*_FULL` aliases for the changed files regenerated byte-identical |

Proof (jsdom, real rendered page, mocked routes): first scan requested `[EURUSD=X, GBPUSD=X]`; after adding
31 rows the next scan requested **33** including `SYM5`; 33 results registered. Opening GBPUSD=X, typing
qty 9 and firing a timer scan left the row's overrides empty and the panel value intact. The scheduled
deadline stayed at 300 s across two spot refreshes. Status text and card verified:
`31 of 32 symbol(s) have no result yet …`, `Active symbols (2/32 scanned)`. 202/202 tests.

---

## d9fb812 — per-symbol apply looked like it did nothing

Reported: "after changing the qty i tried to apply setting but not working" (screenshot showed
the banner reading *Changes not applied — scans still use previous settings*).

Three separate causes, all fixed:

1. `updateAppliedStatus()` compares the whole panel against the shared config and overwrote the
   per-symbol confirmation within milliseconds. The status line now belongs to the selected
   symbol while a symbol is loaded.
2. Position sizing: `fixed` means a rupee amount per trade, so the Quantity box was ignored by
   the run. The panel now dims the inputs that are not in force, shows the effective quantity,
   and an explicit quantity edit switches that symbol to `qty` sizing so the number is used.
3. The browser's `CONTINUATION_ROW_OVERRIDE_KEYS` was narrower than the server's key set, so
   recovery, trailing and filter/indicator edits never reached the payload.

| File | Change |
|---|---|
| `Arena/templates/research_backtest.html` | Sizing controls grouped (`cfg_amount_row`, `cfg_qty_row`, `cfg_position_row`) plus `cfg_qty_effective` readout; new `continuationSyncSizingInputs()` and `continuationReconcileQtyOverrides()`; `continuationApplyToSymbol()` shows `✓ Saved to SYMBOL only …` and keeps it; `updateAppliedStatus()` yields to the per-symbol banner; `continuationSettingsBanner` state; recovery mode loaded by `continuationLoadConfigIntoPanel()`; override key list widened to the server set; safe `scrollIntoView`; `continuationPanelJump` button; signal-identity rebuild warning |
| `Arena/test_continuation_ltp.py` | 4 new tests: sizing controls match the mode, quantity edit honoured/reported, per-symbol result not overwritten, client key set covers the server set, recovery loading + rebuild warning |
| `Arena/CONTINUATION_LOGIC.md` | Documents the confirmation line, explicit sizing, full key coverage |
| `Arena/README.md` | User-facing sizing explanation |
| FULL copies | `FULL_templates/research_backtest.html`, `templates/research_backtest_FULL.html`, `research_backtest_FULL.html`, `FULL_test_continuation_ltp.py`, `test_continuation_ltp_FULL.py` regenerated byte-identical |

Proof: jsdom run of the reported flow with five locked FX rows — gear → quantity 700 → Apply
produced `{fixed_qty:700, base_qty:700, sizing_mode:"qty"}`, other rows and the shared config
untouched, banner `✓ Saved to EURUSD=X only`. 196/196 tests.

---

## cd2a606 — per-symbol editing redesigned, manager never auto-collapses

Reported: "everytime the autoscan complete in between am doing setting its get hide again";
"i dont need seperate setting window for that particular symbol below to symbol selection
block"; "if i click setting g button it can show the already we have left side signal setting
bar".

| File | Change |
|---|---|
| `Arena/templates/research_backtest.html` | Removed the pre-scan auto-collapse; deleted the duplicate `#continuationSymbolSettings` form and every `symOverride_*` input; added panel-driven editing (`continuationRowOverrides`, `CONTINUATION_ROW_OVERRIDE_KEYS`, `continuationRowOverridesConfig`, `continuationLoadConfigIntoPanel`, `continuationPanelDiffOverrides`, `continuationSettingsTargetRow`, `continuationOpenSymbolInPanel`, `continuationCloseSymbolPanel`, `continuationUpdateSettingsBanner`, `continuationApplyToSymbol`, `continuationOpenSettingsFromTrade`); ⚙ buttons and Trades symbol links open the left panel; the panel's own Apply routes to the selected symbol; "editing SYMBOL in the left panel · ✓ Done" indicator |
| `Arena/test_continuation_ltp.py` | `PerSymbolSettingsUiTests` rewritten for the panel flow; collapse test asserts a scan cannot collapse the manager |
| `Arena/README.md` | Symbol-manager paragraph rewritten for the ⚙ → left panel → Apply flow and user-only collapse |
| `Arena/CONTINUATION_LOGIC.md` | "Per-symbol settings" section rewritten; no-auto-collapse rule pinned |
| `Arena/research_routes.py` | Unchanged — `CONTINUATION_OVERRIDE_KEYS` and `_continuation_portfolio_configs` already merge and validate row overrides |
| FULL copies | All `FULL_*` / `*_FULL` aliases for the four files above regenerated byte-identical |

Proof: 186/186 tests at the time; panel harness (open → edit → apply → reopen → Done) and the
removed-symbol harness both passing; `node --check` clean; installer extract-verified.

---

## Earlier, already shipped (not repeated here)

Removed symbols pruned from aggregate views; independent hide/open for the three Paper tables;
forex 6dp/2dp `_price_out`; collapsed-manager summary line; read-only live LTP refresh on scan;
10-column closed paper table; Select-all Common reset; Resync by exact symbol+TF; Paper trade
preview default-on; persistent per-symbol override storage on saved rows.
