#!/usr/bin/env bash
# ship.sh [--slice SLICE_JSON] [--no-auto-merge] BASE RECEIPT TITLE BODY_FILE [LABELS_CSV]
# ship.sh --update PR [--slice SLICE_JSON] [--force-with-lease] [--no-auto-merge] BASE RECEIPT
# Opens a PR: mandatory ship-gate.sh (fail-closed) -> single push with a push token -> git ls-remote SHA check -> ready
# PR -> SHA-pinned/verified squash auto-merge (only when the base branch enforces required status checks).
# --update brings new commits to an open PR of this branch: auto-merge off -> ship-gate.sh -> compare-and-swap push ->
# SHA check -> comment -> auto-merge on again, only if it was on before. A PR that has this commit already is left alone.
# --force-with-lease lets --update replace commits, but only those that were fetched from the remote branch before.
# --no-auto-merge leaves the PR to be merged by hand.
# AHOO_SWARM_REQUIRED_CHECKS=<name,name> names the status checks that the base branch has to require. When it does not
# require one of them, the PR is left to be merged by hand. Names that have a comma in them, like `test (18, linux)`, go
# into a JSON array of texts, or each on a line of its own.
# The base may move while the gate runs: then nothing is pushed (base_moved), because what was checked is out of date.
# Supports GitHub (`gh`) and Gitea (`gt`, https://about.gitea.com/products/gitea-cli/).
# Exit 0 = shipped, updated or nothing to update; 1 = refused or failed; 64 = wrong call; 75 = HOLD.
set -euo pipefail
SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname "$0")" && pwd -P)
ENV_HARDENING="$SCRIPT_DIR/env-hardening.sh"
if ! { [ -f "$ENV_HARDENING" ] && [ -r "$ENV_HARDENING" ]; }; then
  echo "ERROR: env-hardening.sh not found: $ENV_HARDENING" >&2
  exit 1
fi
unset AHOO_SWARM_ENV_HARDENED # only the file itself may say that it ran to its end, not the caller
# shellcheck source=env-hardening.sh
. "$ENV_HARDENING"
if [ "${AHOO_SWARM_ENV_HARDENED:-0}" != "1" ]; then
  echo "ERROR: env-hardening.sh did not complete: $ENV_HARDENING" >&2
  exit 1
fi

usage() {
  echo "Usage: ship.sh [--slice SLICE_JSON] [--no-auto-merge] BASE RECEIPT TITLE BODY_FILE [LABELS_CSV]" >&2
  echo "       ship.sh --update PR [--slice SLICE_JSON] [--force-with-lease] [--no-auto-merge] BASE RECEIPT" >&2
  exit 64
}

SLICE_FILE=''
UPDATE_PR=''
FORCE_WITH_LEASE=0
NO_AUTO_MERGE=0
POSITIONAL=()
while [ $# -gt 0 ]; do
  case "$1" in
    --slice)
      [ $# -ge 2 ] || usage
      SLICE_FILE=$2; shift 2 ;;
    --update)
      [ $# -ge 2 ] || usage
      UPDATE_PR=$2
      case "$UPDATE_PR" in ''|0|0*|*[!0-9]*) usage ;; esac
      shift 2 ;;
    --force-with-lease)
      FORCE_WITH_LEASE=1; shift ;;
    --no-auto-merge)
      NO_AUTO_MERGE=1; shift ;;
    -*)
      usage ;;
    *)
      POSITIONAL+=("$1"); shift ;;
  esac
done

