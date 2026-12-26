#!/usr/bin/env bash
# record-outcome.sh — Append a difficulty-stratified slice outcome to repo-local & global telemetry ledgers.
set -euo pipefail

usage() {
  cat >&2 <<'EOF'
Usage: record-outcome.sh -s SLICE -c COMBO -r REVIEWER [-T TIER] [-V VERSION] [-p PR] [-n ROUNDS] [-f BLOCKERS_FOUND] [-k BLOCKERS_CONFIRMED] [-g FIRST_PUSH_GREEN] [-x CI_CLASS] [-e ESCAPED] [-d DIRTY] [-w WAIT_MIN] [-m WALL_MIN] [-u USD] [-H HOTSPOTS_CSV] [-N NOTE]
  -T TIER: T1-trivial | T2-localized | T3-cross-file | T4-high-risk (default T2-localized)
  -c COMBO: neon-only | neon+sonnet-xhigh | opus-arch+sonnet-xhigh | opus-arch+neon
  -r REVIEWER: sonnet-xhigh | opus-xhigh | dual(opus-xhigh+neon-high) | neon-fallback | none
  -g FIRST_PUSH_GREEN: true | false (default true)
  -x CI_CLASS: none | flake | main_regression | <exact-gate-escape> (default none)
  -e ESCAPED: true | false (default false)
  -d DIRTY: true | false (default false)
EOF
  exit 64
}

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

SLICE='' COMBO='' REVIEWER='' TIER='T2-localized' VER_OVR='' PR=0 ROUNDS=1 B_FOUND=0 B_CONF=0
FPG=true CI_CLASS=none ESCAPED=false DIRTY=false WAIT_MIN=0 WALL_MIN=0 USD=0 HOTSPOTS='' NOTE=''

while getopts 's:c:r:T:V:p:n:f:k:g:x:e:d:w:m:u:H:N:' opt; do
  case "$opt" in
    s) SLICE=$OPTARG ;;
    c) COMBO=$OPTARG ;;
    r) REVIEWER=$OPTARG ;;
    T) TIER=$OPTARG ;;
    V) VER_OVR=$OPTARG ;;
    p) PR=$OPTARG ;;
    n) ROUNDS=$OPTARG ;;
    f) B_FOUND=$OPTARG ;;
    k) B_CONF=$OPTARG ;;
    g) FPG=$OPTARG ;;
    x) CI_CLASS=$OPTARG ;;
    e) ESCAPED=$OPTARG ;;
    d) DIRTY=$OPTARG ;;
    w) WAIT_MIN=$OPTARG ;;
    m) WALL_MIN=$OPTARG ;;
    u) USD=$OPTARG ;;
    H) HOTSPOTS=$OPTARG ;;
    N) NOTE=$OPTARG ;;
    *) usage ;;
  esac
done

[ -n "$SLICE" ] && [ -n "$COMBO" ] && [ -n "$REVIEWER" ] || usage
[ -z "$VER_OVR" ] || PLUGIN_VER=$VER_OVR

GITDIR=$(git rev-parse --path-format=absolute --git-common-dir)
REPO_NAME=$(basename "$(dirname "$GITDIR")")
TEL_DIR="$GITDIR/collab/telemetry"
mkdir -p "$TEL_DIR" "$STATE_DIR"
OUT_FILE="$TEL_DIR/outcomes.jsonl"
TS=$(date -u +"%Y-%m-%dT%H:%M:%SZ")

HOTSPOTS_JSON='[]'
if [ -n "$HOTSPOTS" ]; then
  HOTSPOTS_JSON=$(printf '%s' "$HOTSPOTS" | tr ',' '\n' | sed '/^$/d' | jq -R . | jq -s .)
fi

line=$(jq -nc \
  --arg ts "$TS" \
  --arg ver "$PLUGIN_VER" \
  --arg repo "$REPO_NAME" \
  --arg slice "$SLICE" \
  --arg tier "$TIER" \
  --arg combo "$COMBO" \
  --arg reviewer "$REVIEWER" \
  --argjson pr "$PR" \
  --argjson rounds "$ROUNDS" \
  --argjson bf "$B_FOUND" \
  --argjson bc "$B_CONF" \
  --argjson fpg "$FPG" \
  --arg ci "$CI_CLASS" \
  --argjson esc "$ESCAPED" \
  --argjson dirty "$DIRTY" \
  --argjson wmin "$WAIT_MIN" \
  --argjson wall "$WALL_MIN" \
  --argjson usd "$USD" \
  --argjson hs "$HOTSPOTS_JSON" \
  --arg note "$NOTE" \
  '{
    ts: $ts, plugin_version: $ver, repo: $repo, slice_id: $slice, tier: $tier,
    pr: $pr, impl_combo: $combo, reviewer_combo: $reviewer,
    review_rounds: $rounds, blockers_found: $bf, blockers_confirmed: $bc,
    first_push_green: $fpg, ci_failure_class: $ci, escaped_defect: $esc,
    dirty_conflict: $dirty, review_wait_min: $wmin, wall_clock_min: $wall,
    total_claude_usd: $usd, conflict_files: $hs, note: $note
  }')

printf '%s\n' "$line" >>"$OUT_FILE"
printf '%s\n' "$line" >>"$STATE_DIR/outcomes.jsonl"
echo "RECORDED $SLICE (tier=$TIER, v=$PLUGIN_VER) -> $OUT_FILE"
