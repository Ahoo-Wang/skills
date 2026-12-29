#!/usr/bin/env bash
# claude-run.sh ROLE -p PROMPT -o OUTDIR [-C DIR] [-r SESSION] [-m MODEL] [-e EFFORT] [-b BUDGET] [-s SCHEMA] [-t LIMIT] [-T TIER] [-S SLICE_ID] [-B BRANCH] [-M BASE_REF] [-l SLICE_JSON] [-a DIR]...
# Unified OS-sandboxed runner for local Claude Code CLI (macOS bash 3.2 compatible) with auto-telemetry.
#
# stdout is one line, `<status> <receipt.json>`, or nothing when claude was not launched because of 1 or 64.
# Exit codes:
#   0  - status ok, and no circuit breaker is in the way
#   1  - any other status, or an internal error
#   64 - invalid usage, a tree that is not fit for a review, a session that another role began, a scope that
#        circuit-breaker.py cannot tell (pass -B), or a name in AHOO_SWARM_PASS_ENV that claude-exec.py refuses
#   76 - circuit breaker: `breaker_refused` when claude was not launched, else the status of the finished run
#
# -b is what this very run may spend: a resumed session gets that on top of what it has cost already.
#
# claude gets only the environment variables that claude-exec.py knows. AHOO_SWARM_PASS_ENV names more, separated by
# commas, but no tokens of a forge, no credentials of a cloud, and nothing that changes the thinking.
#
# claude may read neither the state of this runner nor the credential stores: those under $HOME, those that a
# variable like KUBECONFIG has moved elsewhere, and what the symbolic links in them lead to. AHOO_SWARM_DENY_READ
# adds paths to these, separated by colons: absolute, starting with ~/, or relative to -C DIR.
# review, rereview and audit are blind as well: they may not read $GITDIR/collab, where other runs left their word, nor
# the global ledgers, their own OUTDIR and what other sessions of claude have left in its directory ($CLAUDE_CONFIG_DIR,
# else ~/.claude): projects, history.jsonl, file-history, plans, todos and tasks; nor, in a tree that review-tree.sh made,
# the repository and the worktree of the author. What somebody has copied elsewhere, as to /tmp, is not covered.
set -euo pipefail

# All that follows is one function, which is called in the last line. So bash has read this file to its end before anything
# runs: it reads a script as it goes, and an upgrade that replaces this one in place, while claude is at work for an hour,
# would have it go on in the middle of another text. Nothing in here is indented for that, and every variable is global,
# also for the EXIT trap.
main() {

usage() {
  cat >&2 <<'EOF'
Usage: claude-run.sh ROLE -p PROMPT -o OUTDIR [-C DIR] [-r SESSION] [-m MODEL] [-e EFFORT] [-b BUDGET] [-s SCHEMA] [-t LIMIT] [-T TIER] [-S SLICE_ID] [-B BRANCH] [-M BASE_REF] [-l SLICE_JSON] [-a DIR]...
Roles: architect | review | rereview | implement | audit
Tiers: T1-trivial | T2-localized | T3-cross-file | T4-high-risk | unspecified
EOF
  exit 64
}

[ $# -ge 1 ] || usage
ROLE=$1; shift

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
SLICE_CHECK="$SCRIPT_DIR/slice-check.py"
CB="$SCRIPT_DIR/circuit-breaker.py"
CLAUDE_EXEC="$SCRIPT_DIR/claude-exec.py"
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
# Empty when neither variable is set: then there is no global ledger, only the one of the repository.
STATE_DIR="${AHOO_SWARM_STATE_DIR:-${HOME:+$HOME/.gemini/config/state/ahoo-claude-swarm}}"

PROMPT='' OUT='' CWD=$PWD SID='' MODEL_OVR='' EFFORT_OVR='' CAP_OVR='' SCHEMA='' LIMIT_OVR=''
TIER='unspecified' SLICE_ID='' BRANCH_OVR='' BASE_OVR='' SLICE_FILE=''
ADD=()
while getopts 'p:o:C:r:m:e:b:s:t:T:S:B:M:l:a:' f; do
  case "$f" in
    p) PROMPT=$OPTARG ;;
    o) OUT=$OPTARG ;;
    C) CWD=$OPTARG ;;
    r) SID=$OPTARG ;;
    m) MODEL_OVR=$OPTARG ;;
    e) EFFORT_OVR=$OPTARG ;;
    b) CAP_OVR=$OPTARG ;;
    s) SCHEMA=$OPTARG ;;
    t) LIMIT_OVR=$OPTARG ;;
    T) TIER=$OPTARG ;;
    S) SLICE_ID=$OPTARG ;;
    B) BRANCH_OVR=$OPTARG ;;
    M) BASE_OVR=$OPTARG ;;
    l) SLICE_FILE=$OPTARG ;;
    a) ADD+=("$OPTARG") ;;
    *) usage ;;
  esac
done

[ -n "$PROMPT" ] && [ -f "$PROMPT" ] || { echo "ERROR: -p PROMPT file is required" >&2; exit 64; }
[ -n "$OUT" ] || { echo "ERROR: -o OUTDIR is required" >&2; exit 64; }
# Before the first script is asked: that there is no python3 says nothing against a slice.
command -v python3 >/dev/null 2>&1 || {
  echo "ERROR: python3 is required" >&2
  exit 1
}

SLICE_ABS=''
if [ -n "$SLICE_FILE" ]; then
  [ -f "$SLICE_FILE" ] || { echo "ERROR: slice file not found: $SLICE_FILE" >&2; exit 64; }
  SLICE_ABS=$(cd "$(dirname "$SLICE_FILE")" && pwd -P)/$(basename "$SLICE_FILE")
  # Validate slice.json BEFORE launching any paid Claude invocation (fail closed with exit 64).
  python3 -B -I -S "$SLICE_CHECK" validate "$SLICE_ABS" || exit 64
  if [ -z "$SLICE_ID" ]; then
    SLICE_ID=$(jq -r 'if (.slice_id | type) == "string" and (.slice_id | length) > 0 then .slice_id else "" end' "$SLICE_ABS" 2>/dev/null || echo "")
  fi
fi

MODEL=claude-opus-5-6
TOOLS=Read,Bash
MODE=dontAsk
RO=1

case "$ROLE" in
  architect)
    CAP=40
    LIMIT=60m
    ;;
  review|audit)
    [ -z "$SID" ] || { echo "ERROR: $ROLE always starts a fresh session; -r is not allowed" >&2; exit 64; }
    CAP=30
    LIMIT=45m
    ;;
  rereview)
    [ -n "$SID" ] || { echo "ERROR: rereview requires -r SESSION" >&2; exit 64; }
    CAP=25
    LIMIT=45m
    ;;
  implement)
    TOOLS=Read,Edit,Write,Bash
    MODE=acceptEdits
    CAP=40
    LIMIT=60m
    RO=0
    ;;
  *) usage ;;
esac

[ -z "$MODEL_OVR" ] || MODEL=$MODEL_OVR
EFFORT=${EFFORT_OVR:-xhigh}
[ -z "$CAP_OVR" ] || CAP=$CAP_OVR
[ -z "$LIMIT_OVR" ] || LIMIT=$LIMIT_OVR

# One model and one effort for every role: a receipt of anything else could approve nothing.
if [ "$MODEL" != claude-opus-5-6 ]; then
  echo "ERROR: model '$MODEL' is not allowed; every role runs claude-opus-5-6 with --effort xhigh" >&2
  exit 64
fi
if [ "$EFFORT" != xhigh ]; then
  echo "ERROR: effort '$EFFORT' is not allowed; every role runs claude-opus-5-6 with --effort xhigh" >&2
  exit 64
fi

