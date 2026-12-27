#!/usr/bin/env bash
# ship-gate.sh [--slice SLICE_JSON] [--local-only] BASE RECEIPT [PR_BODY_FILE] [PR_TITLE]
# Exit 0 = safe to push; Exit 1 = REJECT;
# Exit 75 = HOLD (active main-broken.json, open circuit breaker of this branch, slice or repository, or file
# overlap with an open PR).
# Auto-logs gate verdicts to repo-local & global ship_events.jsonl.
set -euo pipefail

usage() {
  echo "Usage: ship-gate.sh [--slice SLICE_JSON] [--local-only] BASE RECEIPT [PR_BODY_FILE] [PR_TITLE]" >&2
  exit 64
}

SLICE_FILE=''
LOCAL_ONLY=0
POSITIONAL=()
while [ $# -gt 0 ]; do
  case "$1" in
    --slice)
      [ $# -ge 2 ] || usage
      SLICE_FILE=$2; shift 2 ;;
    --local-only)
      LOCAL_ONLY=1; shift ;;
    -*)
      usage ;;
    *)
      POSITIONAL+=("$1"); shift ;;
  esac
done

[ ${#POSITIONAL[@]} -ge 2 ] && [ ${#POSITIONAL[@]} -le 4 ] || usage
BASE=${POSITIONAL[0]}
RECEIPT=${POSITIONAL[1]}
PR_BODY=${POSITIONAL[2]:-}
PR_TITLE=${POSITIONAL[3]:-}

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
# shellcheck source=forge.sh
. "$SCRIPT_DIR/forge.sh"

PLUGIN_ROOT=$(cd "$SCRIPT_DIR/../../.." && pwd -P)
SLICE_CHECK="$PLUGIN_ROOT/skills/claude-collab/scripts/slice-check.py"
PLUGIN_JSON=''
for candidate in \
  "$PLUGIN_ROOT/plugin.json" \
  "$PLUGIN_ROOT/.antigravity-plugin/plugin.json" \
  "$PLUGIN_ROOT/.claude-plugin/plugin.json" \
  "$PLUGIN_ROOT/.codex-plugin/plugin.json"; do
  if [ -f "$candidate" ]; then
    PLUGIN_JSON=$candidate
    break
  fi
done
PLUGIN_VER=$([ -n "$PLUGIN_JSON" ] && jq -r '.version // "unknown"' "$PLUGIN_JSON" 2>/dev/null || echo "unknown")
STATE_DIR="${AHOO_SWARM_STATE_DIR:-${HOME:+$HOME/.gemini/config/state/ahoo-claude-swarm}}"
GITDIR=$(git rev-parse --path-format=absolute --git-common-dir)
REPO_NAME=$(basename "$(dirname "$GITDIR")")
BRANCH=$(git branch --show-current 2>/dev/null || echo "")

log_event() {
  [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != "1" ] || return 0
  ev=$1; reason=$2; t_sha=${3:-}; p_id=${4:-}
  ts=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
  line=$(jq -nc --arg ts "$ts" --arg ver "$PLUGIN_VER" --arg repo "$REPO_NAME" \
    --arg br "${BRANCH:-detached}" --arg ev "$ev" --arg r "$reason" --arg t "$t_sha" --arg p "$p_id" \
    '{ts:$ts, plugin_version:$ver, repo:$repo, branch:$br, event:$ev, reason:$r, tree:$t, patch_id:$p}')
  mkdir -p "$GITDIR/collab/telemetry" 2>/dev/null || true
  printf '%s\n' "$line" >>"$GITDIR/collab/telemetry/ship_events.jsonl" 2>/dev/null || true
  if [ -n "$STATE_DIR" ]; then
    mkdir -p "$STATE_DIR" 2>/dev/null || true
    printf '%s\n' "$line" >>"$STATE_DIR/ship_events.jsonl" 2>/dev/null || true
  fi
}

[ -n "$BRANCH" ] || { log_event "REJECT" "detached_head"; echo "REJECT: detached HEAD; checkout a feature branch first" >&2; exit 1; }
DEFAULT_BRANCH=$(git symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed 's|^origin/||' || echo "")
if [ "$BRANCH" = "$BASE" ] || { [ -n "$DEFAULT_BRANCH" ] && [ "$BRANCH" = "$DEFAULT_BRANCH" ]; }; then
  log_event "REJECT" "push_to_base_branch"
  echo "REJECT: refusing to ship directly from base/default branch '$BRANCH'" >&2
  exit 1
fi

[ -f "$RECEIPT" ] || { log_event "REJECT" "missing_receipt"; echo "REJECT: receipt not found: $RECEIPT" >&2; exit 1; }
[ -z "$(git status --porcelain)" ] || { log_event "REJECT" "dirty_worktree"; echo "REJECT: working tree is dirty" >&2; exit 1; }

if [ -n "$SLICE_FILE" ] && [ ! -f "$SLICE_FILE" ]; then
  log_event "REJECT" "missing_slice_file"
  echo "REJECT: slice file not found: $SLICE_FILE" >&2
  exit 1
fi

up="origin/$BASE"
if [ "$LOCAL_ONLY" = 1 ]; then
  git fetch -q origin "$BASE" 2>/dev/null || echo "NOTE: --local-only skipped offline/missing-origin fetch for $BASE" >&2
  if ! git rev-parse --verify --quiet "$up" >/dev/null; then
    if git rev-parse --verify --quiet "$BASE" >/dev/null; then
      up="$BASE"
    else
      log_event "REJECT" "missing_base_ref"
      echo "REJECT: neither origin/$BASE nor local branch $BASE exists" >&2
      exit 1
    fi
  fi
else
  git fetch -q origin "$BASE"
fi

mb=$(git merge-base "$up" HEAD)
tree=$(git rev-parse 'HEAD^{tree}')
pid=$(git diff "$mb" HEAD | git patch-id --verbatim | awk '{print $1}')

# 1. Verify machine-readable review receipt binds to this exact tree or verbatim patch-id.
# The circuit breaker did not count a synthetic run (AHOO_SWARM_NO_TELEMETRY=1), so its receipt approves nothing.
if ! jq -e --arg t "$tree" --arg p "$pid" '
  (.role == "review" or .role == "rereview")
  and .status == "ok"
  and .verdict == "approved"
  and .open_blocking == 0
  and (.tree == $t or .patch_id == $p)
  and ((.circuit_breaker.synthetic // false) | not)
' "$RECEIPT" >/dev/null; then
  log_event "REJECT" "invalid_or_unbound_receipt" "$tree" "$pid"
  echo "REJECT: no valid approved, non-synthetic review receipt bound to current tree ($tree) or verbatim patch-id ($pid)" >&2
  exit 1
fi

# 2. Verify conflict-free merge-tree against latest base ref
if ! git merge-tree --write-tree "$up" HEAD >/dev/null 2>&1; then
  log_event "REJECT" "merge_tree_conflict" "$tree" "$pid"
  echo "REJECT: merge conflicts against $up" >&2
  exit 1
fi

# 3. Scan every commit patch, messages, branch, PR title, and PR body for leaks.
# leak-scan.sh reads the private denylist below $HOME. When HOME is unset, `~` still is the home directory of the
# account, so the denylist keeps applying.
if [ -n "${HOME+x}" ]; then LEAK_HOME=$HOME; else LEAK_HOME=~; fi
if ! HOME="$LEAK_HOME" "$SCRIPT_DIR/leak-scan.sh" "$BASE" "$PR_BODY" "$PR_TITLE" >/dev/null; then
  log_event "REJECT" "leak_scan_failed" "$tree" "$pid"
  exit 1
fi

# 3B. Enforce slice.json allowed_paths / forbidden_paths via shared slice-check.py when --slice is supplied
if [ -n "$SLICE_FILE" ]; then
  slice_rc=0
  git -c core.quotePath=false diff --no-renames --name-only -z "$mb" HEAD \
    | python3 "$SLICE_CHECK" check-stdin "$SLICE_FILE" || slice_rc=$?
  if [ "$slice_rc" -ne 0 ]; then
    log_event "REJECT" "slice_scope_violation" "$tree" "$pid"
    exit 1
  fi
fi

# 4. Respect repo-local MAIN-BROKEN circuit breaker unless explicitly shipping the P0 unblock PR.
# If main-broken.json declares a non-empty .base (normalized by stripping refs/heads/, refs/remotes/origin/,
# or origin/), hold only pushes targeting that base; otherwise hold all bases.
if [ -f "$GITDIR/collab/main-broken.json" ] && [ "${AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX:-0}" != "1" ]; then
  mb_base_raw=$(jq -r '.base // ""' "$GITDIR/collab/main-broken.json" 2>/dev/null || echo "")
  mb_base_norm=$(printf '%s' "$mb_base_raw" | sed -E 's|^refs/heads/||; s|^refs/remotes/origin/||; s|^origin/||')
  base_norm=$(printf '%s' "$BASE" | sed -E 's|^refs/heads/||; s|^refs/remotes/origin/||; s|^origin/||')
  if [ -z "$mb_base_norm" ] || [ "$mb_base_norm" = "$base_norm" ]; then
    log_event "HOLD" "main_broken" "$tree" "$pid"
    echo "HOLD: base '$BASE' is marked broken ($GITDIR/collab/main-broken.json); pass AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1 only for the surgical P0 unblock PR"
    cat "$GITDIR/collab/main-broken.json"
    exit 75
  else
    echo "NOTE: main-broken.json targets base '$mb_base_norm'; skipping hold for base '$base_norm'" >&2
  fi
fi

# 4B. Respect open circuit breakers of this branch, slice or repository, under --local-only as well.
# AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX does not waive them. A breaker of level "directive" does not hold; a state that
# cannot be evaluated does.
CB="$PLUGIN_ROOT/skills/claude-collab/scripts/circuit-breaker.py"
REPO=$(git rev-parse --show-toplevel)
SLICE_ID=''
if [ -n "$SLICE_FILE" ]; then
  SLICE_ID=$(jq -r '.slice_id // ""' "$SLICE_FILE" 2>/dev/null || echo "")
fi
if [ -d "$GITDIR/collab/breakers" ]; then
  cb_rc=0
  python3 -B -I -S "$CB" gate --gitdir "$GITDIR" --cwd "$REPO" --branch "$BRANCH" --slice "$SLICE_ID" || cb_rc=$?
  if [ "$cb_rc" -ne 0 ]; then
    log_event "HOLD" "circuit_breaker" "$tree" "$pid"
    if [ "$cb_rc" -ne 75 ]; then
      echo "HOLD: circuit breaker check failed (exit $cb_rc)"
    fi
    exit 75
  fi
fi

# 5. Check file overlap across up to 500 open PRs on GitHub (`gh`) or Gitea (`gt`), skipped only under --local-only.
# Explicitly fail closed if forge detection or PR listing fails (never rely on errexit inside $(...)).
if [ "$LOCAL_ONLY" = 0 ]; then
  if ! FORGE=$(forge_detect); then
    log_event "REJECT" "forge_detect_failed" "$tree" "$pid"
    exit 1
  fi
  mine=$(git -c core.quotePath=false diff --no-renames --name-only -z "$mb" HEAD | jq -Rs 'split("\u0000") | map(select(length > 0))')
  if ! hits=$(forge_open_pr_overlaps "$FORGE" "$BASE" "$BRANCH" "$mine"); then
    log_event "REJECT" "forge_api_failed" "$tree" "$pid"
    echo "REJECT: failed to query open PRs on forge '$FORGE'" >&2
    exit 1
  fi
  if [ -n "$hits" ]; then
    log_event "HOLD" "open_pr_overlap" "$tree" "$pid"
    printf 'HOLD\n%s\n' "$hits"
    exit 75
  fi
fi

log_event "GATE_OK" "clear" "$tree" "$pid"
echo "SHIP_GATE_OK tree=$tree patch_id=$pid"
