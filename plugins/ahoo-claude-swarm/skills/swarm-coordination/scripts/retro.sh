#!/usr/bin/env bash
# retro.sh [--global] [--sync] [--strict] [--compare-versions OLD NEW]
# Stratified empirical A/B retrospective, anomaly trigger detector, circuit breaker summary, and lexicographic
# quality-first canary/rollback comparator.
# The gate escape alert looks at the last 20 outcomes, and the wrong_model, tree_modified and scope alerts at the last 50
# runs. An escaped defect does not grow old: it counts until a later outcome of its slice says what has settled it
# (record-outcome.sh -R).
# Whether first pushes were green is taken from what the forge says (synced_prs.jsonl), and from the recorded outcomes only
# as long as the forge has said nothing. What nobody knows (null) counts neither way.
# Anomalies are only reported. With --strict they also exit 1, after the full report, when an escaped defect is unresolved
# or the last 50 runs hold a wrong_model or tree_modified, and when outcomes.jsonl or runs.jsonl is there but holds lines
# that nobody can read: what these would say is not known. A ledger that is not there at all is none.
set -euo pipefail

usage() {
  echo "Usage: retro.sh [--global] [--sync] [--strict] [--compare-versions OLD NEW]" >&2
  exit 64
}

GLOBAL=0
DO_SYNC=0
STRICT=0
CMP_OLD='' CMP_NEW=''
while [ $# -gt 0 ]; do
  case "$1" in
    --global) GLOBAL=1; shift ;;
    --sync) DO_SYNC=1; shift ;;
    --strict) STRICT=1; shift ;;
    --compare-versions)
      [ $# -ge 3 ] || usage
      CMP_OLD=$2; CMP_NEW=$3; shift 3 ;;
    *) usage ;;
  esac
done

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
STATE_DIR="${AHOO_SWARM_STATE_DIR:-${HOME:+$HOME/.gemini/config/state/ahoo-claude-swarm}}"

# Whether a ledger is known (its path is not empty) and holds anything.
has_rows() { [ -n "$1" ] && [ -s "$1" ]; }

if [ "$DO_SYNC" = 1 ]; then
  if [ -z "$STATE_DIR" ]; then
    echo "WARN: --sync needs AHOO_SWARM_STATE_DIR or HOME; showing cached telemetry" >&2
  elif git rev-parse --git-common-dir >/dev/null 2>&1; then
    SYNC_BASE=$(git symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed 's|^origin/||' || echo "")
    : "${SYNC_BASE:=main}"
    echo "Syncing merged PRs against base '$SYNC_BASE'..." >&2
    "$SCRIPT_DIR/sync-outcomes.sh" "$SYNC_BASE" >&2 || echo "WARN: sync-outcomes.sh failed; showing cached telemetry" >&2
  else
    echo "WARN: --sync requires running inside a git repository; showing cached telemetry" >&2
  fi
fi
if [ "$GLOBAL" = 1 ]; then
  if [ -n "$STATE_DIR" ]; then
    RUNS_FILE="$STATE_DIR/runs.jsonl"
    OUT_FILE="$STATE_DIR/outcomes.jsonl"
    SYNCED_FILE="$STATE_DIR/synced_prs.jsonl"
    BREAKER_FILE="$STATE_DIR/breaker_events.jsonl"
  else
    echo "WARN: neither AHOO_SWARM_STATE_DIR nor HOME is set, so there is no global telemetry to read" >&2
    RUNS_FILE='' OUT_FILE='' SYNCED_FILE='' BREAKER_FILE=''
  fi
  SCOPE="GLOBAL"
else
  GITDIR=$(git rev-parse --path-format=absolute --git-common-dir)
  RUNS_FILE="$GITDIR/collab/telemetry/runs.jsonl"
  OUT_FILE="$GITDIR/collab/telemetry/outcomes.jsonl"
  SYNCED_FILE="$GITDIR/collab/telemetry/synced_prs.jsonl"
  BREAKER_FILE="$GITDIR/collab/telemetry/breaker_events.jsonl"
  SCOPE="REPO ($(basename "$(dirname "$GITDIR")"))"
