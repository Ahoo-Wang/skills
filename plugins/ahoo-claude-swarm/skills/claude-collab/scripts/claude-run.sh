#!/usr/bin/env bash
# claude-run.sh ROLE -p PROMPT -o OUTDIR [-C DIR] [-r SESSION] [-b BUDGET] [-s SCHEMA] [-T TIER] [-S SLICE_ID] [-B BRANCH] [-M BASE_REF] [-l SLICE_JSON] [-a DIR]...
# Unified OS-sandboxed runner for local Claude Code CLI (macOS bash 3.2 compatible) with auto-telemetry.
#
# stdout is one line, `<status> <receipt.json>`, or nothing when this run has no receipt: claude was not launched because of
# 1 or 64, or lib/receipt.py failed after it had ended (1). That leaves no receipt.json or settings.json in OUTDIR. OUTDIR
# belongs to one run: when it holds the receipt.json, settings.json or raw.json of an earlier one, that is 64, and it is left
# as it is.
# Exit codes:
#   0  - status ok, and no circuit breaker is in the way
#   1  - any other status, or an internal error, such as a script of this plugin that is missing, was cut short or gave no
#        answer: that it exits with 0 is none
#   64 - invalid usage, an OUTDIR that was used before, a tree that is not fit for a review, an architect on the branch where
#        an implement run is at work, a session that another role began, a scope that circuit-breaker.py cannot tell (pass
#        -B), or a name in AHOO_SWARM_PASS_ENV that claude-exec.py refuses
#   76 - circuit breaker: `breaker_refused` when claude was not launched, else the status of the finished run
#
# The model, the effort and the time limit are those of the role, and no option changes them. -b is what this very run may
# spend: a resumed session gets that on top of what it has cost already. -T takes one of the four tiers, and without it
# the receipt says `unspecified`, unless a slice knows better.
#
# AHOO_SWARM_STATE_DIR is where the global ledger is. When that is set to nothing, or is not set and the repository lies
# among temporary files, the rows that this script writes itself (runs.jsonl) go only into the ledger of the repository. It
# says nothing about what other scripts write.
#
# claude gets only the environment variables that claude-exec.py knows. AHOO_SWARM_PASS_ENV names more, separated by
# commas, but no tokens of a forge, no credentials of a cloud, and nothing that changes the thinking.
#
# claude may read neither the state of this runner nor the credential stores: those under $HOME, those that a
# variable like KUBECONFIG has moved elsewhere, and what the symbolic links in them lead to. AHOO_SWARM_DENY_READ
# adds paths to these, separated by colons: absolute, starting with ~/, or relative to -C DIR.
# review and rereview are blind as well: they may not read $GITDIR/collab, where other runs left their word, nor
# the global ledgers (that below $HOME too, whatever AHOO_SWARM_STATE_DIR says), their own OUTDIR and what other sessions of
# claude have left in its directory ($CLAUDE_CONFIG_DIR, else ~/.claude): projects, history.jsonl, file-history, plans,
# todos and tasks; nor, in a tree that review-tree.sh made, the repository and the worktree of the author. What somebody has
# copied elsewhere, as to /tmp, is not covered. lib/sandbox.py has the lists.
set -euo pipefail

