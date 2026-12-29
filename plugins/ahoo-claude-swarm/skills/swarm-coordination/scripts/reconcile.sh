#!/usr/bin/env bash
# reconcile.sh [base-branch] — Rebuild ground-truth swarm state from git, slices, circuit breakers, receipts, PRs,
# and live processes.
# Designed to stay resilient in crash, missing-worktree, and offline states.
# At last it refreshes synced_prs.jsonl, unless that was done a moment ago. AHOO_SWARM_NO_TELEMETRY=1 leaves this out.
set -euo pipefail

BASE=${1:-main}
GITDIR=$(git rev-parse --path-format=absolute --git-common-dir)
COLLAB="$GITDIR/collab"

git fetch -q origin "$BASE" 2>/dev/null || echo "NOTE: git fetch origin $BASE skipped (offline or no remote)"

echo "=== 1. WORKTREES ==="
git worktree list --porcelain | awk '
  /^worktree / { wt=substr($0, 10) }
  /^HEAD /     { head=substr($0, 6) }
  /^branch /   { br=substr($0, 8) }
  /^detached/  { br="(detached)" }
  /^$/         { if (wt != "") print wt "\t" br "\t" substr(head,1,10); wt=""; head=""; br="" }
  END          { if (wt != "") print wt "\t" br "\t" substr(head,1,10) }
' | while IFS="$(printf '\t')" read -r wt br sha; do
  if [ ! -d "$wt" ]; then
    printf '%-60s %-32s %s  status=MISSING\n' "$wt" "${br#refs/heads/}" "$sha"
    continue
  fi
  dirty=$( (git -C "$wt" status --porcelain 2>/dev/null || true) | wc -l | tr -d ' ' )
  ahead=$(git -C "$wt" rev-list --count "origin/$BASE..HEAD" 2>/dev/null || echo "?")
  printf '%-60s %-32s %s  dirty=%s ahead=%s\n' "$wt" "${br#refs/heads/}" "$sha" "$dirty" "$ahead"
done

echo ""
echo "=== 2. ACTIVE HOTSPOT CLAIMS (retired; active slices) ==="
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
PLUGIN_ROOT=$(cd "$SCRIPT_DIR/../../.." && pwd -P)
slices_found=0
for s in "$COLLAB/slices"/*.json; do
  [ -f "$s" ] || continue
  slices_found=1
  jq -er '[(.slice_id // "-"), "tier=\(.tier // "-")", "branch=\(.branch // "-")"] | @tsv' "$s" 2>/dev/null || echo "MALFORMED $s"
done
[ "$slices_found" = 1 ] || echo "NO_ACTIVE_SLICES"

if [ -f "$COLLAB/main-broken.json" ]; then
  echo ""
  echo "=== 2B. ACTIVE MAIN-BROKEN CIRCUIT BREAKER ==="
  cat "$COLLAB/main-broken.json"
fi

echo ""
echo "=== 2C. OPEN CIRCUIT BREAKERS ==="
CB="$PLUGIN_ROOT/skills/claude-collab/scripts/circuit-breaker.py"
if ! python3 -B -I -S "$CB" status --gitdir "$GITDIR" --open; then
  echo "BREAKERS_UNAVAILABLE"
fi

echo ""
echo "=== 3. RECENT REVIEW RECEIPTS (last 10) ==="
receipts_found=0
if [ -d "$COLLAB/runs" ]; then
  while IFS= read -r r; do
    [ -f "$r" ] || continue
    receipts_found=1
    jq -r '[.ts, .role, .model, .status, ("verdict=" + (.verdict // "-")), ("blockers=" + ((.open_blocking // "-") | tostring)), ("$" + ((.session_cost_usd // 0) | tostring)), .session_id] | @tsv' "$r" 2>/dev/null || echo "MALFORMED $r"
  done < <( (ls -1t "$COLLAB"/runs/*/receipt.json 2>/dev/null || true) | head -n 10 )
fi
[ "$receipts_found" = 1 ] || echo "NO_RECEIPTS"

echo ""
echo "=== 4. OPEN PRS (limit 500) ==="
# shellcheck source=../../pr-delivery/scripts/forge.sh
. "$PLUGIN_ROOT/skills/pr-delivery/scripts/forge.sh"
FORGE=$(forge_detect 2>/dev/null || echo "github")
FORGE_BIN=$(forge_cli "$FORGE")
if command -v "$FORGE_BIN" >/dev/null 2>&1; then
  if ! forge_list_open_prs_summary "$FORGE" "$BASE"; then
    echo "FORGE_UNAVAILABLE ($FORGE_BIN)"
  fi
else
  echo "FORGE_UNAVAILABLE ($FORGE_BIN)"
fi

echo ""
echo "=== 5. LIVE LOCAL CLAUDE / BUILD PROCESSES ==="
(ps -ef 2>/dev/null | grep -E '[c]laude -p|[g]radle|[p]npm' | head -n 20) || echo "NONE"

# Best effort, and behind the whole report. Without telemetry there is nothing to join, and the directory for it must not
# appear here: the hooks and gates take a repository that has one for a member of a swarm.
if [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != "1" ] && [ -d "$COLLAB/telemetry" ]; then
  "$SCRIPT_DIR/sync-outcomes.sh" --timeout 15 --if-stale "$BASE" >/dev/null 2>&1 || true
fi