fi

TMP_DIR=$(mktemp -d "${TMPDIR:-/tmp}/retro.XXXXXX")
trap 'rm -rf "$TMP_DIR"' EXIT

# Copies the lines of a ledger that are a JSON object, so that a torn line costs neither a section nor the report.
# Sets SANITIZED to the copy (empty without a readable ledger), LEDGER_BROKEN=1 when nothing in the ledger can be used, and
# LEDGER_SKIPPED to the number of lines that were left out.
sanitize_jsonl() {
  local src=$1 dst=$2 lines valid skipped
  SANITIZED='' LEDGER_BROKEN=0 LEDGER_SKIPPED=0
  [ -n "$src" ] && [ -e "$src" ] || return 0
  if [ ! -f "$src" ] || [ ! -r "$src" ]; then
    echo "WARN: cannot read $src" >&2
    LEDGER_BROKEN=1
    return 0
  fi
  # Counted before the copy: a row that is appended meanwhile must not look like a malformed one.
  lines=$(LC_ALL=C grep -c '[^[:space:]]' "$src" || true)
  jq -Rnc 'inputs | fromjson? | objects' "$src" >"$dst" 2>/dev/null || true
  valid=$(wc -l <"$dst" | tr -d ' ')
  skipped=$((lines - valid))
  if [ "$skipped" -gt 0 ]; then
    echo "WARN: skipped $skipped malformed line(s) in $src" >&2
    LEDGER_SKIPPED=$skipped
    [ "$valid" -gt 0 ] || LEDGER_BROKEN=1
  fi
  SANITIZED=$dst
}

ORIG_OUT_FILE=$OUT_FILE ORIG_RUNS_FILE=$RUNS_FILE ORIG_BREAKER_FILE=$BREAKER_FILE
sanitize_jsonl "$OUT_FILE" "$TMP_DIR/outcomes.jsonl"; OUT_FILE=$SANITIZED OUT_BROKEN=$LEDGER_BROKEN OUT_SKIPPED=$LEDGER_SKIPPED
sanitize_jsonl "$RUNS_FILE" "$TMP_DIR/runs.jsonl"; RUNS_FILE=$SANITIZED RUNS_BROKEN=$LEDGER_BROKEN RUNS_SKIPPED=$LEDGER_SKIPPED
sanitize_jsonl "$SYNCED_FILE" "$TMP_DIR/synced_prs.jsonl"; SYNCED_FILE=$SANITIZED
sanitize_jsonl "$BREAKER_FILE" "$TMP_DIR/breaker_events.jsonl"; BREAKER_FILE=$SANITIZED BREAKER_BROKEN=$LEDGER_BROKEN

echo "============================================================"
echo "  EMPIRICAL SELF-ITERATION RETROSPECTIVE [$SCOPE]"
echo "============================================================"