# All that follows is one function, which is called in the last line. So bash has read this file to its end before anything
# runs: it reads a script as it goes, and an upgrade that replaces this one in place, while claude is at work for an hour,
# would have it go on in the middle of another text. Nothing in here is indented for that, and every variable is global,
# also for the EXIT trap.
main() {

usage() {
  cat >&2 <<'EOF'
Usage: claude-run.sh ROLE -p PROMPT -o OUTDIR [-C DIR] [-r SESSION] [-b BUDGET] [-s SCHEMA] [-T TIER] [-S SLICE_ID] [-B BRANCH] [-M BASE_REF] [-l SLICE_JSON] [-a DIR]...
Roles: architect | review | rereview | implement
Tiers: T1-trivial | T2-localized | T3-cross-file | T4-high-risk
Every role runs claude-opus-5-6 with --effort xhigh, up to a time limit of its own.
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
PLUGIN_JSON="$PLUGIN_ROOT/.antigravity-plugin/plugin.json"
[ -f "$PLUGIN_JSON" ] || PLUGIN_JSON="$PLUGIN_ROOT/plugin.json"
[ -f "$PLUGIN_JSON" ] || PLUGIN_JSON=''
PLUGIN_VER=$([ -n "$PLUGIN_JSON" ] && jq -r '.version // "unknown"' "$PLUGIN_JSON" 2>/dev/null || echo "unknown")
# Empty when AHOO_SWARM_STATE_DIR is set to nothing, or is not set and there is no HOME either, or the repository lies among
# temporary files (looked at further below): then the runs.jsonl rows of this script go into no global ledger, only into the
# one of the repository.
DEFAULT_STATE_DIR="${HOME:+$HOME/.gemini/config/state/ahoo-claude-swarm}"
STATE_DIR="${AHOO_SWARM_STATE_DIR-$DEFAULT_STATE_DIR}"

PROMPT='' OUT='' CWD=$PWD SID='' CAP_OVR='' SCHEMA=''
TIER='unspecified' SLICE_ID='' BRANCH_OVR='' BASE_OVR='' SLICE_FILE=''
ADD=()
while getopts 'p:o:C:r:b:s:T:S:B:M:l:a:' f; do
  case "$f" in
    p) PROMPT=$OPTARG ;;
    o) OUT=$OPTARG ;;
    C) CWD=$OPTARG ;;
    r) SID=$OPTARG ;;
    b) CAP_OVR=$OPTARG ;;
    s) SCHEMA=$OPTARG ;;
    T)
      # The receipt would carry any other label into the ledgers, where no report knows it.
      case "$OPTARG" in
        T1-trivial|T2-localized|T3-cross-file|T4-high-risk) TIER=$OPTARG ;;
        *)
          echo "ERROR: -T TIER must be T1-trivial, T2-localized, T3-cross-file or T4-high-risk, not '$OPTARG'" >&2
          exit 64
          ;;
      esac
      ;;
    S) SLICE_ID=$OPTARG ;;
    B) BRANCH_OVR=$OPTARG ;;
    M) BASE_OVR=$OPTARG ;;
    l) SLICE_FILE=$OPTARG ;;
    a) ADD+=("$OPTARG") ;;
    *) usage ;;
  esac
done
# getopts stops at the first word that is no option, and would leave out what follows it, such as -l, -B or -b.
shift $((OPTIND - 1))
[ $# -eq 0 ] || usage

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
  # Whether it is valid is asked further below, of the copy of slice-check.py that this run makes.
  if [ -z "$SLICE_ID" ]; then
    SLICE_ID=$(jq -r 'if (.slice_id | type) == "string" and (.slice_id | length) > 0 then .slice_id else "" end' "$SLICE_ABS" 2>/dev/null || echo "")
  fi
fi

# One model and one effort for every role: a receipt of anything else could approve nothing.
MODEL=claude-opus-5-6
EFFORT=xhigh
TOOLS=Read,Bash
MODE=dontAsk
RO=1

case "$ROLE" in
  architect)
    CAP=40
    LIMIT=60m
    ;;
  review)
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

[ -z "$CAP_OVR" ] || CAP=$CAP_OVR
# For doctor.sh and the tests only: a run that counts has the limit of its role.
if [ -n "${AHOO_SWARM_TEST_LIMIT:-}" ]; then
  if [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != 1 ]; then
    echo "ERROR: AHOO_SWARM_TEST_LIMIT requires AHOO_SWARM_NO_TELEMETRY=1" >&2
    exit 64
  fi
  LIMIT=$AHOO_SWARM_TEST_LIMIT
fi

