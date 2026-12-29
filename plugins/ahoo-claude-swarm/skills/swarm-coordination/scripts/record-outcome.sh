#!/usr/bin/env bash
# record-outcome.sh — Append a difficulty-stratified slice outcome to repo-local & global telemetry ledgers.
# Omitted -u, -m, -n and -f are filled from the runs of the slice in the repo-local runs.jsonl; a passed flag always wins.
# Omitted -g and -e are recorded as null: nobody has said, and retro.sh and kpi.sh count what is unknown neither way.
# A value of the wrong kind exits 64 before anything is written.
set -euo pipefail

usage() {
  cat >&2 <<'EOF'
Usage: record-outcome.sh -s SLICE -c COMBO -r REVIEWER [-T TIER] [-V VERSION] [-p PR] [-n ROUNDS] [-f BLOCKERS_FOUND] [-k BLOCKERS_CONFIRMED] [-g FIRST_PUSH_GREEN] [-x CI_CLASS] [-e ESCAPED] [-R ESCAPE_RESOLUTION] [-d DIRTY] [-w WAIT_MIN] [-m WALL_MIN] [-u USD] [-H HOTSPOTS_CSV] [-N NOTE] [-B BRANCH]
  -T TIER: T1-trivial | T2-localized | T3-cross-file | T4-high-risk (default T2-localized)
  -c COMBO: neon-direct (T1 only) | neon+opus-xhigh | opus-arch+opus-xhigh
  -r REVIEWER: opus-xhigh | dual(opus-xhigh+neon-high) | neon-fallback | none
  -g, --first-push-green FIRST_PUSH_GREEN: true | false (default: unknown)
  -x CI_CLASS: none | flake | main_regression | <exact-gate-escape> (default none)
  -e, --escaped-defects ESCAPED: true | false | <number of escaped defects> (default: unknown)
  -R ESCAPE_RESOLUTION: what has settled the escaped defects recorded for SLICE before, such as "fixed in PR #99";
     until then retro.sh --strict fails
  -d DIRTY: true | false (default false)
  -w WAIT_MIN: minutes spent waiting for review (default 0); with any other value pass -m WALL_MIN too, because an
     omitted -m is the run time of Claude only, without the wait
  -n, -f, -m, -u: when omitted, computed from the runs of SLICE in telemetry/runs.jsonl (without any: 1, 0, 0, 0)
  -B BRANCH: for these, also count the runs on BRANCH that name no slice, neither in slice_id nor in
     circuit_breaker.routing.slice_id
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
STATE_DIR="${AHOO_SWARM_STATE_DIR:-${HOME:+$HOME/.gemini/config/state/ahoo-claude-swarm}}"

SLICE='' COMBO='' REVIEWER='' TIER='T2-localized' VER_OVR='' PR=0 ROUNDS=1 B_FOUND=0 B_CONF=0
FPG=null CI_CLASS=none ESCAPED=null ESCAPED_COUNT=null RESOLUTION='' DIRTY=false WAIT_MIN=0 WALL_MIN=0 USD=0
HOTSPOTS='' NOTE='' BRANCH=''
HAS_USD=0 HAS_WALL=0 HAS_ROUNDS=0 HAS_BFOUND=0 HAS_FPG=0 HAS_ESCAPED=0 # 1 once the flag was passed, whatever its value

# getopts knows no long flags, so the two there are become short ones. Every flag takes a value, which may look like
# another flag, and nothing but flags and their values is expected.
ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --first-push-green) [ $# -ge 2 ] || usage; ARGS+=(-g "$2"); shift 2 ;;
    --first-push-green=*) ARGS+=(-g "${1#*=}"); shift ;;
    --escaped-defects) [ $# -ge 2 ] || usage; ARGS+=(-e "$2"); shift 2 ;;
    --escaped-defects=*) ARGS+=(-e "${1#*=}"); shift ;;
    --*) usage ;;
    -?) [ $# -ge 2 ] || usage; ARGS+=("$1" "$2"); shift 2 ;;
    -?*) ARGS+=("$1"); shift ;;
    *) usage ;;
  esac
done
set -- ${ARGS[@]+"${ARGS[@]}"}

while getopts 's:c:r:T:V:p:n:f:k:g:x:e:R:d:w:m:u:H:N:B:' opt; do
  case "$opt" in
    s) SLICE=$OPTARG ;;
    c) COMBO=$OPTARG ;;
    r) REVIEWER=$OPTARG ;;
    T) TIER=$OPTARG ;;
    V) VER_OVR=$OPTARG ;;
    p) PR=$OPTARG ;;
    n) ROUNDS=$OPTARG; HAS_ROUNDS=1 ;;
    f) B_FOUND=$OPTARG; HAS_BFOUND=1 ;;
    k) B_CONF=$OPTARG ;;
    g) FPG=$OPTARG; HAS_FPG=1 ;;
    x) CI_CLASS=$OPTARG ;;
    e) ESCAPED=$OPTARG; HAS_ESCAPED=1 ;;
    R) RESOLUTION=$OPTARG ;;
    d) DIRTY=$OPTARG ;;
    w) WAIT_MIN=$OPTARG ;;
    m) WALL_MIN=$OPTARG; HAS_WALL=1 ;;
    u) USD=$OPTARG; HAS_USD=1 ;;
    H) HOTSPOTS=$OPTARG ;;
    N) NOTE=$OPTARG ;;
    B) BRANCH=$OPTARG ;;
    *) usage ;;
  esac
