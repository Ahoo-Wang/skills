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

# 1. Mandatory pre-push ship gate (receipt binding, merge-tree, leak-scan, slice scope, main-broken, overlap queue).
# Preserves exit 75 (HOLD) and exit 1 (REJECT) without pushing.
gate_args=()
[ -z "$SLICE_FILE" ] || gate_args+=(--slice "$SLICE_FILE")
gate_args+=("$BASE" "$RECEIPT" "$BODY_FILE" "$TITLE")
gate_rc=0
"$SCRIPT_DIR/ship-gate.sh" "${gate_args[@]}" || gate_rc=$?
if [ "$gate_rc" -ne 0 ]; then
  exit "$gate_rc"
fi

FORGE=$(forge_detect)
BRANCH=$(git branch --show-current)
LOCAL_SHA=$(git rev-parse HEAD)
TREE=$(git rev-parse 'HEAD^{tree}')

# 2. Push once
git push -u origin "$BRANCH"

# 3. Verify remote head matches local HEAD via git ls-remote
REMOTE_SHA=$(git ls-remote origin "refs/heads/$BRANCH" | awk '{print $1}')
if [ "$REMOTE_SHA" != "$LOCAL_SHA" ]; then
  echo "ERROR: remote SHA ($REMOTE_SHA) != local SHA ($LOCAL_SHA)" >&2
  exit 1
fi

# 4. Open ready PR (auto-merge OFF)
pr_info=$(forge_create_pr "$FORGE" "$BASE" "$BRANCH" "$TITLE" "$BODY_FILE" "$LABELS_CSV")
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

if [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != "1" ]; then
  TS=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
  line=$(jq -nc --arg ts "$TS" --arg ver "$PLUGIN_VER" --arg repo "$REPO_NAME" --arg forge "$FORGE" \
    --arg br "$BRANCH" --arg sha "$REMOTE_SHA" --arg tree "$TREE" --arg mode "$merge_mode" --argjson pr "$PR_NUM" \
    '{ts:$ts, plugin_version:$ver, repo:$repo, forge:$forge, branch:$br, event:"SHIPPED", pr:$pr, sha:$sha, tree:$tree, merge_mode:$mode}')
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
