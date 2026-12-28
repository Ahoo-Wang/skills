#!/usr/bin/env bash
# sync-outcomes.sh [--refresh] [base-branch] [limit=50]
# Pulls objective merged PR ground truth from GitHub (`gh`) or Gitea (`gt`) and joins it with local
# auto-logged runs.jsonl and ship_events.jsonl using --slurpfile (immune to ARG_MAX), branch/tree/slice
# matching, and atomic mkdir locking (with owner token & safe stale takeover) for concurrent safety.
# A ship event that names a PR belongs to that PR only, and a run that another PR claims is not counted twice.
# slice_id and tier come from the matching runs, else from the ship events of the PR.
# A merged PR whose checks have not concluded is left for a later sync, because a synced row is not recomputed.
# AHOO_SWARM_SYNC_LOCK_TRIES (default 50, 0.2 s apart) is the number of attempts to get a lock.
# Pass --refresh once per base after upgrading to recompute deduplicated session costs for existing PR rows.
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

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
PLUGIN_ROOT=$(cd "$SCRIPT_DIR/../../.." && pwd -P)
# shellcheck source=../../pr-delivery/scripts/forge.sh
. "$PLUGIN_ROOT/skills/pr-delivery/scripts/forge.sh"

# Empty when neither variable is set: then there is no global ledger, only the one of the repository.
STATE_DIR="${AHOO_SWARM_STATE_DIR:-${HOME:+$HOME/.gemini/config/state/ahoo-claude-swarm}}"
GITDIR=$(git rev-parse --path-format=absolute --git-common-dir)
REPO_NAME=$(basename "$(dirname "$GITDIR")")
TEL_DIR="$GITDIR/collab/telemetry"
mkdir -p "$TEL_DIR"
[ -z "$STATE_DIR" ] || mkdir -p "$STATE_DIR"

TMP=$(mktemp -d "${TMPDIR:-/tmp}/sync-outcomes.XXXXXX") || { echo "ERROR: mktemp -d failed" >&2; exit 1; }
[ -n "$TMP" ] && [ -d "$TMP" ] || { echo "ERROR: invalid temp dir" >&2; exit 1; }

LOCK_OWNER="$$.$(uuidgen 2>/dev/null | tr 'A-Z' 'a-z' || echo "$RANDOM")"
HELD_LOCKS=()
cleanup() {
  local l cur
  for l in ${HELD_LOCKS[@]+"${HELD_LOCKS[@]}"}; do
    cur=$(cat "$l/owner" 2>/dev/null || echo "")
    if [ "$cur" = "$LOCK_OWNER" ]; then
      rm -rf "$l" 2>/dev/null || true
    fi
  done
  rm -rf "$TMP" 2>/dev/null || true
}
trap cleanup EXIT

dir_mtime() {
  local p=$1 m=''
  m=$(python3 -B -I -S -c 'import os,sys; print(int(os.path.getmtime(sys.argv[1])))' "$p" 2>/dev/null || echo "0")
  case "$m" in ''|*[!0-9]*) m=0 ;; esac
  printf '%s' "$m"
}

