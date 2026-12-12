#!/usr/bin/env bash
# Apply the Continuation fixes from the fix branch onto the branch you are on.
#
#   bash apply_continuation_fixes.sh            # apply
#   bash apply_continuation_fixes.sh --check    # only verify, change nothing
#   bash apply_continuation_fixes.sh --undo     # revert the applied files
#
# It only touches these nine files, copies them straight out of the fix branch
# (no merge, no rebase), and never commits.
set -euo pipefail

BRANCH="arena/602676f5-mahadev-core-output"
EXPECTED_TEMPLATE_SHA="bd51b494186aece00e280535f3edfaccc9838679208ecc6dd835c87dab4a5699"

FILES=(
  "Arena/indicators/common.py"
  "Arena/live_engine.py"
  "Arena/paper_engine.py"
  "Arena/research_backtest.py"
  "Arena/research_continuation.py"
  "Arena/research_data.py"
  "Arena/research_routes.py"
  "Arena/templates/research_backtest.html"
  "Arena/templates/research_base.html"
)

MODE="${1:-apply}"
MODE="${MODE#--}"

cd "$(git rev-parse --show-toplevel)"

current=$(git branch --show-current)
echo "Repository : $(pwd)"
echo "Branch     : ${current:-<detached>}"
echo "Mode       : $MODE"
echo

if [ "$current" = "main" ] && [ "$MODE" = "apply" ]; then
  echo "You are on main. That is allowed but not recommended: create a branch first so main stays clean."
  echo "  git switch -c fix/continuation-history"
  echo
  read -r -p "Continue applying onto main anyway? [y/N] " answer
  case "$answer" in y|Y) ;; *) echo "Aborted. Nothing changed."; exit 1 ;; esac
fi

echo "Fetching $BRANCH …"
git fetch -q origin "$BRANCH"

if [ "$MODE" = "check" ]; then
  sha=$(git show "origin/$BRANCH:Arena/templates/research_backtest.html" | sha256sum | cut -d' ' -f1)
  echo "fix-branch template sha256 : $sha"
  [ "$sha" = "$EXPECTED_TEMPLATE_SHA" ] && echo "OK: matches the verified build" || echo "WARN: differs from the verified build"
  echo
  echo "Files that would change:"
  for f in "${FILES[@]}"; do
    if git diff --quiet -- "$f" 2>/dev/null && [ -f "$f" ]; then
      same=$(git show "origin/$BRANCH:$f" | cmp -s - "$f" && echo yes || echo no)
      echo "  $f  (already identical: $same)"
    else
      echo "  $f"
    fi
  done
  exit 0
fi

if [ "$MODE" = "undo" ]; then
  git checkout -- "${FILES[@]}"
  echo "Reverted the nine files to this branch's committed version."
  git status --short
  exit 0
fi

if [ -n "$(git status --porcelain)" ]; then
  echo "Working tree is not clean. Commit or stash first:"
  git status --short
  exit 1
fi

for f in "${FILES[@]}"; do
  git show "origin/$BRANCH:$f" > "$f"
  echo "updated $f"
done

echo
sha=$(sha256sum Arena/templates/research_backtest.html | cut -d' ' -f1)
echo "template sha256 : $sha"
if [ "$sha" = "$EXPECTED_TEMPLATE_SHA" ]; then
  echo "OK: matches the verified build."
else
  echo "WARN: unexpected content — expected $EXPECTED_TEMPLATE_SHA"
fi
echo
echo "Next:"
echo "  1. restart the app server"
echo "  2. hard-refresh the Continuation page (Ctrl+Shift+R / Cmd+Shift+R)"
echo "  3. the header must show 'build ${sha:0:8}-…' next to 'local'"
echo "     If it does not, the server is reading templates from somewhere else."
echo
echo "Changed files:"
git status --short
echo
echo "Keep or discard:"
echo "  git commit -am \"Continuation: full history view, batched scans, sizing notes\""
echo "  bash apply_continuation_fixes.sh --undo"
