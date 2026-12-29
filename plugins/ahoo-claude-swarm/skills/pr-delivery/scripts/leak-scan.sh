#!/usr/bin/env bash
# leak-scan.sh BASE [PR_BODY_FILE] [PR_TITLE]
# Scans EVERY commit reachable from HEAD but not BASE (including merged sub-branches): added lines,
# changed file paths, commit messages and identities, branch name, optional PR title and PR body:
#   1. AI/tool attribution patterns
#   2. Optional local private denylist (~/.gemini/config/private-denylist.txt, 1 regex/line)
#   3. Built-in secret detectors (no path is exempt)
#   4. Names of files that hold secrets (only a warning below test, fixture, example and docs directories)
# A finding that was reviewed is let through by its fingerprint in ~/.gemini/config/leak-allowlist.txt.
# This script collects what git has; the detectors are in leak-scan.py beside it.
# Prints LEAK_SCAN_OK and exits 0, or exits 1 with the findings on stderr. Fails closed on a missing
# PR_BODY_FILE, python3, leak-scan.py, env-hardening.sh or temp directory, a git error, an unreadable
# patch and an invalid regex. Never prints a secret, a denylist pattern or what one matched: only entry
# numbers, masks and fingerprints.
set -euo pipefail
export LC_ALL=C

fail() {
  echo "LEAK_FAIL: $1" >&2
  exit 1
}

# Not every PATH has a dirname.
case "$0" in
  */*) SCRIPT_DIR=${0%/*} ;;
  *) SCRIPT_DIR=. ;;
esac
SCRIPT_DIR=$(CDPATH='' cd -- "${SCRIPT_DIR:-/}" && pwd -P) || fail "cannot find the directory of leak-scan.sh"

ENV_HARDENING="$SCRIPT_DIR/env-hardening.sh"
[ -f "$ENV_HARDENING" ] && [ -r "$ENV_HARDENING" ] || fail "env-hardening.sh not found: $ENV_HARDENING"
# shellcheck source=env-hardening.sh
. "$ENV_HARDENING"

BASE=${1:-main}
PR_BODY=${2:-}
PR_TITLE=${3:-}

if ! command -v python3 >/dev/null 2>&1; then
  fail "python3 is required"
fi
LEAK_SCAN_PY="$SCRIPT_DIR/leak-scan.py"
[ -f "$LEAK_SCAN_PY" ] && [ -r "$LEAK_SCAN_PY" ] || fail "leak-scan.py not found: $LEAK_SCAN_PY"
if [ -n "$PR_BODY" ] && [ ! -f "$PR_BODY" ]; then
  fail "PR body file not found: $PR_BODY"
fi

# env-hardening.sh turns off replace refs, but not grafts, which cut commits out of the history that is scanned.
GITDIR=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null || echo "")
if [ -n "$GITDIR" ]; then
  REPLACED=$(git for-each-ref --count=1 refs/replace 2>/dev/null) || fail "git for-each-ref failed"
  if [ -n "$REPLACED" ] || [ -s "$GITDIR/info/grafts" ]; then
    fail "git replace refs or info/grafts present; remove them first"
  fi
fi

# The base by its full name: git takes a local branch or tag called origin/BASE for the short one first.
SHORT_BASE=$BASE
case "$BASE" in
  refs/heads/*) SHORT_BASE=${BASE#refs/heads/} ;;
  refs/remotes/origin/*) SHORT_BASE=${BASE#refs/remotes/origin/} ;;
  origin/*) SHORT_BASE=${BASE#origin/} ;;
esac
if git show-ref --verify --quiet "refs/heads/origin/$SHORT_BASE" \
  || git show-ref --verify --quiet "refs/tags/origin/$SHORT_BASE"; then
  fail "local ref origin/$SHORT_BASE shadows refs/remotes/origin/$SHORT_BASE"
fi
if git -c core.quotePath=false rev-parse --verify "refs/remotes/origin/$SHORT_BASE^{commit}" >/dev/null 2>&1; then
  RANGE="refs/remotes/origin/$SHORT_BASE..HEAD"
elif git -c core.quotePath=false rev-parse --verify "$BASE^{commit}" >/dev/null 2>&1; then
  RANGE="$BASE..HEAD"
else
  RANGE="$SHORT_BASE..HEAD"
fi
BRANCH=$(git -c core.quotePath=false branch --no-color --show-current) || fail "git branch failed"

TMP_DIR=$(mktemp -d "${TMPDIR:-/tmp}/leak-scan.XXXXXX") || fail "mktemp failed"
trap 'rm -rf "$TMP_DIR"' EXIT
TMP_PATCH="$TMP_DIR/patch"
TMP_COMMITS="$TMP_DIR/commits"
TMP_PATHS="$TMP_DIR/paths"
TMP_NAMES="$TMP_DIR/names"
TMP_META="$TMP_DIR/meta"
TMP_ADDED="$TMP_DIR/added"
TMP_SHALLOW_CHECK="$TMP_DIR/revisions"

# In a shallow clone the history ends early. When it ends within what is scanned, commits are missing that get pushed.
if [ -n "$GITDIR" ] && [ -s "$GITDIR/shallow" ]; then
  git rev-list "$RANGE" >"$TMP_SHALLOW_CHECK" || fail "git rev-list failed"
  shallow_rc=0
  grep -Fxq -f "$GITDIR/shallow" "$TMP_SHALLOW_CHECK" || shallow_rc=$?
  case "$shallow_rc" in
    0) fail "shallow_history_boundary" ;;
    1) ;;
    *) fail "grep failed (shallow history)" ;;
  esac
fi

# User configuration that would hide a part of the history or change the format that is parsed below.
PIN=(-c diff.relative=false -c diff.suppressBlankEmpty=false -c diff.submodule=short
  -c log.showRoot=true -c log.showSignature=false)

# --cc looks at merges too, without flagging again what they bring from the base.
git -c core.quotePath=false "${PIN[@]}" log --no-color --no-ext-diff --no-textconv --text -p --cc \
  --find-renames --src-prefix=a/ --dst-prefix=b/ --format='===LEAK_COMMIT=== %H' "$RANGE" -- \
  >"$TMP_PATCH" || fail "git log failed (patch)"
git -c core.quotePath=false "${PIN[@]}" log --no-color \
  --format='%x1e%H%n%an%n%ae%n%cn%n%ce%n%B' "$RANGE" -- \
  >"$TMP_COMMITS" || fail "git log failed (commit metadata)"
git -c core.quotePath=false "${PIN[@]}" log --no-color --name-only --no-renames --cc --format='' "$RANGE" -- \
  >"$TMP_PATHS" || fail "git log failed (changed paths)"
git -c core.quotePath=false "${PIN[@]}" log --no-color --diff-filter=ACR --name-only -z --find-renames --cc \
  --format='%x1e%H' "$RANGE" -- \
  >"$TMP_NAMES" || fail "git log failed (added files)"

# The detectors. They print what they find, and any other end than 0 is a failure.
rc=0
python3 -B -I -S "$LEAK_SCAN_PY" "$TMP_PATCH" "$TMP_COMMITS" "$TMP_PATHS" "$TMP_NAMES" "$TMP_META" "$TMP_ADDED" \
  "$BRANCH" "$PR_TITLE" "$PR_BODY" || rc=$?
if [ "$rc" -ne 0 ]; then
  exit 1
fi
echo "LEAK_SCAN_OK"
