#!/usr/bin/env bash
# claude-run.sh ROLE -p PROMPT -o OUTDIR [-C DIR] [-r SESSION] [-m MODEL] [-e EFFORT] [-b BUDGET] [-s SCHEMA] [-t LIMIT] [-T TIER] [-S SLICE_ID] [-B BRANCH] [-M BASE_REF] [-l SLICE_JSON] [-a DIR]...
# Unified OS-sandboxed runner for local Claude Code CLI (macOS bash 3.2 compatible) with auto-telemetry.
#
# stdout is one line, `<status> <receipt.json>`, or nothing when claude was not launched because of 1 or 64.
# Exit codes:
#   0  - status ok, and no circuit breaker is in the way
#   1  - any other status, or an internal error
#   64 - invalid usage, or a scope that circuit-breaker.py cannot tell (pass -B)
#   76 - circuit breaker: `breaker_refused` when claude was not launched, else the status of the finished run
#
# claude may read neither the state of this runner nor the credential stores: those under $HOME, those that a
# variable like KUBECONFIG has moved elsewhere, and what the symbolic links in them lead to. AHOO_SWARM_DENY_READ
# adds paths to these, separated by colons: absolute, starting with ~/, or relative to -C DIR.
set -euo pipefail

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
CAP=25
LIMIT=45m
RO=1

case "$ROLE" in
  architect) CAP=40 ;;
  review|audit) ;;
  rereview)
    [ -n "$SID" ] || { echo "ERROR: rereview requires -r SESSION" >&2; exit 64; }
    ;;
  implement)
    TOOLS=Read,Edit,Write,Bash
    MODE=acceptEdits
    CAP=25
    RO=0
    ;;
  *) usage ;;
esac

[ -z "$MODEL_OVR" ] || MODEL=$MODEL_OVR
EFFORT=${EFFORT_OVR:-xhigh}
[ -z "$CAP_OVR" ] || CAP=$CAP_OVR
[ -z "$LIMIT_OVR" ] || LIMIT=$LIMIT_OVR

# Enforce locked model & effort allowlist: strictly claude-opus-5-6 at xhigh (or explicit max on single invariant).
case "$MODEL" in
  claude-opus-5-6|claude-opus-5-6-*)
    if [ "$EFFORT" != "xhigh" ] && [ "$EFFORT" != "max" ]; then
      echo "ERROR: $MODEL requires --effort xhigh (or explicit max on single invariant; got '$EFFORT')" >&2
      exit 64
    fi
    ;;
  *)
    echo "ERROR: model '$MODEL' is not allowed by the locked 2-model stack; use claude-opus-5-6 with --effort xhigh" >&2
    exit 64
    ;;
esac

mkdir -p "$OUT"
OUT=$(cd "$OUT" && pwd -P)
CWD=$(cd "$CWD" && pwd -P)
PROMPT_ABS=$(cd "$(dirname "$PROMPT")" && pwd -P)/$(basename "$PROMPT")
SCHEMA_ABS=''
if [ -n "$SCHEMA" ]; then
  [ -f "$SCHEMA" ] || { echo "ERROR: schema file not found: $SCHEMA" >&2; exit 64; }
  SCHEMA_ABS=$(cd "$(dirname "$SCHEMA")" && pwd -P)/$(basename "$SCHEMA")
fi

IN_GIT=0
GITDIR=''
WT_GITDIR=''
REPO_NAME=$(basename "$CWD")
BRANCH_NAME=''
BASE_REF=''
if GITDIR=$(git -C "$CWD" rev-parse --path-format=absolute --git-common-dir 2>/dev/null); then
  IN_GIT=1
  REPO_NAME=$(basename "$(dirname "$GITDIR")")
  WT_GITDIR=$(git -C "$CWD" rev-parse --path-format=absolute --git-dir 2>/dev/null || echo "")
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
trap 'rm -rf "$SCRATCH" "$RUNNER_STATE"' EXIT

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
  command -v python3 >/dev/null 2>&1 || {
    echo "ERROR: python3 is required for circuit-breaker inside a git repository" >&2
    exit 1
  }
  cb_rc=0
  python3 -B -I -S "$CB" preflight \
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

# Build OS sandbox denyWrite list: sandbox is the real read-only boundary, not --permission-mode plan.
deny=("$RUNNER_STATE")
[ -z "$GITDIR" ] || deny+=("$GITDIR")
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

