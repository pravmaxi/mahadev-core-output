# Files fixed — current state of `arena/602676f5-mahadev-core-output`

Rule for every reply: state which files were touched. This page is the standing answer, kept next to
`FIXES.md` so it can always be checked against the code.

Base: `main` @ `b675a5d`. Everything below is pushed on `arena/602676f5-mahadev-core-output`
(head `dbe94a4` at the time of writing).

---

## Source files that actually changed behaviour

| File | Fix |
| --- | --- |
| `Arena/templates/research_backtest.html` | The whole Continuation UI. Permanent **History view** bar: `Show` (compact/full) + `Trades from` (Backtest history / LTP ledger, backtest by default) + an explanation line for an empty Trades block. Per-symbol **⚙ Settings** opens the existing left panel and applies to that one symbol; symbol manager is never auto-collapsed by a scan; Apply stays usable mid-scan and names its target; live scan progress + last-scan finish time and duration; **History view → Show** bar (compact vs full history) placed between In Process and Trades, outside every collapsible box; expanded per-symbol view now really renders its full signal list. |
| `Arena/research_routes.py` | `UI_BUILD_STAMP` (hash of the served template) passed to every research page; batched candle prefetch (`_continuation_prefetch_candles`, `_CANDLE_CACHE`) and batched quote prefetch (`_continuation_prefetch_quotes`), `raw_quote` plumbed through `_api_backtest_run_impl`, per-symbol scan progress reporting. |
| `Arena/research_data.py` | New `get_live_quotes(symbols, ...)` — one multi-symbol 1m request with the same per-symbol contract as `get_live_quote`. |
| `Arena/research_backtest.py` | `candles_out` built from column arrays instead of `df[col].iloc[i]` per bar; `sizing_notes` explains every refused/reduced entry (an unaffordable Fixed quantity used to make the whole trade list silently empty). |
| `Arena/research_continuation.py` | Per-symbol `overrides` stored on the row, blank/diff = shared, explicit apply only, restored after reset. |
| `Arena/indicators/common.py` | `heikin_ashi` rewritten as an exact numpy float recurrence (bit-identical output, ~600x faster). |
| `Arena/live_engine.py` | Restamped `HEALTH_REVIEWED['common:heikin_ashi']`. |
| `Arena/paper_engine.py` | Same restamp — both engines must agree or `logic_changes()` reports a change. |
| `Arena/test_continuation_ltp.py` | Fake accepts the new `raw_quote` kwarg; asserts the batched paths. |

## Tests added

| File | Covers |
| --- | --- |
| `Arena/test_continuation_history_view.py` | 8 tests: expanded view renders every signal, Show control exists, is outside both collapsible boxes, full scope keeps every row, scope persisted, only one live `#eventsWrap`, full scope opens both tables. |
| `Arena/templates/research_base.html` | Header build stamp `#appBuildStamp` (template hash + render time). |
| `Arena/test_full_aliases.py` | 3 tests: every file shipped by `build_installer.py` has a byte-identical `*_FULL` / `FULL_*` copy. |

## Docs

`Arena/README.md`, `Arena/CONTINUATION_LOGIC.md`, `FIXES.md` (append-only log, newest first, records SHAs),
`FILES_FIXED.md` (this page), `REVERT.md` (how to revert, and what a revert loses).

## Full copies (required by the user — every shipped file must be openable)

26 aliases created in `a0403c9`, including the two the user reported missing:
`Arena/live_engine_FULL.py`, `Arena/paper_engine_FULL.py`, plus
`app_FULL.py`, `backtest_FULL.py`, `data_FULL.py`, `settings_FULL.py`, `sheets_FULL.py`,
`paper_profiles_FULL.py`, `research_autotest_FULL.py`, `research_batch_FULL.py`,
`indicators/{__init__,chandelier,common,support_resistance,t3,wavetrend}_FULL.py`,
`templates/FULL_{base,live_trading,paper_trading,research_backtest,research_base,research_scanner}.html`,
`test_{arena,continuation_json_paper,continuation_ltp,paper_preview,paper_profiles,paper_sessions}_FULL.py`,
and later `templates/research_backtest_FULL.html`, `research_backtest_FULL.py`, `README_FULL.md`,
`CONTINUATION_LOGIC_FULL.md`, `FULL_README.md`, `FULL_CONTINUATION_LOGIC.md`,
`test_continuation_history_view_FULL.py`, `FULL_test_continuation_history_view.py`.

## Build output

`Mahadev_Continuation_COMPLETE.command` — 41 payload entries, rebuilt after every change, all entries
extract-verified byte-identical to `Arena/`, `bash -n` clean. Latest sha256:
`4a5a626f6cf5a2ab6f3729e667c5683608667be7ef85cc42e19a302323c22a72`.

## Test status

274 tests, `python -m unittest discover -s . -p 'test_*.py'` from `Arena/` → OK.
