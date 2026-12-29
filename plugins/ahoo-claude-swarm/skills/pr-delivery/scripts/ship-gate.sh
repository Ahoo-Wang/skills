#!/usr/bin/env bash
# ship-gate.sh [--slice SLICE_JSON] [--local-only] [--update PR] BASE RECEIPT [PR_BODY_FILE] [PR_TITLE]
# Exit 0 = safe to push; Exit 1 = REJECT; Exit 75 = HOLD. The first check that fails decides, in this order:
#   1. REJECT  preconditions: branch, receipt, clean tree, slice file, base ref, and nothing that disguises a commit or
#              the base: refs/replace/*, info/grafts, a local branch or tag called origin/BASE.
#      HOLD    push_hook_missing: a trial `git push --dry-run` without a push token went through, so git runs no push gate:
#              install it with `circuit-breaker.py install-hooks`. push_hook_unproven: the trial push failed for another
#              reason than our gate, as a broken hook or a remote that cannot be reached. Neither is asked for under
#              --local-only, and nothing is installed by itself
#   2. HOLD   a slice file in $GITDIR/collab/slices cannot be read, or that of a T3/T4 slice of the branch is gone;
#              REJECT when --slice names another branch
#   3. REJECT  the receipt does not approve this code; HOLD on a veto, open findings or a corrupt breaker state
#   4. REJECT  merge conflict, leak, or a leak-scan.sh that did not say LEAK_SCAN_OK
#   5. REJECT  malformed slice contract, or a change that a slice of the branch forbids, that none of them allows, or
#              that is outside of the paths of --slice; also when slice-check.py, which has to tell, was cut short
#   6. HOLD    main-broken.json names this base
#   7. HOLD    open circuit breaker or unresolved directive, production code without a slice contract, or a T2/T3/T4 slice
#              without its runs
#   8. REJECT  an acceptance gate of a slice has not passed on this code
#   9. HOLD    a file that another branch has claimed, also under --local-only, or that an open PR changes as well; also
#              when a claim cannot be read or claim-check.py was cut short. REJECT when the forge cannot tell
#  10. REJECT  HEAD or its branch is not what it was in step 2, or the base not what it was in step 1
#  11. REJECT  no push token can be issued for this commit (not asked for under --local-only, which pushes nothing)
# Exit 64 before all of these = wrong call.
# --update PR says that the push updates this open PR; it goes into the push token, and waives no check.
# Every slice of the branch is enforced without --slice too, but for a closed one that BASE has already. --slice adds a
# contract, and replaces none.
# Auto-logs gate verdicts to repo-local & global ship_events.jsonl, with the precise cause in `detail`.
set -euo pipefail
SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname "$0")" && pwd -P)
ENV_HARDENING="$SCRIPT_DIR/env-hardening.sh"
if ! { [ -f "$ENV_HARDENING" ] && [ -r "$ENV_HARDENING" ]; }; then
  echo "REJECT: env-hardening.sh not found: $ENV_HARDENING" >&2
  exit 1
fi
unset AHOO_SWARM_ENV_HARDENED # only the file itself may say that it ran to its end, not the caller
# shellcheck source=env-hardening.sh
. "$ENV_HARDENING"
if [ "${AHOO_SWARM_ENV_HARDENED:-0}" != "1" ]; then
  echo "REJECT: env-hardening.sh did not complete: $ENV_HARDENING" >&2
  exit 1
fi

usage() {
  echo "Usage: ship-gate.sh [--slice SLICE_JSON] [--local-only] [--update PR] BASE RECEIPT [PR_BODY_FILE] [PR_TITLE]" >&2
  exit 64
}

SLICE_FILE=''
LOCAL_ONLY=0
UPDATE_PR=''
POSITIONAL=()
while [ $# -gt 0 ]; do
  case "$1" in
    --slice)
      [ $# -ge 2 ] || usage
      SLICE_FILE=$2; shift 2 ;;
    --local-only)
      LOCAL_ONLY=1; shift ;;
    --update)
      [ $# -ge 2 ] || usage
      UPDATE_PR=$2
      case "$UPDATE_PR" in ''|0|0*|*[!0-9]*) usage ;; esac
      shift 2 ;;
    -*)
      usage ;;
    *)
      POSITIONAL+=("$1"); shift ;;
  esac
done