# Whatever cannot be used is refused before anything is written or paid for.
cap_ok=0
if [[ "$CAP" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
  case "$CAP" in *[1-9]*) cap_ok=1 ;; esac
fi
[ "$cap_ok" = 1 ] || { echo "ERROR: -b BUDGET must be a positive number of USD, not '$CAP'" >&2; exit 64; }
python3 -B -I -S "$CLAUDE_EXEC" check --limit "$LIMIT" --pass-env "${AHOO_SWARM_PASS_ENV:-}" || exit $?

mkdir -p "$OUT"
OUT=$(cd "$OUT" && pwd -P)
CWD_ORIG=$CWD
CWD=$(cd "$CWD" && pwd -P)
PROMPT_ABS=$(cd "$(dirname "$PROMPT")" && pwd -P)/$(basename "$PROMPT")
SCHEMA_ABS=''
SCHEMA_SHA=''
if [ -n "$SCHEMA" ]; then
  [ -f "$SCHEMA" ] || { echo "ERROR: schema file not found: $SCHEMA" >&2; exit 64; }
  SCHEMA_ABS=$(cd "$(dirname "$SCHEMA")" && pwd -P)/$(basename "$SCHEMA")
fi

# Where claude keeps its settings and sessions. It starts in -C DIR, so that is where a relative path begins.
HOME_DIR=${HOME:-}
case "$HOME_DIR" in
  ''|/*) ;;
  *) HOME_DIR=$CWD/$HOME_DIR ;;
esac
claude_home=${CLAUDE_CONFIG_DIR:-${HOME_DIR:+$HOME_DIR/.claude}}
case "$claude_home" in
  ''|/*) ;;
  *) claude_home=$CWD/$claude_home ;;
esac

# The project settings of the whole repository count too when -C is a directory below its root.
REPO_ROOT=$(git -C "$CWD" rev-parse --show-toplevel 2>/dev/null || echo "")
[ -z "$REPO_ROOT" ] || REPO_ROOT=$(cd "$REPO_ROOT" 2>/dev/null && pwd -P) || REPO_ROOT=''
[ "$REPO_ROOT" != "$CWD" ] || REPO_ROOT=''

# claude sets the `env` of its settings files after it has started, so what is unset below would come back from there and
# cap the thinking or turn it off, as alwaysThinkingEnabled does, while the receipt still says what --effort was. A file
# that is no JSON is not applied.
for sf in \
  "${claude_home:+$claude_home/settings.json}" \
  "${claude_home:+$claude_home/settings.local.json}" \
  "$CWD/.claude/settings.json" \
  "$CWD/.claude/settings.local.json" \
  "${REPO_ROOT:+$REPO_ROOT/.claude/settings.json}" \
  "${REPO_ROOT:+$REPO_ROOT/.claude/settings.local.json}"; do
  [ -n "$sf" ] && [ -f "$sf" ] && [ -r "$sf" ] || continue
  thinking=$(jq -r '
    def is_truthy:
      if type == "boolean" then .
      elif type == "number" then . != 0
      elif type == "string" then (ascii_downcase | . == "1" or . == "true" or . == "yes" or . == "on")
      else false end;
    objects |
    (if (.env | type) == "object" then .env else {} end) as $vars |
    if .alwaysThinkingEnabled == false then "always_thinking_off"
    elif ($vars.MAX_THINKING_TOKENS | . != null and (tostring | length) > 0) then "max_thinking_tokens"
    elif ($vars.CLAUDE_CODE_DISABLE_THINKING | is_truthy) then "disable_thinking"
    elif ($vars.CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING | is_truthy) then "disable_adaptive_thinking"
    else empty end
  ' "$sf" 2>/dev/null) || continue
  case "$thinking" in
    always_thinking_off) thinking="alwaysThinkingEnabled=false, which disables thinking under --effort $EFFORT" ;;
    max_thinking_tokens) thinking="env.MAX_THINKING_TOKENS, which overrides --effort $EFFORT" ;;
    disable_thinking) thinking="env.CLAUDE_CODE_DISABLE_THINKING, which disables thinking under --effort $EFFORT" ;;
    disable_adaptive_thinking)
      thinking="env.CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING, which disables adaptive thinking under --effort $EFFORT"
      ;;
    *) continue ;;
  esac
  echo "ERROR: Claude settings file $sf sets $thinking; remove it before running claude-run.sh" >&2
  exit 64
done

IN_GIT=0
ISOLATED=0
GITDIR=''
GITDIR_REAL=''
WT_GITDIR=''
REPO_NAME=$(basename "$CWD")
BRANCH_NAME=''
BASE_REF=''
if GITDIR=$(git -C "$CWD" rev-parse --path-format=absolute --git-common-dir 2>/dev/null); then
  IN_GIT=1
  WT_GITDIR=$(git -C "$CWD" rev-parse --path-format=absolute --git-dir 2>/dev/null || echo "")
  if [ -n "$WT_GITDIR" ] && [ -f "$WT_GITDIR/collab-gitdir" ]; then
    # An isolated tree of review-tree.sh: slices, breakers and ledgers are those of its author. Without them no guard
    # would hold, so a note that leads nowhere, or to a repository without this very tree, stops the run.
    GITDIR=$(tr -d '\r\n' <"$WT_GITDIR/collab-gitdir")
    head_tree=''
    case "$GITDIR" in
      /*) [ ! -d "$GITDIR" ] || head_tree=$(git -C "$CWD" rev-parse --verify --quiet 'HEAD^{tree}' 2>/dev/null || echo "") ;;
    esac
    if [ -z "$head_tree" ] || ! git --git-dir="$GITDIR" cat-file -e "$head_tree" 2>/dev/null; then
      echo "ERROR: the author repository of this review tree ($GITDIR) is gone, or does not hold what is checked out in $CWD; run review-tree.sh again" >&2
      exit 64
    fi
    ISOLATED=1
  fi
  REPO_NAME=$(basename "$(dirname "$GITDIR")")
  GITDIR_REAL=$(cd "$GITDIR" 2>/dev/null && pwd -P) || GITDIR_REAL=$GITDIR
  BRANCH_NAME=$(git -C "$CWD" branch --show-current 2>/dev/null || echo "")
  if [ -z "$BRANCH_NAME" ] && [ -n "$WT_GITDIR" ] && [ -f "$WT_GITDIR/collab-branch" ]; then
    BRANCH_NAME=$(tr -d '\r\n' <"$WT_GITDIR/collab-branch")
  fi
  if [ -n "$WT_GITDIR" ] && [ -f "$WT_GITDIR/collab-base" ]; then
    BASE_REF=$(tr -d '\r\n' <"$WT_GITDIR/collab-base")
  fi
fi
[ -z "$BRANCH_OVR" ] || BRANCH_NAME=$BRANCH_OVR
[ -z "$BASE_OVR" ] || BASE_REF=$BASE_OVR

if [ "$IN_GIT" = 1 ]; then
  # What lies in $GITDIR/collab is denied to these roles below, and so would be the tree that they are to look at.
  case "$ROLE" in
    review|rereview|audit)
      case "$CWD/" in
        "$GITDIR/collab/"*|"$GITDIR_REAL/collab/"*)
          echo "ERROR: $ROLE cannot work below \$GITDIR/collab, which it may not read ($CWD); put the review tree elsewhere" >&2
          exit 64
          ;;
      esac
      ;;
  esac
  # A receipt names the tree and the patch of HEAD, and can only stand for a review of exactly these.
  case "$ROLE" in
    review|rereview)
      dirty=$(git -C "$CWD" status --porcelain -uall --ignore-submodules=none) || { echo "ERROR: git cannot tell whether $CWD is clean" >&2; exit 64; }
      [ -z "$dirty" ] || { echo "ERROR: $ROLE needs a clean tree; commit first ($CWD)" >&2; exit 64; }
      if [ -n "$BASE_REF" ]; then
        base_ok=1
        case "$BASE_REF" in
          -*) base_ok=0 ;;
          *)
            if ! git -C "$CWD" merge-base "$BASE_REF" HEAD >/dev/null 2>&1; then
              base_ok=0
              if [ "$ISOLATED" = 1 ]; then
                # An isolated tree has the commits that it needs, but hardly any ref of its author: a local base is there.
                head_sha=$(git -C "$CWD" rev-parse --verify --quiet HEAD 2>/dev/null || echo "")
                if [ -n "$head_sha" ] && git --git-dir="$GITDIR" merge-base "$BASE_REF" "$head_sha" >/dev/null 2>&1; then
                  base_ok=1
                fi
              fi
            fi
            ;;
        esac
        [ "$base_ok" = 1 ] || { echo "ERROR: base $BASE_REF has no merge base with HEAD" >&2; exit 64; }
      fi
      ;;
  esac
fi

if [ -n "$SLICE_ABS" ] && [ "$IN_GIT" = 0 ]; then
  echo "ERROR: -l SLICE_JSON requires -C DIR to be inside a git worktree" >&2
  exit 64
fi

# Prevent OUTDIR inside tracked worktree from triggering a false tree_modified failure on read-only runs.
# Allow $GITDIR (e.g. /repo/.git/collab/runs/<id> in a main checkout) ONLY when CWD is not itself under $GITDIR.
if [ "$RO" = 1 ]; then
  cwd_in_gitdir=0
  out_in_gitdir=0
  if [ -n "$GITDIR" ]; then
    case "$CWD/" in "$GITDIR/"*) cwd_in_gitdir=1 ;; esac
    case "$OUT/" in "$GITDIR/"*) out_in_gitdir=1 ;; esac
  fi
  if [ "$cwd_in_gitdir" = 1 ] || [ "$out_in_gitdir" = 0 ]; then
    case "$OUT/" in
      "$CWD/"*)
        echo "ERROR: for read-only role '$ROLE', -o OUTDIR ($OUT) must be outside -C CWD ($CWD) or under \$GITDIR/collab/runs/<id>" >&2
        exit 64
        ;;
    esac
  fi
fi

SCRATCH_RAW=$(mktemp -d "${TMPDIR:-/tmp}/claude-run.XXXXXX") || { echo "ERROR: mktemp -d failed" >&2; exit 1; }
[ -n "$SCRATCH_RAW" ] && [ -d "$SCRATCH_RAW" ] || { echo "ERROR: invalid scratch dir" >&2; exit 1; }
SCRATCH=$(cd "$SCRATCH_RAW" && pwd -P)

# Separate runner-private directory (denied to the agent sandbox) for immutable slice copy & scope baseline.
RUNNER_STATE_RAW=$(mktemp -d "${TMPDIR:-/tmp}/claude-runner-state.XXXXXX") || { rm -rf "$SCRATCH"; echo "ERROR: mktemp -d failed" >&2; exit 1; }
[ -n "$RUNNER_STATE_RAW" ] && [ -d "$RUNNER_STATE_RAW" ] || { rm -rf "$SCRATCH"; echo "ERROR: invalid runner state dir" >&2; exit 1; }
RUNNER_STATE=$(cd "$RUNNER_STATE_RAW" && pwd -P)
# An implement run says there that it is at work, for the hooks. `record` removes it, and this does when nothing is recorded.
LEASE_FILE=''
trap 'rm -rf "$SCRATCH" "$RUNNER_STATE"; [ -z "${LEASE_FILE:-}" ] || rm -f -- "$LEASE_FILE" 2>/dev/null || true' EXIT
! command -v chmod >/dev/null 2>&1 || chmod 700 "$RUNNER_STATE" # as mktemp has made it already

# From here on this run calls copies of the scripts. An upgrade of the plugin replaces the installed ones in place, also
# while claude is at work, and then `record` would be of another version than the `preflight` that wrote its ticket.
# They lie as in the plugin, because circuit-breaker.py finds the other scripts, the schema and its own version by that.
ORIG_SCRIPT_DIR=$SCRIPT_DIR
RUNTIME_DIR="$RUNNER_STATE/runtime"
RUNTIME_SCRIPTS="$RUNTIME_DIR/skills/claude-collab/scripts"
RUNTIME_SCHEMAS="$RUNTIME_DIR/skills/claude-collab/schemas"

# Copies the file $1 to $2, or ends the run before anything is paid for. Not every PATH has a cp.
snapshot_file() {
  if [ ! -f "$1" ] || ! cat <"$1" >"$2"; then
    echo "ERROR: cannot copy $1 for this run; is the plugin installed completely?" >&2
    exit 1
  fi
}

mkdir -p "$RUNTIME_SCRIPTS" "$RUNTIME_SCHEMAS" || { echo "ERROR: cannot create $RUNTIME_DIR" >&2; exit 1; }
for name in circuit-breaker.py slice-check.py claude-exec.py; do
  snapshot_file "$SCRIPT_DIR/$name" "$RUNTIME_SCRIPTS/$name"
done
for name in push-gate.py change-evidence.py; do
  [ ! -e "$SCRIPT_DIR/$name" ] || snapshot_file "$SCRIPT_DIR/$name" "$RUNTIME_SCRIPTS/$name"
done
DEFAULT_SCHEMA="$SCRIPT_DIR/../schemas/findings.json"
[ ! -e "$DEFAULT_SCHEMA" ] || snapshot_file "$DEFAULT_SCHEMA" "$RUNTIME_SCHEMAS/findings.json"
# Whatever -s has named: claude is asked for the very text that the receipt has the digest of.
if [ -n "$SCHEMA_ABS" ]; then
  if [ "$SCHEMA_ABS" -ef "$DEFAULT_SCHEMA" ]; then # by whatever path
    SCHEMA_ABS="$RUNTIME_SCHEMAS/findings.json"
  else
    snapshot_file "$SCHEMA_ABS" "$RUNTIME_SCHEMAS/custom.json"
    SCHEMA_ABS="$RUNTIME_SCHEMAS/custom.json"
  fi
  SCHEMA_SHA=$(shasum -a 256 <"$SCHEMA_ABS" | awk '{print $1}')
fi
if [ -n "$PLUGIN_JSON" ] && [ -f "$PLUGIN_JSON" ]; then
  mkdir -p "$RUNTIME_DIR/.antigravity-plugin" || { echo "ERROR: cannot create $RUNTIME_DIR/.antigravity-plugin" >&2; exit 1; }
  snapshot_file "$PLUGIN_JSON" "$RUNTIME_DIR/.antigravity-plugin/plugin.json"
  # It may have been replaced since it was read above, and the receipt names the version of the copies.
  PLUGIN_VER=$(jq -r '.version // "unknown"' "$RUNTIME_DIR/.antigravity-plugin/plugin.json" 2>/dev/null || echo "unknown")
fi
# circuit-breaker.py prints commands for later, when these copies are gone. Each call of it, and nothing else, is told by
# AHOO_SWARM_SCRIPTS_DIR where the installed scripts are.
CB="$RUNTIME_SCRIPTS/circuit-breaker.py"
SLICE_CHECK="$RUNTIME_SCRIPTS/slice-check.py"
CLAUDE_EXEC="$RUNTIME_SCRIPTS/claude-exec.py"

# What a run leaves in $OUT may quote private code, so only its owner may read it. A missing file stays missing.
lock_file() {
  [ -f "$1" ] || return 0
  if command -v chmod >/dev/null 2>&1; then
    chmod 600 "$1"
  elif command -v python3 >/dev/null 2>&1; then
    python3 -B -I -S -c 'import os, sys; os.chmod(sys.argv[1], 0o600)' "$1"
  fi
}

# Creates an empty file that is to be written with `>` afterwards. What was there is removed and not emptied: an old
# file would keep its mode where nothing can change that, and a symbolic link would be written through. The umask
# stays in the subshell, because claude must not inherit it for the files that it writes in the repository.
private_file() {
  (umask 077; rm -f -- "$1" && : >"$1")
  lock_file "$1"
}

# A fresh run gets its session id here, so that a refused receipt names it and is not taken for a resumed session.
RESUME_SID=$SID
IS_RESUME=0
if [ -n "$RESUME_SID" ]; then
  IS_RESUME=1
else
  SID=$(uuidgen | tr 'A-Z' 'a-z')
fi

# Circuit breaker and T3/T4 routing guard: ask before paying, and fail closed when nobody can answer.
CB_TICKET="$RUNNER_STATE/breaker-ticket.json"
if [ "$IN_GIT" = 1 ]; then
  lease_args=()
  if [ "$ROLE" = implement ] && [ -n "$GITDIR" ]; then
    LEASE_FILE="$GITDIR/collab/.prodfp/leases/$$.json"
    lease_args=(--lease-pid "$$")
  fi
  cb_rc=0
  AHOO_SWARM_SCRIPTS_DIR="$ORIG_SCRIPT_DIR" python3 -B -I -S "$CB" preflight \
    --gitdir "$GITDIR" \
    --cwd "$CWD" \
    --role "$ROLE" \
    --branch "$BRANCH_NAME" \
    --slice "$SLICE_ID" \
    --slice-file "$SLICE_ABS" \
    --tier "$TIER" \
    --base "$BASE_REF" \
    --resume "$RESUME_SID" \
    --session-id "$SID" \
    --model "$MODEL" \
    --effort "$EFFORT" \
    ${lease_args[@]+"${lease_args[@]}"} \
    --ticket "$CB_TICKET" \
    --receipt "$OUT/receipt.json" || cb_rc=$?
  if [ "$cb_rc" -ne 0 ]; then
    lock_file "$OUT/receipt.json"
    # An earlier run may have left these, but never as a link. Whoever cannot lock them still has to learn of the refusal.
    for name in settings.json raw.json stderr.log session_id; do
      [ -L "$OUT/$name" ] || lock_file "$OUT/$name" || true
    done
    [ "$cb_rc" -ne 76 ] || printf 'breaker_refused %s\n' "$OUT/receipt.json"
    exit "$cb_rc"
  fi

  # The slice that preflight matched knows its tier better than the -T label of this call.
  SLICE_TIER=$(jq -r 'if (.routing.tier | type) == "string" then .routing.tier else "" end' "$CB_TICKET" 2>/dev/null || echo "")
  if [ -n "$SLICE_TIER" ] && [ "$TIER" != "$SLICE_TIER" ]; then
    [ "$TIER" = "unspecified" ] || echo "WARNING: -T $TIER disagrees with matched slice tier $SLICE_TIER; using $SLICE_TIER" >&2
    TIER=$SLICE_TIER
  fi
fi

# A session goes on in the role that it began with: whoever built or designed something is no reviewer of it, and a
# reviewer that is asked to build is none any more. Only the breaker state and the ledgers know how it began.
ORIGIN=$ROLE
if [ "$IS_RESUME" = 1 ]; then
  ORIGIN=unknown
  if command -v python3 >/dev/null 2>&1; then
    ORIGIN=$(AHOO_SWARM_SCRIPTS_DIR="$ORIG_SCRIPT_DIR" python3 -B -I -S "$CB" session-origin \
      --gitdir "$GITDIR" --cwd "$CWD" --session "$SID" --role "$ROLE" --ledger "${STATE_DIR:+$STATE_DIR/runs.jsonl}")
  fi
  case "$ROLE:$ORIGIN" in
    rereview:review|architect:architect|implement:implement) ;;
    rereview:unknown)
      # A synthetic review leaves no trace, and the receipt of a synthetic rereview approves nothing either.
      if [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != 1 ]; then
        echo "ERROR: nothing shows that session $SID began as a review" >&2
        exit 64
      fi
      ;;
    architect:unknown|implement:unknown)
      echo "WARNING: the origin of session $SID is unknown" >&2
      ;;
    *)
      echo "ERROR: session $SID began as $ORIGIN and cannot go on as $ROLE" >&2
      exit 64
      ;;
  esac
fi

# Build OS sandbox denyWrite list: sandbox is the real read-only boundary, not --permission-mode plan.
deny=("$RUNNER_STATE")
[ -z "$GITDIR" ] || deny+=("$GITDIR")
[ "$ISOLATED" = 0 ] || deny+=("$WT_GITDIR") # not below $GITDIR, as that of a linked worktree is
for d in ${ADD[@]+"${ADD[@]}"}; do
  d_abs=$(cd "$d" && pwd -P)
  deny+=("$d_abs")
done
[ "$RO" = 0 ] || deny+=("$CWD")

# Prints the absolute path $1 without empty, `.` and `..` segments.
lexical_path() {
  local rest="$1/" seg out=''
  while [ -n "$rest" ]; do
    seg=${rest%%/*}
    rest=${rest#*/}
    case "$seg" in
      ''|.) ;;
      ..) out=${out%/*} ;;
      *) out=$out/$seg ;;
    esac
  done
  printf '%s\n' "${out:-/}"
}

# Prints what the symbolic link $1 holds. Not every PATH has a readlink.
read_symlink() {
  if command -v readlink >/dev/null 2>&1; then
    readlink "$1" 2>/dev/null
  elif command -v python3 >/dev/null 2>&1; then
    python3 -B -I -S -c 'import os, sys; print(os.readlink(sys.argv[1]))' "$1" 2>/dev/null
  else
    return 1
  fi
}

# Prints the absolute path $1 with its symbolic links followed, as far as it exists.
physical_path() {
  local p="$1" rest='' dir link hops=0
  while [ "$p" != "/" ]; do
    case "$p" in */) p=${p%/}; continue ;; esac
    if dir=$(cd -P -- "$p" 2>/dev/null && pwd -P); then
      p=$dir
      break
    fi
    if [ -L "$p" ] && [ "$hops" -lt 40 ] && link=$(read_symlink "$p") && [ -n "$link" ]; then
      hops=$((hops + 1))
      case "$link" in
        /*) p=$link ;;
        *) p=${p%/*}/$link ;;
      esac
      continue
    fi
    rest=/${p##*/}$rest
    p=${p%/*}
    p=${p:-/}
  done
  lexical_path "$p$rest"
}

# Device nodes under /dev (e.g. KUBECONFIG=/dev/null) must never be denied: tools like git open /dev/null at startup.
is_dev_path() {
  case "$1" in
    /dev|/dev/*) return 0 ;;
    *) return 1 ;;
  esac
}

# Adds the absolute path $1 to the denyRead list, and where it leads to, because the OS sandbox sees only that. The
# built-in tools of claude see only the name: on a Mac, /tmp/x and /var/x are names of what is in /private as well.
# Whatever leads to / is skipped (it would deny the whole filesystem), and /dev/* is skipped too.
deny_read=()
add_deny_read() {
  local logical physical alias_path
  logical=$(lexical_path "$1")
  physical=$(physical_path "$1")
  if [ "$logical" = "/" ] || [ "$physical" = "/" ]; then
    printf 'WARNING: skipping denyRead path resolving to /: %s\n' "$1" >&2
    return 0
  fi
  if is_dev_path "$logical" || is_dev_path "$physical"; then
    return 0
  fi
  deny_read+=("$logical")
  [ "$physical" = "$logical" ] || deny_read+=("$physical")
  case "$physical" in
    /private/tmp/*|/private/var/*)
      alias_path=${physical#/private}
      if [ "$alias_path" != "$logical" ] && [ "$(physical_path "$alias_path")" = "$physical" ]; then
        deny_read+=("$alias_path")
      fi
      ;;
  esac
}

# The same for a path as a user writes it: `~` is $HOME, and leads nowhere without one, and a relative path starts at
# -C DIR. `~name` is a file of that name.
add_user_path() {
  local entry="$1"
  case "$entry" in
    '') return 0 ;;
    /*) ;;
    '~'|'~/'*)
      [ -n "$HOME_DIR" ] || return 0
      entry=$HOME_DIR${entry#'~'}
      ;;
    *) entry=$CWD/$entry ;;
  esac
  add_deny_read "$entry"
}

# The same for each path of a list that is separated by colons.
add_user_paths() {
  local rest="$1:" entry
  while [ -n "$rest" ]; do
    entry=${rest%%:*}
    rest=${rest#*:}
    add_user_path "$entry"
  done
}

# The first one is the real path. TMPDIR may name it by another one, like /var/folders/... on a Mac.
add_deny_read "$RUNNER_STATE"
case "$RUNNER_STATE_RAW" in
  /*) ;;
  *) RUNNER_STATE_RAW=$PWD/$RUNNER_STATE_RAW ;;
esac
add_deny_read "$RUNNER_STATE_RAW"

if [ -z "$HOME_DIR" ]; then
  echo "WARNING: HOME is unset; default home credential stores are not denied" >&2
else
  for store in \
    .gradle/gradle.properties \
    .m2/settings.xml \
    .m2/settings-security.xml \
    .ssh \
    .aws \
    .gnupg \
    .netrc \
    .npmrc \
    .pypirc \
    .docker/config.json \
    .kube \
    .config/gh \
    .config/gitea \
    .git-credentials \
    .config/git/credentials \
    .azure \
    .config/gcloud \
    .vault-token; do
    add_deny_read "$HOME_DIR/$store"
  done
fi

# The same stores where a variable of their tool has moved them.
[ -z "${GRADLE_USER_HOME:-}" ] || add_user_path "$GRADLE_USER_HOME/gradle.properties"
add_user_paths "${KUBECONFIG:-}"
add_user_path "${AWS_SHARED_CREDENTIALS_FILE:-}"
add_user_path "${AWS_CONFIG_FILE:-}"
[ -z "${DOCKER_CONFIG:-}" ] || add_user_path "$DOCKER_CONFIG/config.json"
add_user_path "${GH_CONFIG_DIR:-}"

add_user_paths "${AHOO_SWARM_DENY_READ:-}"

case "$CWD_ORIG" in
  /*) CWD_LOGICAL=$(lexical_path "$CWD_ORIG") ;;
  *) CWD_LOGICAL=$(lexical_path "$PWD/$CWD_ORIG") ;;
esac

# Denies the absolute path $1. Below -C DIR it has another name as well when a symbolic link led there.
add_deny_read_here() {
  add_deny_read "$1"
  case "$1" in
    "$CWD/"*) [ "$CWD_LOGICAL" = "$CWD" ] || add_deny_read "$CWD_LOGICAL/${1#"$CWD"/}" ;;
  esac
}

# A review is worth something only when it is blind: to what other reviewers found, and to what the author asked for and
# answered. This comes before the search below, which then finds the runs, slices and breakers that are links as well.
if [ "$IN_GIT" = 1 ]; then
  case "$ROLE" in
    review|rereview|audit) add_deny_read_here "$GITDIR/collab" ;;
  esac
fi

# A symbolic link in a denied directory may lead out of it, to a file that no rule covers yet. This looks at the
# entries of each directory (runs, slices and breakers first and bulk last, else by name, for deterministic coverage),
# the upper levels first, and follows no link to look further. The breadth-first search has two queues
# (collections.deque): subdirectories that usually hold bulk, such as caches, logs, evidence and sessions, wait with
# everything below them until all others were read. They are not left out, because credentials lie there as well
# (~/.aws/sso/cache). Both queues share one budget of 1000 entries, and a warning says when it ran out with something
# still unread. Virtual environments of Python (gcloud keeps one next to its
# credentials) are left out: their links lead to the python3 of this machine, which claude has to be able to run.
# Targets under /dev or covering $CWD or $SCRATCH (including their ancestors) are skipped so a symlink cannot break
# the worktree or scratch directory.
case "$SCRATCH_RAW" in
  /*) SCRATCH_LOGICAL=$(lexical_path "$SCRATCH_RAW") ;;
  *) SCRATCH_LOGICAL=$(lexical_path "$PWD/$SCRATCH_RAW") ;;
esac
if command -v python3 >/dev/null 2>&1; then
  LINK_TARGETS="$RUNNER_STATE/link-targets"
  python3 -B -I -S - "$CWD" "$SCRATCH" "$SCRATCH_LOGICAL" "${deny_read[@]}" >"$LINK_TARGETS" <<'PY' || { echo "ERROR: cannot look for symbolic links in the denied directories" >&2; exit 1; }
import collections
import os
import sys

MAX_DEPTH = 3
MAX_ENTRIES = 1000
PRIORITY_DIRS = frozenset({"runs", "slices", "breakers"})
DEFERRED_DIRS = frozenset({"cache", "http-cache", "logs", "__pycache__", "node_modules", "evidence", "sessions"})


def is_dev(path):
    return path == "/dev" or path.startswith("/dev/")


def covers(ancestor, path):
    ancestor = ancestor.rstrip("/") or "/"
    path = path.rstrip("/") or "/"
    return ancestor == "/" or path == ancestor or path.startswith(ancestor + "/")


protected = set()
for p in sys.argv[1:4]:
    if p:
        protected.add(os.path.normpath(p))
        protected.add(os.path.realpath(p))


def covers_protected(candidate):
    return any(covers(candidate, p) for p in protected)


def outside_targets(link, names):
    """Where the link leads, at once and in the end, as far as that is not below one of `names`."""
    real = os.path.realpath(link)
    direct = os.path.normpath(os.path.join(os.path.dirname(link), os.readlink(link)))
    if real == "/" or direct == "/":
        sys.stderr.write("WARNING: skipping denyRead path resolving to /: %s\n" % link)
        return
    if is_dev(real) or is_dev(direct):
        return
    if covers_protected(real) or covers_protected(direct):
        sys.stderr.write(
            "WARNING: skipping denyRead symlink target covering worktree or scratch: %s -> %s\n"
            % (link, real)
        )
        return
    for target in dict.fromkeys((direct, real)):
        if not any(target == name or target.startswith(name.rstrip("/") + "/") for name in names):
            yield target


def scan_order(entry):
    return 0 if entry.name in PRIORITY_DIRS else 1, entry.name


roots = {}  # the real path of each directory, and the names under which it is denied
for given in sys.argv[4:]:
    root = os.path.realpath(given)
    if os.path.isdir(root):
        roots.setdefault(root, {root}).add(given)

for root, names in roots.items():
    left = MAX_ENTRIES
    truncated = False
    primary = collections.deque([(root, 1)])
    deferred = collections.deque()
    while primary or deferred:
        in_deferred = not primary
        directory, depth = (deferred if in_deferred else primary).popleft()
        try:
            if os.path.lexists(os.path.join(directory, "pyvenv.cfg")):
                continue
            with os.scandir(directory) as found:
                all_entries = sorted(found, key=scan_order)
        except OSError:
            continue
        if len(all_entries) > left:
            truncated = True
            entries = all_entries[:left]
        else:
            entries = all_entries
        left -= len(entries)
        for entry in entries:
            try:
                if entry.is_symlink():
                    for target in outside_targets(entry.path, names):
                        sys.stdout.buffer.write(os.fsencode(target) + b"\0")
                elif depth < MAX_DEPTH and entry.is_dir(follow_symlinks=False):
                    later = in_deferred or entry.name in DEFERRED_DIRS
                    (deferred if later else primary).append((entry.path, depth + 1))
            except OSError:
                continue
        if left == 0 and truncated:  # not at 0 alone: what is still queued may all be empty
            break
    if truncated:
        sys.stderr.write("WARNING: denyRead symlink scan truncated at %d entries in %s\n" % (MAX_ENTRIES, root))
PY
  while IFS= read -r -d '' target; do
    add_deny_read "$target"
  done <"$LINK_TARGETS"
fi

# Whether the directory $1 is one of the paths behind it, or holds one.
path_covers() {
  local top=${1%/} one
  shift
  for one in "$@"; do
    case "$one/" in "$top/"*) return 0 ;; esac
  done
  return 1
}

# Denies the absolute path $1, unless that, by the name given or by the real one, would take away the worktree or the
# scratch directory.
add_deny_read_beside() {
  if path_covers "$(lexical_path "$1")" "$CWD" "$CWD_LOGICAL" "$SCRATCH" "$SCRATCH_LOGICAL" \
    || path_covers "$(physical_path "$1")" "$CWD" "$CWD_LOGICAL" "$SCRATCH" "$SCRATCH_LOGICAL"; then
    printf 'WARNING: skipping denyRead path covering worktree or scratch: %s\n' "$1" >&2
    return 0
  fi
  add_deny_read "$1"
}

# Blind as well: in an isolated review tree to the history and the worktree of the author, and everywhere to the global
# ledgers, to what other sessions of claude have written down, and to the receipt that an earlier run left in $OUT. No
# links are looked for in these, which may be large.
case "$ROLE" in
  review|rereview|audit)
    if [ "$ISOLATED" = 1 ]; then
      add_deny_read "$GITDIR"
      for name in collab-gitdir collab-worktree collab-branch collab-base; do
        add_deny_read_here "$WT_GITDIR/$name"
      done
      if [ -f "$WT_GITDIR/collab-worktree" ]; then
        wt_author=$(tr -d '\r\n' <"$WT_GITDIR/collab-worktree")
        [ -z "$wt_author" ] || add_deny_read "$wt_author"
      fi
    fi

    case "$STATE_DIR" in
      '') ;;
      /*) add_deny_read_beside "$STATE_DIR" ;;
      *) add_deny_read_beside "$PWD/$STATE_DIR" ;; # where this script writes it
    esac

    # claude keeps a directory for each working directory, named after its path, with the sessions that ran there. A
    # review needs only its own session: whoever else worked here may be the author, or another reviewer.
    #
    # The name has a dash for every UTF-16 unit that is no ASCII letter or digit. Prints one line per spelling of the
    # paths; without python3 there is a dash per byte.
    project_slugs() {
      python3 -B -I -S -c 'import os, re, sys, unicodedata
for a in sys.argv[1:]:
    s = os.fsencode(a).decode("utf-8", "replace")
    for t in (unicodedata.normalize("NFC", s), s):
        print(re.sub("[^A-Za-z0-9]", "-", re.sub("[\U00010000-\U0010ffff]", "--", t)))' "$@" 2>/dev/null ||
        for a in "$@"; do printf '%s' "$a" | LC_ALL=C tr -c 'A-Za-z0-9' '-'; echo; done
    }
    # Whether claude keeps the sessions of this working directory in $1: the resumed one lies there, or the name says
    # so, of which a long one is cut after 200 characters and ends with a hash.
    is_own_project() {
      local dir=$1 name=${1##*/} slug
      [ -d "$dir" ] || return 1
      if [ "$IS_RESUME" = 1 ] && [ -n "$SID" ]; then
        case "$SID" in
          */*) ;;
          *) [ -f "$dir/$SID.jsonl" ] && return 0 ;;
        esac
      fi
      while IFS= read -r slug; do
        [ -n "$slug" ] || continue
        if [ "${#slug}" -le 200 ]; then
          [ "$name" = "$slug" ] && return 0
        else
          case "$name" in
            "${slug:0:200}"-*) return 0 ;;
          esac
        fi
      done <<<"$own_slugs"
      return 1
    }
    claude_projects=${claude_home:+$claude_home/projects}
    if [ -n "$claude_projects" ] && [ -d "$claude_projects" ]; then
      if [ "$ROLE" = audit ]; then
        add_deny_read_beside "$claude_projects" # it runs with --no-session-persistence
      else
        own_slugs=$(project_slugs "$CWD" "$CWD_LOGICAL")
        for project in "$claude_projects"/*; do
          [ -e "$project" ] || [ -L "$project" ] || continue
          if is_own_project "$project"; then
            for entry in "$project"/* "$project"/.[!.]* "$project"/..?*; do
              [ -e "$entry" ] || [ -L "$entry" ] || continue
              case "${entry##*/}" in
                "$SID"|"$SID.jsonl") ;; # what `rereview -r` goes on with
                *) add_deny_read_beside "$entry" ;;
              esac
            done
          else
            add_deny_read_beside "$project"
          fi
        done
      fi
    fi
    # What all sessions share: the prompts, the files as they were before each edit, the plans and the task lists.
    if [ -n "$claude_home" ]; then
      for store in history.jsonl file-history plans todos tasks; do
        add_deny_read_beside "$claude_home/$store"
      done
    fi

    # Its prompt comes by stdin, and claude itself reads the settings there, which no rule for its tools prevents.
    add_deny_read_beside "$OUT"
    ;;