# Whatever cannot be used is refused before anything is written or paid for.
cap_ok=0
if [[ "$CAP" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
  case "$CAP" in *[1-9]*) cap_ok=1 ;; esac
fi
[ "$cap_ok" = 1 ] || { echo "ERROR: -b BUDGET must be a positive number of USD, not '$CAP'" >&2; exit 64; }

# The real path of a directory that may not exist yet.
real_dir() {
  local dir rest=''
  dir=$(python3 -B -I -S -c 'import os, sys; sys.stdout.buffer.write(os.fsencode(os.path.realpath(sys.argv[1])) + b"\n")' "$1") || return 1
  [ -n "$dir" ] || return 1
  # The part that exists is named as pwd does it, like every path that this one is compared with.
  while [ ! -d "$dir" ]; do
    rest="/${dir##*/}$rest"
    dir=${dir%/*}
    dir=${dir:-/}
  done
  dir=$(cd "$dir" && pwd -P) || return 1
  dir=${dir%/}$rest
  printf '%s\n' "${dir:-/}"
}

# Made only further below, so that a run which is refused before that leaves no directory behind.
OUT=$(real_dir "$OUT") || { echo "ERROR: cannot resolve -o OUTDIR" >&2; exit 1; }
CWD_ORIG=$CWD
CWD=$(cd "$CWD" && pwd -P)
PROMPT_ABS=$(cd "$(dirname "$PROMPT")" && pwd -P)/$(basename "$PROMPT")
SCHEMA_ABS=''
SCHEMA_SHA=''
if [ -n "$SCHEMA" ]; then
  [ -f "$SCHEMA" ] || { echo "ERROR: schema file not found: $SCHEMA" >&2; exit 64; }
  SCHEMA_ABS=$(cd "$(dirname "$SCHEMA")" && pwd -P)/$(basename "$SCHEMA")
fi
# What an earlier run has left, also as a link, is its evidence: nothing of it is replaced or taken away.
out_used=''
for name in receipt.json settings.json raw.json; do
  if [ -e "$OUT/$name" ] || [ -L "$OUT/$name" ]; then out_used="$out_used${out_used:+, }$name"; fi
done
[ -z "$out_used" ] || {
  echo "ERROR: -o OUTDIR ($OUT) already contains artifacts from an earlier run ($out_used); use a fresh output directory" >&2
  exit 64
}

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

# What runs among temporary files is a test or a scratch copy, and no work that the ledger of a user has to know. In a tree
# of review-tree.sh the repository of its author decides. default_state_dir() in env-hardening.sh does the same.
if [ -z "${AHOO_SWARM_STATE_DIR+set}" ]; then
  tmp_root=$(cd "${TMPDIR:-/tmp}" 2>/dev/null && pwd -P) || tmp_root=${TMPDIR:-}
  tmp_root=${tmp_root%/}
  case "${GITDIR_REAL:-$CWD}/" in
    /tmp/*|/private/tmp/*|/var/folders/*|/private/var/folders/*|"${tmp_root:-/tmp}"/*) STATE_DIR='' ;;
  esac
fi

if [ "$IN_GIT" = 1 ]; then
  # What lies in $GITDIR/collab is denied to these roles below, and so would be the tree that they are to look at.
  case "$ROLE" in
    review|rereview)
      case "$CWD/" in
        "$GITDIR/collab/"*|"$GITDIR_REAL/collab/"*)
          echo "ERROR: $ROLE cannot work below \$GITDIR/collab, which it may not read ($CWD); put the review tree elsewhere" >&2
          exit 64
          ;;
      esac
      ;;
  esac
  # A receipt names the tree and the patch of HEAD, and can only stand for a review of exactly these.
  need_clean_tree() {
    dirty=$(git -C "$CWD" status --porcelain -uall --ignore-submodules=none) || { echo "ERROR: git cannot tell whether $CWD is clean" >&2; exit 64; }
    [ -z "$dirty" ] || { echo "ERROR: $ROLE needs a clean tree; commit first ($CWD)" >&2; exit 64; }
  }
  case "$ROLE" in
    review|rereview)
      need_clean_tree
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
    architect)
      # What an implement run writes on the branch that is checked out here would end this run as tree_modified.
      if [ -n "$WT_GITDIR" ] && attached=$(git -C "$CWD" symbolic-ref -q --short HEAD); then
        python3 -B -I -S -c 'import fcntl, os, sys
try: fcntl.flock(os.open(sys.argv[1], os.O_RDONLY), fcntl.LOCK_SH | fcntl.LOCK_NB)
except BlockingIOError: sys.exit(75)
except OSError: pass' "$WT_GITDIR" || [ $? -ne 75 ] || {
          echo "ERROR: an implement run is at work in $CWD on $attached; give architect a worktree of its own: git worktree add --detach DIR HEAD, then -C DIR -B $attached -S SLICE_ID" >&2
          exit 64
        }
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
# However this run ends before its receipt is complete, nothing in $OUT may pass for one.
OUT_STALE=1
cleanup() {
  [ "$OUT_STALE" = 0 ] || rm -f -- "$OUT/settings.json" "$OUT/receipt.json" || true
  rm -rf "$SCRATCH" "$RUNNER_STATE"
}
trap cleanup EXIT
! command -v chmod >/dev/null 2>&1 || chmod 700 "$RUNNER_STATE" # as mktemp has made it already

# Ends the run with 1.
abort() {
  [ -z "${1:-}" ] || echo "ERROR: $1" >&2
  exit 1
}

# Calls a script that says nothing when all is well: 64 stays 64, and any other failure is an internal error.
ask() {
  local rc=0
  python3 -B -I -S "$@" || rc=$?
  [ "$rc" -ne 64 ] || exit 64
  [ "$rc" -eq 0 ] || abort "${1##*/} $2 did not complete (exit code $rc); claude was not launched"
}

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
    abort "cannot copy $1 for this run; is the plugin installed completely?"
  fi
}