done

[ -n "$SLICE" ] && [ -n "$COMBO" ] && [ -n "$REVIEWER" ] || usage
[ -z "$VER_OVR" ] || PLUGIN_VER=$VER_OVR

# need FLAG VALUE REGEX WHAT: a value of another kind ends this script before it has written anything.
need() {
  local flag=$1 value=$2 regex=$3 what=$4
  if ! [[ $value =~ $regex ]]; then
    echo "ERROR: $flag takes $what, not '$value'" >&2
    usage
  fi
}
BOOL_RE='^(true|false)$'
COUNT_RE='^(0|[1-9][0-9]*)$'
AMOUNT_RE='^(0|[1-9][0-9]*)(\.[0-9]+)?$'
need -p "$PR" "$COUNT_RE" "a non-negative integer"
need -n "$ROUNDS" "$COUNT_RE" "a non-negative integer"
need -f "$B_FOUND" "$COUNT_RE" "a non-negative integer"
need -k "$B_CONF" "$COUNT_RE" "a non-negative integer"
need -d "$DIRTY" "$BOOL_RE" "true or false"
need -w "$WAIT_MIN" "$AMOUNT_RE" "a non-negative number"
need -m "$WALL_MIN" "$AMOUNT_RE" "a non-negative number"
need -u "$USD" "$AMOUNT_RE" "a non-negative number"
[ "$HAS_FPG" = 0 ] || need -g "$FPG" "$BOOL_RE" "true or false"
if [ "$HAS_ESCAPED" = 1 ]; then
  case "$ESCAPED" in
    true) ESCAPED_COUNT=1 ;;
    false) ESCAPED_COUNT=0 ;;
    *)
      need -e "$ESCAPED" "$COUNT_RE" "true, false or a non-negative integer"
      ESCAPED_COUNT=$ESCAPED ESCAPED=true
      [ "$ESCAPED_COUNT" != 0 ] || ESCAPED=false ;;
  esac
fi

GITDIR=$(git rev-parse --path-format=absolute --git-common-dir)
REPO_NAME=$(basename "$(dirname "$GITDIR")")
TEL_DIR="$GITDIR/collab/telemetry"
mkdir -p "$TEL_DIR"
[ -z "$STATE_DIR" ] || mkdir -p "$STATE_DIR"
OUT_FILE="$TEL_DIR/outcomes.jsonl"
RUNS_FILE="$TEL_DIR/runs.jsonl"
TS=$(date -u +"%Y-%m-%dT%H:%M:%SZ")

CB="$PLUGIN_ROOT/skills/claude-collab/scripts/circuit-breaker.py"

HOTSPOTS_JSON='[]'
if [ -n "$HOTSPOTS" ]; then
  HOTSPOTS_JSON=$(printf '%s' "$HOTSPOTS" | tr ',' '\n' | sed '/^$/d' | jq -R . | jq -s .)
fi