esac

# denyRead holds for Bash and its child processes, permissions.deny for the built-in tools of claude.
# There, /path is relative to the project and //path is absolute. The effort is pinned here as well as in the
# environment of claude below.
private_file "$OUT/settings.json"
printf '%s\n' "${deny[@]}" | jq -R . | jq -s --arg tmp "$SCRATCH" --arg effort "$EFFORT" '
  (reduce $ARGS.positional[] as $p ([]; if any(.[]; . == $p) then . else . + [$p] end)) as $deny_read |
  {
    env: { CLAUDE_CODE_EFFORT_LEVEL: $effort },
    sandbox: {
      enabled: true,
      failIfUnavailable: true,
      autoAllowBashIfSandboxed: true,
      allowUnsandboxedCommands: false,
      filesystem: { allowWrite: [$tmp], denyWrite: ., denyRead: $deny_read }
    },
    permissions: {
      deny: [
        $deny_read[] as $p | ("Read", "Grep", "Glob") as $tool |
        "\($tool)(/\($p))", "\($tool)(/\($p)/**)"
      ]
    }
  }' --args "${deny_read[@]}" >"$OUT/settings.json"

# What the ledgers know of a session that is resumed: how long ago its last run was (to tell a prompt cache that has
# expired after an hour from one that was invalidated), and what it has cost. session_cost_usd is the sum of a session
# since it began, so its highest value counts, and the budget of this run comes on top of that.
RESUME_GAP=null
EFFECTIVE_CAP=$CAP
if [ "$IS_RESUME" = 1 ]; then
  resume_facts=$(python3 -B -I -S - "$SID" "$CAP" "${GITDIR:+$GITDIR/collab/telemetry/runs.jsonl}" "${STATE_DIR:+$STATE_DIR/runs.jsonl}" <<'PY'
import datetime, decimal, json, os, sys

sid, cap = sys.argv[1:3]
latest = None
spent = decimal.Decimal(0)
for path in sys.argv[3:]:
    if not path or not os.path.isfile(path):
        continue
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    row = json.loads(line, parse_float=decimal.Decimal)
                except Exception:
                    continue
                if not isinstance(row, dict) or row.get("session_id") != sid:
                    continue
                cost = row.get("session_cost_usd")
                if isinstance(cost, (int, decimal.Decimal)) and not isinstance(cost, bool):
                    spent = max(spent, decimal.Decimal(cost))
                try:
                    ts = datetime.datetime.fromisoformat(row["ts"].replace("Z", "+00:00"))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=datetime.timezone.utc)
                    if latest is None or ts > latest:
                        latest = ts
                except Exception:
                    pass
    except Exception:
        pass