mkdir -p "$RUNTIME_SCRIPTS" "$RUNTIME_SCHEMAS" || abort "cannot create $RUNTIME_DIR"
# Every module beside this script and in the directories below, because they load each other from there. A link may lead to
# another place in the plugin, but not out of it. None of the scripts that this run calls may be empty or cut short: python3
# has nothing to say against such a file and exits 0.
python3 -B -I -S - "$SCRIPT_DIR" "$RUNTIME_SCRIPTS" "$PLUGIN_ROOT" \
  circuit-breaker.py slice-check.py claude-exec.py lib/sandbox.py lib/receipt.py <<'PY' || abort
import os, stat, sys
source, target, plugin = sys.argv[1:4]
def fail(path, why):
    sys.stderr.write("ERROR: cannot copy %s for this run (%s); is the plugin installed completely?\n" % (path, why))
    sys.exit(1)
def inside(path):  # the real path of something that has to lie in the plugin
    real = os.path.realpath(path)
    if not real.startswith(os.path.realpath(plugin).rstrip("/") + "/"):
        fail(path, "it leads out of the plugin")
    return real
def copy_modules(directory, copy, above):
    real = inside(directory)
    if real in above:
        fail(directory, "it leads back to where it lies")
    os.makedirs(copy, exist_ok=True)
    for name in sorted(n for n in os.listdir(real) if not n.startswith((".", "__pycache__"))):
        path = os.path.join(directory, name)
        if os.path.isdir(path):
            copy_modules(path, os.path.join(copy, name), above + [real])
        elif name.endswith(".py"):
            module = inside(path)
            if not stat.S_ISREG(os.stat(module).st_mode):
                fail(path, "it is no file")
            with open(module, "rb") as f, open(os.path.join(copy, name), "xb") as out:
                out.write(f.read())
try:
    copy_modules(source, target, [])
except OSError as exc:
    fail(exc.filename or source, exc.strerror or type(exc).__name__)
# lib/*.py print a marker, which is looked for below. The others print none, so they have to end whole.
ENDS = tuple(b'\nif __name__ == "__main__":\n    sys.exit(main(%s))\n' % a for a in (b"", b"sys.argv[1:]"))
for name in sys.argv[4:]:
    path, copy = os.path.join(source, name), os.path.join(target, name)
    if not os.path.isfile(copy):
        fail(path, "it is missing")
    with open(copy, "rb") as f:
        text = f.read()
    if not text or not (name.startswith("lib/") or text.endswith(ENDS)):
        fail(path, "it was cut short" if text else "it is empty")
PY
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
  mkdir -p "$RUNTIME_DIR/.antigravity-plugin" || abort "cannot create $RUNTIME_DIR/.antigravity-plugin"
  snapshot_file "$PLUGIN_JSON" "$RUNTIME_DIR/.antigravity-plugin/plugin.json"
  # It may have been replaced since it was read above, and the receipt names the version of the copies.
  PLUGIN_VER=$(jq -r '.version // "unknown"' "$RUNTIME_DIR/.antigravity-plugin/plugin.json" 2>/dev/null || echo "unknown")
