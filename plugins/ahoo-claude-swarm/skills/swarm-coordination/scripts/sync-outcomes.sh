#!/usr/bin/env bash
# sync-outcomes.sh [base-branch] [limit=50]
# Pulls objective merged PR ground truth from GitHub and joins it with local auto-logged
# runs.jsonl and ship_events.jsonl using --slurpfile (immune to ARG_MAX) and branch/tree matching.
set -euo pipefail

BASE=${1:-main}
LIMIT=${2:-50}
STATE_DIR="${AHOO_SWARM_STATE_DIR:-$HOME/.gemini/config/state/ahoo-claude-swarm}"
GITDIR=$(git rev-parse --path-format=absolute --git-common-dir)
REPO_NAME=$(basename "$(dirname "$GITDIR")")
TEL_DIR="$GITDIR/collab/telemetry"
mkdir -p "$TEL_DIR" "$STATE_DIR"

TMP=$(mktemp -d "${TMPDIR:-/tmp}/sync-outcomes.XXXXXX") || { echo "ERROR: mktemp -d failed" >&2; exit 1; }
[ -n "$TMP" ] && [ -d "$TMP" ] || { echo "ERROR: invalid temp dir" >&2; exit 1; }
trap 'rm -rf "$TMP"' EXIT

gh pr list --state merged --base "$BASE" --limit "$LIMIT" \
  --json number,headRefName,headRefOid,mergedAt,commits,statusCheckRollup,files >"$TMP/prs.json"

[ -s "$TEL_DIR/runs.jsonl" ] && cp "$TEL_DIR/runs.jsonl" "$TMP/runs.jsonl" || : >"$TMP/runs.jsonl"
[ -s "$TEL_DIR/ship_events.jsonl" ] && cp "$TEL_DIR/ship_events.jsonl" "$TMP/ships.jsonl" || : >"$TMP/ships.jsonl"
SYNCED_FILE="$TEL_DIR/synced_prs.jsonl"
[ -s "$SYNCED_FILE" ] && jq -s '[.[].pr]' "$SYNCED_FILE" >"$TMP/seen.json" || printf '[]\n' >"$TMP/seen.json"

new_lines=$(jq -nc \
  --arg repo "$REPO_NAME" \
  --slurpfile prs_wrap "$TMP/prs.json" \
  --slurpfile runs "$TMP/runs.jsonl" \
  --slurpfile ships "$TMP/ships.jsonl" \
  --slurpfile seen_wrap "$TMP/seen.json" '
  ($prs_wrap[0] // []) as $prs |
  ($seen_wrap[0] // []) as $seen |
  $prs[] | select(.number as $n | ($seen | index($n)) == null) |
  .headRefName as $br | .number as $pr |
  ([$ships[] | select(.branch == $br or .pr == $pr)]) as $s |
  ([$s[] | .tree | select(. != null and . != "")] | unique) as $trees |
  ([$runs[] | . as $run | select($run.branch == $br or ($run.tree != null and ($trees | index($run.tree)) != null))]) as $r |
  select(($r | length) > 0 or ($s | length) > 0) |
  ([$s[] | select(.event == "SHIPPED") | .sha | select(. != null and . != "")]) as $shipped_shas |
  ($shipped_shas[0] // null) as $first_ship_sha |
  ([.statusCheckRollup[]? | select(.conclusion == "FAILURE" or .conclusion == "TIMED_OUT")] | length) as $ci_fails |
  {
    ts: .mergedAt,
    repo: $repo,
    pr: $pr,
    branch: $br,
    plugin_version: (($s[-1].plugin_version) // ($r[-1].plugin_version) // "unknown"),
    tier: (([$r[] | select(.tier != "unspecified") | .tier] | last) // "unspecified"),
    commits_count: (.commits | length),
    files_changed: (.files | length),
    ship_holds: ([$s[] | select(.event == "HOLD")] | length),
    ship_rejects: ([$s[] | select(.event == "REJECT")] | length),
    claude_runs: ($r | length),
    review_rounds: ([$r[] | select(.role == "review" or .role == "rereview")] | length),
    total_claude_usd: (($r | map(.session_cost_usd // 0) | add // 0) * 100 | round / 100),
    ci_failed_checks: $ci_fails,
    first_ship_sha_matched: ($first_ship_sha != null and $first_ship_sha == .headRefOid),
    first_push_green_inferred: (
      if $first_ship_sha != null then ($ci_fails == 0 and $first_ship_sha == .headRefOid)
      else null end
    )
  }
')

if [ -n "$new_lines" ]; then
  printf '%s\n' "$new_lines" >>"$SYNCED_FILE"
  printf '%s\n' "$new_lines" >>"$STATE_DIR/synced_prs.jsonl"
  count=$(printf '%s\n' "$new_lines" | wc -l | tr -d ' ')
  echo "SYNCED $count merged PR(s) -> $SYNCED_FILE"
else
  echo "SYNCED 0 new PRs (up to date)"
fi
