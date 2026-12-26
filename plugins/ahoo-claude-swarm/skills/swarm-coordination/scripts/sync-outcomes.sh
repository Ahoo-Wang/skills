#!/usr/bin/env bash
# sync-outcomes.sh [--refresh] [base-branch] [limit=50]
# Pulls objective merged PR ground truth from GitHub and joins it with local auto-logged
# runs.jsonl and ship_events.jsonl using --slurpfile (immune to ARG_MAX) and branch/tree matching.
# Pass --refresh once after upgrading to recompute deduplicated session costs for existing PR rows.
set -euo pipefail

REFRESH=0
POSITIONAL=()
while [ $# -gt 0 ]; do
  case "$1" in
    --refresh) REFRESH=1; shift ;;
    -*) echo "Usage: sync-outcomes.sh [--refresh] [base-branch] [limit=50]" >&2; exit 64 ;;
    *) POSITIONAL+=("$1"); shift ;;
  esac
done

[ ${#POSITIONAL[@]} -le 2 ] || { echo "Usage: sync-outcomes.sh [--refresh] [base-branch] [limit=50]" >&2; exit 64; }
BASE=${POSITIONAL[0]:-main}
LIMIT=${POSITIONAL[1]:-50}
case "$LIMIT" in
  ''|0|0*|*[!0-9]*) echo "Usage: sync-outcomes.sh [--refresh] [base-branch] [limit=50]" >&2; exit 64 ;;
esac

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
if [ "$REFRESH" = 1 ]; then
  printf '[]\n' >"$TMP/seen.json"
else
  [ -s "$SYNCED_FILE" ] && jq -s '[.[].pr]' "$SYNCED_FILE" >"$TMP/seen.json" || printf '[]\n' >"$TMP/seen.json"
fi

new_lines=$(jq -nc \
  --arg repo "$REPO_NAME" \
  --arg repo_slug "$(gh repo view --json nameWithOwner --jq '.nameWithOwner' 2>/dev/null || echo "")" \
  --slurpfile prs_wrap "$TMP/prs.json" \
  --slurpfile runs "$TMP/runs.jsonl" \
  --slurpfile ships "$TMP/ships.jsonl" \
  --slurpfile seen_wrap "$TMP/seen.json" '
  def dedup_cost:
    (
      ([.[] | select((.session_id // "") != "")]
        | group_by(.session_id)
        | map(map(.session_cost_usd // 0) | max)
        | add) // 0
    ) + (
      ([.[] | select((.session_id // "") == "") | (.session_cost_usd // 0)] | add) // 0
    );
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
    repo_slug: (if $repo_slug != "" then $repo_slug else null end),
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
    total_claude_usd: (($r | dedup_cost) * 100 | round / 100),
    ci_failed_checks: $ci_fails,
    first_ship_sha_matched: ($first_ship_sha != null and $first_ship_sha == .headRefOid),
    first_push_green_inferred: (
      if $first_ship_sha != null then ($ci_fails == 0 and $first_ship_sha == .headRefOid)
      else null end
    )
  }
')

if [ -n "$new_lines" ]; then
  printf '%s\n' "$new_lines" >"$TMP/new.jsonl"
  if [ "$REFRESH" = 1 ]; then
    jq -s '[.[].pr]' "$TMP/new.jsonl" >"$TMP/recomputed_prs.json"
    REPO_SLUG=$(gh repo view --json nameWithOwner --jq '.nameWithOwner' 2>/dev/null || echo "")

    # Repo-local ledger: replace ONLY recomputed PR numbers, preserving older PRs and other bases.
    repo_tmp=$(mktemp "$TEL_DIR/.synced_prs.XXXXXX") || { echo "ERROR: mktemp failed in $TEL_DIR" >&2; exit 1; }
    if [ -s "$SYNCED_FILE" ]; then
      if ! jq -c --slurpfile prs_wrap "$TMP/recomputed_prs.json" '
        ($prs_wrap[0] // []) as $prs | select(.pr as $n | ($prs | index($n)) == null)
      ' "$SYNCED_FILE" >"$repo_tmp"; then
        rm -f "$repo_tmp"
        echo "ERROR: malformed JSON in $SYNCED_FILE; left untouched" >&2
        exit 1
      fi
    fi
    cat "$TMP/new.jsonl" >>"$repo_tmp"
    mv "$repo_tmp" "$SYNCED_FILE"

    # Global ledger: replace ONLY rows matching BOTH this repository and a recomputed PR number;
    # fail closed without touching the file if any existing line is malformed.
    global_file="$STATE_DIR/synced_prs.jsonl"
    global_tmp=$(mktemp "$STATE_DIR/.synced_prs.XXXXXX") || { echo "ERROR: mktemp failed in $STATE_DIR" >&2; exit 1; }
    if [ -s "$global_file" ]; then
      if ! jq -c --arg repo "$REPO_NAME" --arg slug "$REPO_SLUG" --slurpfile prs_wrap "$TMP/recomputed_prs.json" '
        ($prs_wrap[0] // []) as $prs
        | (if ($slug != "" and (.repo_slug // "") != "") then (.repo_slug == $slug) else (.repo == $repo) end) as $same_repo
        | select(($same_repo and ((.pr as $n | ($prs | index($n)) != null))) | not)
      ' "$global_file" >"$global_tmp"; then
        rm -f "$global_tmp"
        echo "ERROR: malformed JSON in $global_file; left untouched" >&2
        exit 1
      fi
    fi
    cat "$TMP/new.jsonl" >>"$global_tmp"
    mv "$global_tmp" "$global_file"
  else
    printf '%s\n' "$new_lines" >>"$SYNCED_FILE"
    printf '%s\n' "$new_lines" >>"$STATE_DIR/synced_prs.jsonl"
  fi
  count=$(wc -l <"$TMP/new.jsonl" | tr -d ' ')
  echo "SYNCED $count merged PR(s) -> $SYNCED_FILE"
else
  echo "SYNCED 0 new PRs (up to date)"
fi
