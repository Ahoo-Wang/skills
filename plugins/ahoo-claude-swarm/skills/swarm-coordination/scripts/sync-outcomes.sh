#!/usr/bin/env bash
# sync-outcomes.sh [--refresh] [base-branch] [limit=25]
# Pulls objective merged PR ground truth from GitHub (`gh`) or Gitea (`gt`) and joins it with local
# auto-logged runs.jsonl and ship_events.jsonl using --slurpfile (immune to ARG_MAX), timestamp-bounded
# tree/branch/slice matching, and atomic mkdir locking (with owner token & safe stale takeover) for concurrent safety.
# Above a limit of 40, GitHub is not asked for the commits of the PRs, because the query would hold too many nodes: then
# commits_count is null (unknown), and a NOTE says so.
# A ship event that names a PR belongs to that PR only.
# A sync gives a run to at most one PR: the one that shipped its tree, else one of its branch, else one of its slice when no
# PR has its branch. It never belongs to a PR that shipped another slice or merged before the run.
# By branch a PR gets the runs up to its merge, so that rework after its SHIPPED event counts; while it has not merged, those
# up to that event. By slice alone it gets those up to its SHIPPED event (its merge when there is none), because a later run
# can be the start of a follow-up PR that has not shipped yet, and would be counted again there.
# Of several PRs the one that shipped first gets the run, also when another one merges first. Only a run that names no slice
# goes to a merged PR of its branch first.
# A row that is synced already does not learn that a run of it went to another PR, because that one shipped or merged only
# later (a run on a branch that no PR had, taken for a renamed one; a run that names no slice): --refresh corrects it when
# the limit covers that row. --refresh recomputes only the PRs that the forge lists; the other rows stay and keep their runs.
# slice_id and tier come from the ship events of the PR, else from its runs.
# A merged PR whose checks have not concluded is left for a later sync, because a synced row is not recomputed. From 24 h
# after the merge on it is synced all the same, with ci_failed_checks and first_push_green_inferred null (unknown).
# A malformed line of a ledger is skipped with a warning; a ledger that cannot be read fails the sync.
# AHOO_SWARM_SYNC_LOCK_TRIES (default 50, 0.2 s apart) is the number of attempts to get a lock.
# Pass --refresh once per base after upgrading to recompute deduplicated session costs for existing PR rows.
set -euo pipefail

REFRESH=0
POSITIONAL=()
while [ $# -gt 0 ]; do
  case "$1" in
    --refresh) REFRESH=1; shift ;;
    -*) echo "Usage: sync-outcomes.sh [--refresh] [base-branch] [limit=25]" >&2; exit 64 ;;
    *) POSITIONAL+=("$1"); shift ;;
  esac
done