[ -z "$UPDATE_PR" ] || [ "$LOCAL_ONLY" = 0 ] || usage
[ ${#POSITIONAL[@]} -ge 2 ] && [ ${#POSITIONAL[@]} -le 4 ] || usage
BASE=${POSITIONAL[0]}
# The short name of the base branch, as the forge knows it. At most one prefix goes.
case "$BASE" in
  refs/heads/*) BASE=${BASE#refs/heads/} ;;
  refs/remotes/origin/*) BASE=${BASE#refs/remotes/origin/} ;;
  origin/*) BASE=${BASE#origin/} ;;
esac
RECEIPT=${POSITIONAL[1]}
PR_BODY=${POSITIONAL[2]:-}
PR_TITLE=${POSITIONAL[3]:-}

# shellcheck source=forge.sh
. "$SCRIPT_DIR/forge.sh"

PLUGIN_ROOT=$(cd "$SCRIPT_DIR/../../.." && pwd -P)
SLICE_CHECK="$PLUGIN_ROOT/skills/claude-collab/scripts/slice-check.py"
CLAIM_CHECK="$PLUGIN_ROOT/skills/swarm-coordination/scripts/claim-check.py"
PLUGIN_JSON="$PLUGIN_ROOT/.antigravity-plugin/plugin.json"
[ -f "$PLUGIN_JSON" ] || PLUGIN_JSON="$PLUGIN_ROOT/plugin.json"
PLUGIN_VER=$(jq -r '.version // "unknown"' "$PLUGIN_JSON" 2>/dev/null || echo "unknown")
GITDIR=$(git rev-parse --path-format=absolute --git-common-dir)
# Empty means: no copy of the events outside of this repository.
DEFAULT_STATE_DIR=$(default_state_dir "$GITDIR")
STATE_DIR="${AHOO_SWARM_STATE_DIR-$DEFAULT_STATE_DIR}"
REPO_NAME=$(basename "$(dirname "$GITDIR")")
REPO=$(git rev-parse --show-toplevel)
CB="$PLUGIN_ROOT/skills/claude-collab/scripts/circuit-breaker.py"
BRANCH=$(git branch --show-current 2>/dev/null || echo "")

# Prints slice_id or tier of a slice.json or receipt.json, else what the circuit breaker routed; nothing when neither is set.
slice_field() {
  local field=$1 file=$2
  [ -n "$file" ] && [ -f "$file" ] || return 0
  jq -r --arg field "$field" '
    [(.[$field], (.circuit_breaker | objects | .routing | objects | .[$field]))
      | strings | select(. != "" and ($field != "tier" or . != "unspecified"))][0] // ""
  ' "$file" 2>/dev/null || true
}

# What every event says about the slice, each field for itself: --slice, else the slice that the branch ships under
# (FOUND_*, known from step 2 on), else the receipt.
FOUND_SLICE_ID=''
FOUND_TIER=''
name_slice() {
  TELEM_SLICE_ID=$(slice_field slice_id "$SLICE_FILE")
  [ -n "$TELEM_SLICE_ID" ] || TELEM_SLICE_ID=$FOUND_SLICE_ID
  [ -n "$TELEM_SLICE_ID" ] || TELEM_SLICE_ID=$(slice_field slice_id "$RECEIPT")
  TELEM_TIER=$(slice_field tier "$SLICE_FILE")
  [ -n "$TELEM_TIER" ] || TELEM_TIER=$FOUND_TIER
  [ -n "$TELEM_TIER" ] || TELEM_TIER=$(slice_field tier "$RECEIPT")
  : "${TELEM_TIER:=unspecified}"
}
name_slice

# log_event EVENT REASON [TREE] [PATCH_ID] [DETAIL]; DETAIL is the precise cause, and REASON when there is no other.
log_event() {
  [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != "1" ] || return 0
  local ev=$1 reason=$2 t_sha=${3:-} p_id=${4:-} why=${5:-$2} ts line
  ts=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
  line=$(jq -nc --arg ts "$ts" --arg ver "$PLUGIN_VER" --arg repo "$REPO_NAME" \
    --arg br "${BRANCH:-detached}" --arg ev "$ev" --arg r "$reason" --arg d "$why" --arg t "$t_sha" --arg p "$p_id" \
    --arg sid "$TELEM_SLICE_ID" --arg tier "$TELEM_TIER" \
    '{ts:$ts, plugin_version:$ver, repo:$repo, branch:$br, event:$ev, reason:$r, detail:$d, tree:$t, patch_id:$p, slice_id:$sid, tier:$tier}')
  mkdir -p "$GITDIR/collab/telemetry" 2>/dev/null || true
  printf '%s\n' "$line" >>"$GITDIR/collab/telemetry/ship_events.jsonl" 2>/dev/null || true
  if [ -n "$STATE_DIR" ]; then
    mkdir -p "$STATE_DIR" 2>/dev/null || true
    printf '%s\n' "$line" >>"$STATE_DIR/ship_events.jsonl" 2>/dev/null || true
  fi
}

# Whether the Python script $1 is there and ends with the call of its main(). One that was cut short says nothing and exits
# 0, as if all were well, so this is asked before each script whose silence lets something through.
is_whole() {
  case "$(sed -n '$p' "$1" 2>/dev/null || true)" in
    '    sys.exit(main('*'))') return 0 ;;
  esac
  return 1
}

# 1. Preconditions.
[ -n "$BRANCH" ] || { log_event "REJECT" "detached_head"; echo "REJECT: detached HEAD; checkout a feature branch first" >&2; exit 1; }
# Whatever is asked by the short name `origin/BASE`, here or by the user, git takes such a local ref for it first.
if git show-ref --verify --quiet "refs/heads/origin/$BASE" || git show-ref --verify --quiet "refs/tags/origin/$BASE"; then
  log_event "REJECT" "shadowed_base_ref"
  echo "REJECT: local branch or tag 'origin/$BASE' shadows refs/remotes/origin/$BASE; delete it first" >&2
  exit 1
fi
# The checks do not read by way of these, but the reviewer and the user may have.
if [ -n "$(git for-each-ref --count=1 refs/replace 2>/dev/null || true)" ] || [ -s "$GITDIR/info/grafts" ]; then
  log_event "REJECT" "replace_or_grafts"
  echo "REJECT: git replace refs or info/grafts present" >&2
  exit 1
fi
DEFAULT_BRANCH=$(git symbolic-ref refs/remotes/origin/HEAD 2>/dev/null | sed 's|^refs/remotes/origin/||' || echo "")
if [ "$BRANCH" = "$BASE" ] || { [ -n "$DEFAULT_BRANCH" ] && [ "$BRANCH" = "$DEFAULT_BRANCH" ]; }; then
  log_event "REJECT" "push_to_base_branch"
  echo "REJECT: refusing to ship directly from base/default branch '$BRANCH'" >&2
  exit 1
fi

[ -f "$RECEIPT" ] || { log_event "REJECT" "missing_receipt"; echo "REJECT: receipt not found: $RECEIPT" >&2; exit 1; }
[ -z "$(git status --porcelain --ignore-submodules=none)" ] || { log_event "REJECT" "dirty_worktree"; echo "REJECT: working tree is dirty" >&2; exit 1; }

if [ -n "$SLICE_FILE" ] && [ ! -f "$SLICE_FILE" ]; then
  log_event "REJECT" "missing_slice_file"
  echo "REJECT: slice file not found: $SLICE_FILE" >&2
  exit 1
fi

# By its full name, which nothing else can be taken for, and fetched by an explicit refspec: by the short name alone,
# remote.origin.fetch decides which ref is brought up to date, if any.
up="refs/remotes/origin/$BASE"
base_refspec="+refs/heads/$BASE:$up"
if [ "$LOCAL_ONLY" = 1 ]; then
  git fetch -q origin "$base_refspec" 2>/dev/null || echo "NOTE: --local-only skipped offline/missing-origin fetch for $BASE" >&2
  if ! git rev-parse --verify --quiet "$up^{commit}" >/dev/null; then
    if git rev-parse --verify --quiet "refs/heads/$BASE^{commit}" >/dev/null; then
      up="refs/heads/$BASE"
    elif git rev-parse --verify --quiet "$BASE^{commit}" >/dev/null; then
      up="$BASE"
    else
      log_event "REJECT" "missing_base_ref"
      echo "REJECT: neither origin/$BASE nor local branch $BASE exists" >&2
      exit 1
    fi
  fi
elif ! git fetch -q origin "$base_refspec" || ! git rev-parse --verify --quiet "$up^{commit}" >/dev/null; then
  log_event "REJECT" "missing_base_ref"
  echo "REJECT: cannot fetch $up" >&2
  exit 1
else
  # What the remote has just said is in FETCH_HEAD. A ref that says anything else is not the base.
  fetched_sha=$(git rev-parse --verify --quiet "FETCH_HEAD^{commit}" 2>/dev/null || echo "")
  up_sha=$(git rev-parse --verify --quiet "$up^{commit}" 2>/dev/null || echo "")
  if [ -z "$fetched_sha" ] || [ "$fetched_sha" != "$up_sha" ]; then
    log_event "REJECT" "missing_base_ref" "" "" "fetch_head_mismatch"
    echo "REJECT: $up is at ${up_sha:-nothing}, but origin has just sent ${fetched_sha:-nothing}" >&2
    exit 1
  fi
fi
# The commit that every check below is about. Another process can move the ref meanwhile, so step 10 looks again, and
# ship.sh compares it with the remote before it pushes.
BASE_SHA=$(git rev-parse --verify "$up^{commit}")

# Whatever is pushed passes the push gate once more, so git really has to run it. No text of a hook proves that, but a trial
# push does, with the configuration and the hooks of the real one. Nobody has a token for its branch, so our gate refuses
# and names it. Because of --dry-run nothing is sent, and nothing is installed here either: that is up to the user.
if [ "$LOCAL_ONLY" = 0 ]; then
  mkdir -p "$GITDIR/collab/telemetry" 2>/dev/null || true # without swarm state the hook allows everything
  probe="refs/heads/ahoo-gate-probe-$$-$(date +%s)"       # never created
  probe_rc=0
  probe_out=$(env -u AHOO_SWARM_SKIP_PUSH_GATE git -C "$REPO" \
    push --dry-run origin "HEAD:$probe" 2>&1 </dev/null) || probe_rc=$?
  # The line that a shared hook needs, as `install-hooks` prints it too.
  # shellcheck disable=SC2016
  delegate='h=$(git rev-parse --git-common-dir)/hooks/pre-push; [ ! -x "$h" ] || [ "$h" -ef "$0" ] || "$h" "$@" || exit $?'
  if [ "$probe_rc" -eq 0 ]; then
    log_event "HOLD" "push_hook_missing"
    echo "HOLD: push_hook_missing: git runs no push gate here: a trial push (--dry-run) without a push token went through"
    echo "Install it once in this repository:"
    echo "  python3 -B -I -S \"$CB\" install-hooks --cwd \"$REPO\""
    hooks_dir=$(git -C "$REPO" rev-parse --path-format=absolute --git-path hooks)
    hooks_dir=$(cd "$hooks_dir" 2>/dev/null && pwd -P || printf '%s\n' "$hooks_dir")
    case "$hooks_dir/" in
      "$GITDIR"/*|"$(cd "$GITDIR" && pwd -P)"/*) ;;
      # .git/hooks is a link to there, so that line would call itself. install-hooks says what to do.
      "$(cd "$GITDIR/hooks" 2>/dev/null && pwd -P || printf '%s\n' "$GITDIR")"/) ;;
      *)
        hook_file="$hooks_dir/pre-push"
        # Husky writes all that is in `_` anew, and runs the hook beside that directory.
        [ "${hooks_dir##*/}" != _ ] || hook_file="${hooks_dir%/_}/pre-push, which Husky runs,"
        echo "core.hooksPath leads git to shared hooks. Then add this line to $hook_file"
        echo "before any exit, exec, or command that reads standard input:"
        printf '  %s\n' "$delegate" ;;
    esac
    exit 75
  fi
  case "$probe_out" in
    *"PUSH_GATE ref=$probe reason="*) ;;
    *)
      log_event "HOLD" "push_hook_unproven"
      echo "HOLD: push_hook_unproven: a trial push (--dry-run) failed (exit $probe_rc) before the push gate could refuse it:"
      LC_ALL=C sed -E -e 's|://[^/@[:space:]]+@|://|g' -e 's/^(.{200}).*/\1.../' -e 's/^/  /' -e 12q <<<"$probe_out"
      echo "Next: mend what it says. Either origin cannot be reached or refuses you, or a pre-push hook fails by itself. A gate"
      echo "that is unavailable is installed anew by: python3 -B -I -S \"$CB\" install-hooks --cwd \"$REPO\""
      echo "A shared hook has to run the push gate first, by this line at its top:"
      printf '  %s\n' "$delegate"
      exit 75 ;;
  esac
