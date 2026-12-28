#!/usr/bin/env bash
# ship.sh [--slice SLICE_JSON] BASE RECEIPT TITLE BODY_FILE [LABELS_CSV]
# Runs mandatory ship-gate.sh (fail-closed) -> single-push ready PR -> git ls-remote SHA check ->
# SHA-pinned/verified squash auto-merge (only when base branch enforces required status checks).
# Supports GitHub (`gh`) and Gitea (`gt`, https://about.gitea.com/products/gitea-cli/).
set -euo pipefail

usage() {
  echo "Usage: ship.sh [--slice SLICE_JSON] BASE RECEIPT TITLE BODY_FILE [LABELS_CSV]" >&2
  exit 64
}

SLICE_FILE=''
POSITIONAL=()
while [ $# -gt 0 ]; do
  case "$1" in
    --slice)
      [ $# -ge 2 ] || usage
      SLICE_FILE=$2; shift 2 ;;
    -*)
      usage ;;
    *)
      POSITIONAL+=("$1"); shift ;;
  esac
done

[ ${#POSITIONAL[@]} -ge 4 ] && [ ${#POSITIONAL[@]} -le 5 ] || usage
BASE=${POSITIONAL[0]}
RECEIPT=${POSITIONAL[1]}
TITLE=${POSITIONAL[2]}
BODY_FILE=${POSITIONAL[3]}
LABELS_CSV=${POSITIONAL[4]:-}

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
# shellcheck source=forge.sh
. "$SCRIPT_DIR/forge.sh"

PLUGIN_ROOT=$(cd "$SCRIPT_DIR/../../.." && pwd -P)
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

[ -f "$BODY_FILE" ] || { echo "ERROR: PR body file not found: $BODY_FILE" >&2; exit 64; }

# 1. Mandatory pre-push ship gate (approval of the receipt, merge-tree, leak-scan, slice scope, main-broken, circuit
# breakers, evidence of the acceptance gates, overlap queue).
# Preserves exit 75 (HOLD) and exit 1 (REJECT) without pushing. What is pushed afterwards is the commit pinned here, to
# the branch pinned here.
PIN_SHA=$(git rev-parse HEAD)
PIN_TREE=$(git rev-parse 'HEAD^{tree}')
PIN_BRANCH=$(git branch --show-current 2>/dev/null || echo "")
gate_args=()
[ -z "$SLICE_FILE" ] || gate_args+=(--slice "$SLICE_FILE")
gate_args+=("$BASE" "$RECEIPT" "$BODY_FILE" "$TITLE")
gate_rc=0
"$SCRIPT_DIR/ship-gate.sh" "${gate_args[@]}" || gate_rc=$?
if [ "$gate_rc" -ne 0 ]; then
  exit "$gate_rc"
fi

LOCAL_SHA=$(git rev-parse HEAD)
TREE=$(git rev-parse 'HEAD^{tree}')
BRANCH=$(git branch --show-current 2>/dev/null || echo "")
if ! { [ "$LOCAL_SHA" = "$PIN_SHA" ] && [ "$TREE" = "$PIN_TREE" ] && [ "$BRANCH" = "$PIN_BRANCH" ]; }; then
  echo "ERROR: HEAD moved during ship-gate.sh (pinned $PIN_SHA on '$PIN_BRANCH', now $LOCAL_SHA on '$BRANCH'); aborting push" >&2
  exit 1
fi

FORGE=$(forge_detect)

# 2. Push once, and no other commit than the one that passed. git sets no upstream for a push by commit, whatever -u
# says, so that follows by itself.
git push -u origin "$PIN_SHA:refs/heads/$PIN_BRANCH"
git branch -q --set-upstream-to="origin/$PIN_BRANCH" "$PIN_BRANCH" >/dev/null 2>&1 || true

# 3. Verify that the remote head is the pinned commit via git ls-remote
REMOTE_SHA=$(git ls-remote origin "refs/heads/$PIN_BRANCH" | awk '{print $1}')
if [ "$REMOTE_SHA" != "$PIN_SHA" ]; then
  echo "ERROR: remote SHA ($REMOTE_SHA) != local SHA ($PIN_SHA)" >&2
  exit 1
fi

# 4. Open ready PR (auto-merge OFF)
pr_info=$(forge_create_pr "$FORGE" "$BASE" "$PIN_BRANCH" "$TITLE" "$BODY_FILE" "$LABELS_CSV")
PR_NUM=$(printf '%s\n' "$pr_info" | awk -F '\t' '{print $1}')
PR_URL=$(printf '%s\n' "$pr_info" | awk -F '\t' '{print $2}')

# 5. Enable auto-merge ONLY when we can positively verify that the base branch enforces required status checks.
repo_slug=$(forge_repo_slug "$FORGE")
read -r has_required_checks checks_determined <<<"$(forge_check_required_checks "$FORGE" "$BASE" "$repo_slug")"

merge_mode="open_manual"
merge_failed=0
if [ "$has_required_checks" -eq 1 ]; then
  if merge_mode=$(forge_enable_auto_merge "$FORGE" "$PR_NUM" "$REMOTE_SHA"); then
    :
  else
    merge_mode="auto_merge_failed"
    merge_failed=1
  fi
elif [ "$checks_determined" -eq 1 ]; then
  echo "NOTE: base branch '$BASE' has no required status checks; left PR #$PR_NUM open without --auto to prevent merging before CI completes." >&2
else
  echo "NOTE: could not verify required status checks on '$BASE' (insufficient permissions or API unavailable); left PR #$PR_NUM open without --auto." >&2
fi

# Prints slice_id or tier of a slice.json or receipt.json, else what the circuit breaker routed; nothing when neither is set.
slice_field() {
  local field=$1 file=$2
  [ -n "$file" ] && [ -f "$file" ] || return 0
  jq -r --arg field "$field" '
    [(.[$field], (.circuit_breaker | objects | .routing | objects | .[$field]))
      | strings | select(. != "" and ($field != "tier" or . != "unspecified"))][0] // ""
  ' "$file" 2>/dev/null || true
}

if [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != "1" ]; then
  TS=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
  # Each field for itself: --slice, else the slice that this branch ships under, else the receipt (as in ship-gate.sh).
  CB="$PLUGIN_ROOT/skills/claude-collab/scripts/circuit-breaker.py"
  REPO=$(git rev-parse --show-toplevel)
  ACTIVE_BASE=$BASE
  if git rev-parse --verify --quiet "origin/$BASE" >/dev/null; then
    ACTIVE_BASE="origin/$BASE"
  fi
  ACTIVE=$(python3 -B -I -S "$CB" active-slice --gitdir "$GITDIR" --cwd "$REPO" --branch "$PIN_BRANCH" --base "$ACTIVE_BASE" 2>/dev/null || echo "")
  FOUND_SLICE_ID=$(printf '%s' "$ACTIVE" | jq -r '(.slice_id // "") | if type == "string" and . != "" then . else "" end' 2>/dev/null || echo "")
  FOUND_TIER=$(printf '%s' "$ACTIVE" | jq -r '(.tier // "") | if type == "string" and . != "" and . != "unspecified" then . else "" end' 2>/dev/null || echo "")
  SLICE_ID=$(slice_field slice_id "$SLICE_FILE")
  [ -n "$SLICE_ID" ] || SLICE_ID=$FOUND_SLICE_ID
  [ -n "$SLICE_ID" ] || SLICE_ID=$(slice_field slice_id "$RECEIPT")
  SLICE_TIER=$(slice_field tier "$SLICE_FILE")
  [ -n "$SLICE_TIER" ] || SLICE_TIER=$FOUND_TIER
  [ -n "$SLICE_TIER" ] || SLICE_TIER=$(slice_field tier "$RECEIPT")
  : "${SLICE_TIER:=unspecified}"
  line=$(jq -nc --arg ts "$TS" --arg ver "$PLUGIN_VER" --arg repo "$REPO_NAME" --arg forge "$FORGE" \
    --arg br "$PIN_BRANCH" --arg sha "$REMOTE_SHA" --arg tree "$TREE" --arg mode "$merge_mode" --argjson pr "$PR_NUM" \
    --arg sid "$SLICE_ID" --arg tier "$SLICE_TIER" \
    '{ts:$ts, plugin_version:$ver, repo:$repo, forge:$forge, branch:$br, event:"SHIPPED", pr:$pr, sha:$sha, tree:$tree, merge_mode:$mode, slice_id:$sid, tier:$tier}')
  mkdir -p "$GITDIR/collab/telemetry" 2>/dev/null || true
  printf '%s\n' "$line" >>"$GITDIR/collab/telemetry/ship_events.jsonl" 2>/dev/null || true
  if [ -n "$STATE_DIR" ]; then
    mkdir -p "$STATE_DIR" 2>/dev/null || true
    printf '%s\n' "$line" >>"$STATE_DIR/ship_events.jsonl" 2>/dev/null || true
  fi
fi

if [ "$merge_failed" -eq 1 ]; then
  echo "ERROR: PR #$PR_NUM opened ($PR_URL) but enabling auto-merge failed; mode=$merge_mode" >&2
  exit 1
fi

echo "SHIPPED pr=#$PR_NUM sha=$REMOTE_SHA mode=$merge_mode forge=$FORGE url=$PR_URL"

# 6. Best effort: join the PRs that merged recently with the local telemetry. The PR is out, so nothing here may fail,
# print, or hold the caller up: the sync gets 15 s, and leaves a held lock to the sync that holds it. It runs in the
# foreground, so that no lock and no process outlives this script.
if [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != "1" ] && [ "${AHOO_SWARM_SKIP_POST_SHIP_SYNC:-0}" != "1" ]; then
  SYNC_SCRIPT="$PLUGIN_ROOT/skills/swarm-coordination/scripts/sync-outcomes.sh"
  if [ -x "$SYNC_SCRIPT" ]; then
    sync_timeout=${AHOO_SWARM_POST_SHIP_SYNC_TIMEOUT:-15}
    number_re='^[0-9]+(\.[0-9]+)?$'
    # `timeout 0` would wait forever.
    [[ $sync_timeout =~ $number_re && $sync_timeout == *[1-9]* ]] || sync_timeout=15
    TIMEOUT_BIN=$(command -v timeout 2>/dev/null || command -v gtimeout 2>/dev/null || echo '')
    (
      export AHOO_SWARM_SYNC_LOCK_TRIES="${AHOO_SWARM_SYNC_LOCK_TRIES:-1}"
      if [ -n "$TIMEOUT_BIN" ]; then
        exec "$TIMEOUT_BIN" -k 2 "$sync_timeout" "$SYNC_SCRIPT" "$BASE" 30
      else
        exec python3 -B -I -S -c '
import os, signal, subprocess, sys

proc = None

def stop():
    if proc is None or proc.poll() is not None:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
            return
        except subprocess.TimeoutExpired:
            pass

def handle_signal(signum, _frame):
    stop()
    sys.exit(128 + signum)

for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(s, handle_signal)

proc = subprocess.Popen(sys.argv[2:], start_new_session=True)
try:
    sys.exit(proc.wait(timeout=float(sys.argv[1])))
except subprocess.TimeoutExpired:
    stop()
    sys.exit(124)
' "$sync_timeout" "$SYNC_SCRIPT" "$BASE" 30
      fi
    ) </dev/null >/dev/null 2>&1 || true
  fi
fi