# The omitted metrics, from the runs of this slice. What is missing in AUTO keeps its default, and that is everything
# when the ledger cannot be read; lines that are not a JSON object are skipped.
AUTO='{}'
if [ "$HAS_USD$HAS_WALL$HAS_ROUNDS$HAS_BFOUND" != 1111 ] && [ -r "$RUNS_FILE" ] && [ -s "$RUNS_FILE" ]; then
  AUTO=$(jq -Rnc \
    --arg slice "$SLICE" \
    --arg branch "$BRANCH" \
    --argjson has_usd "$HAS_USD" \
    --argjson has_wall "$HAS_WALL" \
    --argjson has_rounds "$HAS_ROUNDS" \
    --argjson has_bfound "$HAS_BFOUND" '
    def num: if type == "number" then . else 0 end;
    def str: if type == "string" then . else "" end;
    # The slice that the run names, else the one that the circuit breaker found active on its branch.
    def row_slice:
      (.slice_id | str) as $s
      | if $s != "" then $s
        elif (.circuit_breaker | type) == "object" and (.circuit_breaker.routing | type) == "object" then
          (.circuit_breaker.routing.slice_id | str)
        else ""
        end;
    def row_cost: if (.session_cost_usd | type) == "number" then .session_cost_usd else (.cost_usd | num) end;
    # What each run added to the cost of its session, which is cumulative: as with_deltas in retro.sh. This needs all
    # runs of the session, also those that it had for another slice.
    def with_deltas:
      to_entries
      | map(.value + {_idx: .key, _cost: (.value | row_cost)})
      | group_by((._idx | tostring) as $i | (.session_id | str) | if . != "" then . else "__nosid_" + $i end)
      | map(
          sort_by((.ts | str), ._idx)
          | . as $g
          | [range(length) | . as $i |
              (([$g[:$i][]._cost] | max) // 0) as $prev_max |
              ($g[$i]._cost - $prev_max) as $raw_delta |
              $g[$i] + { delta_cost_usd: (if $raw_delta < 0 then 0 else $raw_delta end) }
            ]
        )
      | add // [];
    # The rounds of a resumed session repeat what it reported before: take its maximum, and every row without a session.
    def per_session(value):
      (([.[] | select((.session_id | str) != "")] | group_by(.session_id) | map(map(value) | max) | add) // 0)
      + (([.[] | select((.session_id | str) == "") | value] | add) // 0);
    [
      inputs | fromjson? | select(type == "object")
      | select((.synthetic == true or (.circuit_breaker | type == "object" and .synthetic == true)) | not)
    ]
    | with_deltas
    | map(select(row_slice as $s | $s == $slice or ($branch != "" and $s == "" and (.branch | str) == $branch))) as $runs
    | [$runs[] | select(.role == "review" or .role == "rereview")] as $reviews
    | {}
    | if $has_usd == 0 then .usd = ((($runs | map(.delta_cost_usd) | add) // 0) * 100 | round / 100) else . end
    | if $has_wall == 0 then .wall = ((($runs | map(.duration_ms | num) | add) // 0) * 10 / 60000 | round / 10) else . end
    | if $has_rounds == 0 and ($reviews | length) > 0 then .rounds = ($reviews | length) else . end
    | if $has_bfound == 0 then .found = ($reviews | per_session(.open_blocking | num)) else . end
  ' "$RUNS_FILE" 2>/dev/null) || AUTO='{}'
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
  --argjson escn "$ESCAPED_COUNT" \
  --arg resolution "$RESOLUTION" \
  --argjson dirty "$DIRTY" \
  --argjson wmin "$WAIT_MIN" \
  --argjson wall "$WALL_MIN" \
  --argjson usd "$USD" \
  --argjson hs "$HOTSPOTS_JSON" \
  --arg note "$NOTE" \
  --argjson auto "$AUTO" \
  '{
    ts: $ts, plugin_version: $ver, repo: $repo, slice_id: $slice, tier: $tier,
    pr: $pr, impl_combo: $combo, reviewer_combo: $reviewer,
    review_rounds: ($auto.rounds // $rounds), blockers_found: ($auto.found // $bf), blockers_confirmed: $bc,
    first_push_green: $fpg, ci_failure_class: $ci, escaped_defect: $esc, escaped_defects: $escn,
    dirty_conflict: $dirty, review_wait_min: $wmin, wall_clock_min: ($auto.wall // $wall),
    total_claude_usd: ($auto.usd // $usd), conflict_files: $hs, note: $note
  }
  + (if $resolution != "" then {escape_resolution: $resolution} else {} end)')

printf '%s\n' "$line" >>"$OUT_FILE"
[ -z "$STATE_DIR" ] || printf '%s\n' "$line" >>"$STATE_DIR/outcomes.jsonl"
echo "RECORDED $SLICE (tier=$TIER, v=$PLUGIN_VER) -> $OUT_FILE"

if [ "$HAS_WALL" -eq 0 ] && printf '%s\n' "$line" | jq -e '.review_wait_min > .wall_clock_min' >/dev/null; then
  printf '%s\n' "$line" | jq -r '
    "WARN: -w \(.review_wait_min) exceeds the auto-filled wall_clock_min \(.wall_clock_min), which is the run time of Claude without the wait; pass -m <wall_min> with -w"
  ' >&2
fi

# A broken base holds the pushes of every lane, so arming it stays a decision of the coordinator: only say how.
if [ "$CI_CLASS" = "main_regression" ] && [ ! -f "$GITDIR/collab/main-broken.json" ]; then
  BASE_GUESS=$(git symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed 's|^origin/||' || echo "")
  : "${BASE_GUESS:=main}"
  SHA_GUESS=$(git rev-parse --short "origin/$BASE_GUESS" 2>/dev/null || git rev-parse --short HEAD 2>/dev/null || echo "<sha>")
  cat >&2 <<EOF
NOTE: main-broken.json is not armed (not auto-armed by record-outcome.sh). To hold pushes until fixed, run:
  python3 -B -I -S "$CB" main-broken arm --base "$BASE_GUESS" --sha "$SHA_GUESS" --symptom "<symptom>" --owner "<owner>"
EOF
fi
