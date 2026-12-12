# Getting off `arena-4` and onto `main` — and how to keep today's fixes without a merge

You are on `arena-4` (4 commits / 4 PRs, see `arena-4` in your status bar). `main` is already up to date at
`16c2599` (Merge PR #33). Nothing here requires merging anything, and nothing on `main` changes.

---

## Step 0 — see where you are (nothing is modified yet)

```bash
cd ~/mahadev-core-output
git status
git branch --show-current        # prints arena-4
git log --oneline -5
```

If `git status` lists modified files, save them first:

```bash
git stash push -u -m "arena-4 work in progress"
```

---

## Step 1 — leave `arena-4` and be on `main` (no merge, no pull needed)

Do **not** merge or delete `arena-4` while you might still want it. Just switch:

```bash
git switch main
git status
```

**If it refuses** with `error: Your local changes … would be overwritten`:

```bash
git stash push -u -m "wip on arena-4"
git switch main
```

**If it refuses** with `error: you need to resolve your current index first`:

```bash
git reset --hard          # ONLY if you do not need the uncommitted work
git switch main
```

Then make sure your copy of `main` is the latest. `main` is at `16c2599` now, so this usually does nothing:

```bash
git fetch origin
git pull --ff-only origin main
# "Already up to date." is the expected answer
```

`--ff-only` is important: it can never create a merge commit and can never touch `arena-4`.

Keep `arena-4` around, just stop working on it:

```bash
git branch            # confirm: * main  /  arena-4
```

To delete it later, once you are sure: `git branch -d arena-4` (local only) and
`git push origin --delete arena-4` (remote).

---

## Step 2 — get the Continuation fixes onto `main` WITHOUT a merge

`main` and the fix branch (`arena/602676f5-mahadev-core-output`, 18 commits) have diverged, so plain
`git merge` would create a merge commit — exactly what you do not want. Two clean alternatives.

### Option 1 — no git at all: use the installer (recommended, simplest)

The installer already contains the finished app as one self-extracting zip. Copy the current file onto the
`main` checkout and run it:

```bash
# with `main` checked out
ls -l Mahadev_Continuation_COMPLETE.command    # 41 entries, sha256 4a5a626f…
bash Mahadev_Continuation_COMPLETE.command
```

It overwrites the app files in place; `git status` on `main` then shows them as modified working-tree changes.
No branch, no merge, no PR. Commit them on `main` only if you want history:

```bash
git add -A Arena
git commit -m "Continuation: full history view, batched scans, sizing explanation"
```

### ⚠️ Read this before using Option 2

`main` is at `16c2599` and already contains its own newer Continuation work. The nine files below were
verified **against that exact commit** on 2026-12-12:

| Check | Result |
| --- | --- |
| `research_backtest.run()` — trades, metrics, candles, event counts, 4 sizing modes | **identical to `main`** (byte-for-byte JSON) |
| `heikin_ashi()` — 3,000 bars, 4 OHLC columns | **identical hash** to `main` |
| `main`'s own test suite with these 9 files in place | **passes** (24 tests) |

The only `main` code these files replace is exactly the code they supersede (the hidden
`#continuationTradeHistoryPicker`, the ledger-only `continuationPortfolioDecorateTrades`, the per-bar
`candles_out` loop, the old iterative `heikin_ashi`, the `preserve = True` local, and missing trailing
newlines). No `main` feature is dropped — `continuationSymbolRows`, ⚙ Own settings, `continuationScanProgress`
and `continuationLatestBySymbol` all remain.

### Option 2 — copy just the files that matter, from the fix branch

Switching to another branch is not needed; `git show` reads any commit. These are all the functional files
that differ from `main` (the `*_FULL` / `FULL_*` files are byte-identical copies for viewing and can be skipped):

```bash
# still on main
B=origin/arena/602676f5-mahadev-core-output
for f in \
  Arena/indicators/common.py \
  Arena/live_engine.py \
  Arena/paper_engine.py \
  Arena/research_backtest.py \
  Arena/research_continuation.py \
  Arena/research_data.py \
  Arena/research_routes.py \
  Arena/templates/research_backtest.html \
  Arena/templates/research_base.html ; do
  git show $B:$f > $f
  echo "updated $f"
done

git status            # review the 9 changed files
git diff --stat
```

Then restart your server, and hard-refresh the browser (Ctrl+Shift+R). The header must show a **new** build
hash — the current template hashes to `bd51b494`; the old one you were running was `d5f64658`.

Undo at any time, because these are uncommitted working-tree edits:

```bash
git restore Arena
```

---

## Don't copy these by hand (they are runtime data, not code)

From the divergence with `main`, these are live data files that the app rewrites while running. Copying them
from the fix branch would push your paper/setup state backwards:

```
web/data/*.json     (allocations, paper_trades, setup_state_cache, auto_state_cache, …)
*.json in the repo root (Nsr_trade_*, Sniper_trade_*, US_order_sent_*, …)
```

The nine files in Option 2 are the complete functional set — nothing else is needed.

---

## What you would be getting (so it is not a surprise)

| File | Change |
| --- | --- |
| `Arena/templates/research_backtest.html` | History view bar (Show: compact/full — **full is default**; Trades from: Backtest history / LTP ledger — **backtest is default**), ↺ Reset view defaults, expanded per-symbol signal list actually renders, scan progress + last-scan timing, per-symbol ⚙ settings via the left panel |
| `Arena/templates/research_base.html` | header build stamp (served-template hash + time) |
| `Arena/research_routes.py` | batched candle + quote prefetch, per-symbol scan progress, build stamp |
| `Arena/research_data.py` | `get_live_quotes()` — one multi-symbol request |
| `Arena/research_backtest.py` | vectorised `candles_out`, single-sentence `sizing_notes` |
| `Arena/research_continuation.py` | per-symbol overrides |
| `Arena/indicators/common.py` | exact-but-fast `heikin_ashi` (bit-identical output) |
| `Arena/live_engine.py`, `Arena/paper_engine.py` | restamped logic fingerprint for the above |

Skipping them means: one row per symbol in Trades (no full list), no per-symbol quantity editing, ~27s scans
instead of ~16.5s on 31 symbols, and no explanation when a trade is refused.

---

## If something goes wrong

| Symptom | Cause | Fix |
| --- | --- | --- |
| `git switch main` says local changes would be overwritten | uncommitted edits on `arena-4` | `git stash push -u -m wip`, switch, later `git stash pop` |
| `git pull` opens an editor asking for a merge message | someone passed a branch name, or no `--ff-only` | `:q!` then `git merge --abort`, run `git pull --ff-only origin main` |
| Page still shows old controls | server serving old templates | check header build hash; restart server; Ctrl+Shift+R |
| `git status` shows `web/data/*.json` modified | the app writes state while running | leave them alone (or `git restore web/data` if you want a clean tree) |