fi
# circuit-breaker.py prints commands for later, when these copies are gone. Each call of it, and nothing else, is told by
# AHOO_SWARM_SCRIPTS_DIR where the installed scripts are.
CB="$RUNTIME_SCRIPTS/circuit-breaker.py"
SLICE_CHECK="$RUNTIME_SCRIPTS/slice-check.py"
CLAUDE_EXEC="$RUNTIME_SCRIPTS/claude-exec.py"
SANDBOX_PY="$RUNTIME_SCRIPTS/lib/sandbox.py"
RECEIPT_PY="$RUNTIME_SCRIPTS/lib/receipt.py"

# What only these scripts can judge of the arguments. Nothing is written to $OUT or paid for yet.
ask "$CLAUDE_EXEC" check --limit "$LIMIT" --pass-env "${AHOO_SWARM_PASS_ENV:-}"
[ -z "$SLICE_ABS" ] || ask "$SLICE_CHECK" validate "$SLICE_ABS"

# An exit code of 0 alone proves nothing: also a file that is not empty, but was cut short, exits 0. So the last thing that
# each command of lib/sandbox.py and lib/receipt.py does is to print a marker, and without that the run ends.
helper_rc=0
helper_out=$(python3 -B -I -S "$SANDBOX_PY" check-thinking \
  --effort="$EFFORT" --cwd="$CWD" --claude-home="$claude_home" --repo-root="$REPO_ROOT") || helper_rc=$?
[ "$helper_rc" -ne 64 ] || exit 64
if [ "$helper_rc" -ne 0 ] || [ "$helper_out" != SANDBOX_THINKING_OK ]; then
  abort "lib/sandbox.py check-thinking did not complete (exit code $helper_rc); claude was not launched"
fi

mkdir -p "$OUT"
OUT=$(cd "$OUT" && pwd -P)

# What a run leaves in $OUT may quote private code, so only its owner may read it. A missing file stays missing.
lock_file() {
  [ -f "$1" ] || return 0
  ! command -v chmod >/dev/null 2>&1 || { chmod 600 "$1"; return; }
  python3 -B -I -S -c 'import os, sys; os.chmod(sys.argv[1], 0o600)' "$1"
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
    --ticket "$CB_TICKET" \
    --receipt "$OUT/receipt.json" || cb_rc=$?
  if [ "$cb_rc" -eq 76 ]; then
    OUT_STALE=0 # the receipt is that of this refusal
    lock_file "$OUT/receipt.json"
    printf 'breaker_refused %s\n' "$OUT/receipt.json"
    exit 76
  fi
  [ "$cb_rc" -ne 64 ] || exit 64
  # Whoever is let through has a ticket. Without one, nobody has asked, and nobody could count this run.
  [ "$cb_rc" -eq 0 ] && [ "$(jq -r type "$CB_TICKET" 2>/dev/null || true)" = object ] \
    || abort "circuit-breaker.py preflight did not complete (exit code $cb_rc); claude was not launched"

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
  helper_rc=0
  ORIGIN=$(AHOO_SWARM_SCRIPTS_DIR="$ORIG_SCRIPT_DIR" python3 -B -I -S "$CB" session-origin \
    --gitdir "$GITDIR" --cwd "$CWD" --session "$SID" --role "$ROLE" --ledger "${STATE_DIR:+$STATE_DIR/runs.jsonl}") || helper_rc=$?
  [ "$helper_rc" -ne 64 ] || exit 64
  [ "$helper_rc" -eq 0 ] && [ -n "$ORIGIN" ] \
    || abort "circuit-breaker.py session-origin did not complete (exit code $helper_rc); claude was not launched"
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

# What the OS sandbox and the built-in tools are denied goes into $OUT/settings.json: sandbox.py knows what, and for whom.
add_args=()
for d in ${ADD[@]+"${ADD[@]}"}; do
  d_abs=$(cd "$d" && pwd -P)
  add_args+=(--add-dir="$d_abs")
done
helper_rc=0
helper_out=$(python3 -B -I -S "$SANDBOX_PY" build-settings \
  --out="$OUT" \
  --role="$ROLE" \
  --read-only="$RO" \
  --effort="$EFFORT" \
  --pwd="$PWD" \
  --cwd="$CWD" \
  --cwd-as-given="$CWD_ORIG" \
  --scratch="$SCRATCH" \
  --scratch-as-given="$SCRATCH_RAW" \
  --runner-state="$RUNNER_STATE" \
  --runner-state-as-given="$RUNNER_STATE_RAW" \
  --home="$HOME_DIR" \
  --claude-home="$claude_home" \
  --state-dir="$STATE_DIR" \
  --gitdir="$GITDIR" \
  --wt-gitdir="$WT_GITDIR" \
  --isolated="$ISOLATED" \
  --session-id="$SID" \
  --resume="$IS_RESUME" \
  ${add_args[@]+"${add_args[@]}"}) || helper_rc=$?
if [ "$helper_rc" -ne 0 ] || [ "$helper_out" != SANDBOX_SETTINGS_OK ] \
  || [ ! -f "$OUT/settings.json" ] || [ -L "$OUT/settings.json" ]; then
  abort "lib/sandbox.py build-settings did not write $OUT/settings.json (exit code $helper_rc); claude was not launched"
fi

# How long ago the last run of a resumed session was, and its budget, which comes on top of what the session has cost.
RESUME_GAP=null
EFFECTIVE_CAP=$CAP
if [ "$IS_RESUME" = 1 ]; then
  helper_rc=0
  helper_out=$(python3 -B -I -S "$RECEIPT_PY" resume-facts --session="$SID" --cap="$CAP" \
    "${GITDIR:+$GITDIR/collab/telemetry/runs.jsonl}" "${STATE_DIR:+$STATE_DIR/runs.jsonl}") || helper_rc=$?
  read -r facts_marker RESUME_GAP EFFECTIVE_CAP <<<"$helper_out" || true
  case "$RESUME_GAP" in null) ;; ''|*[!0-9]*) facts_marker='' ;; esac
  case "$EFFECTIVE_CAP" in ''|*[!0-9.]*) facts_marker='' ;; esac
  if [ "$helper_rc" -ne 0 ] || [ "$facts_marker" != RESUME_FACTS_OK ]; then
    abort "lib/receipt.py resume-facts did not complete (exit code $helper_rc); claude was not launched"
  fi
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