[ ${#POSITIONAL[@]} -le 2 ] || { echo "Usage: sync-outcomes.sh [--refresh] [base-branch] [limit=25]" >&2; exit 64; }
BASE=${POSITIONAL[0]:-main}
LIMIT=${POSITIONAL[1]:-25}
case "$LIMIT" in
  ''|0|0*|*[!0-9]*) echo "Usage: sync-outcomes.sh [--refresh] [base-branch] [limit=25]" >&2; exit 64 ;;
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

# Copies the lines of a ledger that are a JSON object, so that a torn line does not cost the sync. A ledger that is not
# there is an empty one; one that cannot be read is an error, because its rows must not look as if they did not exist.
sanitize_jsonl() {
  local src=$1 dst=$2 lines valid skipped
  if [ ! -e "$src" ]; then
    : >"$dst"
    return 0
  fi
  if [ ! -f "$src" ] || [ ! -r "$src" ]; then
    echo "ERROR: cannot read $src" >&2
    return 1
  fi
  # Counted before the copy: a row that is appended meanwhile must not look like a malformed one.
  lines=$(LC_ALL=C grep -c '[^[:space:]]' "$src" || true)
  if ! jq -Rnc 'inputs | fromjson? | objects' "$src" >"$dst"; then
    echo "ERROR: cannot copy the rows of $src" >&2
    return 1
  fi
  valid=$(wc -l <"$dst" | tr -d ' ')
  skipped=$((lines - valid))
  if [ "$skipped" -gt 0 ]; then
    echo "WARN: skipped $skipped malformed line(s) in $src" >&2
  fi
}

# So that an appended row does not fuse with a torn last line.
ensure_trailing_newline() {
  local f=$1 last_hex
  [ -s "$f" ] || return 0
  last_hex=$(tail -c 1 "$f" | od -An -tx1 | tr -d ' \n')
  [ "$last_hex" = "0a" ] || printf '\n' >>"$f"
}

FORGE=$(forge_detect)
REPO_SLUG=$(forge_repo_slug "$FORGE")
forge_list_merged_prs_json "$FORGE" "$BASE" "$LIMIT" >"$TMP/prs.json"

# Lock repo-local and global ledgers in fixed order (repo -> global) to avoid deadlock and lost updates.
acquire_lock "$TEL_DIR/.synced_prs.lock"
[ -z "$STATE_DIR" ] || acquire_lock "$STATE_DIR/.synced_prs.lock"

SYNCED_FILE="$TEL_DIR/synced_prs.jsonl"
sanitize_jsonl "$TEL_DIR/runs.jsonl" "$TMP/runs.jsonl"
sanitize_jsonl "$TEL_DIR/ship_events.jsonl" "$TMP/ships.jsonl"
sanitize_jsonl "$SYNCED_FILE" "$TMP/synced.jsonl"
if [ "$REFRESH" = 1 ]; then
  printf '[]\n' >"$TMP/seen.json"
else
  # Without a fallback: if synced PRs were taken for unknown ones, all of them would be appended again.
  jq -s --arg forge "$FORGE" '[.[] | select((.forge // "github") == $forge) | .pr]' "$TMP/synced.jsonl" >"$TMP/seen.json"
fi

jq -nc \
  --arg repo "$REPO_NAME" \
  --arg repo_slug "$REPO_SLUG" \
  --arg forge "$FORGE" \
  --argjson refresh "$REFRESH" \
  --argjson now "$(date -u +%s)" \
  --slurpfile prs_wrap "$TMP/prs.json" \
  --slurpfile runs "$TMP/runs.jsonl" \
  --slurpfile ships "$TMP/ships.jsonl" \
  --slurpfile synced "$TMP/synced.jsonl" \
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
  # The epoch seconds of an ISO 8601 time with Z or an offset, without its fraction; null when it is none.
  def parse_ts:
    (try [
      strings
      | capture("^(?<time>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\\.[0-9]+)?(?:Z|(?<sign>[+-])(?<h>[0-9]{2}):(?<m>[0-9]{2}))$")
      | (.time + "Z" | fromdateiso8601)
        - (if .sign == null then 0
           else ((.h | tonumber) * 3600 + (.m | tonumber) * 60) * (if .sign == "-" then -1 else 1 end) end)
    ] catch []) | .[0];

  # Whether a PR of the catalog can own a run of this slice and time. A missing slice or time rules nothing out.
  def slice_compatible($p; $rs): $rs == null or ($p.slices | length) == 0 or ($p.slices | index($rs)) != null;
  def within_merged($p; $rts): $rts == null or $p.merged_ts == null or $rts <= $p.merged_ts;
  def within_boundary($p; $rts): within_merged($p; $rts) and ($rts == null or $p.boundary_ts == null or $rts <= $p.boundary_ts);
  # By branch: up to the merge once it is known, because a PR is reworked after it shipped; until then up to SHIPPED.
  def within_branch($p; $rts): if $p.merged_ts != null then within_merged($p; $rts) else within_boundary($p; $rts) end;
  def pick_earliest: sort_by([(.boundary_ts == null), (.boundary_ts // 0), .pr]) | .[0].pr;
  # The PRs of the catalog by each of these names, so that a run does not have to look at every PR.
  def by_name(names): [.[] | {name: names[], pr: .}] | group_by(.name) | map({key: .[0].name, value: map(.pr)}) | from_entries;

  # The number of the one PR that a run belongs to, or null.
  def assign_run($by_tree; $by_branch; $by_slice):
    (.tree | str) as $rt | (.branch | str) as $rb | slice_name as $rs | (.ts | parse_ts) as $rts |
    [$by_tree[$rt][]? | select(slice_compatible(.; $rs) and within_merged(.; $rts))] as $of_tree |
    [$by_branch[$rb][]? | select(slice_compatible(.; $rs) and within_branch(.; $rts))] as $of_branch |
    if ($of_tree | length) > 0 then $of_tree | pick_earliest
    elif ($of_branch | length) > 0 then
      # Rather a PR that names the slice of the run; for a run without a slice, rather one that merged.
      [$of_branch[] | select(if $rs != null then (.slices | index($rs)) != null else .is_merged end)] as $rather |
      (if ($rather | length) > 0 then $rather else $of_branch end) | pick_earliest
    # On no branch, or on one that no PR has, because it was renamed.
    # Not up to the merge: a run after SHIPPED can be the start of a follow-up PR that has not shipped yet.
    elif $rs != null and ($by_branch | has($rb) | not) then
      [$by_slice[$rs][]? | select(within_boundary(.; $rts))] | pick_earliest
    else null end;

  ($prs_wrap[0] // []) as $prs |
  ($seen_wrap[0] // []) as $seen |
  ([$ships[] | select((.forge // $forge) == $forge)]) as $forge_ships |
  INDEX($prs[]; .number) as $merged_by_pr |
  # --refresh recomputes the PRs that the forge lists, so it does not rely on their rows. Every other row keeps its runs.
  ([$synced[] | select((.forge // "github") == $forge and ($refresh == 0 or $merged_by_pr[.pr | tostring] == null))]) as $synced_forge |
  INDEX($synced_forge[]; .pr) as $synced_by_pr |
  ([$forge_ships[] | select((.pr | type) == "number")] | group_by(.pr) | INDEX(.[]; .[0].pr)) as $ships_by_pr |

  # Every PR that can own a run: also those that are synced already, wait for their checks or have not merged, because
  # their runs would go to another PR otherwise.
  ([$prs[].number, $synced_forge[].pr, ($forge_ships[] | select(.event == "SHIPPED") | .pr) | numbers] | unique | map(
    . as $n | $merged_by_pr[tostring] as $merged_pr | $synced_by_pr[tostring] as $synced_row |
    # The name of a branch can be used again, so an event of the branch counts only when it names no PR. $s_ship says what
    # the PR shipped; the holds and rejects in .events come before there is a PR, and never name one.
    ($ships_by_pr[tostring] // []) as $s_by_pr |
    (if $merged_pr == null then []
     else ($merged_pr.headRefName | str) as $br | [$forge_ships[] | select(.pr == null and .branch == $br)] end) as $s_no_pr |
    (if ($s_by_pr | length) > 0 then $s_by_pr else $s_no_pr end) as $s_ship |
    ([$s_ship[] | slice_name | select(. != null)] | unique) as $ship_slices |
    ([$s_ship[] | select(.event == "SHIPPED") | .ts | parse_ts | numbers] | max) as $ship_ts |
    (($merged_pr.mergedAt | parse_ts) // ($synced_row.ts | parse_ts)) as $merged_ts |
    {
      pr: $n,
      is_merged: ($merged_pr != null or $synced_row != null),
      s_ship: $s_ship,
      events: ($s_by_pr + $s_no_pr),
      branches: ([$merged_pr.headRefName, $s_ship[].branch, $synced_row.branch | str | select(. != "")] | unique),
      trees: ([$s_ship[].tree | str | select(. != "")] | unique),
      slices: (if ($ship_slices | length) > 0 then $ship_slices else [$synced_row.slice_id | str | select(. != "")] end),
      merged_ts: $merged_ts,
      boundary_ts: ($ship_ts // $merged_ts)
    }
  )) as $pr_catalog |
  INDEX($pr_catalog[]; .pr) as $catalog_by_pr |
  ($pr_catalog | by_name(.trees)) as $by_tree |
  ($pr_catalog | by_name(.branches)) as $by_branch |
  ($pr_catalog | by_name(.slices)) as $by_slice |
  ([$runs[] | {owner_pr: assign_run($by_tree; $by_branch; $by_slice), run: .} | select(.owner_pr != null)]
    | group_by(.owner_pr) | map({key: (.[0].owner_pr | tostring), value: map(.run)}) | from_entries) as $runs_by_pr |

  [$prs[] | select(.number as $n | ($seen | index($n)) == null) |
    .headRefName as $br | .number as $pr |
    $catalog_by_pr[$pr | tostring].s_ship as $s_ship |
    $catalog_by_pr[$pr | tostring].events as $s |
    ($runs_by_pr[$pr | tostring] // []) as $r |
    select(($r | length) > 0 or ($s | length) > 0) |
    ((.statusCheckRollup | type) == "array" and any(.statusCheckRollup[] | objects; check_unconcluded)) as $unconcluded |
    (.mergedAt | parse_ts) as $merged_ts |
    if $unconcluded and ($merged_ts == null or $now - $merged_ts < 86400) then {skipped_pending: true}
    else
      # An update is no first push: a PR that is known only from updates leaves open whether its first push was green.
      ([$s_ship[] | select(.event == "SHIPPED" and (.action // "create") != "update") | .sha | select(. != null and . != "")]) as $shipped_shas |
      ($shipped_shas[0] // null) as $first_ship_sha |
      (if (.statusCheckRollup | type) == "array" and ($unconcluded | not) then
        ([.statusCheckRollup[] | select(.conclusion == "FAILURE" or .conclusion == "TIMED_OUT")] | length)
       else null end) as $ci_fails |
      {row: {
        ts: .mergedAt,
        repo: $repo,
        repo_slug: (if $repo_slug != "" then $repo_slug else null end),
        forge: $forge,
        pr: $pr,
        branch: $br,
        plugin_version: (($s_ship[-1].plugin_version) // ($s[-1].plugin_version) // ($r[-1].plugin_version) // "unknown"),
        slice_id: (($s_ship | last_name(slice_name)) // ($r | last_name(slice_name)) // ""),
        tier: (($s_ship | last_name(tier_name)) // ($r | last_name(tier_name)) // "unspecified"),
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
      }}
    end
  ] | {rows: map(.row | values), skipped_pending: (map(select(.skipped_pending)) | length)}
' >"$TMP/result.json"

jq -c '.rows[]' "$TMP/result.json" >"$TMP/new.jsonl"
skipped_pending=$(jq -r '.skipped_pending' "$TMP/result.json")
count=$(wc -l <"$TMP/new.jsonl" | tr -d ' ')
pending_note=''
[ "$skipped_pending" -eq 0 ] || pending_note="$skipped_pending skipped pending checks"

if [ "$count" -gt 0 ]; then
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
    # Both before the first append: when the global ledger cannot be read, no row gets into the other one alone.
    ensure_trailing_newline "$SYNCED_FILE"
    [ -z "$STATE_DIR" ] || ensure_trailing_newline "$STATE_DIR/synced_prs.jsonl"
    cat "$TMP/new.jsonl" >>"$SYNCED_FILE"
    [ -z "$STATE_DIR" ] || cat "$TMP/new.jsonl" >>"$STATE_DIR/synced_prs.jsonl"
  fi
  echo "SYNCED $count merged PR(s) -> $SYNCED_FILE${pending_note:+ ($pending_note)}"
else
  echo "SYNCED 0 new PRs (${pending_note:-up to date})"
fi
