#!/usr/bin/env bash
# ship-gate.sh BASE RECEIPT [PR_BODY_FILE] [PR_TITLE]
# Exit 0 = safe to push; Exit 75 = HOLD (file overlap with open PR or active main-broken.json); Exit 1 = REJECT.
# Auto-logs gate verdicts to global & repo-local ship_events.jsonl.
set -euo pipefail

[ $# -ge 2 ] || { echo "Usage: ship-gate.sh BASE RECEIPT [PR_BODY_FILE] [PR_TITLE]" >&2; exit 64; }
BASE=$1
RECEIPT=$2
PR_BODY=${3:-}
PR_TITLE=${4:-}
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
GITDIR=$(git rev-parse --path-format=absolute --git-common-dir)
REPO_NAME=$(basename "$(dirname "$GITDIR")")
BRANCH=$(git branch --show-current 2>/dev/null || echo "")

log_event() {
  [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != "1" ] || return 0
  ev=$1; reason=$2; t_sha=${3:-}; p_id=${4:-}
  ts=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
  line=$(jq -nc --arg ts "$ts" --arg ver "$PLUGIN_VER" --arg repo "$REPO_NAME" \
    --arg br "${BRANCH:-detached}" --arg ev "$ev" --arg r "$reason" --arg t "$t_sha" --arg p "$p_id" \
    '{ts:$ts, plugin_version:$ver, repo:$repo, branch:$br, event:$ev, reason:$r, tree:$t, patch_id:$p}')
  mkdir -p "$STATE_DIR" "$GITDIR/collab/telemetry" 2>/dev/null || true
  printf '%s\n' "$line" >>"$STATE_DIR/ship_events.jsonl" 2>/dev/null || true
  printf '%s\n' "$line" >>"$GITDIR/collab/telemetry/ship_events.jsonl" 2>/dev/null || true
}

[ -n "$BRANCH" ] || { log_event "REJECT" "detached_head"; echo "REJECT: detached HEAD; checkout a feature branch first" >&2; exit 1; }
DEFAULT_BRANCH=$(git symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed 's|^origin/||' || echo "")
if [ "$BRANCH" = "$BASE" ] || { [ -n "$DEFAULT_BRANCH" ] && [ "$BRANCH" = "$DEFAULT_BRANCH" ]; }; then
  log_event "REJECT" "push_to_base_branch"
  echo "REJECT: refusing to ship directly from base/default branch '$BRANCH'" >&2
  exit 1
fi

[ -f "$RECEIPT" ] || { log_event "REJECT" "missing_receipt"; echo "REJECT: receipt not found: $RECEIPT" >&2; exit 1; }
[ -z "$(git status --porcelain)" ] || { log_event "REJECT" "dirty_worktree"; echo "REJECT: working tree is dirty" >&2; exit 1; }

git fetch -q origin "$BASE"
up="origin/$BASE"
mb=$(git merge-base "$up" HEAD)
tree=$(git rev-parse 'HEAD^{tree}')
pid=$(git diff "$mb" HEAD | git patch-id --verbatim | awk '{print $1}')

# 1. Verify machine-readable review receipt binds to this exact tree or verbatim patch-id
if ! jq -e --arg t "$tree" --arg p "$pid" '
  (.role == "review" or .role == "rereview")
  and .status == "ok"
  and .verdict == "approved"
  and .open_blocking == 0
  and (.tree == $t or .patch_id == $p)
' "$RECEIPT" >/dev/null; then
  log_event "REJECT" "invalid_or_unbound_receipt" "$tree" "$pid"
  echo "REJECT: no valid approved review receipt bound to current tree ($tree) or verbatim patch-id ($pid)" >&2
  exit 1
fi

# 2. Verify conflict-free merge-tree against latest origin/<base>
if ! git merge-tree --write-tree "$up" HEAD >/dev/null 2>&1; then
  log_event "REJECT" "merge_tree_conflict" "$tree" "$pid"
  echo "REJECT: merge conflicts against $up" >&2
  exit 1
fi

# 3. Scan every commit patch, messages, branch, PR title, and PR body for leaks
if ! "$SCRIPT_DIR/leak-scan.sh" "$BASE" "$PR_BODY" "$PR_TITLE" >/dev/null; then
  log_event "REJECT" "leak_scan_failed" "$tree" "$pid"
  exit 1
fi

# 4. Respect repo-local MAIN-BROKEN circuit breaker unless explicitly shipping the P0 unblock PR.
# If main-broken.json declares a non-empty .base (normalized by stripping refs/heads/, refs/remotes/origin/,
# or origin/), hold only pushes targeting that base; otherwise hold all bases.
if [ -f "$GITDIR/collab/main-broken.json" ] && [ "${AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX:-0}" != "1" ]; then
  mb_base_raw=$(jq -r '.base // ""' "$GITDIR/collab/main-broken.json" 2>/dev/null || echo "")
  mb_base_norm=$(printf '%s' "$mb_base_raw" | sed -E 's|^refs/heads/||; s|^refs/remotes/origin/||; s|^origin/||')
  base_norm=$(printf '%s' "$BASE" | sed -E 's|^refs/heads/||; s|^refs/remotes/origin/||; s|^origin/||')
  if [ -z "$mb_base_norm" ] || [ "$mb_base_norm" = "$base_norm" ]; then
    log_event "HOLD" "main_broken" "$tree" "$pid"
    echo "HOLD: base '$BASE' is marked broken ($GITDIR/collab/main-broken.json); pass AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1 only for the surgical P0 unblock PR"
    cat "$GITDIR/collab/main-broken.json"
    exit 75
  else
    echo "NOTE: main-broken.json targets base '$mb_base_norm'; skipping hold for base '$base_norm'" >&2
  fi
fi

# 5. Check file overlap across up to 500 open PRs (no rename hiding for local diff, unquoted UTF-8 paths).
# For PRs whose GraphQL file list is truncated (>100 files), fetch the full REST file list
# (which also exposes previous_filename for remote renames) so disjoint PRs do not false-positive HOLD.
# Non-truncated PRs are matched against GraphQL .files[].path (which does not expose previous_filename).
mine=$(git -c core.quotePath=false diff --no-renames --name-only -z "$mb" HEAD | jq -Rs 'split("\u0000") | map(select(length > 0))')
open_prs_json=$(gh pr list --state open --base "$BASE" --limit 500 --json number,headRefName,changedFiles,files)

hits=$(
  printf '%s\n' "$open_prs_json" \
  | jq -r --argjson mine "$mine" --arg me "$BRANCH" '
      .[]
      | select(.headRefName != $me)
      | [.files[].path] as $f
      | ($f - ($f - $mine)) as $hit
      | if ($hit | length) > 0 then
          "#\(.number) OVERLAP: \($hit | join(" "))"
        else empty end
    '
)

trunc_prs=$(
  printf '%s\n' "$open_prs_json" \
  | jq -r --argjson mine "$mine" --arg me "$BRANCH" '
      .[]
      | select(.headRefName != $me)
      | [.files[].path] as $f
      | ($f - ($f - $mine)) as $hit
      | select(($hit | length) == 0 and .changedFiles > ($f | length))
      | "\(.number) \(.changedFiles)"
    '
)

if [ -n "$trunc_prs" ]; then
  repo_slug=$(gh repo view --json nameWithOwner --jq '.nameWithOwner' 2>/dev/null || echo "")
  while IFS=' ' read -r pr_num changed_cnt; do
    [ -n "$pr_num" ] || continue
    extra_hit=''
    if [ -n "$repo_slug" ] && pages_json=$(gh api --paginate "repos/$repo_slug/pulls/$pr_num/files" 2>/dev/null) && [ -n "$pages_json" ]; then
      if extra_hit=$(
        printf '%s\n' "$pages_json" \
        | jq -s -r --argjson mine "$mine" --arg num "$pr_num" --argjson expected "$changed_cnt" '
            [.[][] | select(type == "object")] as $objs
            | ([$objs[] | (.filename // empty), (.previous_filename // empty)] | unique) as $all
            | ($all - ($all - $mine)) as $hit
            | if ($hit | length) > 0 then
                "#\($num) OVERLAP: \($hit | join(" "))"
              elif ($objs | length) < $expected then
                "#\($num) TRUNCATED_FILE_LIST (changedFiles=\($expected), fetched=\($objs | length); inspect manually)"
              else empty end
          ' 2>/dev/null
      ); then
        :
      else
        extra_hit="#$pr_num TRUNCATED_FILE_LIST (changedFiles=$changed_cnt, invalid_api_response; inspect manually)"
      fi
    else
      extra_hit="#$pr_num TRUNCATED_FILE_LIST (changedFiles=$changed_cnt, api_unavailable; inspect manually)"
    fi
    if [ -n "$extra_hit" ]; then
      hits="${hits:+$hits$'\n'}$extra_hit"
    fi
  done <<EOF
$trunc_prs
EOF
fi

if [ -n "$hits" ]; then
  log_event "HOLD" "open_pr_overlap" "$tree" "$pid"
  printf 'HOLD\n%s\n' "$hits"
  exit 75
fi

log_event "GATE_OK" "clear" "$tree" "$pid"
echo "SHIP_GATE_OK tree=$tree patch_id=$pid"
