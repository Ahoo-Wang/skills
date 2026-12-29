#!/usr/bin/env bash
# eval-replay.sh — Golden-case historical bug regression replay harness for self-iteration.
# Stores ONLY sanitized metadata (repo path, base_sha, head_sha, tier, expected invariant, optional file/pattern).
set -euo pipefail

usage() {
  cat >&2 <<'EOF'
Usage:
  eval-replay.sh add --id <id> --repo <path> --base <sha> --head <sha> --tier <T1..T4> --expected <desc> [--file <relpath>] [--pattern <regex>]
  eval-replay.sh list
  eval-replay.sh run [--case <id> | --all] [--min-cases <n>] [--model <model>] [--prompt <file>]
      Fails when there are fewer cases than --min-cases (1 or more, 1 by default): no case proves nothing.
EOF
  exit 64
}

[ $# -ge 1 ] || usage
CMD=$1; shift

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
RUNNER="$SCRIPT_DIR/claude-run.sh"
REVIEW_TREE="$SCRIPT_DIR/review-tree.sh"
SCHEMA="$SCRIPT_DIR/../schemas/findings.json"
STATE_DIR="${AHOO_SWARM_STATE_DIR:-${HOME:+$HOME/.gemini/config/state/ahoo-claude-swarm}}"
[ -n "$STATE_DIR" ] || { echo "ERROR: golden cases need AHOO_SWARM_STATE_DIR or HOME" >&2; exit 1; }
CASES_DIR="$STATE_DIR/golden-cases"
mkdir -p "$CASES_DIR"

case "$CMD" in
  add)
    ID='' REPO='' BASE='' HEAD_SHA='' TIER='T3-cross-file' EXPECTED='' EXP_FILE='' EXP_PAT=''
    while [ $# -gt 0 ]; do
      case "$1" in
        --id) ID=$2; shift 2 ;;
        --repo) REPO=$2; shift 2 ;;
        --base) BASE=$2; shift 2 ;;
        --head) HEAD_SHA=$2; shift 2 ;;
        --tier) TIER=$2; shift 2 ;;
        --expected) EXPECTED=$2; shift 2 ;;
        --file) EXP_FILE=$2; shift 2 ;;
        --pattern) EXP_PAT=$2; shift 2 ;;
        *) usage ;;
      esac
    done
    [ -n "$ID" ] && [ -n "$REPO" ] && [ -n "$BASE" ] && [ -n "$HEAD_SHA" ] && [ -n "$EXPECTED" ] || usage
    REPO_ABS=$(cd "$REPO" && pwd -P)
    git -C "$REPO_ABS" rev-parse --verify "${BASE}^{commit}" >/dev/null
    git -C "$REPO_ABS" rev-parse --verify "${HEAD_SHA}^{commit}" >/dev/null
    TS=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
    jq -n --arg ts "$TS" --arg id "$ID" --arg repo "$REPO_ABS" --arg base "$BASE" \
          --arg head "$HEAD_SHA" --arg tier "$TIER" --arg exp "$EXPECTED" \
          --arg ef "$EXP_FILE" --arg ep "$EXP_PAT" \
      '{ts:$ts, id:$id, repo:$repo, base_sha:$base, head_sha:$head, tier:$tier, expected_invariant:$exp, expected_file:$ef, expected_pattern:$ep}' \
      >"$CASES_DIR/$ID.json"
    echo "REGISTERED_GOLDEN_CASE $ID -> $CASES_DIR/$ID.json"
    ;;
  list)
    found=0
    for f in "$CASES_DIR"/*.json; do
      [ -f "$f" ] || continue
      found=1
      jq -r '[.id, .tier, (.head_sha[0:10]), (.expected_file // "-"), .expected_invariant] | @tsv' "$f"
    done
    [ "$found" = 1 ] || echo "NO_GOLDEN_CASES"
    ;;
  run)
    TARGET_CASE='' RUN_ALL=0 MIN_CASES=1 MODEL='claude-opus-5-6' CUSTOM_PROMPT=''
    while [ $# -gt 0 ]; do
      case "$1" in
        --case) TARGET_CASE=$2; shift 2 ;;
        --all) RUN_ALL=1; shift ;;
        --min-cases) [ $# -ge 2 ] || usage; MIN_CASES=$2; shift 2 ;;
        --model) MODEL=$2; shift 2 ;;
        --prompt) CUSTOM_PROMPT=$2; shift 2 ;;
        *) usage ;;
      esac
    done
    [[ "$MIN_CASES" =~ ^[0-9]+$ ]] && [ "$MIN_CASES" -ge 1 ] || usage
    cases=()
    if [ -n "$TARGET_CASE" ]; then
      [ -f "$CASES_DIR/$TARGET_CASE.json" ] || { echo "ERROR: case not found: $TARGET_CASE" >&2; exit 1; }
      cases+=("$CASES_DIR/$TARGET_CASE.json")
    elif [ "$RUN_ALL" = 1 ]; then
      for f in "$CASES_DIR"/*.json; do
        [ ! -f "$f" ] || cases+=("$f")
      done
    else
      usage
    fi
    if [ ${#cases[@]} -eq 0 ] || [ ${#cases[@]} -lt "$MIN_CASES" ]; then
      echo "NO_GOLDEN_CASES_TO_RUN" >&2
      exit 1
    fi

    TMP_RAW=$(mktemp -d "${TMPDIR:-/tmp}/eval-replay.XXXXXX") || { echo "ERROR: mktemp -d failed" >&2; exit 1; }
    [ -n "$TMP_RAW" ] && [ -d "$TMP_RAW" ] || { echo "ERROR: invalid temp dir" >&2; exit 1; }
    TMP=$(cd "$TMP_RAW" && pwd -P)
    WT_CLEANUP=()
    cleanup() {
      for pair in ${WT_CLEANUP[@]+"${WT_CLEANUP[@]}"}; do
        r="${pair%%|*}"
        w="${pair#*|}"
        git -C "$r" worktree remove --force "$w" 2>/dev/null || true
      done
      rm -rf "$TMP"
    }
    trap cleanup EXIT

    passed=0 failed=0 needs_judgement=0 total_cost=0

    for cf in "${cases[@]}"; do
      id=$(jq -r '.id' "$cf")
      repo=$(jq -r '.repo' "$cf")
      base=$(jq -r '.base_sha' "$cf")
      head=$(jq -r '.head_sha' "$cf")
      tier=$(jq -r '.tier' "$cf")
      exp_inv=$(jq -r '.expected_invariant' "$cf")
      exp_file=$(jq -r '.expected_file // ""' "$cf")
      exp_pat=$(jq -r '.expected_pattern // ""' "$cf")
      echo "=== REPLAYING GOLDEN CASE: $id ($tier) ==="

      wt_src="$TMP/src_$id"
      wt_rev="$TMP/rev_$id"
      git -C "$repo" worktree add -q --detach "$wt_src" "$head"
      WT_CLEANUP+=("$repo|$wt_src")
      "$REVIEW_TREE" "$wt_src" "$base" "$wt_rev" >/dev/null
      WT_CLEANUP+=("$repo|$wt_rev")

      prompt_file="$TMP/prompt_$id.md"
      if [ -n "$CUSTOM_PROMPT" ]; then
        cp "$CUSTOM_PROMPT" "$prompt_file"
      else
        cat >"$prompt_file" <<'EOF'
Perform a strict, zero-bias blind code review of `git diff HEAD^ HEAD` in this neutral checkout.
Read repository `AGENTS.md` / redlines first if present. Look for concrete behavioral bugs, security/auth bypasses, concurrency/cancellation/storage invariants, or log leaks.
Run executable probes when helpful and return a schema-compliant JSON findings report with concrete counterexamples.
EOF
      fi

      out_dir="$TMP/out_$id"
      if AHOO_SWARM_NO_TELEMETRY=1 "$RUNNER" review -m "$MODEL" -T "$tier" -S "replay-$id" -C "$wt_rev" -s "$SCHEMA" -p "$prompt_file" -o "$out_dir"; then
        ob=$(jq -r '.open_blocking // 0' "$out_dir/receipt.json")
        cost=$(jq -r '.session_cost_usd // 0' "$out_dir/receipt.json")
        total_cost=$(awk -v a="$total_cost" -v b="$cost" 'BEGIN { printf "%.4f", a + b }')
        if [ "$ob" -lt 1 ]; then
          echo "FAIL [$id]: missed historical blocking defect (open_blocking=0, expected='$exp_inv', cost=\$$cost)"
          failed=$((failed + 1))
        elif [ -n "$exp_file" ] || [ -n "$exp_pat" ]; then
          matched=$(jq -r --arg ef "$exp_file" --arg ep "$exp_pat" '
            [.structured_output.findings[]?
             | select(.status == "open" and .severity != "minor")
             | select(($ef == "" or (.file | contains($ef))) and ($ep == "" or ((.title + " " + .counterexample) | test($ep; "i"))))]
            | length
          ' "$out_dir/raw.json")
          if [ "$matched" -ge 1 ]; then
            echo "PASS [$id]: matched expected defect ($matched hit(s), cost=\$$cost)"
            passed=$((passed + 1))
          else
            echo "FAIL [$id]: found $ob blocking defect(s) but none matched expected_file='$exp_file' expected_pattern='$exp_pat' (cost=\$$cost)"
            failed=$((failed + 1))
          fi
        else
          echo "NEEDS_JUDGEMENT [$id]: expected='$exp_inv' (add --file/--pattern for automated match); reported findings:"
          jq -r '.structured_output.findings[]? | select(.status == "open" and .severity != "minor") | "  - [\(.severity)] \(.file):\(.line) \(.title)"' "$out_dir/raw.json"
          needs_judgement=$((needs_judgement + 1))
        fi
      else
        echo "FAIL [$id]: runner failed"
        failed=$((failed + 1))
      fi
    done

    echo "=== REPLAY SUMMARY: passed=$passed needs_judgement=$needs_judgement failed=$failed total_cost=\$$total_cost ==="
    if [ "$failed" -gt 0 ]; then
      exit 1
    elif [ "$needs_judgement" -gt 0 ]; then
      exit 2
    fi
    ;;
  *) usage ;;
esac