[ -z "$SCHEMA_ABS" ] || args+=(--json-schema "$(cat "$SCHEMA_ABS")")
for d in ${add_args[@]+"${add_args[@]}"}; do args+=(--add-dir "${d#--add-dir=}"); done

# What the worktree holds, with the content of its untracked files. Fails when git cannot tell.
fp() {
  if [ "$IN_GIT" = 1 ]; then
    python3 -B -I -S "$SLICE_CHECK" fingerprint "$CWD"
  else
    echo "non-git"
  fi
}

# Whether $1 is what fp() says: in a repository a SHA-256. The digits are spelled out, because a range such as a-f holds
# capitals too in some locales.
is_fp() {
  if [ "$IN_GIT" != 1 ]; then
    [ "$1" = non-git ]
    return
  fi
  [ "${#1}" -eq 64 ] || return 1
  case "$1" in *[!0123456789abcdef]*) return 1 ;; esac
}

# For implement with -l SLICE_JSON, freeze a validated copy of slice.json and snapshot repo state
# inside $RUNNER_STATE (write-denied to the agent sandbox) before running claude.
BEFORE_HEAD=''
[ "$IN_GIT" = 0 ] || BEFORE_HEAD=$(git -C "$CWD" rev-parse --verify --quiet HEAD 2>/dev/null || echo "")
BEFORE_SNAP="$RUNNER_STATE/before_snap.json"
FROZEN_SLICE="$RUNNER_STATE/slice.json"
if [ "$RO:$IN_GIT" = 1:1 ]; then
  # Only to name what has changed, should this run end as tree_modified. Whether it does is for fp() to say.
  python3 -B -I -S "$SLICE_CHECK" snapshot "$CWD" - "$BEFORE_SNAP" 2>/dev/null || true
elif [ "$RO" = 0 ] && [ -n "$SLICE_ABS" ] && [ "$IN_GIT" = 1 ]; then
  cp "$SLICE_ABS" "$FROZEN_SLICE"
  ask "$SLICE_CHECK" snapshot "$CWD" "$FROZEN_SLICE" "$BEFORE_SNAP"
  [ -s "$BEFORE_SNAP" ] || abort "slice-check.py snapshot wrote nothing; claude was not launched"