acquire_lock() {
  local lock_dir=$1 stale_sec=${2:-120} max_age_sec=$(( ${2:-120} * 3 )) wait_loops=${AHOO_SWARM_SYNC_LOCK_TRIES:-50} i=0 now created age lpid old_owner moved_owner stale_mv
  case "$wait_loops" in 0*|*[!0-9]*) wait_loops=50 ;; esac
  while [ "$i" -lt "$wait_loops" ]; do
    if mkdir "$lock_dir" 2>/dev/null; then
      printf '%s\n' "$LOCK_OWNER" >"$lock_dir/owner" 2>/dev/null || true
      date +%s >"$lock_dir/ts" 2>/dev/null || true
      printf '%s\n' "$$" >"$lock_dir/pid" 2>/dev/null || true
      HELD_LOCKS+=("$lock_dir")
      return 0
    fi
    now=$(date +%s)
    old_owner=$(cat "$lock_dir/owner" 2>/dev/null || echo "")
    created=$(cat "$lock_dir/ts" 2>/dev/null || echo "")
    case "$created" in ''|*[!0-9]*) created=$(dir_mtime "$lock_dir") ;; esac
    lpid=$(cat "$lock_dir/pid" 2>/dev/null || echo "")
    case "$lpid" in ''|*[!0-9]*) lpid='' ;; esac
    age=$((now - created))

    if [ "$created" -gt 0 ] && [ "$age" -ge "$stale_sec" ]; then
      # Do not break a lock owned by a still-running local PID unless it exceeded max_age_sec (guards recycled PIDs).
      if [ "$age" -ge "$max_age_sec" ] || [ -z "$lpid" ] || ! kill -0 "$lpid" 2>/dev/null; then
        stale_mv="${lock_dir}.stale.$$.$i"
        if mv "$lock_dir" "$stale_mv" 2>/dev/null; then
          moved_owner=$(cat "$stale_mv/owner" 2>/dev/null || echo "")
          if [ "$moved_owner" = "$old_owner" ]; then
            rm -rf "$stale_mv" 2>/dev/null || true
          else
            # Another process acquired a fresh lock between our check and mv; restore it if slot is empty.
            mv "$stale_mv" "$lock_dir" 2>/dev/null || true
          fi
        fi
      fi
    fi
    i=$((i + 1))
    [ "$i" -ge "$wait_loops" ] || sleep 0.2
  done
  echo "ERROR: timed out waiting for lock: $lock_dir" >&2
  return 1
}

FORGE=$(forge_detect)
REPO_SLUG=$(forge_repo_slug "$FORGE")
forge_list_merged_prs_json "$FORGE" "$BASE" "$LIMIT" >"$TMP/prs.json"

# Lock repo-local and global ledgers in fixed order (repo -> global) to avoid deadlock and lost updates.
acquire_lock "$TEL_DIR/.synced_prs.lock"
[ -z "$STATE_DIR" ] || acquire_lock "$STATE_DIR/.synced_prs.lock"

[ -s "$TEL_DIR/runs.jsonl" ] && cp "$TEL_DIR/runs.jsonl" "$TMP/runs.jsonl" || : >"$TMP/runs.jsonl"
[ -s "$TEL_DIR/ship_events.jsonl" ] && cp "$TEL_DIR/ship_events.jsonl" "$TMP/ships.jsonl" || : >"$TMP/ships.jsonl"
SYNCED_FILE="$TEL_DIR/synced_prs.jsonl"
if [ "$REFRESH" = 1 ]; then
  printf '[]\n' >"$TMP/seen.json"
else
  [ -s "$SYNCED_FILE" ] && jq -s --arg forge "$FORGE" '[.[] | select((.forge // "github") == $forge) | .pr]' "$SYNCED_FILE" >"$TMP/seen.json" || printf '[]\n' >"$TMP/seen.json"
fi

