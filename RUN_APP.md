# Running the app locally, and checking an older branch

From your terminal: `(myenv) apple@MacBook-Pro mahadev core output %` — so your repo root is
`/Users/apple/Downloads/PK/visual studio/mahadev core output` and the app lives in `Arena/`.

---

## 1. Before you compare anything: know that `arena-3` == `main`

`arena-3` (`e961bd4`) is already merged into `main` (`16c2599`, PR #33). Both commits have the **same tree
hash** `25eca9a667e4a54fc94cfa3921646e7584077ac4`, and `git diff arena-3 main` is empty. Running `arena-3`
runs the same code you have on `main` right now — it cannot tell you anything new about "the previous version".

If what you actually want is **the version before today's Continuation work**, the commits to use are:

| Want to test | Commit | What it is |
| --- | --- | --- |
| Current state | `16c2599` | `main` / `arena-3` — has ⚙ per-symbol settings, scan progress, ledger only |
| Before `arena-3`'s work | `0e4f77d` | "Stop tracking macOS .DS_Store files" |
| Before the position-block merge | `b675a5d` | PR #31 — my branch's base commit |
| Fixes applied | side branch `arena/602676f5-mahadev-core-output` | History view bar, batched scans, sizing notes |

---

## 2. Run the app (any branch) — the short version

```bash
cd "/Users/apple/Downloads/PK/visual studio/mahadev core output"
source myenv/bin/activate          # your prompt already shows (myenv)

cd Arena
python app.py                      # serves http://127.0.0.1:8020
```

Open <http://127.0.0.1:8020/research/continuation> (that is the URL in your screenshot).

Stop it with `Ctrl+C` in that terminal. If the port is stuck:

```bash
lsof -ti :8020 | xargs kill -9
```

---

## 3. Check an older commit safely (no branch switching, nothing lost)

Use a **separate worktree** so your `main` checkout is never disturbed and no stash juggling is needed:

```bash
cd "/Users/apple/Downloads/PK/visual studio/mahadev core output"

# 1) is arena-3 identical to main? (already answered: yes)
git fetch origin
git diff --stat arena-3 origin/main        # prints nothing => identical

# 2) put any older commit in its own folder, e.g. the state before arena-3
git worktree add ../check-old 0e4f77d

# 3) run it from that folder, in a second terminal, on a second port
cd ../check-old/Arena
PORT=8021 python app.py        # if app.py ignores PORT, see below
```

`app.py` must listen on a different port than the running instance, otherwise you will be looking at the old
process. Check how it is configured:

```bash
grep -n "8020\|app.run" Arena/app.py
```

If the port is hard-coded, either stop the first server (`Ctrl+C` / `lsof -ti :8020 | xargs kill -9`) before
starting the second, or edit that one line in the throwaway worktree only.

Open <http://127.0.0.1:8021/research/continuation> in a **new incognito window** — a normal window will reuse
cached JS/localStorage from the first app, which makes an old build look like a new one.

When finished:

```bash
cd "/Users/apple/Downloads/PK/visual studio/mahadev core output"
git worktree remove ../check-old
```

Nothing is committed, nothing is switched, your stash list and `main` stay exactly as they are.

---

## 4. How to tell which build a browser tab is showing

There are two independent tells:

1. **Header build stamp** (only in builds that include it): next to `local`, e.g. `build bd51b494-2026-12-12 11:59`.
   The hash is of `Arena/templates/research_backtest.html`.
   ```bash
   shasum -a 256 Arena/templates/research_backtest.html | cut -c1-8
   ```
   The first 8 characters must match the stamp.
2. **The Trades block header**: `Trades · latest per symbol` = old build; `Trades · all symbols · full history ·
   BACKTEST HISTORY` = new build.

Also useful: `grep -c continuationHistoryScopeBar Arena/templates/research_backtest.html` — `0` means that
checkout does not contain the fix at all.

---

## 5. Checking the Python environment before blaming the code

```bash
cd Arena
python -c "import flask, pandas, numpy; print('ok')"
python -m unittest discover -s . -p 'test_*.py' -q     # ~50 s, must end with OK
```

If imports fail, the venv you activated is not the one with `requirements.txt` installed:

```bash
python -m pip install -r Arena/requirements.txt
```

---

## 6. Common traps seen in this session

| Symptom | Cause | Fix |
| --- | --- | --- |
| Page looks unchanged after editing files | Flask process started before the edit, templates cached | restart `python app.py`, then hard-refresh (Cmd+Shift+R) |
| Two servers fighting for 8020 | an old `python app.py` still running | `lsof -ti :8020 \| xargs kill -9` |
| Old build still shown in a normal tab | localStorage + browser cache | use an incognito window |
| `git switch` refuses | uncommitted edits | `git stash push -u -m wip`, or use `git worktree` as in section 3 |
| `arena-3` shows no difference from `main` | they are the same commit tree | expected — use a different commit as in section 1 |