fi

helper_rc=0
before=$(fp) || helper_rc=$?
[ "$helper_rc" -eq 0 ] && is_fp "$before" \
  || abort "slice-check.py fingerprint did not complete (exit code $helper_rc); claude was not launched"
# Looked at again, because it may have changed since: the receipt names a commit, and claude reads the files.
case "$ROLE:$IN_GIT" in review:1|rereview:1) need_clean_tree ;; esac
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

# Tells an architect that somebody is at work in this worktree. The lock is on its git directory, so it leaves no file and
# ends with the last process that holds it: this one or claude-exec.py, which does not hand it to claude.
if [ "$ROLE" = implement ] && [ -n "$WT_GITDIR" ] && [ -r "$WT_GITDIR" ]; then
  exec 9<"$WT_GITDIR"
  python3 -B -I -S -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)' 2>/dev/null || true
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

needs_output=0
[ -z "$SCHEMA_ABS" ] || needs_output=1
helper_rc=0
helper_out=$(python3 -B -I -S "$RECEIPT_PY" classify \
  --raw="$OUT/raw.json" --model="$MODEL" --cli-rc="$rc" --needs-output="$needs_output") || helper_rc=$?
status=${helper_out#CLASSIFY_OK }
if [ "$helper_rc" -ne 0 ] || [ -z "$status" ] || [ "$helper_out" != "CLASSIFY_OK $status" ]; then
  abort "lib/receipt.py classify did not complete (exit code $helper_rc); nothing was recorded, and what claude printed is in $OUT/raw.json"
fi

if [ "$RO" = 1 ]; then
  after_ok=1
  after=$(fp) || after_ok=0
  # A tree that nobody can look at any more is not the one that was there before.
  if [ "$after_ok" = 0 ] || ! is_fp "$after" || [ "$before" != "$after" ]; then
    status=tree_modified
  fi
fi
case "$ROLE:$IN_GIT" in
  review:1|rereview:1)
    [ -z "$(git -C "$CWD" status --porcelain -uall --ignore-submodules=none 2>/dev/null || echo dirty)" ] || status=tree_modified
    ;;
esac
MODIFIED_PATHS='' # a JSON array, or nothing when nobody can tell
if [ "$status:$IN_GIT" = tree_modified:1 ]; then
  MODIFIED_PATHS=$(python3 -B -I -S "$SLICE_CHECK" changed "$CWD" "$BEFORE_SNAP" "$BEFORE_HEAD" 2>/dev/null) || MODIFIED_PATHS=''
  [ -z "$MODIFIED_PATHS" ] || printf 'TREE_MODIFIED_PATHS: %s\n' "$MODIFIED_PATHS" >&2
fi

# Check implement edits against frozen slice.json via shared slice-check.py unconditionally
# (even when Claude exited via timeout, api_error, or budget cap, so dirty out-of-scope edits are never silently missed).
# Exit 2 = scope_violation; any other non-zero = scope_check_error (never misclassified as scope_violation).
SCOPE_VIOLATED=null
SCOPE_CHECK=''
if [ "$RO" = 0 ] && [ -n "$SLICE_ABS" ] && [ "$IN_GIT" = 1 ]; then
  sc_rc=0
  python3 -B -I -S "$SLICE_CHECK" check-run "$CWD" "$BEFORE_SNAP" "$BEFORE_HEAD" "$FROZEN_SLICE" || sc_rc=$?
  if [ "$sc_rc" -eq 0 ]; then
    SCOPE_VIOLATED=false
    SCOPE_CHECK=ok
  elif [ "$sc_rc" -eq 2 ]; then
    SCOPE_VIOLATED=true
    SCOPE_CHECK=violation
    if [ "$status" = "ok" ]; then
      status=scope_violation
    fi
  else
    SCOPE_CHECK=error
    if [ "$status" = "ok" ]; then
      status=scope_check_error
    fi
  fi
fi