gap = "null"
if latest is not None:
    gap = max(0, int((datetime.datetime.now(datetime.timezone.utc) - latest).total_seconds()))
if spent > 0:
    cap = format((decimal.Decimal(cap) + spent).normalize(), "f")
print(gap, cap)
PY
  ) || resume_facts=''
  read -r RESUME_GAP EFFECTIVE_CAP <<<"$resume_facts" || true
  case "$RESUME_GAP" in ''|*[!0-9]*) RESUME_GAP=null ;; esac
  case "$EFFECTIVE_CAP" in ''|*[!0-9.]*) EFFECTIVE_CAP=$CAP ;; esac
fi

args=(
  -p
  --model "$MODEL"
  --effort "$EFFORT"
  --output-format json
  --tools "$TOOLS"
  --permission-mode "$MODE"
  --permission-prompts none
  --settings "$OUT/settings.json"
  --strict-mcp-config
  --max-budget-usd "$EFFECTIVE_CAP"
)

# Read-only roles run in --safe-mode so auto-memory, CLAUDE.md, skills, hooks, and MCP cannot bias the run.
[ "$RO" = 0 ] || args+=(--safe-mode)

if [ "$IS_RESUME" = 1 ]; then
  args+=(--resume "$SID")
else
  args+=(--session-id "$SID")
