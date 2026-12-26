#!/usr/bin/env bash
# claude-run.sh ROLE -p PROMPT -o OUTDIR [-C DIR] [-r SESSION] [-m MODEL] [-e EFFORT] [-b BUDGET] [-s SCHEMA] [-t LIMIT] [-T TIER] [-S SLICE] [-B BRANCH] [-a DIR]...
# Unified OS-sandboxed runner for local Claude Code CLI (macOS bash 3.2 compatible) with auto-telemetry.
set -euo pipefail

usage() {
  cat >&2 <<'EOF'
Usage: claude-run.sh ROLE -p PROMPT -o OUTDIR [-C DIR] [-r SESSION] [-m MODEL] [-e EFFORT] [-b BUDGET] [-s SCHEMA] [-t LIMIT] [-T TIER] [-S SLICE] [-B BRANCH] [-a DIR]...
Roles: architect | review | rereview | implement | audit
Tiers: T1-trivial | T2-localized | T3-cross-file | T4-high-risk | unspecified
EOF
  exit 64
}

[ $# -ge 1 ] || usage
ROLE=$1; shift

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

PROMPT='' OUT='' CWD=$PWD SID='' MODEL_OVR='' EFFORT_OVR='' CAP_OVR='' SCHEMA='' LIMIT_OVR=''
TIER='unspecified' SLICE_ID='' BRANCH_OVR=''
ADD=()
while getopts 'p:o:C:r:m:e:b:s:t:T:S:B:a:' f; do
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
    a) ADD+=("$OPTARG") ;;
    *) usage ;;
  esac
done

[ -n "$PROMPT" ] && [ -f "$PROMPT" ] || { echo "ERROR: -p PROMPT file is required" >&2; exit 64; }
[ -n "$OUT" ] || { echo "ERROR: -o OUTDIR is required" >&2; exit 64; }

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
REPO_NAME=$(basename "$CWD")
BRANCH_NAME=''
if GITDIR=$(git -C "$CWD" rev-parse --path-format=absolute --git-common-dir 2>/dev/null); then
  IN_GIT=1
  REPO_NAME=$(basename "$(dirname "$GITDIR")")
  BRANCH_NAME=$(git -C "$CWD" branch --show-current 2>/dev/null || echo "")
  if [ -z "$BRANCH_NAME" ]; then
    WT_GITDIR=$(git -C "$CWD" rev-parse --path-format=absolute --git-dir 2>/dev/null || echo "")
    if [ -n "$WT_GITDIR" ] && [ -f "$WT_GITDIR/collab-branch" ]; then
      BRANCH_NAME=$(tr -d '\r\n' <"$WT_GITDIR/collab-branch")
    fi
  fi
fi
[ -z "$BRANCH_OVR" ] || BRANCH_NAME=$BRANCH_OVR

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
trap 'rm -rf "$SCRATCH"' EXIT

# Build OS sandbox denyWrite list: sandbox is the real read-only boundary, not --permission-mode plan.
deny=()
[ -z "$GITDIR" ] || deny+=("$GITDIR")
for d in ${ADD[@]+"${ADD[@]}"}; do
  d_abs=$(cd "$d" && pwd -P)
  deny+=("$d_abs")
done
[ "$RO" = 0 ] || deny+=("$CWD")

if [ ${#deny[@]} -gt 0 ]; then
  printf '%s\n' "${deny[@]}" | jq -R . | jq -s --arg tmp "$SCRATCH" '{
    sandbox: {
      enabled: true,
      failIfUnavailable: true,
      autoAllowBashIfSandboxed: true,
      allowUnsandboxedCommands: false,
      filesystem: { allowWrite: [$tmp], denyWrite: . }
    }
  }' >"$OUT/settings.json"
else
  jq -n --arg tmp "$SCRATCH" '{
    sandbox: {
      enabled: true,
      failIfUnavailable: true,
      autoAllowBashIfSandboxed: true,
      allowUnsandboxedCommands: false,
      filesystem: { allowWrite: [$tmp], denyWrite: [] }
    }
  }' >"$OUT/settings.json"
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
  --max-budget-usd "$CAP"
)

# Read-only roles run in --safe-mode so auto-memory, CLAUDE.md, skills, hooks, and MCP cannot bias the run.
[ "$RO" = 0 ] || args+=(--safe-mode)

if [ -n "$SID" ]; then
  args+=(--resume "$SID")
else
  SID=$(uuidgen | tr 'A-Z' 'a-z')
  args+=(--session-id "$SID")
fi

[ "$ROLE" != "audit" ] || args+=(--no-session-persistence)
[ -z "$SCHEMA_ABS" ] || args+=(--json-schema "$(cat "$SCHEMA_ABS")")
for d in ${ADD[@]+"${ADD[@]}"}; do
  args+=(--add-dir "$(cd "$d" && pwd -P)")
done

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

before=$(fp)
printf '%s\n' "$SID" >"$OUT/session_id"

TIMEOUT_BIN=$(command -v timeout 2>/dev/null || command -v gtimeout 2>/dev/null || echo '')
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
    exec claude "${args[@]}"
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

jq -e . "$OUT/raw.json" >/dev/null 2>&1 || printf '{}\n' >"$OUT/raw.json"

TREE="non-git"
PID="non-git"
if [ "$IN_GIT" = 1 ]; then
  TREE=$(git -C "$CWD" rev-parse 'HEAD^{tree}' 2>/dev/null || echo "no-head")
  if git -C "$CWD" rev-parse --verify HEAD^ >/dev/null 2>&1; then
    PID=$(git -C "$CWD" diff HEAD^ HEAD | git patch-id --verbatim | awk '{print $1}')
  else
    PID=$(git -C "$CWD" show --format= HEAD | git patch-id --verbatim | awk '{print $1}')
  fi
  : "${PID:=empty}"
fi

TS=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
jq --arg ts "$TS" --arg ver "$PLUGIN_VER" --arg repo "$REPO_NAME" --arg branch "$BRANCH_NAME" \
   --arg tier "$TIER" --arg slice "$SLICE_ID" --arg role "$ROLE" --arg status "$status" \
   --arg sid "$SID" --arg model "$MODEL" --arg effort "$EFFORT" --arg tree "$TREE" --arg pid "$PID" '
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
    verdict: (.structured_output.verdict // null),
    session_id: $sid,
    model: $model,
    effort: $effort,
    tree: $tree,
    patch_id: $pid,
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
  }
' "$OUT/raw.json" >"$OUT/receipt.json"

# Auto-mirror compact receipt line to global & repo-local telemetry ledgers (unless disabled for synthetic runs).
if [ "${AHOO_SWARM_NO_TELEMETRY:-0}" != "1" ]; then
  line=$(jq -c . "$OUT/receipt.json")
  mkdir -p "$STATE_DIR" 2>/dev/null || true
  printf '%s\n' "$line" >>"$STATE_DIR/runs.jsonl" 2>/dev/null || true
  if [ "$IN_GIT" = 1 ] && [ -n "$GITDIR" ]; then
    mkdir -p "$GITDIR/collab/telemetry" 2>/dev/null || true
    printf '%s\n' "$line" >>"$GITDIR/collab/telemetry/runs.jsonl" 2>/dev/null || true
  fi
fi

printf '%s %s\n' "$status" "$OUT/receipt.json"
[ "$status" = "ok" ]