# Only now, and in the scratch directory: this starts once more whatever stands in PATH as claude. What that does is not
# held against the run, and it finds neither the worktree nor the temporary files of anybody else.
CLI_VERSION=$(TMPDIR="$SCRATCH" python3 -B -I -S "$CLAUDE_EXEC" version --cwd "$SCRATCH" 2>/dev/null || echo "unknown")
[ -n "$CLI_VERSION" ] || CLI_VERSION="unknown"

# What HEAD was, and which change that is: computed in one place, so that ship-gate.sh finds the same patch id. A run
# that was paid for keeps its receipt also when nobody can tell, but that is bound to nothing then.
BIND=null
if [ "$IN_GIT" = 1 ]; then
  BIND=$(AHOO_SWARM_SCRIPTS_DIR="$ORIG_SCRIPT_DIR" python3 -B -I -S "$CB" binding \
    --cwd "$CWD" --base "$BASE_REF" --branch "$BRANCH_NAME") || BIND=''
  [ "$(printf '%s' "$BIND" | jq -r type 2>/dev/null || true)" = object ] \
    || BIND='{"head_sha":null,"tree":"no-head","base_sha":null,"patch_id":"unbound"}'
fi
TREE=$(printf '%s' "$BIND" | jq -r '.tree // "non-git"')
INDEPENDENCE=fresh
[ "$IS_RESUME" = 0 ] || INDEPENDENCE=resumed

TS=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
synthetic=0
[ "${AHOO_SWARM_NO_TELEMETRY:-0}" != 1 ] || synthetic=1
# Outside of a repository there is no breaker, and the receipt says so; inside, `record` adds what that has to say.
rm -f -- "$OUT/receipt.json"
helper_rc=0
helper_out=$(python3 -B -I -S "$RECEIPT_PY" assemble \
  --raw="$OUT/raw.json" \
  --receipt="$OUT/receipt.json" \
  --ts="$TS" \
  --plugin-version="$PLUGIN_VER" \
  --repo="$REPO_NAME" \
  --branch="$BRANCH_NAME" \
  --slice-id="$SLICE_ID" \
  --tier="$TIER" \
  --role="$ROLE" \
  --status="$status" \
  --scope-violated="$SCOPE_VIOLATED" \
  --scope-check="$SCOPE_CHECK" \
  --tree-modified-paths="${MODIFIED_PATHS:-null}" \
  --session-id="$SID" \
  --session-origin="$ORIGIN" \
  --independence="$INDEPENDENCE" \
  --model="$MODEL" \
  --effort="$EFFORT" \
  --bind="$BIND" \
  --schema-sha256="$SCHEMA_SHA" \
  --cli-rc="$rc" \
  --cli-version="$CLI_VERSION" \
  --resume-gap="$RESUME_GAP" \
  --in-git="$IN_GIT" \
  --synthetic="$synthetic") || helper_rc=$?
if [ "$helper_rc" -ne 0 ] || [ "$helper_out" != RECEIPT_ASSEMBLE_OK ] \
  || [ ! -f "$OUT/receipt.json" ] || [ -L "$OUT/receipt.json" ]; then
  abort "lib/receipt.py assemble did not write $OUT/receipt.json (exit code $helper_rc); nothing was recorded, and what claude printed is in $OUT/raw.json"
fi
OUT_STALE=0 # the receipt is that of this run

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
  # What `record` has to say goes into the receipt. When that has nothing of it, nothing was recorded.
  if [ "$cb_rc" -eq 0 ] && [ "$(jq -r '.circuit_breaker.phase' "$OUT/receipt.json" 2>/dev/null || true)" != record ]; then
    cb_rc=1
  fi
  # `record` replaces the receipt by a new file, which it makes private itself. This is in case it does not.
  lock_file "$OUT/receipt.json"
  if [ "$cb_rc" -ne 0 ] && [ "$cb_rc" -ne 76 ]; then
    echo "CIRCUIT_BREAKER_RECORD_FAILED rc=$cb_rc receipt=$OUT/receipt.json" >&2
  fi
fi

# Auto-mirror compact receipt line to global & repo-local telemetry ledgers (unless disabled for synthetic runs).
if [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != "1" ]; then
  line=$(jq -c 'del(.tree_modified_paths)' "$OUT/receipt.json") # the ledgers name no file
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
