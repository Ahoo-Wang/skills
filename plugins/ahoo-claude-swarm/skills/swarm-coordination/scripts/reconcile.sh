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
echo "=== 2. ACTIVE SLICES ==="
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
PLUGIN_ROOT=$(cd "$SCRIPT_DIR/../../.." && pwd -P)
slices_found=0
for s in "$COLLAB/slices"/*.json; do
  [ -f "$s" ] || continue
  # Nobody works on a branch that is gone; its contract stays where it is.
  branch=$(jq -r '.branch | strings | sub("^(refs/heads/|refs/remotes/origin/|origin/)"; "")' "$s" 2>/dev/null || true)
  [ -z "$branch" ] || git show-ref --verify --quiet "refs/heads/$branch" || continue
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
python3 -B -I -S "$CB" status --gitdir "$GITDIR" --open || echo "BREAKERS_UNAVAILABLE"
# Also without a breaker: three rounds and no fresh approval mean that the design is in question, and not the next fix.
(python3 -B -I -S "$CB" status --gitdir "$GITDIR" --json 2>/dev/null || true) \
  | jq -r '.[] | select((.lineage_rounds // 0) >= 3) | [.scope_key, .lineage_rounds] | @tsv' \
  | while IFS="$(printf '\t')" read -r scope rounds; do
    case "$scope" in branch:*) git show-ref --verify --quiet "refs/heads/${scope#branch:}" || continue ;; esac
    echo "STOP_THE_LINE $scope lineage_rounds=$rounds"
  done || true

echo ""
echo "=== 3. RECENT REVIEW RECEIPTS (last 10) ==="
columns='[.ts, .role, .model, .status, ("verdict=" + (.verdict // "-")), ("blockers=" + ((.open_blocking // "-") | tostring)), ("$" + ((.session_cost_usd // 0) | tostring)), .session_id] | @tsv'
# From the ledger, which has the run of every OUTDIR; the newest first.
receipts=$(jq -Rr "fromjson? | objects | select(.role == \"review\" or .role == \"rereview\") | $columns" "$COLLAB/telemetry/runs.jsonl" 2>/dev/null \
  | awk '{ line[NR] = $0 } END { for (i = NR; i > 0 && i > NR - 10; i--) print line[i] }') || true
if [ -z "$receipts" ]; then
  receipts=$( (ls -1t "$COLLAB"/runs/*/receipt.json 2>/dev/null || true) | head -n 10 | while IFS= read -r r; do
    jq -r "$columns" "$r" 2>/dev/null || echo "MALFORMED $r"
  done)
fi
printf '%s\n' "${receipts:-NO_RECEIPTS}"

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
# pid, age and the beginning of the command, with the -o OUTDIR of a run: its whole command line holds a JSON schema.
(ps -A -o pid= -o etime= -o args= 2>/dev/null || true) | awk '
  /[c]laude-run\.sh|[c]laude -p|[g]radle|[p]npm/ && ++n <= 20 {
    out = ""
    for (i = 3; i < NF; i++) {
      dir = $(i + 1)
      if ($i == "-o" && /[c]laude-run\.sh/ || $i == "--settings" && sub(/\/settings\.json$/, "", dir)) out = " -o " dir
    }
    print substr($0, 1, 100) out
  }
  END { if (!n) print "NONE" }'

# Best effort, and behind the whole report. Without telemetry there is nothing to join, and the directory for it must not
# appear here: the hooks and gates take a repository that has one for a member of a swarm.
if [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != "1" ] && [ -d "$COLLAB/telemetry" ]; then
  "$SCRIPT_DIR/sync-outcomes.sh" --timeout 15 --if-stale "$BASE" >/dev/null 2>&1 || true
fi