# What several sections ask of outcomes.
OUTCOME_DEFS='
  # The share of true among known values, in percent; null without any.
  def pct_true: map(select(. != null)) | if length == 0 then null else ((map(select(. == true)) | length) * 1000 / length | round / 10) end;
  def is_escape: .escaped_defect == true or ((.escaped_defects | type) == "number" and .escaped_defects > 0);
  # How many escapes in all rows have no later row of the same slice that says what has settled them. A row settles what
  # came before it, and not what it reports itself.
  def unresolved_escapes:
    def key: [(.repo // ""), (.slice_id // "")] | tojson;
    def settles: (.escape_resolution | type) == "string" and (.escape_resolution | test("\\S"));
    to_entries as $rows
    | (reduce ($rows[] | select(.value | settles)) as $row ({}; .[$row.value | key] = $row.key)) as $settled_at
    | [$rows[] | select(.value | is_escape) | select(.key >= ($settled_at[.value | key] // -1))]
    | length;
'

echo ""
echo "=== 0. ANOMALY & IMMEDIATE SELF-CORRECTION TRIGGERS ==="
anomalies=0 # triggered alerts of both blocks below
synced_known=0
if has_rows "$SYNCED_FILE"; then
  synced_known=$(jq -s 'map(select(.first_push_green_inferred != null)) | length' "$SYNCED_FILE")
fi
if has_rows "$OUT_FILE" || [ "$synced_known" -gt 0 ]; then
  alerts=$(jq -n --slurpfile outcomes "${OUT_FILE:-/dev/null}" --slurpfile synced "${SYNCED_FILE:-/dev/null}" "$OUTCOME_DEFS"'
    # By the time of the merge: a sync appends the PRs as the forge lists them, which is the newest one first.
    ([$synced[] | select(.first_push_green_inferred != null)]
      | sort_by(.ts | if type == "string" then . else "" end) | map(.first_push_green_inferred)) as $inferred |
    (if ($inferred | length) > 0 then "synced_prs" else "outcomes" end) as $source |
    (if $source == "synced_prs" then $inferred else [$outcomes[] | .first_push_green | select(. != null)] end) as $known |
    ($known[-10:] | pct_true) as $last10_fpg |
    ($outcomes[-20:]) as $last20 |
    ($outcomes | unresolved_escapes) as $unresolved |
    ([$last20[] | select(.first_push_green == false and .ci_failure_class != "none" and .ci_failure_class != "flake" and .ci_failure_class != "main_regression") | .ci_failure_class]
      | group_by(.) | map(select(length >= 2) | {class: .[0], count: length})) as $rec_esc |
    {
      escaped_defects_alert: ($unresolved > 0),
      unresolved_escapes: $unresolved,
      escaped_defects_count: ([$outcomes[] | select(is_escape)] | length),
      escaped_defects_recent_count: ([$last20[] | select(is_escape)] | length),
      first_push_green_source: $source,
      last10_first_push_green_pct: $last10_fpg,
      low_first_push_green_alert: (($known | length) >= 5 and $last10_fpg < 90),
      recurring_gate_escapes: $rec_esc
    }
  ')
  printf '%s\n' "$alerts"
  triggered=$(printf '%s\n' "$alerts" | jq '
    [.escaped_defects_alert, .low_first_push_green_alert, (.recurring_gate_escapes | length > 0)]
    | map(select(.)) | length
  ')
  anomalies=$((anomalies + triggered))
else
  echo "NO_OUTCOMES_RECORDED"
fi

if has_rows "$RUNS_FILE"; then
  alerts=$(jq -s '
    (.[-50:]) as $last50 |
    ([$last50[] | select(.status == "wrong_model")] | length) as $wm |
    ([$last50[] | select(.status == "tree_modified")] | length) as $tm |
    ([$last50[] | select(.status == "scope_violation" or .scope_violated == true)] | length) as $sv |
    ([.[] | select(.role == "rereview" and .resume_gap_sec != null and .resume_gap_sec > 3600)] | length) as $exp_ttl |
    ([.[] | select(.role == "rereview" and .cache_hit_pct != null and (.resume_gap_sec == null or .resume_gap_sec <= 3600))]
      | if length > 0 then (map(.cache_hit_pct) | add / length * 10 | round / 10) else null end) as $ch |
    {
      wrong_model_alert: ($wm > 0),
      tree_modified_alert: ($tm > 0),
      scope_violation_alert: ($sv > 0),
      rereview_avg_cache_hit_pct: $ch,
      rereview_expired_ttl_runs: $exp_ttl,
      low_cache_hit_info: ($ch != null and $ch < 65)
    }
  ' "$RUNS_FILE")
  printf '%s\n' "$alerts"
  # low_cache_hit_info is about cost alone, so it is no anomaly.
  triggered=$(printf '%s\n' "$alerts" | jq '
    [.wrong_model_alert, .tree_modified_alert, .scope_violation_alert]
    | map(select(.)) | length
  ')
  anomalies=$((anomalies + triggered))
fi
echo "anomalies_detected=$anomalies"

echo ""
echo "=== 0B. CIRCUIT BREAKER EVENTS (BY RULE) ==="
if [ "$BREAKER_BROKEN" = 1 ]; then
  echo "BREAKER_EVENTS_UNREADABLE ($ORIG_BREAKER_FILE)"
elif has_rows "$BREAKER_FILE"; then
  jq -s '
    def count($event): [.[] | select(.event == $event)] | length;
    map(select(.event != "test")) # gate runs, which are no transition of a breaker
    | group_by(.rule // "unspecified")
    | map({
        rule: (.[0].rule // "unspecified"),
        trips: count("trip"),
        refusals: count("refuse"),
        denials: count("deny"),
        overrides: count("override"),
        clears: count("clear"),
        arms: count("arm"),
        stale: count("stale"),
        total: length
      })
    | sort_by(-.total, .rule)
  ' "$BREAKER_FILE" || echo "BREAKER_EVENTS_UNREADABLE ($ORIG_BREAKER_FILE)"
else
  echo "NO_BREAKER_EVENTS_RECORDED"
fi

# Slices whose latest review approved them without an open blocker, and that have no outcome; the section is left out
# when there are none.
if has_rows "$RUNS_FILE"; then
  unrecorded=$(jq -s --argjson global "$GLOBAL" --slurpfile outcomes "${OUT_FILE:-/dev/null}" '
    def str: if type == "string" then . else "" end;
    def routing:
      if (.circuit_breaker | type) == "object" and (.circuit_breaker.routing | type) == "object" then .circuit_breaker.routing
      else {} end;
    # The slice that the run names, else the one that the circuit breaker found active on its branch.
    def row_slice: (.slice_id | str) as $s | if $s != "" then $s else (routing.slice_id | str) end;
    def row_tier: [(.tier, routing.tier) | str | select(. != "" and . != "unspecified")][0] // "";
    # Slice names are unique within a repository only.
    def key($slice): if $global == 1 then [(.repo | str), $slice] else [$slice] end;
    def last_named: map(select(. != "")) | last // "";
    (reduce $outcomes[] as $o ({}; .[$o | key(.slice_id | str) | tojson] = true)) as $recorded
    | to_entries
    | map(
        .key as $idx | .value
        | select((.synthetic == true or ((.circuit_breaker | type) == "object" and .circuit_breaker.synthetic == true)) | not)
        # A review of any other status (wrong_model, tree_modified, timeout) says nothing about the slice.
        | select((.role == "review" or .role == "rereview") and .status == "ok")
        | row_slice as $slice
        | select($slice != "")
        | {
            key: key($slice), slice_id: $slice, repo: (.repo | str), tier: row_tier, branch: (.branch | str), ts: (.ts | str),
            _idx: $idx, verdict, open_blocking
          }
      )
    | group_by(.key)
    | map(
        sort_by(.ts, ._idx)
        | select($recorded[.[0].key | tojson] | not)
        | select(last | .verdict == "approved" and (.open_blocking == null or .open_blocking == 0))
      )
    | map({
        repo: (map(.repo) | last_named),
        slice_id: .[0].slice_id,
        tier: (map(.tier) | last_named | if . == "" then "unspecified" else . end),
        branch: (map(.branch) | last_named),
        last_ts: (map(.ts) | max)
      })
    | {total: length, slices: (sort_by(.repo, .slice_id) | group_by(.last_ts) | reverse | (add // [])[:10])}
  ' "$RUNS_FILE" 2>/dev/null) || {
    echo "WARN: could not look for unrecorded approved slices" >&2
    unrecorded='{}'
  }
  unrecorded_count=$(printf '%s\n' "$unrecorded" | jq -r '.total // 0')
  if [ "$unrecorded_count" -gt 0 ]; then
    echo ""
    echo "=== 0C. UNRECORDED APPROVED SLICES ==="
    printf '%s\n' "$unrecorded" | jq '.slices'
    # record-outcome.sh reads the runs of the repository that it is run in.
    where=''
    [ "$GLOBAL" = 0 ] || where=" inside each slice's repo directory"
    hint="Hint: run record-outcome.sh -s <slice_id> -T <tier> -B <branch> -c <impl_combo> -r <reviewer_combo>$where to record each slice outcome."
    [ "$unrecorded_count" -le 10 ] || hint="$hint Showing 10 most recent of $unrecorded_count unrecorded slices."
    printf '%s\n' "$hint"
  fi
fi

echo ""
echo "=== 1. STRATIFIED IMPLEMENTATION A/B (tier x impl_combo) ==="
if has_rows "$OUT_FILE"; then
  jq -s "$OUTCOME_DEFS"'
    group_by([(.tier // "unspecified"), .impl_combo]) | map({
      tier: (.[0].tier // "unspecified"),
      combo: .[0].impl_combo,
      slices: length,
      first_push_green_pct: (map(.first_push_green) | pct_true),
      avg_review_rounds: ((map(.review_rounds) | add) * 100 / length | round / 100),
      escaped_defects: ([.[] | select(is_escape)] | length),
      avg_wall_min: ((map(.wall_clock_min) | add) * 10 / length | round / 10),
      avg_claude_usd: ((map(.total_claude_usd) | add) * 100 / length | round / 100)
    })
  ' "$OUT_FILE"
else
  echo "NO_OUTCOMES_RECORDED"
fi

echo ""
echo "=== 2. STRATIFIED REVIEWER A/B (tier x reviewer_combo) ==="
if has_rows "$OUT_FILE"; then
  jq -s "$OUTCOME_DEFS"'
    group_by([(.tier // "unspecified"), .reviewer_combo]) | map({
      tier: (.[0].tier // "unspecified"),
      reviewer: .[0].reviewer_combo,
      slices: length,
      blockers_confirmed: (map(.blockers_confirmed) | add),
      blockers_found: (map(.blockers_found) | add),
      escaped_defects: ([.[] | select(is_escape)] | length),
      first_push_green_pct: (map(.first_push_green) | pct_true)
    })
  ' "$OUT_FILE"
else
  echo "NO_OUTCOMES_RECORDED"
fi

echo ""
echo "=== 3. RECURRING CONFLICT HOTSPOT FILES (>= 2 => NEW BUCKET) ==="
if has_rows "$OUT_FILE"; then
  jq -s '
    [.[] | select(.dirty_conflict == true) | .conflict_files[]?]
    | group_by(.)
    | map({file: .[0], conflicts: length, promote_to_hotspot_bucket: (length >= 2)})
    | sort_by(-.conflicts)
  ' "$OUT_FILE"
else
  echo "NO_OUTCOMES_RECORDED"
fi

echo ""
echo "=== 4. PER-ROLE COST P50 / P95 (DELTA & SESSION) ==="
if has_rows "$RUNS_FILE"; then
  jq -s '
    def with_deltas:
      to_entries
      | map(.value + {_idx: .key})
      | group_by(if (.session_id // "") != "" then .session_id else ("__nosid_" + (._idx | tostring)) end)
      | map(
          sort_by(.ts // "", ._idx)
          | . as $g
          | [range(length) | . as $i |
              (([$g[:$i][].session_cost_usd // 0] | max) // 0) as $prev_max |
              (($g[$i].session_cost_usd // 0) - $prev_max) as $raw_delta |
              $g[$i] + { delta_cost_usd: (if $raw_delta < 0 then 0 else $raw_delta end) }
            ]
        )
      | add // [];
    with_deltas
    | group_by(.role) | map(
      (map(.delta_cost_usd // 0) | sort) as $dc |
      (
        (
          [.[] | select((.session_id // "") != "")]
          | group_by(.session_id)
          | map(map(.session_cost_usd // 0) | max)
        ) + (
          [.[] | select((.session_id // "") == "") | (.session_cost_usd // 0)]
        )
        | sort
      ) as $sc |
      ($dc | length) as $n |
      ($sc | length) as $sn |
      ($dc[(($n * 50 / 100 | ceil) - 1)]) as $dp50 |
      ($dc[(($n * 95 / 100 | ceil) - 1)]) as $dp95 |
      ($sc[(($sn * 95 / 100 | ceil) - 1)]) as $sp95 |
      {
        role: .[0].role,
        runs: $n,
        sessions: $sn,
        delta_p50_usd: ($dp50 * 100 | round / 100),
        delta_p95_usd: ($dp95 * 100 | round / 100),
        session_p95_usd: ($sp95 * 100 | round / 100)
      }
    )
  ' "$RUNS_FILE"
else
  echo "NO_RUNS_RECORDED"
fi

echo ""
echo "=== 4B. PER-MODEL x ROLE BREAKDOWN ==="
if has_rows "$RUNS_FILE"; then
  jq -s '
    def with_deltas:
      to_entries
      | map(.value + {_idx: .key})
      | group_by(if (.session_id // "") != "" then .session_id else ("__nosid_" + (._idx | tostring)) end)
      | map(
          sort_by(.ts // "", ._idx)
          | . as $g
          | [range(length) | . as $i |
              (([$g[:$i][].session_cost_usd // 0] | max) // 0) as $prev_max |
              (($g[$i].session_cost_usd // 0) - $prev_max) as $raw_delta |
              $g[$i] + { delta_cost_usd: (if $raw_delta < 0 then 0 else $raw_delta end) }
            ]
        )
      | add // [];
    with_deltas
    | group_by([.role, .model]) | map(
      ([.[] | select(.findings_total != null and .findings_total > 0)]) as $rf |
      {
        role: .[0].role,
        model: .[0].model,
        runs: length,
        sessions: (([.[] | select((.session_id // "") != "") | .session_id] | unique | length) + ([.[] | select((.session_id // "") == "")] | length)),
        avg_dur_s: ((map(.duration_ms // 0) | add / length) / 1000 | round),
        avg_thinking_tokens: ((map(.thinking_tokens // 0) | add / length) | round),
        avg_delta_usd: ((map(.delta_cost_usd // 0) | add / length) * 100 | round / 100),
        confirmed_finding_pct: (
          if ($rf | length) == 0 then null
          else (($rf | map(.findings_confirmed // 0) | add) * 1000 / ($rf | map(.findings_total) | add) | round / 10)
          end
        )
      }
    )
  ' "$RUNS_FILE"
else
  echo "NO_RUNS_RECORDED"
fi

echo ""
echo "=== 4C. FORGE SYNCED PR TRUTH (OBJECTIVE) ==="
if has_rows "$SYNCED_FILE"; then
  jq -s '
    group_by(.tier // "unspecified") | map(
      ([.[] | select(.first_push_green_inferred != null)]) as $known |
      ([.[] | select(.commits_count != null) | .commits_count]) as $cc |
      {
        tier: (.[0].tier // "unspecified"),
        merged_prs: length,
        unknown_first_push_prs: (length - ($known | length)),
        first_push_green_inferred_pct: (
          if ($known | length) == 0 then null
          else (([$known[] | select(.first_push_green_inferred == true)] | length) * 1000 / ($known | length) | round / 10)
          end
        ),
        avg_commits: (if ($cc | length) == 0 then null else (($cc | add) * 100 / ($cc | length) | round / 100) end),
        avg_review_rounds: ((map(.review_rounds) | add) * 100 / length | round / 100),
        avg_claude_usd: ((map(.total_claude_usd // 0) | add) * 100 / length | round / 100)
      }
    )
  ' "$SYNCED_FILE"
else
  echo "NO_SYNCED_PRS_RECORDED"
  if [ "$DO_SYNC" -eq 0 ]; then
    echo "Hint: run retro.sh --sync (or sync-outcomes.sh) to populate forge PR truth."
  fi
fi

if [ -n "$CMP_OLD" ] && [ -n "$CMP_NEW" ]; then
  echo ""
  echo "=== 5. CANARY VERSION COMPARISON ($CMP_OLD vs $CMP_NEW) ==="
  if has_rows "$OUT_FILE"; then
    jq -s --arg old "$CMP_OLD" --arg new "$CMP_NEW" "$OUTCOME_DEFS"'
      # Several outcomes of one slice are one slice. The name of a slice is unique within its repository only, and a row
      # without one stands for itself.
      def distinct_slices:
        to_entries
        | map(if (.value.slice_id // "") != "" then [(.value.repo // ""), .value.slice_id] else [.key] end)
        | unique | length;
      def summarize:
        if length == 0 then {slices:0, escaped_defects:0, first_push_green_pct:null, avg_review_rounds:null, avg_claude_usd:null}
        else {
          slices: distinct_slices,
          escaped_defects: ([.[] | select(is_escape)] | length),
          first_push_green_pct: (map(.first_push_green) | pct_true),
          avg_review_rounds: ((map(.review_rounds) | add) * 100 / length | round / 100),
          avg_claude_usd: ((map(.total_claude_usd) | add) * 100 / length | round / 100)
        } end;
      ([.[] | select(.plugin_version == $old)] | summarize) as $o |
      ([.[] | select(.plugin_version == $new)] | summarize) as $n |
      {
        baseline_version: $old,
        canary_version: $new,
        baseline: $o,
        canary: $n,
        verdict: (
          if $n.escaped_defects > 0 then "ROLLBACK_RECOMMENDED (Tier 0 safety floor breached: escaped_defects > 0)"
          elif $n.slices < 10 then "INSUFFICIENT_DATA (need >=10 canary slices)"
          elif $o.first_push_green_pct == null or $n.first_push_green_pct == null then "INSUFFICIENT_DATA (need known first_push_green for baseline and canary)"
          elif ($o.first_push_green_pct - $n.first_push_green_pct) > 5 then "ROLLBACK_RECOMMENDED (Tier 1 regression: first_push_green_pct dropped >5 pp)"
          else "PROMOTE_ELIGIBLE (passes lexicographic quality-first checks)"
          end
        )
      }
    ' "$OUT_FILE"
  else
    echo "NO_OUTCOMES_RECORDED"
  fi
fi

# strict_ledger_fault NAME BROKEN SKIPPED FILE: says that nobody knows what the rows of a ledger were that were left out.
strict_ledger_fault() {
  if [ "$2" = 1 ]; then
    echo "STRICT_BREACH: $1 holds nothing that can be read, so nobody can tell what it would say ($4)" >&2
  elif [ "$3" -gt 0 ]; then
    echo "STRICT_BREACH: $1 holds $3 malformed line(s), and nobody can tell what they would say ($4)" >&2
  else
    return 1
  fi
}

if [ "$STRICT" = 1 ]; then
  # Both ledgers are looked at, and what the other rows say as well, before this fails.
  breached=0
  if strict_ledger_fault outcomes.jsonl "$OUT_BROKEN" "$OUT_SKIPPED" "$ORIG_OUT_FILE"; then breached=1; fi
  if strict_ledger_fault runs.jsonl "$RUNS_BROKEN" "$RUNS_SKIPPED" "$ORIG_RUNS_FILE"; then breached=1; fi
  escaped=0 untrusted=0
  if has_rows "$OUT_FILE"; then
    escaped=$(jq -s "$OUTCOME_DEFS"'unresolved_escapes' "$OUT_FILE")
  fi
  if has_rows "$RUNS_FILE"; then
    untrusted=$(jq -s '[(.[-50:] // [])[] | select(.status == "wrong_model" or .status == "tree_modified")] | length' "$RUNS_FILE")
  fi
  if [ "$escaped" -gt 0 ] || [ "$untrusted" -gt 0 ]; then
    echo "STRICT_BREACH: $escaped unresolved escaped defect(s) in all outcomes, $untrusted wrong_model/tree_modified run(s) in the last 50 runs" >&2
    breached=1
  fi
  [ "$breached" = 0 ] || exit 1
fi
