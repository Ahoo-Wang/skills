#!/usr/bin/env bash
# kpi.sh [--global] [--sync] — Summarize live collaboration KPIs from auto-logged runs.jsonl & outcomes.jsonl.
set -euo pipefail

GLOBAL=0
DO_SYNC=0
while [ $# -gt 0 ]; do
  case "$1" in
    --global) GLOBAL=1; shift ;;
    --sync) DO_SYNC=1; shift ;;
    *) echo "Usage: kpi.sh [--global] [--sync]" >&2; exit 64 ;;
  esac
done

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
STATE_DIR="${AHOO_SWARM_STATE_DIR:-${HOME:+$HOME/.gemini/config/state/ahoo-claude-swarm}}"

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

if [ "$GLOBAL" = 1 ] && [ -z "$STATE_DIR" ]; then
  echo "WARN: neither AHOO_SWARM_STATE_DIR nor HOME is set, so there is no global telemetry to read" >&2
  RUNS_FILE='' OUT_FILE='' SYNCED_FILE='' SCOPE="GLOBAL"
elif [ "$GLOBAL" = 1 ]; then
  RUNS_FILE="$STATE_DIR/runs.jsonl"
  OUT_FILE="$STATE_DIR/outcomes.jsonl"
  SCOPE="GLOBAL ($STATE_DIR)"
  SYNCED_FILE="$STATE_DIR/synced_prs.jsonl"
else
  GITDIR=$(git rev-parse --path-format=absolute --git-common-dir)
  RUNS_FILE="$GITDIR/collab/telemetry/runs.jsonl"
  OUT_FILE="$GITDIR/collab/telemetry/outcomes.jsonl"
  SYNCED_FILE="$GITDIR/collab/telemetry/synced_prs.jsonl"
  SCOPE="REPO ($(basename "$(dirname "$GITDIR")"))"
fi

echo "=== CLAUDE RECEIPT METRICS [$SCOPE] ==="
if [ -s "$RUNS_FILE" ]; then
  jq -s '
    def dedup_cost:
      (
        ([.[] | select((.session_id // "") != "")]
          | group_by(.session_id)
          | map(map(.session_cost_usd // 0) | max)
          | add) // 0
      ) + (
        ([.[] | select((.session_id // "") == "") | (.session_cost_usd // 0)] | add) // 0
      );
    {
      total_runs: length,
      unique_sessions: (
        ([.[] | select((.session_id // "") != "") | .session_id] | unique | length)
        + ([.[] | select((.session_id // "") == "")] | length)
      ),
      ok_runs: ([.[] | select(.status == "ok")] | length),
      refused_runs: ([.[] | select(.status == "refused")] | length),
      wrong_model_runs: ([.[] | select(.status == "wrong_model")] | length),
      tree_modified_runs: ([.[] | select(.status == "tree_modified")] | length),
      rereview_cache_hit_pct: (
        [.[] | select(.role == "rereview" and ((.cache_read_tokens + .cache_creation_tokens + .input_tokens) > 0))] as $rr |
        if ($rr | length) == 0 then null
        else (($rr | map(.cache_read_tokens) | add) * 1000 / ($rr | map(.cache_read_tokens + .cache_creation_tokens + .input_tokens) | add) | round / 10)
        end
      ),
      confirmed_finding_pct: (
        [.[] | select(.findings_total != null and .findings_total > 0)] as $rf |
        if ($rf | length) == 0 then null
        else (($rf | map(.findings_confirmed // 0) | add) * 1000 / ($rf | map(.findings_total) | add) | round / 10)
        end
      ),
      total_cost_usd: (dedup_cost * 100 | round / 100)
    }
  ' "$RUNS_FILE"
else
  echo "NO_RUNS_YET"
fi

echo ""
echo "=== SLICE DELIVERY OUTCOMES [$SCOPE] ==="
if [ -s "$OUT_FILE" ]; then
  jq -s '
    {
      total_slices: length,
      first_push_green_pct: (([.[] | select(.first_push_green == true)] | length) * 1000 / length | round / 10),
      escaped_defects: ([.[] | select(.escaped_defect == true)] | length),
      dirty_conflict_pct: (([.[] | select(.dirty_conflict == true)] | length) * 1000 / length | round / 10),
      avg_review_rounds: ((map(.review_rounds) | add) * 100 / length | round / 100),
      review_wait_pct: (
        (map(.wall_clock_min) | add) as $w |
        if $w == 0 then null else ((map(.review_wait_min) | add) * 1000 / $w | round / 10) end
      ),
      cost_per_confirmed_blocker_usd: (
        (map(.blockers_confirmed) | add) as $bc |
        if $bc == 0 then null else ((map(.total_claude_usd) | add) * 100 / $bc | round / 100) end
      )
    }
  ' "$OUT_FILE"
else
  echo "NO_OUTCOMES_YET"
fi

echo ""
echo "=== FORGE SYNCED PR TRUTH [$SCOPE] ==="
if [ -s "$SYNCED_FILE" ]; then
  jq -s '
    ([.[] | select(.first_push_green_inferred != null)]) as $known |
    ([.[] | select(.commits_count != null) | .commits_count]) as $cc |
    {
      synced_prs: length,
      unknown_first_push_prs: (length - ($known | length)),
      first_push_green_inferred_pct: (
        if ($known | length) == 0 then null
        else (([$known[] | select(.first_push_green_inferred == true)] | length) * 1000 / ($known | length) | round / 10)
        end
      ),
      avg_commits_per_pr: (if ($cc | length) == 0 then null else (($cc | add) * 100 / ($cc | length) | round / 100) end),
      total_ship_holds: (map(.ship_holds) | add),
      total_claude_usd: (map(.total_claude_usd // 0) | add | . * 100 | round / 100)
    }
  ' "$SYNCED_FILE"
else
  echo "NO_SYNCED_PRS_YET"
fi
