#!/usr/bin/env bash
# leak-scan.sh BASE [PR_BODY_FILE] [PR_TITLE]
# Scans EVERY commit reachable from HEAD but not BASE (including merged sub-branches),
# all changed file paths, commit messages, branch name, optional PR title, and optional PR body:
#   1. AI/tool attribution patterns (metadata, paths, and added lines only)
#   2. Optional local private denylist (~/.gemini/config/private-denylist.txt, 1 regex/line)
# Fails closed on missing PR_BODY_FILE, git error, or invalid regex; reports ONLY entry numbers.
set -euo pipefail
export LC_ALL=C

BASE=${1:-main}
PR_BODY=${2:-}
PR_TITLE=${3:-}
# When HOME is unset, `~` still is the home directory of the account, so the denylist keeps applying.
if [ -n "${HOME+x}" ]; then DENYLIST=$HOME; else DENYLIST=~; fi
DENYLIST="$DENYLIST/.gemini/config/private-denylist.txt"

if [ -n "$PR_BODY" ] && [ ! -f "$PR_BODY" ]; then
  echo "LEAK_FAIL: PR body file not found: $PR_BODY" >&2
  exit 1
fi

if git rev-parse --verify "origin/$BASE^{commit}" >/dev/null 2>&1; then
  RANGE="origin/$BASE..HEAD"
else
  RANGE="$BASE..HEAD"
fi
BRANCH=$(git branch --show-current 2>/dev/null || echo "")

TMP_PATCH=$(mktemp "${TMPDIR:-/tmp}/leak-patch.XXXXXX") || { echo "LEAK_FAIL: mktemp failed" >&2; exit 1; }
TMP_ADDED=$(mktemp "${TMPDIR:-/tmp}/leak-added.XXXXXX") || { rm -f "$TMP_PATCH"; echo "LEAK_FAIL: mktemp failed" >&2; exit 1; }
TMP_META=$(mktemp "${TMPDIR:-/tmp}/leak-meta.XXXXXX") || { rm -f "$TMP_PATCH" "$TMP_ADDED"; echo "LEAK_FAIL: mktemp failed" >&2; exit 1; }
trap 'rm -f "$TMP_PATCH" "$TMP_ADDED" "$TMP_META"' EXIT

{
  printf '%s\n' "$BRANCH"
  [ -z "$PR_TITLE" ] || printf '%s\n' "$PR_TITLE"
  git -c core.quotePath=false log --no-color --format='%B' "$RANGE"
  git -c core.quotePath=false log --no-color --name-only --no-renames --cc --format='' "$RANGE"
  if [ -n "$PR_BODY" ]; then
    cat "$PR_BODY"
  fi
} >"$TMP_META"

# Scan every commit in RANGE (including merged sub-branches; --cc avoids re-flagging base merges).
# Fail closed if git fails; only grep rc=1 (no added lines) is harmless.
git -c core.quotePath=false log --no-color --no-ext-diff --no-textconv --text -p --cc --format='' "$RANGE" >"$TMP_PATCH"

awk '
  /^\+\+\+ (b\/|"b\/|\/dev\/null)/ { next }
  /^\+/ { print }
' "$TMP_PATCH" >"$TMP_ADDED"

hits=0

# 1. AI / tool attribution guard (constructed from fragments so this script does not match itself)
CO_AUTH='Co-Authored-''By:'
GEN_BY='Generated (with|by).*(Clau''de|Gem''ini|Antigrav''ity)'
ATTR_PAT="(${CO_AUTH}.*(Clau""de|Anthro""pic|Gem""ini|Antigrav""ity|Open""AI|Copi""lot)|${GEN_BY}|noreply@anthro""pic\\.com)"

for target in "$TMP_META" "$TMP_ADDED"; do
  rc=0
  grep -Eiq -- "$ATTR_PAT" "$target" 2>/dev/null || rc=$?
  if [ "$rc" -eq 0 ]; then
    echo "LEAK_FAIL: AI/tool attribution pattern detected in commits, added lines, paths, or PR metadata" >&2
    hits=$((hits + 1))
    break
  elif [ "$rc" -ge 2 ]; then
    echo "LEAK_FAIL: internal attribution regex error" >&2
    exit 1
  fi
done

# 2. Optional private denylist (fails closed on invalid regex; reports entry line number only)
if [ -f "$DENYLIST" ]; then
  line_no=0
  while IFS= read -r pattern || [ -n "$pattern" ]; do
    line_no=$((line_no + 1))
    case "$pattern" in
      ''|'#'*) continue ;;
    esac
    matched=0
    for target in "$TMP_META" "$TMP_ADDED"; do
      rc=0
      grep -Eiq -- "$pattern" "$target" 2>/dev/null || rc=$?
      if [ "$rc" -eq 0 ]; then
        matched=1
        break
      elif [ "$rc" -ge 2 ]; then
        echo "LEAK_FAIL: invalid regex in private-denylist entry #$line_no" >&2
        hits=$((hits + 1))
        matched=0
        break
      fi
    done
    if [ "$matched" -eq 1 ]; then
      echo "LEAK_FAIL: matched private-denylist entry #$line_no (rewrite history; do not add a cleanup commit)" >&2
      hits=$((hits + 1))
    fi
  done <"$DENYLIST"
fi

if [ "$hits" -gt 0 ]; then
  exit 1
fi
echo "LEAK_SCAN_OK"
