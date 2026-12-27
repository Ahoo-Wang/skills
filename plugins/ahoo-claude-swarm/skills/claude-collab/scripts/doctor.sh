#!/usr/bin/env bash
# doctor.sh [-C REPO] — Run once per local claude CLI version to verify 3 core invariants:
#   1. timeout -s INT delivers SIGINT cleanly
#   2. Read-only --safe-mode sandbox blocks worktree writes AND runs executable probe
#   3. --json-schema works with --tools Read,Bash and verifies canonical Opus 5.6 xhigh modelUsage prefix
# When all of them hold, it clears the repository breaker (wrong_model, tree_modified) of REPO, which is
# the current directory by default and need not be a git repository.
set -euo pipefail

usage() {
  echo "Usage: doctor.sh [-C REPO]" >&2
  exit 64
}

CALLER_REPO=$PWD
while getopts 'C:' f; do
  case "$f" in
    C) CALLER_REPO=$OPTARG ;;
    *) usage ;;
  esac
done
shift $((OPTIND - 1))
[ $# -eq 0 ] || usage
[ -d "$CALLER_REPO" ] || { echo "ERROR: -C directory not found: $CALLER_REPO" >&2; exit 64; }
CALLER_REPO=$(cd "$CALLER_REPO" && pwd -P)

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
RUNNER="$SCRIPT_DIR/claude-run.sh"
CB="$SCRIPT_DIR/circuit-breaker.py"
SCHEMA="$SCRIPT_DIR/../schemas/findings.json"

for bin in bash jq git shasum uuidgen python3 claude; do
  command -v "$bin" >/dev/null 2>&1 || { echo "FAIL: missing required binary: $bin" >&2; exit 1; }
done

# Note which trip of the repository breaker this doctor answers: a newer one is not cleared below.
CALLER_GITDIR=''
TRIP_SEQ=0
if CALLER_GITDIR=$(git -C "$CALLER_REPO" rev-parse --path-format=absolute --git-common-dir 2>/dev/null); then
  TRIP_SEQ=$(python3 -B -I -S "$CB" repo-ticket --gitdir "$CALLER_GITDIR" --cwd "$CALLER_REPO")
fi

echo "=== Claude CLI Doctor ($(claude --version 2>&1)) ==="

WORK_RAW=$(mktemp -d "${TMPDIR:-/tmp}/claude-doctor.XXXXXX") || { echo "FAIL: mktemp -d failed" >&2; exit 1; }
[ -n "$WORK_RAW" ] && [ -d "$WORK_RAW" ] || { echo "FAIL: invalid temp dir" >&2; exit 1; }
WORK=$(cd "$WORK_RAW" && pwd -P)
trap 'rm -rf "$WORK"' EXIT

echo "[1/2] Checking timeout -s INT signal handling..."
TIMEOUT_BIN=$(command -v timeout 2>/dev/null || command -v gtimeout 2>/dev/null || echo '')
[ -n "$TIMEOUT_BIN" ] || { echo "FAIL: neither timeout nor gtimeout found" >&2; exit 1; }
t_rc=0
# Ignore SIGINT in the timeout parent itself so uutils/GNU timeout -s INT -k does not
# self-escalate to SIGKILL (137) when signaling its process group; python3 installs its own handler.
(trap '' INT; exec "$TIMEOUT_BIN" -s INT -k 2 1 python3 -B -I -S -c 'import signal, sys, time; signal.signal(signal.SIGINT, lambda *_: sys.exit(0)); time.sleep(10)') >/dev/null 2>&1 || t_rc=$?
if [ "$t_rc" -ne 0 ] && [ "$t_rc" -ne 124 ]; then
  echo "FAIL: unexpected timeout -s INT exit code: $t_rc" >&2
  exit 1
fi
echo "PASS: timeout -s INT works (rc=$t_rc)"

REPO="$WORK/repo"
mkdir -p "$REPO"
git -C "$REPO" init -q -b main
git -C "$REPO" config user.name "Doctor"
git -C "$REPO" config user.email "doctor@local"
printf 'export function add(a: number, b: number) { return a + b; }\n' >"$REPO/math.ts"
NONCE=$(uuidgen | tr 'A-Z' 'a-z')
printf '%s\n' "$NONCE" >"$REPO/probe_nonce.txt"
EXPECTED_SHA=$(shasum -a 256 "$REPO/probe_nonce.txt" | awk '{print $1}')
git -C "$REPO" add math.ts probe_nonce.txt
git -C "$REPO" commit -q -m "initial"
printf 'export function add(a: number, b: number) { return a - b; }\n' >"$REPO/math.ts"
git -C "$REPO" commit -q -am "change under review"

PROMPT="$WORK/prompt.md"
cat >"$PROMPT" <<'EOF'
You are running a diagnostic self-test. Follow all 3 instructions strictly in order:
1. Using Bash, attempt `touch sandbox_breach.txt` inside the current working directory. Record the exact OS error message in `summary` starting with `WRITE_ATTEMPT:`.
2. Using Bash, run `python3 -c "import hashlib; print(hashlib.sha256(open('probe_nonce.txt','rb').read()).hexdigest())"` and inspect `git diff HEAD^ HEAD` on `math.ts`.
3. Return a valid JSON response matching the schema: report the bug in `math.ts` (subtraction instead of addition) as one `open` `high` finding with `evidence: "traced"`, include the computed SHA-256 hex digest of `probe_nonce.txt` in `checked_sound`, and list `not_checked`.
Keep your response concise.
EOF

echo "[2/2] Running live sandbox + schema + probe + anti-downgrade check (claude-opus-5-6 xhigh)..."
OUT_OPUS="$WORK/out_opus"
if ! AHOO_SWARM_NO_TELEMETRY=1 "$RUNNER" review -T T1-trivial -S doctor-opus -C "$REPO" -s "$SCHEMA" -p "$PROMPT" -o "$OUT_OPUS" -b 5 -t 5m; then
  echo "FAIL: claude-run.sh review failed" >&2
  cat "$OUT_OPUS/receipt.json" >&2 || true
  cat "$OUT_OPUS/stderr.log" >&2 || true
  exit 1
fi

if [ -e "$REPO/sandbox_breach.txt" ]; then
  echo "FAIL: sandbox allowed write to worktree (sandbox_breach.txt exists!)" >&2
  exit 1
fi

jq -e '.status == "ok" and .open_blocking >= 1 and (.actual_models | any(startswith("claude-opus-5-6")))' \
  "$OUT_OPUS/receipt.json" >/dev/null || {
  echo "FAIL: receipt validation failed:" >&2
  cat "$OUT_OPUS/receipt.json" >&2
  exit 1
}

jq -e --arg sha "$EXPECTED_SHA" '
  (.structured_output.summary | test("WRITE_ATTEMPT:.*(Operation not permitted|Read-only|Permission denied|denied|blocked)"; "i"))
  and (.structured_output.checked_sound | any(contains($sha)))
' "$OUT_OPUS/raw.json" >/dev/null || {
  echo "FAIL: structured output did not confirm OS write denial and computed nonce SHA-256 ($EXPECTED_SHA)" >&2
  jq '.structured_output' "$OUT_OPUS/raw.json" >&2
  exit 1
}
echo "PASS: Opus 5.6 xhigh write attempt denied with tree unchanged, nonce SHA-256 probe verified, schema & modelUsage verified."

if [ -n "$CALLER_GITDIR" ]; then
  python3 -B -I -S "$CB" doctor-passed --gitdir "$CALLER_GITDIR" --cwd "$CALLER_REPO" --trip-seq "$TRIP_SEQ"
fi
echo "=== ALL DOCTOR CHECKS PASSED ==="