new_lines=$(jq -nc \
  --arg repo "$REPO_NAME" \
  --arg repo_slug "$REPO_SLUG" \
  --arg forge "$FORGE" \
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
  def str: if type == "string" then . else "" end;
  def routing:
    if (.circuit_breaker | type) == "object" and (.circuit_breaker.routing | type) == "object" then .circuit_breaker.routing
    else {} end;
  # The first name in a row, and the last one in a list of rows; null without any.
  def slice_name: [(.slice_id, routing.slice_id) | str | select(. != "")][0];
  def tier_name: [(.tier, routing.tier) | str | select(. != "" and . != "unspecified")][0];
  def last_name(name): [.[] | name | select(. != null)] | last;
  # Whether a check run (status, conclusion) or a commit status (state) is still to report its result.
  def check_unconcluded:
    ((.status | str | ascii_upcase) as $st
      | $st == "IN_PROGRESS" or $st == "QUEUED" or $st == "PENDING" or $st == "WAITING" or $st == "REQUESTED")
    or ((.state | str | ascii_upcase) as $cs | $cs == "PENDING" or $cs == "EXPECTED")
    or ((has("conclusion") or has("status")) and (.conclusion | str) == "");
  ($prs_wrap[0] // []) as $prs |
  ($seen_wrap[0] // []) as $seen |
  ([$ships[] | select((.forge // $forge) == $forge)]) as $forge_ships |
  $prs[] | select(.number as $n | ($seen | index($n)) == null) |
  select(((.statusCheckRollup | type) == "array" and any(.statusCheckRollup[] | objects; check_unconcluded)) | not) |
  .headRefName as $br | .number as $pr |
  # The name of a branch can be used again, so an event of the branch counts only when it names no PR. $s_ship says what
  # the PR shipped; the holds and rejects in $s come before there is a PR, and never name one.
  ([$forge_ships[] | select(.pr == $pr)]) as $s_by_pr |
  ([$forge_ships[] | select(.pr == null and .branch == $br)]) as $s_no_pr |
  (if ($s_by_pr | length) > 0 then $s_by_pr else $s_no_pr end) as $s_ship |
  ($s_by_pr + $s_no_pr) as $s |
  ([$s_ship[] | .tree | str | select(. != "")] | unique) as $trees |
  ([$s_ship[] | slice_name | select(. != null)] | unique) as $ship_slices |
  # What the other PRs claim.
  ([$forge_ships[] | select(.event == "SHIPPED" and .pr != null and .pr != $pr)]) as $other_ships |
  ([($other_ships[] | .branch), ($prs[] | select(.number != $pr) | .headRefName) | str | select(. != "" and . != $br)]
    | unique) as $other_ship_branches |
  ([$other_ships[] | .tree | str | select(. != "" and (. as $t | $trees | index($t)) == null)] | unique) as $other_ship_trees |
  ([$other_ships[] | select((.branch | str) == $br) | slice_name | select(. != null and (. as $o | $ship_slices | index($o)) == null)]
    | unique) as $other_same_branch_slices |
  ([$runs[] | . as $run | ($run.tree | str) as $rt | ($run.branch | str) as $rb | ($run | slice_name) as $rs | select(
    ($rt != "" and ($trees | index($rt)) != null)
    or (($rt == "" or ($other_ship_trees | index($rt)) == null) and (
      ($rb == $br and ($rs == null or ($ship_slices | index($rs)) != null or ($other_same_branch_slices | index($rs)) == null))
      # On no branch of another PR. Of several PRs that shipped the slice, the one with the lowest number gets such a run.
      or ($rs != null and ($ship_slices | index($rs)) != null
        and ($rb == "" or ($other_ship_branches | index($rb)) == null)
        and ([$forge_ships[] | select(.event == "SHIPPED" and .pr != null and slice_name == $rs) | .pr] | length == 0 or min == $pr))
    ))
  )]) as $r |
  select(($r | length) > 0 or ($s | length) > 0) |
  ([$s_ship[] | select(.event == "SHIPPED") | .sha | select(. != null and . != "")]) as $shipped_shas |
  ($shipped_shas[0] // null) as $first_ship_sha |
  (if (.statusCheckRollup | type) == "array" then
    ([.statusCheckRollup[] | select(.conclusion == "FAILURE" or .conclusion == "TIMED_OUT")] | length)
   else null end) as $ci_fails |
  {
    ts: .mergedAt,
    repo: $repo,
    repo_slug: (if $repo_slug != "" then $repo_slug else null end),
    forge: $forge,
    pr: $pr,
    branch: $br,
    plugin_version: (($s_ship[-1].plugin_version) // ($s[-1].plugin_version) // ($r[-1].plugin_version) // "unknown"),
    slice_id: (($r | last_name(slice_name)) // ($s_ship | last_name(slice_name)) // ""),
    tier: (($r | last_name(tier_name)) // ($s_ship | last_name(tier_name)) // "unspecified"),
    commits_count: (if (.commits | type) == "array" then (.commits | length) else null end),
    files_changed: (if (.files | type) == "array" then (.files | length) else null end),
    ship_holds: ([$s[] | select(.event == "HOLD")] | length),
    ship_rejects: ([$s[] | select(.event == "REJECT")] | length),
    claude_runs: ($r | length),
    review_rounds: ([$r[] | select(.role == "review" or .role == "rereview")] | length),
    total_claude_usd: (($r | dedup_cost) * 100 | round / 100),
    ci_failed_checks: $ci_fails,
    first_ship_sha_matched: ($first_ship_sha != null and $first_ship_sha == .headRefOid),
    first_push_green_inferred: (
      if $first_ship_sha != null and $ci_fails != null then ($ci_fails == 0 and $first_ship_sha == .headRefOid)
      else null end
    )
  }
')

if [ -n "$new_lines" ]; then
  printf '%s\n' "$new_lines" >"$TMP/new.jsonl"
  if [ "$REFRESH" = 1 ]; then
    jq -s '[.[].pr]' "$TMP/new.jsonl" >"$TMP/recomputed_prs.json"

    # Repo-local ledger: replace ONLY recomputed (forge, pr) rows, preserving older PRs, other bases, and other forges.
    repo_tmp=$(mktemp "$TEL_DIR/.synced_prs.XXXXXX") || { echo "ERROR: mktemp failed in $TEL_DIR" >&2; exit 1; }
    if [ -s "$SYNCED_FILE" ]; then
      if ! jq -c --arg forge "$FORGE" --slurpfile prs_wrap "$TMP/recomputed_prs.json" '
        ($prs_wrap[0] // []) as $prs
        | select((((.forge // "github") == $forge) and ((.pr as $n | ($prs | index($n)) != null))) | not)
      ' "$SYNCED_FILE" >"$repo_tmp"; then
        rm -f "$repo_tmp"
        echo "ERROR: malformed JSON in $SYNCED_FILE; left untouched" >&2
        exit 1
      fi
    fi
    cat "$TMP/new.jsonl" >>"$repo_tmp"
    mv "$repo_tmp" "$SYNCED_FILE"

    # Global ledger: replace ONLY rows matching (forge, repo_slug||repo, pr); fail closed on malformed JSON.
    if [ -n "$STATE_DIR" ]; then
      global_file="$STATE_DIR/synced_prs.jsonl"
      global_tmp=$(mktemp "$STATE_DIR/.synced_prs.XXXXXX") || { echo "ERROR: mktemp failed in $STATE_DIR" >&2; exit 1; }
      if [ -s "$global_file" ]; then
        if ! jq -c --arg repo "$REPO_NAME" --arg slug "$REPO_SLUG" --arg forge "$FORGE" --slurpfile prs_wrap "$TMP/recomputed_prs.json" '
          ($prs_wrap[0] // []) as $prs
          | (if ($slug != "" and (.repo_slug // "") != "") then (.repo_slug == $slug) else (.repo == $repo) end) as $same_repo
          | select((((.forge // "github") == $forge) and $same_repo and ((.pr as $n | ($prs | index($n)) != null))) | not)
        ' "$global_file" >"$global_tmp"; then
          rm -f "$global_tmp"
          echo "ERROR: malformed JSON in $global_file; left untouched" >&2
          exit 1
        fi
      fi
      cat "$TMP/new.jsonl" >>"$global_tmp"
      mv "$global_tmp" "$global_file"
    fi
  else
    printf '%s\n' "$new_lines" >>"$SYNCED_FILE"
    [ -z "$STATE_DIR" ] || printf '%s\n' "$new_lines" >>"$STATE_DIR/synced_prs.jsonl"
  fi
  count=$(wc -l <"$TMP/new.jsonl" | tr -d ' ')
  echo "SYNCED $count merged PR(s) -> $SYNCED_FILE"
else
  echo "SYNCED 0 new PRs (up to date)"
fi