fi

[ "$ROLE" != "audit" ] || args+=(--no-session-persistence)
[ -z "$SCHEMA_ABS" ] || args+=(--json-schema "$(cat "$SCHEMA_ABS")")
for d in ${ADD[@]+"${ADD[@]}"}; do
  args+=(--add-dir "$(cd "$d" && pwd -P)")
done

# What the worktree holds, with the content of its untracked files. Fails when git cannot tell.
fp() {
  if [ "$IN_GIT" = 1 ]; then
    python3 -B -I -S "$SLICE_CHECK" fingerprint "$CWD"
  else
    echo "non-git"
  fi
}

# For implement with -l SLICE_JSON, freeze a validated copy of slice.json and snapshot repo state
# inside $RUNNER_STATE (write-denied to the agent sandbox) before running claude.
BEFORE_HEAD=''
BEFORE_SNAP="$RUNNER_STATE/before_snap.json"
FROZEN_SLICE="$RUNNER_STATE/slice.json"
if [ "$RO" = 0 ] && [ -n "$SLICE_ABS" ] && [ "$IN_GIT" = 1 ]; then
  cp "$SLICE_ABS" "$FROZEN_SLICE"
  BEFORE_HEAD=$(git -C "$CWD" rev-parse --verify --quiet HEAD 2>/dev/null || echo "")
  python3 -B -I -S "$SLICE_CHECK" snapshot "$CWD" "$FROZEN_SLICE" "$BEFORE_SNAP"
