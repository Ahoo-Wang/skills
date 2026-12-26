#!/usr/bin/env bash
# retro.sh [--global] [--sync] [--compare-versions OLD NEW]
# Stratified empirical A/B retrospective, anomaly trigger detector, P95*2 cap calibrator,
# and lexicographic quality-first canary/rollback comparator.
set -euo pipefail

GLOBAL=0
DO_SYNC=0
CMP_OLD='' CMP_NEW=''
while [ $# -gt 0 ]; do
  case "$1" in
    --global) GLOBAL=1; shift ;;
    --sync) DO_SYNC=1; shift ;;
    --compare-versions)
      [ $# -ge 3 ] || { echo "Usage: retro.sh [--global] [--sync] [--compare-versions OLD NEW]" >&2; exit 64; }
      CMP_OLD=$2; CMP_NEW=$3; shift 3 ;;
    *) echo "Usage: retro.sh [--global] [--sync] [--compare-versions OLD NEW]" >&2; exit 64 ;;
  esac
done

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
STATE_DIR="${AHOO_SWARM_STATE_DIR:-$HOME/.gemini/config/state/ahoo-claude-swarm}"
if [ "$DO_SYNC" = 1 ]; then
  if git rev-parse --git-common-dir >/dev/null 2>&1; then
    SYNC_BASE=$(git symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed 's|^origin/||' || echo "")
    : "${SYNC_BASE:=main}"
    echo "Syncing merged PRs against base '$SYNC_BASE'..." >&2
    "$SCRIPT_DIR/sync-outcomes.sh" "$SYNC_BASE" >&2 || echo "WARN: sync-outcomes.sh failed; showing cached telemetry" >&2
  else
    echo "WARN: --sync requires running inside a git repository; showing cached telemetry" >&2
  fi
fi
if [ "$GLOBAL" = 1 ]; then
  RUNS_FILE="$STATE_DIR/runs.jsonl"
  OUT_FILE="$STATE_DIR/outcomes.jsonl"
  SYNCED_FILE="$STATE_DIR/synced_prs.jsonl"
  SCOPE="GLOBAL"
else
  GITDIR=$(git rev-parse --path-format=absolute --git-common-dir)
  RUNS_FILE="$GITDIR/collab/telemetry/runs.jsonl"
  OUT_FILE="$GITDIR/collab/telemetry/outcomes.jsonl"
  SYNCED_FILE="$GITDIR/collab/telemetry/synced_prs.jsonl"
  SCOPE="REPO ($(basename "$(dirname "$GITDIR")"))"
fi

echo "============================================================"
echo "  EMPIRICAL SELF-ITERATION RETROSPECTIVE [$SCOPE]"
echo "============================================================"

echo ""
echo "=== 0. ANOMALY & IMMEDIATE SELF-CORRECTION TRIGGERS ==="
anomalies=0
if [ -s "$OUT_FILE" ]; then
  jq -s '
    (.[-10:] | if length > 0 then (([.[] | select(.first_push_green == true)] | length) * 1000 / length | round / 10) else 100 end) as $last10_fpg |
    ([.[] | select(.escaped_defect == true)] | length) as $esc |
    ([.[] | select(.first_push_green == false and .ci_failure_class != "none" and .ci_failure_class != "flake" and .ci_failure_class != "main_regression") | .ci_failure_class]
      | group_by(.) | map(select(length >= 2) | {class: .[0], count: length})) as $rec_esc |
    {
      escaped_defects_alert: ($esc > 0),
      escaped_defects_count: $esc,
      last10_first_push_green_pct: $last10_fpg,
      low_first_push_green_alert: (length >= 5 and $last10_fpg < 90),
      recurring_gate_escapes: $rec_esc
    }
  ' "$OUT_FILE"
else
  echo "NO_OUTCOMES_RECORDED"
fi

if [ -s "$RUNS_FILE" ]; then
  jq -s '
    ([.[] | select(.status == "wrong_model")] | length) as $wm |
    ([.[] | select(.status == "tree_modified")] | length) as $tm |
    ([.[] | select(.status == "scope_violation" or .scope_violated == true)] | length) as $sv |
    ([.[] | select(.role == "rereview" and .resume_gap_sec != null and .resume_gap_sec > 3600)] | length) as $exp_ttl |
    ([.[] | select(.role == "rereview" and .cache_hit_pct != null and (.resume_gap_sec == null or .resume_gap_sec <= 3600))]
      | if length > 0 then (map(.cache_hit_pct) | add / length * 10 | round / 10) else null end) as $ch |
    {
      wrong_model_alert: ($wm > 0),
      tree_modified_alert: ($tm > 0),
      scope_violation_alert: ($sv > 0),
      rereview_avg_cache_hit_pct: $ch,
      rereview_expired_ttl_runs: $exp_ttl,
      low_cache_hit_alert: ($ch != null and $ch < 65)
    }
  ' "$RUNS_FILE"