TITLE=''
BODY_FILE=''
LABELS_CSV=''
if [ -n "$UPDATE_PR" ]; then
  [ ${#POSITIONAL[@]} -eq 2 ] || usage
else
  [ "$FORCE_WITH_LEASE" -eq 0 ] || usage
  [ ${#POSITIONAL[@]} -ge 4 ] && [ ${#POSITIONAL[@]} -le 5 ] || usage
  TITLE=${POSITIONAL[2]}
  BODY_FILE=${POSITIONAL[3]}
  LABELS_CSV=${POSITIONAL[4]:-}
  [ -f "$BODY_FILE" ] || { echo "ERROR: PR body file not found: $BODY_FILE" >&2; exit 64; }
fi
BASE=${POSITIONAL[0]}
# The short name of the base branch, as the forge knows it. At most one prefix goes.
case "$BASE" in
  refs/heads/*) BASE=${BASE#refs/heads/} ;;
  refs/remotes/origin/*) BASE=${BASE#refs/remotes/origin/} ;;
  origin/*) BASE=${BASE#origin/} ;;
esac
RECEIPT=${POSITIONAL[1]}

# shellcheck source=forge.sh
. "$SCRIPT_DIR/forge.sh"

PLUGIN_ROOT=$(cd "$SCRIPT_DIR/../../.." && pwd -P)
PLUGIN_JSON="$PLUGIN_ROOT/.antigravity-plugin/plugin.json"
[ -f "$PLUGIN_JSON" ] || PLUGIN_JSON="$PLUGIN_ROOT/plugin.json"
PLUGIN_VER=$(jq -r '.version // "unknown"' "$PLUGIN_JSON" 2>/dev/null || echo "unknown")
GITDIR=$(git rev-parse --path-format=absolute --git-common-dir)
# When AHOO_SWARM_STATE_DIR is set to nothing, or is not set and the repository lies among temporary files, the rows that
# this script writes itself go only into the ledger of the repository. It says nothing about what other scripts write, also
# those that are called from here.
DEFAULT_STATE_DIR=$(default_state_dir "$GITDIR")
STATE_DIR="${AHOO_SWARM_STATE_DIR-$DEFAULT_STATE_DIR}"
REPO_NAME=$(basename "$(dirname "$GITDIR")")
git rev-parse --show-toplevel >/dev/null # ends here outside of a worktree
CB="$PLUGIN_ROOT/skills/claude-collab/scripts/circuit-breaker.py"

# --------------------------------------------------------------------------------------------------
# What both modes do
# --------------------------------------------------------------------------------------------------

# The short name of a branch, as norm_branch() of circuit-breaker.py makes it: at most one prefix goes.
norm_branch() {
  local name=$1
  case "$name" in
    refs/heads/*) name=${name#refs/heads/} ;;
    refs/remotes/origin/*) name=${name#refs/remotes/origin/} ;;
    origin/*) name=${name#origin/} ;;
  esac
  printf '%s\n' "$name"
}

# What is pushed later is the commit pinned here, to the branch pinned here.
PIN_SHA=''
pin_head() {
  PIN_SHA=$(git rev-parse HEAD)
  PIN_TREE=$(git rev-parse 'HEAD^{tree}')
  PIN_BRANCH=$(git branch --show-current 2>/dev/null || echo "")
}

# After the gate: HEAD still has to be what was pinned, the gate has to have left a push token for it, and the base has to
# be on the remote what it was for the gate. The token is only read here, because the pre-push hook uses it up. Sets
# TOKEN_JSON.
TOKEN_JSON=''
recheck_pin() {
  local now_sha now_tree now_branch token_base_sha live_base_sha
  now_sha=$(git rev-parse HEAD)
  now_tree=$(git rev-parse 'HEAD^{tree}')
  now_branch=$(git branch --show-current 2>/dev/null || echo "")
  if ! { [ "$now_sha" = "$PIN_SHA" ] && [ "$now_tree" = "$PIN_TREE" ] && [ "$now_branch" = "$PIN_BRANCH" ]; }; then
    echo "ERROR: HEAD moved during ship-gate.sh (pinned $PIN_SHA on '$PIN_BRANCH', now $now_sha on '$now_branch'); aborting push" >&2
    exit 1
  fi
  TOKEN_JSON=$(python3 -B -I -S "$CB" push-token verify --gitdir "$GITDIR" --sha "$PIN_SHA" --tree "$PIN_TREE" --branch "$PIN_BRANCH") || {
    echo "ERROR: no valid push token for $PIN_SHA on '$PIN_BRANCH'; aborting push" >&2
    exit 1
  }
  token_base_sha=$(printf '%s\n' "$TOKEN_JSON" | jq -r '.base_sha // ""' 2>/dev/null || echo "")
  live_base_sha=$(git ls-remote origin "refs/heads/$BASE" 2>/dev/null | awk 'NR == 1 {print $1}') || live_base_sha=''
  if [ -z "$token_base_sha" ] || [ -z "$live_base_sha" ] || [ "$live_base_sha" != "$token_base_sha" ]; then
    echo "ERROR: base_moved: origin/$BASE is at ${live_base_sha:-unreadable}, expected ${token_base_sha:-unknown}; aborting push" >&2
    exit 1
  fi
}

# However this script ends, it leaves no push token behind that somebody else could use. Runs in a trap, so it changes
# neither the exit code nor anything that is printed.
prune_token() {
  [ -z "$PIN_SHA" ] || python3 -B -I -S "$CB" push-token prune --gitdir "$GITDIR" --sha "$PIN_SHA" >/dev/null 2>&1 || true
}

# The commit is out, but nobody has used its token up, so git ran no push gate for it, or was told to skip it. Puts that on
# record in the ledgers of the circuit breaker, with the fields that circuit-breaker.py gives its events.
report_unused_token() {
  echo "WARNING: push_gate_not_run: $PIN_SHA was pushed, but the pre-push hook has not used up its push token (AHOO_SWARM_SKIP_PUSH_GATE=1, or git ran no such hook); run circuit-breaker.py install-hooks" >&2
  [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != "1" ] || return 0
  local line
  line=$(jq -nc --arg ts "$(date -u +"%Y-%m-%dT%H:%M:%SZ")" --arg ver "$PLUGIN_VER" --arg repo "$REPO_NAME" --arg br "$PIN_BRANCH" \
    '{ts:$ts, plugin_version:$ver, repo:$repo, scope_key:("branch:" + $br), event:"push_gate_not_run", rule:"push_gate",
      required_action:null, round:0, seq:0, actor:"ship.sh", reason:"the push token was not used up by the pre-push hook"}') || return 0
  mkdir -p "$GITDIR/collab/telemetry" 2>/dev/null || true
  printf '%s\n' "$line" >>"$GITDIR/collab/telemetry/breaker_events.jsonl" 2>/dev/null || true
  if [ -n "$STATE_DIR" ]; then
    mkdir -p "$STATE_DIR" 2>/dev/null || true
    printf '%s\n' "$line" >>"$STATE_DIR/breaker_events.jsonl" 2>/dev/null || true
  fi
}

# settle_push PREV_SHA: after the push the remote branch has to be at the pinned commit, and a token that no hook has used
# up is reported and goes. When PREV_SHA, where the branch was before, is that commit already, git had nothing to push and
# asked no hook about it. When this ends the script, the trap removes the token. Sets REMOTE_SHA.
REMOTE_SHA=''
settle_push() {
  REMOTE_SHA=$(git ls-remote origin "refs/heads/$PIN_BRANCH" | awk '{print $1}') || REMOTE_SHA=''
  if [ "$REMOTE_SHA" != "$PIN_SHA" ]; then
    echo "ERROR: remote SHA ($REMOTE_SHA) != local SHA ($PIN_SHA)" >&2
    exit 1
  fi
  if [ "$1" != "$PIN_SHA" ] && [ -f "$GITDIR/collab/push-tokens/$PIN_SHA.json" ]; then
    report_unused_token
  fi
  prune_token
}

# pr_field JSON NAME: a field of what forge_pr_view prints.
pr_field() {
  printf '%s\n' "$1" | jq -r --arg name "$2" '.[$name] | tostring'
}

# pr_identity_fault [PREV_SHA]: prints in what way the PR is not the one that leads the pinned commit from this branch to
# BASE; nothing when it is. PREV_SHA is the head that an update has just replaced. A forge may go on naming that one for a
# moment, and forge_enable_auto_merge() holds the merge to the pinned commit anyway.
pr_identity_fault() {
  local prev_sha=${1:-} view head_sha
  view=$(forge_pr_view "$FORGE" "$PR_NUM" 2>/dev/null) || view=''
  if [ -z "$view" ]; then
    echo "the forge does not say what it is"
  elif [ "$(pr_field "$view" state)" != "OPEN" ]; then
    echo "its state is $(pr_field "$view" state)"
  elif [ "$(pr_field "$view" cross_repo)" != "false" ]; then
    echo "its head is in another repository"
  elif [ "$(norm_branch "$(pr_field "$view" head)")" != "$PIN_BRANCH" ]; then
    echo "its head branch is '$(pr_field "$view" head)', not '$PIN_BRANCH'"
  elif [ "$(norm_branch "$(pr_field "$view" base)")" != "$(norm_branch "$BASE")" ]; then
    echo "its base branch is '$(pr_field "$view" base)', not '$BASE'"
  else
    head_sha=$(pr_field "$view" head_sha)
    if [ "$head_sha" != "$PIN_SHA" ] && { [ -z "$prev_sha" ] || [ "$head_sha" != "$prev_sha" ]; }; then
      echo "its head is $head_sha, not $PIN_SHA"
    fi
  fi
}

# Prints the names in AHOO_SWARM_REQUIRED_CHECKS that are not in the JSON array $1, as a list; nothing when all are.
# A list that begins like a JSON array and is none of texts is an error: then nobody knows what the user has asked for.
missing_expected_checks() {
  jq -rn --arg expected "${AHOO_SWARM_REQUIRED_CHECKS:-}" --argjson names "$1" '
    def trimmed: sub("^\\s+"; "") | sub("\\s+$"; "");
    def listed:
      if startswith("[") then
        fromjson | if all(.[]; type == "string") then .[] else error("expected an array of names") end
      elif contains("\n") then split("\n")[]
      else split(",")[] end;
    [$expected | trimmed | listed | trimmed | select(. != "")] - $names | join(", ")
  '
}

# enable_auto_merge [--verify-pr [PREV_SHA]]: enables auto-merge ONLY when we can positively verify that the base branch
# enforces required status checks, and all those of AHOO_SWARM_REQUIRED_CHECKS among them. With --verify-pr it looks first
# whether the PR is the one that was just opened or updated, as pr_identity_fault() does. Sets merge_mode, merge_failed when
# the forge refuses or the PR is another one, and REQUIRED_CHECKS_JSON, the names that the merge now waits for.
merge_mode="open_manual"
merge_failed=0
REQUIRED_CHECKS_JSON='[]'
enable_auto_merge() {
  local verify_pr=0 repo_slug req_json required_checks_json has_required_checks=0 checks_determined=0 missing fault=''
  [ "${1:-}" != "--verify-pr" ] || verify_pr=1
  REQUIRED_CHECKS_JSON='[]'
  repo_slug=$(forge_repo_slug "$FORGE")
  req_json=$(forge_required_check_names "$FORGE" "$BASE" "$repo_slug" 2>/dev/null) || req_json=''
  # An answer that cannot be read requires nothing, and is not determined either.
  required_checks_json=$(printf '%s\n' "$req_json" | jq -c '
    .names | if type == "array" and all(.[]; type == "string") then . else error("expected names") end
  ' 2>/dev/null) || required_checks_json=''
  : "${required_checks_json:=[]}"
  [ "$required_checks_json" = '[]' ] || has_required_checks=1
  checks_determined=$(printf '%s\n' "$req_json" | jq -r 'if .determined == true then 1 else 0 end' 2>/dev/null) || checks_determined=0
  [ "$checks_determined" = 1 ] || checks_determined=0

  missing=$(missing_expected_checks "$required_checks_json" 2>/dev/null) || missing=${AHOO_SWARM_REQUIRED_CHECKS:-}
  if [ -n "$missing" ]; then
    echo "NOTE: base branch '$BASE' is missing required check(s) from AHOO_SWARM_REQUIRED_CHECKS: $missing; left PR #$PR_NUM open without --auto." >&2
    return 0
  fi
  if [ "$has_required_checks" -eq 1 ]; then
    [ "$verify_pr" -eq 0 ] || fault=$(pr_identity_fault "${2:-}")
    if [ -n "$fault" ]; then
      echo "ERROR: PR #$PR_NUM is not what was shipped: $fault; auto-merge stays off" >&2
      merge_mode="auto_merge_failed"
      merge_failed=1
    elif merge_mode=$(forge_enable_auto_merge "$FORGE" "$PR_NUM" "$REMOTE_SHA"); then
      REQUIRED_CHECKS_JSON=$required_checks_json
    else
      merge_mode="auto_merge_failed"
      merge_failed=1
    fi
  elif [ "$checks_determined" -eq 1 ]; then
    echo "NOTE: base branch '$BASE' has no required status checks; left PR #$PR_NUM open without --auto to prevent merging before CI completes." >&2
  else
    echo "NOTE: could not verify required status checks on '$BASE'; left PR #$PR_NUM open without --auto (insufficient permissions or API unavailable)." >&2
  fi
}

# Prints slice_id or tier of a slice.json or receipt.json, else what the circuit breaker routed; nothing when neither is set.
slice_field() {
  local field=$1 file=$2
  [ -n "$file" ] && [ -f "$file" ] || return 0
  jq -r --arg field "$field" '
    [(.[$field], (.circuit_breaker | objects | .routing | objects | .[$field]))
      | strings | select(. != "" and ($field != "tier" or . != "unspecified"))][0] // ""
  ' "$file" 2>/dev/null || true
}

# log_shipped_event create|update [PREV_SHA]: PREV_SHA is the head that an update has replaced. `required_checks` is there
# only when auto-merge is on, and says what it waits for.
log_shipped_event() {
  [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != "1" ] || return 0
  local action=$1 prev_sha=${2:-}
  local ts found_slice_id found_tier slice_id slice_tier line auto_merge_on=0
  ts=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
  if [ "$merge_failed" -eq 0 ] && { [ "$merge_mode" = "auto_merge_pinned" ] || [ "$merge_mode" = "auto_merge_scheduled" ]; }; then
    auto_merge_on=1
  fi
  # Each field for itself: --slice, else the slice that this branch shipped under, else the receipt (as in ship-gate.sh).
  # The push token names that slice. After the push it may be closed or merged, and a look at the state could find another.
  found_slice_id=$(printf '%s\n' "$TOKEN_JSON" | jq -r '.slice_id | strings' 2>/dev/null || echo "")
  found_tier=$(printf '%s\n' "$TOKEN_JSON" | jq -r '.tier | strings | select(. != "unspecified")' 2>/dev/null || echo "")
  slice_id=$(slice_field slice_id "$SLICE_FILE")
  [ -n "$slice_id" ] || slice_id=$found_slice_id
  [ -n "$slice_id" ] || slice_id=$(slice_field slice_id "$RECEIPT")
  slice_tier=$(slice_field tier "$SLICE_FILE")
  [ -n "$slice_tier" ] || slice_tier=$found_tier
  [ -n "$slice_tier" ] || slice_tier=$(slice_field tier "$RECEIPT")
  : "${slice_tier:=unspecified}"
  line=$(jq -nc --arg ts "$ts" --arg ver "$PLUGIN_VER" --arg repo "$REPO_NAME" --arg forge "$FORGE" \
    --arg br "$PIN_BRANCH" --arg sha "$REMOTE_SHA" --arg tree "$PIN_TREE" --arg mode "$merge_mode" --argjson pr "$PR_NUM" \
    --arg sid "$slice_id" --arg tier "$slice_tier" --arg act "$action" --arg prev "$prev_sha" \
    --argjson auto_on "$auto_merge_on" --argjson req_checks "$REQUIRED_CHECKS_JSON" \
    '{ts:$ts, plugin_version:$ver, repo:$repo, forge:$forge, branch:$br, event:"SHIPPED", pr:$pr, sha:$sha, tree:$tree, merge_mode:$mode, slice_id:$sid, tier:$tier, action:$act}
     + (if $act == "update" then {prev_sha:$prev} else {} end)
     + (if $auto_on == 1 then {required_checks:$req_checks} else {} end)')
  mkdir -p "$GITDIR/collab/telemetry" 2>/dev/null || true
  printf '%s\n' "$line" >>"$GITDIR/collab/telemetry/ship_events.jsonl" 2>/dev/null || true
  if [ -n "$STATE_DIR" ]; then
    mkdir -p "$STATE_DIR" 2>/dev/null || true
    printf '%s\n' "$line" >>"$STATE_DIR/ship_events.jsonl" 2>/dev/null || true
  fi
}

# Best effort: join the PRs that merged recently with the local telemetry. The PR is out, so nothing here may fail,
# print, or hold the caller up: the sync gets 15 s, and leaves a held lock to the sync that holds it. It runs in the
# foreground, so that no lock and no process outlives this script.
sync_after_ship() {
  [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != "1" ] && [ "${AHOO_SWARM_SKIP_POST_SHIP_SYNC:-0}" != "1" ] || return 0
  local sync_script sync_timeout number_re timeout_bin
  sync_script="$PLUGIN_ROOT/skills/swarm-coordination/scripts/sync-outcomes.sh"
  [ -x "$sync_script" ] || return 0
  sync_timeout=${AHOO_SWARM_POST_SHIP_SYNC_TIMEOUT:-15}
  number_re='^[0-9]+(\.[0-9]+)?$'
  # `timeout 0` would wait forever.
  [[ $sync_timeout =~ $number_re && $sync_timeout == *[1-9]* ]] || sync_timeout=15
  timeout_bin=$(command -v timeout 2>/dev/null || command -v gtimeout 2>/dev/null || echo '')
  (
    export AHOO_SWARM_SYNC_LOCK_TRIES="${AHOO_SWARM_SYNC_LOCK_TRIES:-1}"
    if [ -n "$timeout_bin" ]; then
      exec "$timeout_bin" -k 2 "$sync_timeout" "$sync_script" "$BASE" 30
    else
      exec python3 -B -I -S -c '
import os, signal, subprocess, sys

proc = None

def stop():
    if proc is None or proc.poll() is not None:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
            return
        except subprocess.TimeoutExpired:
            pass

def handle_signal(signum, _frame):
    stop()
    sys.exit(128 + signum)

for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(s, handle_signal)

proc = subprocess.Popen(sys.argv[2:], start_new_session=True)
try:
    sys.exit(proc.wait(timeout=float(sys.argv[1])))
except subprocess.TimeoutExpired:
    stop()
    sys.exit(124)
' "$sync_timeout" "$sync_script" "$BASE" 30
    fi
  ) </dev/null >/dev/null 2>&1 || true
}

# --------------------------------------------------------------------------------------------------
# Create a PR
# --------------------------------------------------------------------------------------------------

ship_create() {
  local gate_args gate_rc=0 pr_info prev_sha

  # 1. Mandatory pre-push ship gate (approval of the receipt, merge-tree, leak-scan, slice scope, main-broken, circuit
  # breakers, evidence of the acceptance gates, overlap queue, push token).
  # Preserves exit 75 (HOLD) and exit 1 (REJECT) without pushing.
  pin_head
  trap prune_token EXIT
  gate_args=()
  [ -z "$SLICE_FILE" ] || gate_args+=(--slice "$SLICE_FILE")
  gate_args+=("$BASE" "$RECEIPT" "$BODY_FILE" "$TITLE")
  "$SCRIPT_DIR/ship-gate.sh" "${gate_args[@]}" || gate_rc=$?
  if [ "$gate_rc" -ne 0 ]; then
    exit "$gate_rc"
  fi
  recheck_pin

  FORGE=$(forge_detect)

  # 2. Push once, and no other commit than the one that passed. git sets no upstream for a push by commit, whatever -u
  # says, so that follows by itself.
  prev_sha=$(git ls-remote origin "refs/heads/$PIN_BRANCH" 2>/dev/null | awk 'NR == 1 {print $1}') || prev_sha=''
  git push -u origin "$PIN_SHA:refs/heads/$PIN_BRANCH"
  git branch -q --set-upstream-to="origin/$PIN_BRANCH" "$PIN_BRANCH" >/dev/null 2>&1 || true

  # 3. Verify that the remote head is the pinned commit via git ls-remote
  settle_push "$prev_sha"

  # 4. Open ready PR (auto-merge OFF)
  pr_info=$(forge_create_pr "$FORGE" "$BASE" "$PIN_BRANCH" "$TITLE" "$BODY_FILE" "$LABELS_CSV")
  PR_NUM=$(printf '%s\n' "$pr_info" | awk -F '\t' '{print $1}')
  PR_URL=$(printf '%s\n' "$pr_info" | awk -F '\t' '{print $2}')

  # 5. Auto-merge
  if [ "$NO_AUTO_MERGE" -eq 1 ]; then
    echo "NOTE: --no-auto-merge set; left PR #$PR_NUM open without --auto." >&2
  else
    enable_auto_merge --verify-pr
  fi

  log_shipped_event create
  if [ "$merge_failed" -eq 1 ]; then
    echo "ERROR: PR #$PR_NUM opened ($PR_URL) but enabling auto-merge failed; mode=$merge_mode" >&2
    exit 1
  fi
  echo "SHIPPED pr=#$PR_NUM sha=$REMOTE_SHA mode=$merge_mode forge=$FORGE url=$PR_URL"
}

# --------------------------------------------------------------------------------------------------
# Update a PR
# --------------------------------------------------------------------------------------------------

AUTO_MERGE_LEFT_OFF_NOTE=0
PUSHED=0
COMMENT_TMP=''
cleanup_update() {
  if [ -n "$COMMENT_TMP" ]; then
    rm -f "$COMMENT_TMP" || true
  fi
  prune_token
  [ "$AUTO_MERGE_LEFT_OFF_NOTE" -eq 1 ] || return 0
  if [ "$PUSHED" -eq 0 ]; then
    echo "NOTE: PR #$PR_NUM auto-merge remains OFF after aborting update; re-enable only after fixing the issue and re-running ship.sh --update." >&2
    return 0
  fi
  # The PR has the commit by now, so another --update would find nothing to do and leave auto-merge off.
  local command="gh pr merge $PR_NUM --auto --squash --match-head-commit $PIN_SHA"
  [ "$FORGE" != "gitea" ] || command="gt pr merge $PR_NUM --auto --squash"
  echo "NOTE: PR #$PR_NUM auto-merge remains OFF after pushing $PIN_SHA; verify the PR state and re-enable manually: $command" >&2
}

# Tells the reviewers on the forge what stands behind the new head. The comment is public, so it names no model, slice or
# path. Every failure is returned, because errexit is off where this is called.
post_update_comment() {
  local tok_verdict tok_fresh tok_critic tok_gates
  tok_verdict=$(printf '%s\n' "$TOKEN_JSON" | jq -r '.signoff.verdict // "approved"') || return 1
  tok_fresh=$(printf '%s\n' "$TOKEN_JSON" | jq -r 'if .signoff.fresh == true then "fresh" else "resumed" end') || return 1
  tok_critic=$(printf '%s\n' "$TOKEN_JSON" | jq -r '
    .signoff.critic_status
    | if . == "approved" then "recorded" elif . == "waived" then "waived by the owner" else "not required" end
  ') || return 1
  tok_gates=$(printf '%s\n' "$TOKEN_JSON" | jq -r '
    .signoff.gates_status
    | if . == "passed_merged" then "passed on the merge result" elif . == "passed_head" then "passed on this tree"
      else "none declared" end
  ') || return 1
  COMMENT_TMP=$(mktemp "${TMPDIR:-/tmp}/ship-comment.XXXXXX") || { COMMENT_TMP=''; return 1; }
  {
    printf 'Updated to %s (tree %s).\n' "$REMOTE_SHA" "$PIN_TREE"
    printf -- '- Independent review: %s (%s)\n' "$tok_verdict" "$tok_fresh"
    printf -- '- Second-model sign-off: %s\n' "$tok_critic"
    printf -- '- Acceptance gates: %s\n' "$tok_gates"
  } >"$COMMENT_TMP" || return 1
  forge_pr_comment "$FORGE" "$PR_NUM" "$COMMENT_TMP" || return 1
}

ship_update() {
  local pr_json pr_state pr_head pr_base old_sha pr_cross_repo pr_auto_merge seen_remote_sha before_push_sha
  local was_auto_merge_enabled=0 disable_out gate_args gate_rc=0
  trap cleanup_update EXIT

  # 1. Pin.
  pin_head
  [ -n "$PIN_BRANCH" ] || { echo "ERROR: detached HEAD; checkout the branch of PR #$UPDATE_PR first" >&2; exit 1; }

  # 2. The PR has to be open, of this repository, and lead from this branch to BASE.
  FORGE=$(forge_detect) || exit 1
  pr_json=$(forge_pr_view "$FORGE" "$UPDATE_PR") || {
    echo "ERROR: pr_not_found: cannot read PR #$UPDATE_PR on $FORGE" >&2
    exit 1
  }
  PR_NUM=$(pr_field "$pr_json" number)
  PR_URL=$(pr_field "$pr_json" url)
  pr_state=$(pr_field "$pr_json" state)
  pr_head=$(pr_field "$pr_json" head)
  pr_base=$(pr_field "$pr_json" base)
  old_sha=$(pr_field "$pr_json" head_sha)
  pr_cross_repo=$(pr_field "$pr_json" cross_repo)
  pr_auto_merge=$(pr_field "$pr_json" auto_merge)
  if [ "$pr_state" != "OPEN" ]; then
    echo "ERROR: pr_not_open: PR #$PR_NUM is $pr_state; ship a new PR instead" >&2
    exit 1
  fi
  if [ "$pr_cross_repo" = "true" ]; then
    echo "ERROR: pr_cross_repository: the head of PR #$PR_NUM is in another repository, which origin does not reach" >&2
    exit 1
  fi
  if [ "$(norm_branch "$pr_head")" != "$PIN_BRANCH" ]; then
    echo "ERROR: pr_head_mismatch: PR #$PR_NUM is of branch '$pr_head', but '$PIN_BRANCH' is checked out" >&2
    exit 1
  fi
  if [ "$(norm_branch "$pr_base")" != "$(norm_branch "$BASE")" ]; then
    echo "ERROR: pr_base_mismatch: PR #$PR_NUM goes to '$pr_base', not to '$BASE'" >&2
    exit 1
  fi

  # 3. Nothing to do.
  if [ "$old_sha" = "$PIN_SHA" ]; then
    echo "NOTHING_TO_UPDATE pr=#$PR_NUM sha=$PIN_SHA"
    exit 0
  fi

  # 4. Commits of the PR are replaced only when that is asked for, and only when they were fetched, so that somebody
  # here can have seen them. A head that this repository does not know is no ancestor either.
  if ! git merge-base --is-ancestor "$old_sha" "$PIN_SHA" 2>/dev/null; then
    if [ "$FORCE_WITH_LEASE" -ne 1 ]; then
      echo "ERROR: non_fast_forward: $PIN_SHA does not contain the head of PR #$PR_NUM ($old_sha); merge it, or pass --force-with-lease to replace it" >&2
      exit 1
    fi
    seen_remote_sha=$(git rev-parse --verify --quiet "refs/remotes/origin/$PIN_BRANCH" 2>/dev/null || echo "")
    if [ "$seen_remote_sha" != "$old_sha" ]; then
      echo "ERROR: remote_head_unseen: the head of PR #$PR_NUM is $old_sha, but origin/$PIN_BRANCH was last fetched at ${seen_remote_sha:-nothing}; fetch it and look at what would be replaced" >&2
      exit 1
    fi
  fi

  # 5. Auto-merge goes off before the head changes: Gitea does not pin it to a commit. What Gitea schedules can be seen
  # only in the timeline, so there it is always taken back; that this fails is normal when nothing was scheduled.
  if [ "$pr_auto_merge" = "true" ]; then
    was_auto_merge_enabled=1
  fi
  if [ "$FORGE" = "gitea" ] || [ "$was_auto_merge_enabled" -eq 1 ]; then
    if ! disable_out=$(forge_disable_auto_merge "$FORGE" "$PR_NUM" 2>&1) && [ "$was_auto_merge_enabled" -eq 1 ]; then
      echo "ERROR: cannot disable auto-merge of PR #$PR_NUM; nothing was pushed" >&2
      [ -z "$disable_out" ] || printf '%s\n' "$disable_out" >&2
      exit 1
    fi
  fi
  pr_json=$(forge_pr_view "$FORGE" "$PR_NUM") || {
    echo "ERROR: cannot read PR #$PR_NUM again after disabling auto-merge, which may be off now; nothing was pushed" >&2
    exit 1
  }
  pr_state=$(pr_field "$pr_json" state)
  if [ "$pr_state" != "OPEN" ]; then
    echo "ERROR: pr_not_open: PR #$PR_NUM is $pr_state by now; nothing was pushed" >&2
    exit 1
  fi
  if [ "$(pr_field "$pr_json" auto_merge)" != "false" ]; then
    echo "ERROR: auto_merge_still_enabled: auto-merge of PR #$PR_NUM is still on; nothing was pushed" >&2
    exit 1
  fi
  # From here on, whatever fails leaves it off, and cleanup_update says so. On Gitea nobody can tell whether it was on.
  if [ "$was_auto_merge_enabled" -eq 1 ] || [ "$FORGE" = "gitea" ]; then
    AUTO_MERGE_LEFT_OFF_NOTE=1
  fi

  # 6. The same gate as for a new PR. Preserves exit 75 (HOLD) and exit 1 (REJECT) without pushing.
  gate_args=(--update "$PR_NUM")
  [ -z "$SLICE_FILE" ] || gate_args+=(--slice "$SLICE_FILE")
  gate_args+=("$BASE" "$RECEIPT")
  "$SCRIPT_DIR/ship-gate.sh" "${gate_args[@]}" || gate_rc=$?
  if [ "$gate_rc" -ne 0 ]; then
    exit "$gate_rc"
  fi

  # 7. Still the same commit and the same base, and a token for it.
  recheck_pin

  # 8. Compare-and-swap: the push is refused when the remote branch is not at the head that was looked at in step 2, unless
  # it has the pinned commit already. The forge may lag behind and not know that, so settle_push hears it from origin.
  before_push_sha=$(git ls-remote origin "refs/heads/$PIN_BRANCH" 2>/dev/null | awk 'NR == 1 {print $1}') || before_push_sha=''
  git push --force-with-lease="refs/heads/$PIN_BRANCH:$old_sha" origin "$PIN_SHA:refs/heads/$PIN_BRANCH" || {
    echo "ERROR: push to PR #$PR_NUM failed; its head was $old_sha when this update began" >&2
    exit 1
  }
  PUSHED=1

  # 9. The remote branch has the commit, but that says nothing when somebody has merged the PR meanwhile.
  settle_push "$before_push_sha"
  pr_json=$(forge_pr_view "$FORGE" "$PR_NUM") || {
    echo "ERROR: pushed $REMOTE_SHA, but cannot read PR #$PR_NUM again; check by hand that it is still open" >&2
    exit 1
  }
  pr_state=$(pr_field "$pr_json" state)
  if [ "$pr_state" = "MERGED" ]; then
    echo "ERROR: merged_before_update: PR #$PR_NUM was merged meanwhile, maybe without $REMOTE_SHA; ship what is missing as a new PR" >&2
    exit 1
  fi
  if [ "$pr_state" != "OPEN" ]; then
    echo "ERROR: pr_not_open: PR #$PR_NUM is $pr_state by now, though $REMOTE_SHA was pushed to its branch" >&2
    exit 1
  fi

  # 10. A comment that is missing stops nothing.
  if ! post_update_comment; then
    echo "WARN: failed to post update comment on PR #$PR_NUM; continuing" >&2
  fi

  # 11. Auto-merge on again, for the new head, if it was on before. Somebody may have given the PR another base since step 2,
  # which would be merged into then without anybody having looked at that.
  if [ "$was_auto_merge_enabled" -eq 1 ] && [ "$NO_AUTO_MERGE" -eq 0 ]; then
    enable_auto_merge --verify-pr "$old_sha"
  elif [ "$was_auto_merge_enabled" -eq 1 ]; then
    echo "NOTE: --no-auto-merge set; left PR #$PR_NUM open without --auto." >&2
  fi
  if [ "$merge_failed" -eq 0 ]; then
    AUTO_MERGE_LEFT_OFF_NOTE=0
  fi

  # 12. The update is out.
  log_shipped_event update "$old_sha"
  if [ "$merge_failed" -eq 1 ]; then
    echo "ERROR: PR #$PR_NUM updated to $REMOTE_SHA ($PR_URL) but re-enabling auto-merge failed; mode=$merge_mode" >&2
    exit 1
  fi
  echo "UPDATED pr=#$PR_NUM sha=$REMOTE_SHA prev=$old_sha mode=$merge_mode forge=$FORGE url=$PR_URL"
}

if [ -n "$UPDATE_PR" ]; then
  ship_update
else
  ship_create
fi
sync_after_ship