fi

before=$(fp) || exit 1
# Looked at again, because it may have changed since: the receipt names a commit, and claude reads the files.
case "$ROLE:$IN_GIT" in
  review:1|rereview:1)
    dirty=$(git -C "$CWD" status --porcelain -uall --ignore-submodules=none) || { echo "ERROR: git cannot tell whether $CWD is clean" >&2; exit 64; }
    [ -z "$dirty" ] || { echo "ERROR: $ROLE needs a clean tree; commit first ($CWD)" >&2; exit 64; }
    ;;
esac
private_file "$OUT/session_id"
printf '%s\n' "$SID" >"$OUT/session_id"

private_file "$OUT/raw.json"
private_file "$OUT/stderr.log"

# Noted down before claude starts, so that a session whose run gets interrupted can still go on in its role. A synthetic
# run leaves no trace.
if [ "$IN_GIT" = 1 ] && [ "$IS_RESUME" = 0 ] && [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != "1" ]; then
  mkdir -p "$GITDIR/collab/sessions" 2>/dev/null || true
  if [ -d "$GITDIR/collab/sessions" ]; then
    private_file "$GITDIR/collab/sessions/$SID"
    printf '%s\n' "$ROLE" >"$GITDIR/collab/sessions/$SID"
  fi
fi