fi

echo ""
echo "=== 1. STRATIFIED IMPLEMENTATION A/B (tier x impl_combo) ==="
if [ -s "$OUT_FILE" ]; then
  jq -s '
    group_by([(.tier // "unspecified"), .impl_combo]) | map({
      tier: (.[0].tier // "unspecified"),
      combo: .[0].impl_combo,
      slices: length,
      first_push_green_pct: (([.[] | select(.first_push_green == true)] | length) * 1000 / length | round / 10),
      avg_review_rounds: ((map(.review_rounds) | add) * 100 / length | round / 100),
      escaped_defects: ([.[] | select(.escaped_defect == true)] | length),
      avg_wall_min: ((map(.wall_clock_min) | add) * 10 / length | round / 10),
      avg_claude_usd: ((map(.total_claude_usd) | add) * 100 / length | round / 100)
    })
  ' "$OUT_FILE"
else
  echo "NO_OUTCOMES_RECORDED"
fi

echo ""
echo "=== 2. STRATIFIED REVIEWER A/B (tier x reviewer_combo) ==="
if [ -s "$OUT_FILE" ]; then
  jq -s '
    group_by([(.tier // "unspecified"), .reviewer_combo]) | map({
      tier: (.[0].tier // "unspecified"),
      reviewer: .[0].reviewer_combo,
      slices: length,
      blockers_confirmed: (map(.blockers_confirmed) | add),
      blockers_found: (map(.blockers_found) | add),
      escaped_defects: ([.[] | select(.escaped_defect == true)] | length),
      first_push_green_pct: (([.[] | select(.first_push_green == true)] | length) * 1000 / length | round / 10)
    })
  ' "$OUT_FILE"
else
  echo "NO_OUTCOMES_RECORDED"
fi

echo ""
echo "=== 3. RECURRING CONFLICT HOTSPOT FILES (>= 2 => NEW BUCKET) ==="
if [ -s "$OUT_FILE" ]; then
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
echo "=== 4. PER-ROLE COST P50 / P95 (DELTA & SESSION) & RECOMMENDED CAP (P95 * 2) ==="
if [ -s "$RUNS_FILE" ]; then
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
        session_p95_usd: ($sp95 * 100 | round / 100),
        recommended_cap_usd: (if $sn >= 50 then (($sp95 * 2) | ceil) else "need >=50 sessions" end)
      }
    )
  ' "$RUNS_FILE"
else
  echo "NO_RUNS_RECORDED"
fi

echo ""
echo "=== 4B. PER-MODEL x ROLE BREAKDOWN ==="
if [ -s "$RUNS_FILE" ]; then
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
if [ -s "$SYNCED_FILE" ]; then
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
fi

if [ -n "$CMP_OLD" ] && [ -n "$CMP_NEW" ]; then
  echo ""
  echo "=== 5. CANARY VERSION COMPARISON ($CMP_OLD vs $CMP_NEW) ==="
  if [ -s "$OUT_FILE" ]; then
    jq -s --arg old "$CMP_OLD" --arg new "$CMP_NEW" '
      def summarize:
        if length == 0 then {slices:0, escaped_defects:0, first_push_green_pct:null, avg_review_rounds:null, avg_claude_usd:null}
        else {
          slices: length,
          escaped_defects: ([.[] | select(.escaped_defect == true)] | length),
          first_push_green_pct: (([.[] | select(.first_push_green == true)] | length) * 1000 / length | round / 10),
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
          elif $n.slices < 5 then "INSUFFICIENT_DATA (need >=5 canary slices)"
          elif ($o.first_push_green_pct != null) and (($o.first_push_green_pct - $n.first_push_green_pct) > 5) then "ROLLBACK_RECOMMENDED (Tier 1 regression: first_push_green_pct dropped >5 pp)"
          else "PROMOTE_ELIGIBLE (passes lexicographic quality-first checks)"
          end
        )
      }
    ' "$OUT_FILE"
  else
    echo "NO_OUTCOMES_RECORDED"
  fi
fi
