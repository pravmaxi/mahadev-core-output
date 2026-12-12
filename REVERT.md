# How to revert today's UI changes

Written because you asked to revert: *"revert the today changes, because it's not showing the trades fully."*

Read this first, because it changes what you might want:

1. **The build you are running (`d5f64658`) is not from today.** The build stamp is a hash of the template
   file the server actually served. No commit from today hashes to `d5f64658`; it predates all of today's work
   (`a0403c9` and earlier also hash to `d5f64658`). So reverting to "before today" would put you back on the
   build that has **no** full-history control at all — the thing you asked for on the first day.
2. **Three fixes are in the repo but were never on your screen.** The History view bar (`dbe94a4`), the
   Trades-from selector (`8c9aeb6`) and the single-line sizing explanation (`c1ae2f8`) only appear in builds
   `f5ed9eda` or later.

If the full list still does not appear after installing the current build, reverting will not help; the cause
will be the settings in the table below, and `FIXES.md` entry `1c` explains them.

---

## Option A — revert only the display behaviour (recommended, keeps everything else)

Nothing to install. In the Continuation page, in the **History view** bar:

- **Show** → `Every trade + signal for every symbol (full history)`
- **Trades from** → `Backtest history · every simulated trade`
- press **↺ Reset view defaults**, which forces both of the above, clears the saved choice, opens both tables
  and restores newest-first sorting.

As of the current build, `full` + `backtest` is already the default on a fresh browser, so the tables open
full and populated without touching anything.

## Option B — revert the UI file to the last build before today's UI work

Restores the page exactly as it was at commit `a0403c9` (template hash `d5f6f458`).

```bash
cd /path/to/repo
git show a0403c9:Arena/templates/research_backtest.html > Arena/templates/research_backtest.html
# restart your server, then hard-refresh (Ctrl+Shift+R)
```

What you lose: the History view bar, the Show scope selector, the Trades-from selector, the sizing
explanation, the stale-build banner. **There is no way to see the full trade history after this** — that is
precisely what those commits added.

## Option C — revert today's commits on this branch

```bash
git revert --no-commit 9ee61a0 c1ae2f8 8c9aeb6 dbe94a4 742c34e da37585
git commit -m "Revert today's Continuation UI changes"
```

Or restore the branch to its state before today:

```bash
git checkout da37585~1 -- Arena/      # = a0403c9 content for Arena/
```

Do **not** revert these if you still want the speed work: `3131649` (one candle request per scan),
`afc62a0` (batched quotes + no per-bar pandas loops) and `a0403c9` (missing FULL copies). They are unrelated
to the display and are what made the 31-symbol scan take 16.5s instead of 27.4s.

---

## Why "trades are not fully showing" happens without a code change

| Symptom | Cause | Fix |
| --- | --- | --- |
| Trades: `No trades.` while All signals lists hundreds | `Trades from` = **LTP ledger** (real fills only), or the sizing cannot afford the quantity | Switch to **Backtest history**; see the sentence under the bar |
| Trades: one row per symbol | `Show` = **compact** | Switch to **full history** |
| Trades: `No trades` with a capital message | Fixed quantity × price exceeds Initial ₹ (1150 × ₹25,802 vs ₹10,00,000) | % of capital, Fixed ₹ 5000, or Quantity ~30 |
| No History view bar at all | Server serving an old template | Check the header build hash; reinstall and restart |

## Restoring after a revert

The current build is always recoverable from the installer (`Mahadev_Continuation_COMPLETE.command`) or by
checking out `Arena/` from the latest commit on `arena/602676f5-mahadev-core-output`.