rc=0
(
  cd "$CWD"
  export CLAUDE_CODE_DISABLE_AUTO_MEMORY=1
  export CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK=1
  export CLAUDE_CODE_DISABLE_MODEL_ACCESS_FALLBACK=1
  export CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1
  # All of these would win over --effort, and the receipt says what that was.
  unset MAX_THINKING_TOKENS CLAUDE_CODE_DISABLE_THINKING CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING
  export CLAUDE_CODE_EFFORT_LEVEL="$EFFORT"
  export GIT_OPTIONAL_LOCKS=0
  export TMPDIR="$SCRATCH"
  exec python3 -B -I -S "$CLAUDE_EXEC" run \
    --limit "$LIMIT" \
    --pass-env "${AHOO_SWARM_PASS_ENV:-}" \
    -- claude "${args[@]}"
) <"$PROMPT_ABS" >"$OUT/raw.json" 2>"$OUT/stderr.log" || rc=$?

status=$(jq -r --arg m "$MODEL" --arg schema "$SCHEMA_ABS" '
  [(.modelUsage // {}) | keys[] | select(test("opus|sonnet|fable"))] as $k |
  if .stop_reason == "refusal" then "refused"
  elif .subtype != "success" then (.subtype // "no_result")
  elif .is_error == true then "api_error"
  # A date may follow the name of the model, but no digit: that is another model.
  elif ($k | length) == 0 or any($k[]; (startswith($m) and (ltrimstr($m) | test("^[0-9]") | not)) | not) then "wrong_model"
  elif $schema != "" and .structured_output == null then "no_structured_output"
  else "ok" end
' "$OUT/raw.json" 2>/dev/null) || status=''
: "${status:=no_result}"

# A CLI that failed has not finished, whatever it printed before. That it ran another model weighs more than that.
case "$rc" in
  0) ;;
  124|137) [ "$status" = wrong_model ] || status=timeout ;;
  *) [ "$status" != ok ] || status=cli_error ;;
esac

if [ "$RO" = 1 ]; then
  after_ok=1
  after=$(fp) || after_ok=0
  # A tree that nobody can look at any more is not the one that was there before.
  if [ "$after_ok" = 0 ] || [ "$before" != "$after" ]; then
    status=tree_modified
  fi
fi
case "$ROLE:$IN_GIT" in
  review:1|rereview:1)
    [ -z "$(git -C "$CWD" status --porcelain -uall --ignore-submodules=none 2>/dev/null || echo dirty)" ] || status=tree_modified
    ;;
esac

# Check implement edits against frozen slice.json via shared slice-check.py unconditionally
# (even when Claude exited via timeout, api_error, or budget cap, so dirty out-of-scope edits are never silently missed).
# Exit 2 = scope_violation; any other non-zero = scope_check_error (never misclassified as scope_violation).
SCOPE_VIOLATED=null
SCOPE_CHECK=null
if [ "$RO" = 0 ] && [ -n "$SLICE_ABS" ] && [ "$IN_GIT" = 1 ]; then
  sc_rc=0
  python3 -B -I -S "$SLICE_CHECK" check-run "$CWD" "$BEFORE_SNAP" "$BEFORE_HEAD" "$FROZEN_SLICE" || sc_rc=$?
  if [ "$sc_rc" -eq 0 ]; then
    SCOPE_VIOLATED=false
    SCOPE_CHECK='"ok"'
  elif [ "$sc_rc" -eq 2 ]; then
    SCOPE_VIOLATED=true
    SCOPE_CHECK='"violation"'
    if [ "$status" = "ok" ]; then
      status=scope_violation
    fi
  else
    SCOPE_CHECK='"error"'
    if [ "$status" = "ok" ]; then
      status=scope_check_error
    fi
  fi
fi

# Only now, and in the scratch directory: this starts once more whatever stands in PATH as claude. What that does is not
# held against the run, and it finds neither the worktree nor the temporary files of anybody else.
CLI_VERSION=$(TMPDIR="$SCRATCH" python3 -B -I -S "$CLAUDE_EXEC" version --cwd "$SCRATCH" 2>/dev/null || echo "unknown")
[ -n "$CLI_VERSION" ] || CLI_VERSION="unknown"

jq -e . "$OUT/raw.json" >/dev/null 2>&1 || printf '{}\n' >"$OUT/raw.json"

# What HEAD was, and which change that is: computed in one place, so that ship-gate.sh finds the same patch id. A run
# that was paid for keeps its receipt also when nobody can tell, but that is bound to nothing then.
BIND=null
if [ "$IN_GIT" = 1 ]; then
  BIND=$(AHOO_SWARM_SCRIPTS_DIR="$ORIG_SCRIPT_DIR" python3 -B -I -S "$CB" binding \
    --cwd "$CWD" --base "$BASE_REF" --branch "$BRANCH_NAME") \
    || BIND='{"head_sha":null,"tree":"no-head","base_sha":null,"patch_id":"unbound"}'
fi
TREE=$(printf '%s' "$BIND" | jq -r '.tree // "non-git"')
INDEPENDENCE=fresh
[ "$IS_RESUME" = 0 ] || INDEPENDENCE=resumed