# Adds the absolute path $1 to the denyRead list, and where it leads to, because the OS sandbox sees only that.
# Whatever leads to / is skipped (it would deny the whole filesystem), and /dev/* is skipped too.
deny_read=()
add_deny_read() {
  local logical physical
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

HOME_DIR=${HOME:-}
case "$HOME_DIR" in
  ''|/*) ;;
  *) HOME_DIR=$CWD/$HOME_DIR ;;
esac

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

# A symbolic link in a denied directory may lead out of it, to a file that no rule covers yet. This looks at the
# entries of each directory (sorted by name for deterministic coverage), the upper levels first, and follows no link
# to look further. The breadth-first search has two queues (collections.deque): subdirectories that usually hold bulk,
# such as caches and logs, wait with everything below them until all others were read. They are not left out, because
# credentials lie there as well (~/.aws/sso/cache). Both queues share one budget of 1000 entries, and a warning says
# when it ran out with something still unread. Virtual environments of Python (gcloud keeps one next to its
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
DEFERRED_DIRS = frozenset({"cache", "http-cache", "logs", "__pycache__", "node_modules"})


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
                all_entries = sorted(found, key=lambda entry: entry.name)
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

# denyRead holds for Bash and its child processes, permissions.deny for the built-in tools of claude.
# There, /path is relative to the project and //path is absolute.
private_file "$OUT/settings.json"
printf '%s\n' "${deny[@]}" | jq -R . | jq -s --arg tmp "$SCRATCH" '
  (reduce $ARGS.positional[] as $p ([]; if any(.[]; . == $p) then . else . + [$p] end)) as $deny_read |
  {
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
  --max-budget-usd "$CAP"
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

# Compute resume_gap_sec when resuming a session (for distinguishing >1h TTL expiry from cache invalidation).
RESUME_GAP=null
if [ "$IS_RESUME" = 1 ] && command -v python3 >/dev/null 2>&1; then
  RESUME_GAP=$(python3 -B -I -S - "$SID" "${GITDIR:+$GITDIR/collab/telemetry/runs.jsonl}" "${STATE_DIR:+$STATE_DIR/runs.jsonl}" <<'PY'
import datetime, json, os, sys

sid = sys.argv[1]
latest = None
for path in sys.argv[2:]:
    if not path or not os.path.isfile(path):
        continue
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if row.get("session_id") == sid and isinstance(row.get("ts"), str):
                    ts_str = row["ts"].replace("Z", "+00:00")
                    try:
                        dt = datetime.datetime.fromisoformat(ts_str)
                        if latest is None or dt > latest:
                            latest = dt
                    except Exception:
                        pass
    except Exception:
        pass

if latest is None:
    print("null")
else:
    now = datetime.datetime.now(datetime.timezone.utc)
    gap = int((now - latest).total_seconds())
    print(max(0, gap))
PY
  )
  case "$RESUME_GAP" in
    null|[0-9]*) ;;
    *) RESUME_GAP=null ;;
  esac
fi

fp() {
  if [ "$IN_GIT" = 1 ]; then
    {
      git -C "$CWD" rev-parse HEAD 2>/dev/null || echo "NO_HEAD"
      git -C "$CWD" status --porcelain=v2 -uall
      git -C "$CWD" diff HEAD 2>/dev/null || true
    } | shasum -a 256 | awk '{print $1}'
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

before=$(fp)
private_file "$OUT/session_id"
printf '%s\n' "$SID" >"$OUT/session_id"

# Enforce timeout cleanly: prefer timeout/gtimeout, fall back to python3 process-group watchdog; never drop silently.
TIMEOUT_BIN=$(command -v timeout 2>/dev/null || command -v gtimeout 2>/dev/null || echo '')
if [ -z "$TIMEOUT_BIN" ] && ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: timeout, gtimeout, or python3 is required to enforce -t $LIMIT" >&2
  exit 1
fi

private_file "$OUT/raw.json"
private_file "$OUT/stderr.log"

rc=0
(
  cd "$CWD"
  export CLAUDE_CODE_DISABLE_AUTO_MEMORY=1
  export CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK=1
  export CLAUDE_CODE_DISABLE_MODEL_ACCESS_FALLBACK=1
  export CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1
  export GIT_OPTIONAL_LOCKS=0
  export TMPDIR="$SCRATCH"
  if [ -n "$TIMEOUT_BIN" ]; then
    exec "$TIMEOUT_BIN" -s INT -k 60 "$LIMIT" claude "${args[@]}"
  else
    exec python3 -B -I -S -c '
import os, re, signal, subprocess, sys

m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", sys.argv[1])
if not m:
    sys.stderr.write(f"ERROR: invalid timeout duration {sys.argv[1]!r}\n")
    sys.exit(64)
mult = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
limit_sec = float(m.group(1)) * mult
cmd = sys.argv[2:]

proc = None
terminated_sig = None

def kill_group(sig, grace=5):
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()

def handle_signal(signum, _frame):
    global terminated_sig
    terminated_sig = signum
    kill_group(signum, grace=5)
    sys.exit(128 + signum)

for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(s, handle_signal)

proc = subprocess.Popen(cmd, start_new_session=True)
try:
    sys.exit(proc.wait(timeout=limit_sec))
except subprocess.TimeoutExpired:
    kill_group(signal.SIGINT, grace=60)
    sys.exit(124)
finally:
    if proc is not None and proc.poll() is None:
        kill_group(signal.SIGTERM, grace=5)
' "$LIMIT" claude "${args[@]}"
  fi
) <"$PROMPT_ABS" >"$OUT/raw.json" 2>"$OUT/stderr.log" || rc=$?

status=$(jq -r --arg m "$MODEL" --arg schema "$SCHEMA_ABS" '
  [(.modelUsage // {}) | keys[] | select(test("opus|sonnet|fable"))] as $k |
  if .stop_reason == "refusal" then "refused"
  elif .subtype != "success" then (.subtype // "no_result")
  elif .is_error == true then "api_error"
  elif ($k | length) == 0 or any($k[]; startswith($m) | not) then "wrong_model"
  elif $schema != "" and .structured_output == null then "no_structured_output"
  else "ok" end
' "$OUT/raw.json" 2>/dev/null) || status=''
: "${status:=no_result}"

case "$rc" in
  124|137) status=timeout ;;
esac

after=$(fp)
if [ "$RO" = 1 ] && [ "$before" != "$after" ]; then
  status=tree_modified
fi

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

jq -e . "$OUT/raw.json" >/dev/null 2>&1 || printf '{}\n' >"$OUT/raw.json"

TREE="non-git"
PID="non-git"
if [ "$IN_GIT" = 1 ]; then
  TREE=$(git -C "$CWD" rev-parse --verify --quiet 'HEAD^{tree}' 2>/dev/null || echo "no-head")
  MB=''
  if [ -n "$BASE_REF" ]; then
    MB=$(git -C "$CWD" merge-base "$BASE_REF" HEAD 2>/dev/null || echo "")
  fi
  if [ -n "$MB" ]; then
    PID=$(git -C "$CWD" diff "$MB" HEAD | git patch-id --verbatim | awk '{print $1}')
  elif git -C "$CWD" rev-parse --verify --quiet HEAD^ >/dev/null 2>&1; then
    PID=$(git -C "$CWD" diff HEAD^ HEAD | git patch-id --verbatim | awk '{print $1}')
  elif git -C "$CWD" rev-parse --verify --quiet HEAD >/dev/null 2>&1; then
    PID=$(git -C "$CWD" show --format= HEAD | git patch-id --verbatim | awk '{print $1}')
  else
    PID="empty"
  fi
  : "${PID:=empty}"
fi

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
    routing: null
  }')
fi

TS=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
private_file "$OUT/receipt.json"
jq --arg ts "$TS" --arg ver "$PLUGIN_VER" --arg repo "$REPO_NAME" --arg branch "$BRANCH_NAME" \
   --arg tier "$TIER" --arg slice "$SLICE_ID" --arg role "$ROLE" --arg status "$status" \
   --arg sid "$SID" --arg model "$MODEL" --arg effort "$EFFORT" --arg tree "$TREE" --arg pid "$PID" \
   --argjson resume_gap "$RESUME_GAP" --argjson scope_violated "$SCOPE_VIOLATED" --argjson scope_check "$SCOPE_CHECK" \
   --argjson circuit "$CIRCUIT" '
  ((.usage.input_tokens // 0) + (.usage.cache_read_input_tokens // 0) + (.usage.cache_creation_input_tokens // 0)) as $tot_in |
  {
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
    tree: $tree,
    patch_id: $pid,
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
    )
  } + (if $circuit == null then {} else { circuit_breaker: $circuit } end)
' "$OUT/raw.json" >"$OUT/receipt.json"

# Feed the outcome back to the circuit breaker, which patches the receipt before that is mirrored.
# A dirty tree is reviewed in the state it was in, so its fingerprint is part of what a review round is about.
cb_rc=0
if [ "$IN_GIT" = 1 ]; then
  SUBJECT=$TREE
  if [ -n "$(git -C "$CWD" status --porcelain -uall 2>/dev/null || true)" ]; then
    SUBJECT="$TREE+$before"
  fi
  python3 -B -I -S "$CB" record \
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
[ "$status" = "ok" ]