fi

# 2. What is shipped, and the slices in force: all of this branch, and that of --slice.
HEAD_SHA=$(git rev-parse HEAD)
mb=$(git merge-base "$up" HEAD)
tree=$(git rev-parse 'HEAD^{tree}')
pid=$(python3 -B -I -S "$CB" binding --cwd "$REPO" --base "$up" --branch "$BRANCH" 2>/dev/null \
  | jq -r '.patch_id // ""' 2>/dev/null || echo "")
# A contract that cannot be read may be one of this branch, so nobody can say what is in force.
active_rc=0
ACTIVE=$(python3 -B -I -S "$CB" active-slice --gitdir "$GITDIR" --cwd "$REPO" --branch "$BRANCH" --base "$up") || active_rc=$?
# Nor does a T3/T4 contract that is gone release its gates and forbidden paths. That of --slice may lie anywhere: it is
# in force below, and step 7 asks for all others again. Prints `missing` and the ids that nothing stands for, one a line.
missing=$(printf '%s' "$ACTIVE" | jq -r --arg own "$(slice_field slice_id "$SLICE_FILE")" '
  select(type == "object" and ((.invalid_files // []) | length) == 0 and ((.missing_contracts // []) | length) > 0)
  | "missing", (.missing_contracts[].slice_id | select(. != $own) | gsub("[^A-Za-z0-9_./:@+=,#-]+"; "_"))
' 2>/dev/null || echo "")
if [ "$missing" = missing ]; then
  active_rc=0
elif [ -n "$missing" ]; then
  missing_ids=${missing#*$'\n'}
  shown=${missing_ids//$'\n'/, }
  log_event "HOLD" "missing_contract" "$tree" "$pid" "missing_contract"
  echo "HOLD: missing T3/T4 slice contract(s): $shown"
  echo "Restore each file in $GITDIR/collab/slices. Only when the user explicitly decides to retire a slice:"
  while IFS= read -r one; do
    echo "  circuit-breaker.py override --scope branch:$BRANCH --slice $one --reason <why>"
  done <<<"$missing_ids"
  exit 75
fi
if [ "$active_rc" -ne 0 ] || ! printf '%s' "$ACTIVE" | jq -e 'type == "object"' >/dev/null 2>&1 \
  || [ "$(printf '%s' "$ACTIVE" | jq -r '(.invalid_files // []) | length' 2>/dev/null || echo 1)" -gt 0 ]; then
  log_event "HOLD" "circuit_breaker" "$tree" "$pid" "invalid_slice"
  echo "HOLD: cannot determine active slice contracts (active-slice failed or invalid slice JSON in $GITDIR/collab/slices)"
  exit 75
fi
active_field() {
  printf '%s' "$ACTIVE" | jq -r --arg field "$1" '.[$field] | strings' 2>/dev/null || echo ""
}
FOUND_SLICE_ID=$(active_field slice_id)
FOUND_TIER=$(active_field tier)
[ "$FOUND_TIER" != "unspecified" ] || FOUND_TIER=''
name_slice

SLICES=()        # all in force: --slice, and those of the branch
BRANCH_SLICES=() # those of the branch alone, which share its change among them
SLICE_ID=''
if [ -n "$SLICE_FILE" ]; then
  SLICES+=("$SLICE_FILE")
  SLICE_ID=$(jq -r '.slice_id | strings' "$SLICE_FILE" 2>/dev/null || echo "")
fi
[ -n "$SLICE_ID" ] || SLICE_ID=$FOUND_SLICE_ID
FOUND_FILES=$(printf '%s' "$ACTIVE" | jq -r '.slices[]?.file, .file | strings | select(. != "")')
while IFS= read -r found; do
  [ -n "$found" ] || continue
  if [ ! -f "$found" ]; then
    log_event "HOLD" "circuit_breaker" "$tree" "$pid" "invalid_slice"
    echo "HOLD: active slice file disappeared: $found"
    exit 75
  fi
  for one in ${BRANCH_SLICES[@]+"${BRANCH_SLICES[@]}"}; do
    if [ "$found" -ef "$one" ]; then
      continue 2
    fi
  done
  BRANCH_SLICES+=("$found")
  for one in ${SLICES[@]+"${SLICES[@]}"}; do
    if [ "$found" -ef "$one" ]; then
      continue 2
    fi
  done
  SLICES+=("$found")
done <<<"$FOUND_FILES"

if [ -n "$SLICE_FILE" ]; then
  # The short name, as norm_branch() of circuit-breaker.py makes it: at most one prefix goes.
  slice_branch=$(jq -r '.branch | strings' "$SLICE_FILE" 2>/dev/null | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//' || echo "")
  case "$slice_branch" in
    refs/heads/*) slice_branch=${slice_branch#refs/heads/} ;;
    refs/remotes/origin/*) slice_branch=${slice_branch#refs/remotes/origin/} ;;
    origin/*) slice_branch=${slice_branch#origin/} ;;
  esac
  if [ -n "$slice_branch" ] && [ "$slice_branch" != "$BRANCH" ]; then
    log_event "REJECT" "slice_branch_mismatch" "$tree" "$pid"
    echo "REJECT: slice belongs to another branch" >&2
    exit 1
  fi
fi

# 3. The receipt has to be that of a recorded review of this exact tree or verbatim patch-id, and nobody may hold
# anything against this code. The circuit breaker did not count a synthetic run (AHOO_SWARM_NO_TELEMETRY=1), so its
# receipt approves nothing. From T2 on a second model has to approve as well, and for T3/T4 or after rework a fresh
# review. A check that cannot run holds.
ap_args=(--gitdir "$GITDIR" --cwd "$REPO" --branch "$BRANCH" --slice "$SLICE_ID"
  --tree "$tree" --patch-id "$pid" --base "$up" --receipt "$RECEIPT")
[ -z "$SLICE_FILE" ] || ap_args+=(--slice-file "$SLICE_FILE")
ap_rc=0
ap_out=$(python3 -B -I -S "$CB" approval "${ap_args[@]}") || ap_rc=$?
ap_first=${ap_out%%$'\n'*} # not `| head -n 1`, which can end this script by SIGPIPE under pipefail
case "$ap_rc:$ap_first" in
  0:APPROVED*) ;;
  1:REJECT*)
    ap_rest=${ap_first#REJECT: }
    ap_detail=${ap_rest%% *}
    : "${ap_detail:=invalid_or_unbound_receipt}"
    log_event "REJECT" "invalid_or_unbound_receipt" "$tree" "$pid" "$ap_detail"
    echo "REJECT: no valid approved, non-synthetic review receipt bound to current tree ($tree) or verbatim patch-id ($pid): $ap_rest" >&2
    exit 1 ;;
  75:HOLD*)
    ap_rest=${ap_first#HOLD: }
    ap_why=${ap_rest%% *}
    : "${ap_why:=circuit_breaker}"
    ap_detail=$ap_why
    if [ "$ap_why" = "circuit_breaker" ]; then
      ap_detail=$(printf '%s\n' "$ap_out" | sed -n 's/.*rule=\([^ ]*\).*/\1/p' | head -n 1 || true)
      : "${ap_detail:=circuit_breaker}"
    fi
    log_event "HOLD" "$ap_why" "$tree" "$pid" "$ap_detail"
    printf '%s\n' "$ap_out"
    exit 75 ;;
  *)
    log_event "HOLD" "circuit_breaker" "$tree" "$pid" "circuit_breaker"
    echo "HOLD: circuit breaker check failed (exit $ap_rc)"
    exit 75 ;;
esac

# 4. Verify conflict-free merge-tree against latest base ref, and scan every commit patch, messages, branch, PR title,
# and PR body for leaks.
if ! git merge-tree --write-tree "$up" HEAD >/dev/null 2>&1; then
  log_event "REJECT" "merge_tree_conflict" "$tree" "$pid"
  echo "REJECT: merge conflicts against $up" >&2
  exit 1
fi
# An exit code of 0 alone proves no scan: a leak-scan.sh that is empty or was cut short exits 0 too.
scan_rc=0
scan_out=$("$SCRIPT_DIR/leak-scan.sh" "$up" "$PR_BODY" "$PR_TITLE") || scan_rc=$?
if [ "$scan_rc" -ne 0 ] || [ "$scan_out" != LEAK_SCAN_OK ]; then
  [ "$scan_rc" -ne 0 ] || echo "REJECT: leak-scan.sh did not complete" >&2
  log_event "REJECT" "leak_scan_failed" "$tree" "$pid"
  exit 1
fi

# 5. Every slice in force has to be well-formed (shared slice-check.py). The slices of the branch share its change: each
# file has to be allowed by one of them, and forbidden by none. An explicit --slice has to cover all of it by itself.
if [ ${#SLICES[@]} -gt 0 ] && ! is_whole "$SLICE_CHECK"; then
  log_event "REJECT" "invalid_slice" "$tree" "$pid" "slice_check_incomplete"
  echo "REJECT: $SLICE_CHECK is missing or was cut short; is the plugin installed completely?" >&2
  exit 1
fi
for one in ${SLICES[@]+"${SLICES[@]}"}; do
  val_rc=0
  val_out=$(python3 -B -I -S "$SLICE_CHECK" validate "$one" 2>&1) || val_rc=$?
  if [ "$val_rc" -ne 0 ]; then
    log_event "REJECT" "invalid_slice" "$tree" "$pid" "invalid_slice"
    echo "REJECT: invalid slice file $one" >&2
    [ -z "$val_out" ] || printf '%s\n' "$val_out" >&2
    exit 1
  fi
  [ -z "$val_out" ] || printf '%s\n' "$val_out" >&2 # warnings
done
# check_scope COMMAND SLICE...: ends the gate unless this command of slice-check.py accepts the files that changed.
check_scope() {
  local scope_rc=0
  git -C "$REPO" -c core.quotePath=false diff --no-relative --no-renames --ignore-submodules=none --name-only -z "$mb" HEAD \
    | python3 -B -I -S "$SLICE_CHECK" "$@" || scope_rc=$?
  if [ "$scope_rc" -ne 0 ]; then
    log_event "REJECT" "slice_scope_violation" "$tree" "$pid" "slice_scope_violation"
    exit 1
  fi
}
if [ ${#BRANCH_SLICES[@]} -gt 0 ]; then
  check_scope check-union "${BRANCH_SLICES[@]}"
fi
if [ -n "$SLICE_FILE" ]; then
  check_scope check-stdin "$SLICE_FILE"
fi

# 6. Respect repo-local MAIN-BROKEN circuit breaker unless explicitly shipping the P0 unblock PR.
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

# 7. Respect open circuit breakers of this branch, slice or repository, under --local-only as well, and hold
# production code that no slice contract covers, or whose T2/T3/T4 slice still lacks its architect or implement run,
# wherever its review came from. AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX does not waive them. A breaker of level "directive"
# lets the work go on, but it holds here as well until it is resolved: `cb gate` then exits 75 with `HOLD: circuit breaker
# directive is unresolved` and its rule=<rule>, which goes into `detail`. So does a state that cannot be evaluated.
if [ -d "$GITDIR/collab" ] || [ -n "$SLICE_FILE" ]; then
  cb_rc=0
  cb_out=$(python3 -B -I -S "$CB" gate --gitdir "$GITDIR" --cwd "$REPO" --branch "$BRANCH" --slice "$SLICE_ID" \
    --slice-file "$SLICE_FILE" --base "$up") || cb_rc=$?
  [ -z "$cb_out" ] || printf '%s\n' "$cb_out"
  if [ "$cb_rc" -ne 0 ]; then
    cb_rule=$(printf '%s\n' "$cb_out" | sed -n 's/.*rule=\([^ ]*\).*/\1/p' | head -n 1 || true)
    hold=circuit_breaker
    case "$cb_rule" in
      slice_missing|missing_contract) hold=$cb_rule ;;
    esac
    log_event "HOLD" "$hold" "$tree" "$pid" "${cb_rule:-$hold}"
    if [ "$cb_rc" -ne 75 ]; then
      echo "HOLD: circuit breaker check failed (exit $cb_rc)"
    fi
    exit 75
  fi
fi

# 8. Every acceptance gate of every slice in force has to have passed on this tree, or on what its merge gives
# (`circuit-breaker.py test --gate ID` leaves that evidence). What was proven, and on which of them, goes into the token.
GATES_STATUS="none_declared"
if [ ${#SLICES[@]} -gt 0 ]; then
  ev_args=()
  for one in "${SLICES[@]}"; do
    ev_args+=(--slice-file "$one")
  done
  ev_rc=0
  ev_out=$(python3 -B -I -S "$CB" evidence --gitdir "$GITDIR" --cwd "$REPO" --base "$up" --report-status "${ev_args[@]}") || ev_rc=$?
  if [ "$ev_rc" -ne 0 ]; then
    ev_detail=$(printf '%s\n' "$ev_out" | sed -n 's/^MISSING_GATE_EVIDENCE .*reason=\([^ ]*\).*/\1/p' | head -n 1 || true)
    : "${ev_detail:=missing_gate_evidence}"
    log_event "REJECT" "missing_gate_evidence" "$tree" "$pid" "$ev_detail"
    printf 'REJECT: missing_gate_evidence\n%s\n' "$ev_out" >&2
    exit 1
  fi
  GATES_STATUS=$(printf '%s\n' "$ev_out" | sed -n 's/^GATES_STATUS //p')
  case "$GATES_STATUS" in
    none_declared|passed_head|passed_merged) ;;
    *) GATES_STATUS="passed_head" ;;
  esac
fi

# 9. What another branch has claimed (claim.sh) and has not shipped yet is in no PR, so nobody but the claim can tell. This
# needs no forge, and holds under --local-only as well. Without any claim there is no such directory.
if [ -d "$GITDIR/collab/claims" ]; then
  claim_rc=0
  claim_out=''
  if is_whole "$CLAIM_CHECK"; then
    claim_out=$(git -C "$REPO" -c core.quotePath=false diff --no-relative --no-renames --ignore-submodules=none --name-only -z "$mb" HEAD \
      | python3 -B -I -S "$CLAIM_CHECK" conflicts --claims-dir "$GITDIR/collab/claims" --branch "$BRANCH") || claim_rc=$?
  else
    claim_rc=1
    echo "ERROR: $CLAIM_CHECK is missing or was cut short; is the plugin installed completely?" >&2
  fi
  if [ "$claim_rc" -ne 0 ]; then
    claim_why=claim_unreadable
    [ "$claim_rc" -ne 75 ] || claim_why=claim_conflict
    log_event "HOLD" "$claim_why" "$tree" "$pid" "$claim_why"
    echo "HOLD: $claim_why"
    [ -z "$claim_out" ] || printf '%s\n' "$claim_out"
    exit 75
  fi
fi
# Check file overlap across up to 500 open PRs on GitHub (`gh`) or Gitea (`gt`), skipped only under --local-only.
# Explicitly fail closed if forge detection or PR listing fails (never rely on errexit inside $(...)).
if [ "$LOCAL_ONLY" = 0 ]; then
  if ! FORGE=$(forge_detect); then
    log_event "REJECT" "forge_detect_failed" "$tree" "$pid"
    exit 1
  fi
  mine=$(git -C "$REPO" -c core.quotePath=false diff --no-relative --no-renames --ignore-submodules=none --name-only -z "$mb" HEAD \
    | jq -Rs 'split("\u0000") | map(select(length > 0))')
  if ! hits=$(forge_open_pr_overlaps "$FORGE" "$BASE" "$BRANCH" "$mine"); then
    log_event "REJECT" "forge_api_failed" "$tree" "$pid"
    echo "REJECT: failed to query open PRs on forge '$FORGE'" >&2
    exit 1
  fi
  if [ -n "$hits" ]; then
    log_event "HOLD" "open_pr_overlap" "$tree" "$pid"
    printf 'HOLD\n%s\n' "$hits"
    exit 75
  fi
fi

# 10. Some checks above name the commit and the branch of step 2, and others read HEAD: they have to be about the same. And
# all of them read the base by its ref, which a fetch in another worktree moves.
CUR_HEAD=$(git rev-parse HEAD)
CUR_TREE=$(git rev-parse 'HEAD^{tree}')
CUR_BRANCH=$(git branch --show-current 2>/dev/null || echo "")
if [ "$CUR_HEAD" != "$HEAD_SHA" ] || [ "$CUR_TREE" != "$tree" ] || [ "$CUR_BRANCH" != "$BRANCH" ]; then
  log_event "REJECT" "head_moved" "$CUR_TREE" "$pid" "head_moved"
  echo "REJECT: HEAD moved during ship-gate.sh ($HEAD_SHA on '$BRANCH' -> $CUR_HEAD on '$CUR_BRANCH')" >&2
  exit 1
fi
CUR_BASE_SHA=$(git rev-parse --verify --quiet "$up^{commit}" 2>/dev/null || echo "")
if [ "$CUR_BASE_SHA" != "$BASE_SHA" ]; then
  log_event "REJECT" "base_moved" "$CUR_TREE" "$pid" "base_moved"
  echo "REJECT: base ref $up moved during ship-gate.sh ($BASE_SHA -> ${CUR_BASE_SHA:-missing})" >&2
  exit 1
fi

# 11. The pre-push hook lets this commit through only for a token, which is good for one push within two minutes. It is
# not printed here: ship.sh asks for it by itself.
if [ "$LOCAL_ONLY" = 0 ]; then
  token_args=(--gitdir "$GITDIR" --cwd "$REPO" --sha "$HEAD_SHA" --tree "$tree" --branch "$BRANCH" --base "$up"
    --base-sha "$BASE_SHA" --receipt "$RECEIPT" --gates-status "$GATES_STATUS")
  [ -z "$SLICE_ID" ] || token_args+=(--slice "$SLICE_ID")
  [ -z "$SLICE_FILE" ] || token_args+=(--slice-file "$SLICE_FILE")
  if [ -n "$UPDATE_PR" ]; then
    token_args+=(--action update --pr "$UPDATE_PR")
  else
    token_args+=(--action create)
  fi
  token_rc=0
  token_out=$(python3 -B -I -S "$CB" push-token issue "${token_args[@]}" 2>&1) || token_rc=$?
  if [ "$token_rc" -ne 0 ]; then
    log_event "REJECT" "push_token_unavailable" "$tree" "$pid" "push_token_unavailable"
    echo "REJECT: push_token_unavailable" >&2
    [ -z "$token_out" ] || printf '%s\n' "$token_out" >&2
    exit 1
  fi
fi

log_event "GATE_OK" "clear" "$tree" "$pid" "clear"
echo "SHIP_GATE_OK tree=$tree patch_id=$pid"