# Outside of a repository there is no breaker, and the receipt says so; inside, `record` adds the field below.
CIRCUIT=null
if [ "$IN_GIT" = 0 ]; then
  CIRCUIT=$(jq -nc --arg no_telemetry "${AHOO_SWARM_NO_TELEMETRY:-0}" '{
    phase: "record",
    synthetic: ($no_telemetry == "1"),
    state: "UNAVAILABLE",
    tripped: false,
    rule: null,
    required_action: null,
    round: 0,
    cycle_id: 1,
    reason: "not a git repository",
    scope_key: null,
    breaker_file: null,
    routing: null,
    ledger_open: 0
  }')
fi

TS=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
private_file "$OUT/receipt.json"
jq --arg ts "$TS" --arg ver "$PLUGIN_VER" --arg repo "$REPO_NAME" --arg branch "$BRANCH_NAME" \
   --arg tier "$TIER" --arg slice "$SLICE_ID" --arg role "$ROLE" --arg status "$status" \
   --arg sid "$SID" --arg model "$MODEL" --arg effort "$EFFORT" --argjson bind "$BIND" \
   --arg independence "$INDEPENDENCE" --arg origin "$ORIGIN" --arg schema_sha "$SCHEMA_SHA" --argjson cli_rc "$rc" \
   --argjson resume_gap "$RESUME_GAP" --argjson scope_violated "$SCOPE_VIOLATED" --argjson scope_check "$SCOPE_CHECK" \
   --argjson circuit "$CIRCUIT" --arg cli_version "$CLI_VERSION" '
  def trimmed: gsub("^\\s+|\\s+$"; "");
  ((.usage.input_tokens // 0) + (.usage.cache_read_input_tokens // 0) + (.usage.cache_creation_input_tokens // 0)) as $tot_in |
  {
    receipt_version: 2,
    ts: $ts,
    plugin_version: $ver,
    repo: $repo,
    branch: $branch,
    slice_id: $slice,
    tier: $tier,
    role: $role,
    status: $status,
    scope_violated: $scope_violated,
    scope_check: $scope_check,
    verdict: (.structured_output.verdict // null),
    session_id: $sid,
    model: $model,
    effort: $effort,
    independence: $independence,
    session_origin_role: $origin,
    head_sha: ($bind.head_sha // null),
    base_sha: ($bind.base_sha // null),
    tree: ($bind.tree // "non-git"),
    patch_id: ($bind.patch_id // "non-git"),
    schema_sha256: (if $schema_sha == "" then null else $schema_sha end),
    cli_exit_code: $cli_rc,
    cli_version: $cli_version,
    resume_gap_sec: $resume_gap,
    duration_ms: (.duration_ms // 0),
    session_cost_usd: (.total_cost_usd // 0),
    input_tokens: (.usage.input_tokens // 0),
    cache_read_tokens: (.usage.cache_read_input_tokens // 0),
    cache_creation_tokens: (.usage.cache_creation_input_tokens // 0),
    cache_hit_pct: (if $tot_in > 0 then ((.usage.cache_read_input_tokens // 0) * 1000 / $tot_in | round / 10) else null end),
    output_tokens: (.usage.output_tokens // 0),
    thinking_tokens: (.usage.output_tokens_details.thinking_tokens // 0),
    actual_models: [(.modelUsage // {}) | keys[]],
    open_blocking: (
      if .structured_output and (.structured_output.findings | type == "array") then
        [.structured_output.findings[] | select(.status == "open" and .severity != "minor")] | length
      else null end
    ),
    open_minor: (
      if .structured_output and (.structured_output.findings | type == "array") then
        [.structured_output.findings[] | select(.status == "open" and .severity == "minor")] | length
      else null end
    ),
    findings_total: (
      if .structured_output and (.structured_output.findings | type == "array") then
        (.structured_output.findings | length)
      else null end
    ),
    findings_confirmed: (
      if .structured_output and (.structured_output.findings | type == "array") then
        [.structured_output.findings[] | select(.evidence == "executed" or .evidence == "traced")] | length
      else null end
    ),
    findings_suspected: (
      if .structured_output and (.structured_output.findings | type == "array") then
        [.structured_output.findings[] | select(.evidence == "suspected")] | length
      else null end
    ),
    not_checked_count: (
      if .structured_output and (.structured_output.not_checked | type == "array") then
        (.structured_output.not_checked | length)
      else null end
    ),
    # Whatever does not say that it is immaterial counts as material.
    not_checked_material: (
      if .structured_output and (.structured_output.not_checked | type == "array") then
        [.structured_output.not_checked[] | select((type == "object" and .material == false) | not)] | length
      else null end
    ),
    # Only how many: receipts go into the ledgers, and the names of the files stay in raw.json.
    reviewed_files_count: (
      if .structured_output and (.structured_output.reviewed_files | type == "array") then
        [.structured_output.reviewed_files[] | select(type == "string") | trimmed | select(length > 0)] | unique | length
      else null end
    ),
    # Open minor findings that nobody has accepted or put off with a reason of at least 20 characters. Blanks in a row
    # count as one, as they do in circuit-breaker.py.
    minor_undisposed: (
      if .structured_output and (.structured_output.findings | type == "array") then
        [
          .structured_output.findings[]
          | select(type == "object" and .status == "open" and .severity == "minor")
          | select((
              (.minor_disposition == "accept" or .minor_disposition == "follow_up")
              and (.disposition_rationale | type == "string")
              and ((.disposition_rationale | gsub("\\s+"; " ") | trimmed | length) >= 20)
            ) | not)
        ] | length
      else null end
    ),
    open_suspected: (
      if .structured_output and (.structured_output.findings | type == "array") then
        [.structured_output.findings[] | select(type == "object" and .status == "open" and .evidence == "suspected")] | length
      else null end
    )
  } + (if $circuit == null then {} else { circuit_breaker: $circuit } end)
' "$OUT/raw.json" >"$OUT/receipt.json"

# Feed the outcome back to the circuit breaker, which patches the receipt before that is mirrored.
# A review begins on a clean tree. Should somebody have changed that just before claude started, the fingerprint keeps
# its round apart from one that is about the commit.
cb_rc=0
if [ "$IN_GIT" = 1 ]; then
  SUBJECT=$TREE
  if [ -n "$(git -C "$CWD" status --porcelain -uall --ignore-submodules=none 2>/dev/null || true)" ]; then
    SUBJECT="$TREE+$before"
  fi
  AHOO_SWARM_SCRIPTS_DIR="$ORIG_SCRIPT_DIR" python3 -B -I -S "$CB" record \
    --ticket "$CB_TICKET" \
    --subject "$SUBJECT" \
    --receipt "$OUT/receipt.json" \
    --raw "$OUT/raw.json" || cb_rc=$?
  # `record` replaces the receipt by a new file, which it makes private itself. This is in case it does not.
  lock_file "$OUT/receipt.json"
  if [ "$cb_rc" -ne 0 ] && [ "$cb_rc" -ne 76 ]; then
    echo "CIRCUIT_BREAKER_RECORD_FAILED rc=$cb_rc receipt=$OUT/receipt.json" >&2
  fi
fi

# Auto-mirror compact receipt line to global & repo-local telemetry ledgers (unless disabled for synthetic runs).
if [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != "1" ]; then
  line=$(jq -c . "$OUT/receipt.json")
  if [ -n "$STATE_DIR" ]; then
    mkdir -p "$STATE_DIR" 2>/dev/null || true
    printf '%s\n' "$line" >>"$STATE_DIR/runs.jsonl" 2>/dev/null || true
  fi
  if [ "$IN_GIT" = 1 ] && [ -n "$GITDIR" ]; then
    mkdir -p "$GITDIR/collab/telemetry" 2>/dev/null || true
    printf '%s\n' "$line" >>"$GITDIR/collab/telemetry/runs.jsonl" 2>/dev/null || true
  fi
fi

printf '%s %s\n' "$status" "$OUT/receipt.json"
[ "$cb_rc" -eq 0 ] || exit "$cb_rc"
[ "$status" = "ok" ] || exit 1

}

main "$@"; exit $?
