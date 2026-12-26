#!/usr/bin/env bash
# ship.sh BASE TITLE BODY_FILE [LABELS_CSV]
# Single-push ready PR -> git ls-remote SHA check -> SHA-pinned squash auto-merge (only when
# base branch enforces required status checks; otherwise opens ready PR without auto-merge).
set -euo pipefail

[ $# -ge 3 ] || { echo "Usage: ship.sh BASE TITLE BODY_FILE [LABELS_CSV]" >&2; exit 64; }
BASE=$1
TITLE=$2
BODY_FILE=$3
LABELS_CSV=${4:-}

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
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
STATE_DIR="${AHOO_SWARM_STATE_DIR:-$HOME/.gemini/config/state/ahoo-claude-swarm}"
GITDIR=$(git rev-parse --path-format=absolute --git-common-dir)
REPO_NAME=$(basename "$(dirname "$GITDIR")")

[ -f "$BODY_FILE" ] || { echo "ERROR: PR body file not found: $BODY_FILE" >&2; exit 64; }
BRANCH=$(git branch --show-current 2>/dev/null || echo "")
[ -n "$BRANCH" ] || { echo "ERROR: detached HEAD; checkout a feature branch first" >&2; exit 1; }
DEFAULT_BRANCH=$(git symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed 's|^origin/||' || echo "")
if [ "$BRANCH" = "$BASE" ] || { [ -n "$DEFAULT_BRANCH" ] && [ "$BRANCH" = "$DEFAULT_BRANCH" ]; }; then
  echo "ERROR: refusing to push directly to base/default branch '$BRANCH'" >&2
  exit 1
fi

LOCAL_SHA=$(git rev-parse HEAD)
TREE=$(git rev-parse 'HEAD^{tree}')

# Always run leak-scan.sh with the exact PR title and body before pushing.
"$SCRIPT_DIR/leak-scan.sh" "$BASE" "$BODY_FILE" "$TITLE" >/dev/null

# Push once
git push -u origin "$BRANCH"

# Verify remote head matches local HEAD via git ls-remote
REMOTE_SHA=$(git ls-remote origin "refs/heads/$BRANCH" | awk '{print $1}')
if [ "$REMOTE_SHA" != "$LOCAL_SHA" ]; then
  echo "ERROR: remote SHA ($REMOTE_SHA) != local SHA ($LOCAL_SHA)" >&2
  exit 1
fi

# Open ready PR (auto-merge OFF)
pr_args=(pr create --base "$BASE" --head "$BRANCH" --title "$TITLE" --body-file "$BODY_FILE")
if [ -n "$LABELS_CSV" ]; then
  IFS=',' read -r -a lbls <<<"$LABELS_CSV"
  for l in "${lbls[@]}"; do
    [ -n "$l" ] && pr_args+=(--label "$l")
  done
fi

PR_URL=$(gh "${pr_args[@]}")
PR_NUM=$(printf '%s\n' "$PR_URL" | sed -E 's|.*/pull/([0-9]+).*|\1|')

# Enable auto-merge ONLY when we can positively verify that the base branch enforces required status checks.
has_required_checks=0
checks_determined=0
repo_slug=$(gh repo view --json nameWithOwner --jq '.nameWithOwner' 2>/dev/null || echo "")
if [ -n "$repo_slug" ]; then
  prot_ok=0
  ruleset_ok=0
  prot_count=0
  ruleset_count=0
  prot_err=$(mktemp "${TMPDIR:-/tmp}/ship-prot.XXXXXX") || prot_err=''
  if prot_raw=$(gh api "repos/$repo_slug/branches/$BASE/protection/required_status_checks" \
      --jq '((.checks // []) | length) + ((.contexts // []) | length)' 2>"${prot_err:-/dev/null}"); then
    case "$prot_raw" in
      ''|*[!0-9]*) ;;
      *) prot_count=$prot_raw; prot_ok=1 ;;
    esac
  elif [ -n "$prot_err" ] && grep -qi 'Branch not protected' "$prot_err" 2>/dev/null; then
    prot_count=0
    prot_ok=1
  fi
  [ -z "$prot_err" ] || rm -f "$prot_err"
  if ruleset_raw=$(gh api "repos/$repo_slug/rules/branches/$BASE" \
      --jq '[.[]? | select(.type == "required_status_checks")] | length' 2>/dev/null); then
    case "$ruleset_raw" in
      ''|*[!0-9]*) ;;
      *) ruleset_count=$ruleset_raw; ruleset_ok=1 ;;
    esac
  fi
  if [ "$prot_ok" -eq 1 ] && [ "$ruleset_ok" -eq 1 ]; then
    checks_determined=1
  fi
  if [ "$prot_count" -gt 0 ] || [ "$ruleset_count" -gt 0 ]; then
    has_required_checks=1
  fi
fi

merge_mode="open_manual"
if [ "$has_required_checks" -eq 1 ]; then
  gh pr merge "$PR_NUM" --squash --auto --match-head-commit "$REMOTE_SHA"
  merge_mode="auto_merge_pinned"
elif [ "$checks_determined" -eq 1 ]; then
  echo "NOTE: base branch '$BASE' has no required status checks; left PR #$PR_NUM open without --auto to prevent merging before CI completes." >&2
else
  echo "NOTE: could not verify required status checks on '$BASE' (insufficient permissions or API unavailable); left PR #$PR_NUM open without --auto." >&2
fi

if [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != "1" ]; then
  TS=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
  line=$(jq -nc --arg ts "$TS" --arg ver "$PLUGIN_VER" --arg repo "$REPO_NAME" \
    --arg br "$BRANCH" --arg sha "$REMOTE_SHA" --arg tree "$TREE" --arg mode "$merge_mode" --argjson pr "$PR_NUM" \
    '{ts:$ts, plugin_version:$ver, repo:$repo, branch:$br, event:"SHIPPED", pr:$pr, sha:$sha, tree:$tree, merge_mode:$mode}')
  mkdir -p "$STATE_DIR" "$GITDIR/collab/telemetry" 2>/dev/null || true
  printf '%s\n' "$line" >>"$STATE_DIR/ship_events.jsonl" 2>/dev/null || true
  printf '%s\n' "$line" >>"$GITDIR/collab/telemetry/ship_events.jsonl" 2>/dev/null || true
fi

echo "SHIPPED pr=#$PR_NUM sha=$REMOTE_SHA mode=$merge_mode url=$PR_URL"
