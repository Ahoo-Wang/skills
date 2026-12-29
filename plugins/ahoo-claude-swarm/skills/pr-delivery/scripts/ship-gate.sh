#!/usr/bin/env bash
# ship-gate.sh [--slice SLICE_JSON] [--local-only] [--update PR] BASE RECEIPT [PR_BODY_FILE] [PR_TITLE]
# Exit 0 = safe to push; Exit 1 = REJECT; Exit 75 = HOLD. The first check that fails decides, in this order:
#   1. REJECT  preconditions: branch, receipt, clean tree, slice file, base ref, and nothing that disguises a commit or
#              the base: refs/replace/*, info/grafts, a local branch or tag called origin/BASE; nor a core.hooksPath that
#              leads git past the push gate that is installed here.
#      HOLD    push_hook_missing: git runs no push gate before a push, neither the pre-push hook of `circuit-breaker.py
#              install-hooks` nor a shared one of core.hooksPath, or the .husky/pre-push behind the wrapper of Husky v9,
#              with a command `circuit-breaker.py pre-push` whose failure ends the hook, as with `|| exit $?` behind it, so
#              not one in `echo`, in front of `|| true`, or in front of other commands that run all the same; nor one that is
#              never reached, or whose standard input another command has used up (not asked for under --local-only).
#              Nothing is installed by itself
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
# git shows every commit as it is stored, and not what refs/replace/* puts in its place.
export GIT_NO_REPLACE_OBJECTS=1
# Nor may the caller point git to another repository, index or history than that of the working directory.
unset GIT_GRAFT_FILE GIT_REPLACE_REF_BASE GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE \
  GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR \
  GIT_DIFF_OPTS GIT_EXTERNAL_DIFF GIT_PREFIX GIT_SHALLOW_FILE
# Nor to another configuration, program or repository on the forge. gh keeps its login where XDG_CONFIG_HOME says.
if [ -z "${GH_CONFIG_DIR-}" ] && [ -n "${XDG_CONFIG_HOME-}" ]; then
  export GH_CONFIG_DIR="$XDG_CONFIG_HOME/gh"
fi
unset GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS GIT_CONFIG GIT_SSH_COMMAND GIT_SSH GIT_PROXY_COMMAND GIT_EXEC_PATH \
  XDG_CONFIG_HOME GH_REPO
for _v in ${!GIT_CONFIG_KEY_@} ${!GIT_CONFIG_VALUE_@}; do unset "$_v"; done
[ "${GIT_CONFIG_GLOBAL-}" = "/dev/null" ] || unset GIT_CONFIG_GLOBAL
[ "${GIT_CONFIG_SYSTEM-}" = "/dev/null" ] || unset GIT_CONFIG_SYSTEM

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

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
# shellcheck source=forge.sh
. "$SCRIPT_DIR/forge.sh"

PLUGIN_ROOT=$(cd "$SCRIPT_DIR/../../.." && pwd -P)
SLICE_CHECK="$PLUGIN_ROOT/skills/claude-collab/scripts/slice-check.py"
CLAIM_CHECK="$PLUGIN_ROOT/skills/swarm-coordination/scripts/claim-check.py"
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
# Empty means: no copy of the events outside of this repository.
STATE_DIR="${AHOO_SWARM_STATE_DIR-${HOME:+$HOME/.gemini/config/state/ahoo-claude-swarm}}"
GITDIR=$(git rev-parse --path-format=absolute --git-common-dir)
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
# Whatever is pushed passes the push gate once more, so git really has to run it: as the hook that `install-hooks` writes,
# or by the line that a shared hook of core.hooksPath has for it. This script installs neither, which is up to the user.
HOOK_MARKER='# ahoo-claude-swarm pre-push gate v1'
is_gate_hook() {
  [ -f "$1" ] && [ "$(sed -n '2{p;q;}' "$1" 2>/dev/null || true)" = "$HOOK_MARKER" ]
}
# Whether the script $1 runs `circuit-breaker.py pre-push` as a command, and ends with a failure when that refuses the push:
# by `|| exit $?`, `|| { echo ...; exit 1; }`, `if ! ...; then exit 1; fi`, a later `exit $rc` or `[ $rc -ne 0 ] && exit 1`,
# `set -e`, or because no other command follows. $2 is `errexit` when `sh -e` runs the script. No gate are a comment, a hint in
# `echo`, and a call in `( ... )`, in front of `|| true`, `|| echo ...`, `|| exit 0`, `| tee log` or `&`, or in front of
# another command that runs all the same. Nor is one that is never reached (behind `exit 0`, in `if false`, in a function that
# nobody calls), or that does not get what git writes to the hook: with an input of its own (`</dev/null`), or behind
# `exec </dev/null`, `cat`, `read`, `git lfs pre-push` or a filter that names no file, as `grep -q x` and `ref=$(cut -f3)`,
# unless a pipe feeds it. What cannot be read as a script has none.
has_manual_gate_line() {
  python3 -B -I -S - "$1" "${2-}" 2>/dev/null <<'PY'
import os
import re
import sys

ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
TOKEN = re.compile(
    r"(?P<gap>(?:[ \t\r]|\\\n)+|#[^\n]*)|(?P<sent>\d*(?:&>>?|<<<|<<-?|<>|[<>]&|>>|>\||[<>]))|(?P<op>&&|\|\||[;&|()\n])"
    r"""|(?P<word>(?:'[^']*'|"(?:[^"\\]|\\.)*"|\$\((?:[^()'"]|'[^']*'|"(?:[^"\\]|\\.)*")*\)|`[^`]*`|\\."""
    r"""|[^\s;&|()<>'"\\`])+)""",
    re.DOTALL,
)
PART = re.compile(r"""'([^']*)'|"((?:[^"\\]|\\.)*)"|\\(.)|([^'"\\]+)""", re.DOTALL)
INNER = re.compile(  # what a word starts by `$(...)` or backquotes: within "...", or outside of any quotes
    r"""'[^']*'|\\.|"((?:[^"\\]|\\.)*)"|\$\(((?:[^()'"]|'[^']*'|"(?:[^"\\]|\\.)*")*)\)|`([^`]*)`""", re.DOTALL
)
ENDS = {"{": "}", "if": "fi", "while": "done", "until": "done", "for": "done", "select": "done", "case": "esac"}
LEADS = ("{", "!", "if", "then", "elif", "else", "while", "until", "do")
DEAD, FRESH, SPENT = range(3)  # a command is never reached, or finds what git writes to the hook, or finds that used up
known = {}  # the variables that the script has set so far; `$?` becomes `$?N`, the exit code of command N
defs = []  # the functions of the script, each as the group that is its body


class Node:
    def __init__(self, **fields):
        self.__dict__.update(fields)


def filled_in(text):
    return re.sub(r"\$(?:(\w+|\?)|\{(\w+|\?)\})", lambda m: known.get(m.group(1) or m.group(2), m.group()), text)


def plain(m):
    single, double, escaped, bare = m.groups()
    if double is not None:
        return re.sub(r'\\([$`"\\\n])', lambda m: m.group(1).strip("\n"), filled_in(double))
    if single is None:
        return filled_in(bare) if escaped is None else escaped.strip("\n")
    return single


def with_set(options, args):
    """The options of the shell after `set` with these words."""
    args = list(args)
    while args and re.match(r"[-+][A-Za-z]", args[0]):
        word = args.pop(0)
        names = {"errexit"} if "e" in word else set()
        if "o" in word and args:
            names.add(args.pop(0))
        options = options | names if word[0] == "-" else options - names
    return options


def uses_up(raw, options):
    """Whether what a word starts reads the standard input, as in `input=$(cat)`."""
    texts = []
    for double, bare, quoted in INNER.findall(raw):
        texts += [bare, quoted, *(a or b for a, b in re.findall(r"\$\(([^()]*)\)|`([^`]*)`", double))]
    kept = dict(known)
    try:
        return any([commands_of(text + "\n", options)[1] for text in texts if text])
    except ValueError:
        return False
    finally:
        known.clear()
        known.update(kept)


# What reads the standard input unless a file is named: the letters of its options that take a value, those among them that
# give the pattern or program (None when it has none, else that is its first word), and those with which it reads no input.
FILTERS = {
    "cat": ("", None, ""), "head": ("cn", None, ""), "tail": ("bcns", None, ""), "wc": ("", None, ""), "cut": ("bcdf", None, ""),
    "sort": ("koSTt", None, ""), "uniq": ("fsw", None, ""), "sed": ("ef", "ef", "iI"), "jq": ("L", "", "n"),
    **dict.fromkeys(("grep", "egrep", "fgrep"), ("ABCDdefm", "ef", "rR")),
    **dict.fromkeys(("awk", "gawk", "mawk"), ("Ffv", "f", "")),
}
# The same for whole words, which may have their value behind `=` as well.
LONG_VALUES = {
    **dict.fromkeys("--arg --argjson --slurpfile --rawfile".split(), 2),
    **dict.fromkeys(
        "--regexp --file --expression --max-count --after-context --before-context --context --include --exclude --exclude-from "
        "--exclude-dir --label --binary-files --directories --devices --lines --bytes --characters --fields --delimiter "
        "--output-delimiter --sleep-interval --pid --key --field-separator --output --buffer-size --temporary-directory "
        "--parallel --batch-size --sort --skip-fields --skip-chars --check-chars --assign --line-length --indent --library-path".split(), 1
    ),
}
LONG_GIVING = ("--regexp", "--file", "--expression")
LONG_IDLE = ("--recursive", "--dereference-recursive", "--in-place", "--null-input", "--help", "--version")


def reads_input(program, args):
    """Whether one of FILTERS reads the standard input, because no file is named for it, or `-` is."""
    valued, giving, idle = FILTERS[program]
    left, words, needs_first, is_idle = list(args), [], giving is not None, False
    while left:
        word = left.pop(0)
        if word == "--":
            words += left
            break
        if word[:1] != "-" or word == "-":
            words.append(word)
        elif word[:2] == "--":
            name, eq, _ = word.partition("=")
            del left[: LONG_VALUES.get(name, 0) if valued and not eq else 0]  # to `wc`, --bytes is a mere switch
            needs_first, is_idle = needs_first and name not in LONG_GIVING, is_idle or name in LONG_IDLE
        else:  # `-qe x`, `-d:`: each letter is an option, up to the first with a value
            at = next((i for i, letter in enumerate(word) if letter in valued), len(word))
            del left[: 1 if at == len(word) - 1 else 0]
            is_idle = is_idle or any(letter in idle for letter in word[1:at])
            needs_first = needs_first and word[at : at + 1] not in tuple(giving)
    first, files = words[:1] if needs_first else [], words[1:] if needs_first else words
    if program == "jq":
        files = [] if {"--args", "--jsonargs"} & set(args) else files
        if is_idle:  # `jq -n` reads only what `input` and `inputs` ask for
            is_idle = not any(re.search(r"\binputs?\b", word) for word in first)
    elif program.endswith("awk"):
        files = [word for word in files if not ASSIGNMENT.match(word)]
        is_idle = is_idle or any(re.fullmatch(r"\s*BEGIN\s*\{[^{}]*\}\s*", word) for word in first)
    return not is_idle and (not files or bool({"-", "/dev/stdin"} & set(files)))


def drains(c, function, is_nested, raws):
    """Whether a command uses up the standard input of the hook, or puts another one in its place."""
    if c.argv == ["exec"]:
        return c.is_redirected and not is_nested
    if c.from_pipe:
        return False
    if any(uses_up(raw, c.options) for raw in raws):
        return True
    if c.is_redirected or not c.argv:
        return False
    if function:
        return function.spent
    argv = list(c.argv)
    while argv[:1] == ["command"]:
        del argv[0]
        while argv and re.match(r"-[A-Za-z-]", argv[0]):
            option = argv.pop(0)
            if re.search(r"[vV]", option):  # it only looks for one
                return False
            if option == "--":
                break
    if not argv:
        return False
    program, args = os.path.basename(argv[0]), argv[1:]
    if program in ("read", "mapfile", "readarray"):  # with -u from another place
        return not any(re.match(r"-[A-Za-z]*u", arg) for arg in args)
    if program in FILTERS:
        return reads_input(program, args)
    is_lfs = program == "git-lfs" and args[:1] == ["pre-push"] or program == "git" and args[:2] == ["lfs", "pre-push"]
    return is_lfs or program in ("tee", "xargs", "tr") or is_gate(c.words)


def commands_of(text, options):
    """The commands of a script, and whether they use up its standard input. Each has its `words` (`argv`: without the
    assignments in front), the operator `op` behind it, the keywords `lead` in front, the `groups` around it, up to the
    `function` that it belongs to (`base` of them open before those keywords, and the branch of each in `arms`), the shell
    `options` that hold there, and `flow`: whether it is reached, and what it then finds on the standard input."""
    commands, stack, top, lead, name = [], [], Node(spent=False), [], ""
    words, raws, base, at, is_target, is_redirected, truth, flow = [], [], 0, 0, False, False, None, FRESH

    def link():
        """The operator in front of what comes next, unless a keyword stands between them."""
        return commands[-1].op if commands and not set(lead) - {"!"} else ";"

    def is_skipped(by):  # `true || x` and `false && x` never run x; `truth` is what the last command surely says
        return by in ("&&", "||") and truth is (by == "||")

    def begin(word, end, is_sub):
        nonlocal flow, name
        by, is_piped = link(), bool(commands) and commands[-1].op == "|"
        group = Node(word=word, end=end, name=name, number=len(commands), after="", arm=0, ends=[], entry=flow)
        group.is_sub, group.is_piped, group.hangs = is_sub or is_piped, is_piped, by in ("&&", "||")
        group.tests, group.status = word in ("if", "while", "until"), known.get("?", "0")
        group.is_redirected = group.has_else = group.spent = group.returns = group.stops = False
        if name:  # what is in a function runs when it is called
            defs.append(group)
            flow, known["?"] = FRESH, ""
        elif is_skipped(by):
            flow = DEAD
        group.rest, name = flow, ""  # rest: how the branch is reached that no test has let run so far
        stack.append(group)

    def turn(word):
        """Go on to `then`, `do`, `elif` or `else` of the innermost group."""
        nonlocal flow
        group = stack[-1]
        group.tests = word == "elif"
        if word in ("elif", "else"):
            group.ends.append(flow)
            group.arm, group.has_else, flow = group.arm + 1, word == "else", group.rest
        elif group.word in ("if", "while", "until"):
            group.rest = DEAD if truth is True else flow
            if truth is (group.word == "until"):
                flow = DEAD

    def close(op, is_redirected):
        nonlocal flow, truth
        group, truth = stack.pop(), None
        group.after, group.is_redirected = op, is_redirected
        has_own_input = is_redirected or group.is_piped or bool(group.name)
        if group.end in ("fi", "esac"):
            flow = max([*group.ends, flow, DEAD if group.has_else else group.rest])
        if group.name:
            group.stops, known["?"] = flow == DEAD and not group.returns, group.status
        if has_own_input:
            flow = min(flow, group.entry)
        elif group.spent:
            (stack[-1] if stack else top).spent = True
        if group.name or group.end in (")", "done") or group.is_sub or op in ("|", "&"):  # to leave it leaves not the hook
            flow = SPENT if group.entry and group.spent and not has_own_input else group.entry
        elif group.hangs:
            flow = max(flow, group.entry)

    while at < len(text):
        m = TOKEN.match(text, at)
        if m is None:
            raise ValueError("this is no word of a shell")
        at, kind, op = m.end(), m.lastgroup, m.group()
        if kind == "sent":
            is_target, is_redirected = True, is_redirected or re.match(r"0?<", op) is not None
        elif kind == "word":
            words += [] if is_target else [PART.sub(plain, op)]
            raws.append(op)
            is_target = False
        elif kind == "op":
            parens = re.compile(r"[ \t]*\)").match(text, at)
            if op == "(" and parens and words and re.fullmatch(r"[\w.:-]+", words[-1]):
                at, name = parens.end(), words.pop()  # `name()`: its body follows
                continue
            if words and words[0] in ENDS.values():
                if stack and stack[-1].end == words[0]:
                    close(op, is_redirected)
                words = []
            if not words:
                if op != "(" and commands and commands[-1].op in (")", ";", "\n"):
                    commands[-1].op = op  # what follows a group follows its last command
            else:
                base = base if lead else len(stack)
                while words and words[0] in LEADS:
                    if words[0] in ENDS:
                        begin(words[0], ENDS[words[0]], False)
                    elif stack and words[0] != "!":
                        turn(words[0])
                    lead.append(words.pop(0))
                if words:
                    if words[0] in ENDS:
                        begin(words[0], ENDS[words[0]], False)
                    if words in (["exit"], ["return"]):
                        words.append(known.get("?", "0"))
                    by, before = link(), truth
                    argv = words[next((i for i, word in enumerate(words) if not ASSIGNMENT.match(word)), len(words)) :]
                    if op == ")" and stack and stack[-1].end == "esac":  # the pattern of a branch
                        group, argv = stack[-1], []
                        group.ends += [flow] if group.arm else []
                        group.arm, group.has_else, flow = group.arm + 1, group.has_else or words[-1] == "*", group.rest
                    depth = max((i + 1 for i, group in enumerate(stack) if group.name), default=0)
                    c = Node(words=words, argv=argv, op=op, lead=lead, base=max(base - depth, 0), options=options)
                    c.function, c.groups = stack[depth - 1] if depth else None, tuple(stack[depth:])
                    c.arms, c.is_test = tuple((g.arm, g.tests) for g in c.groups), any(g.tests for g in c.groups)
                    c.number, c.flow = len(commands), DEAD if is_skipped(by) else flow
                    c.from_pipe, c.is_redirected = bool(commands) and commands[-1].op == "|", is_redirected
                    called = next((d for d in reversed(defs) if argv[:1] == [d.name]), None)
                    if c.flow and drains(c, called, any(g.is_sub for g in stack), raws):
                        flow = (stack[-1] if stack else top).spent = SPENT
                    if c.flow and depth and argv[:1] == ["return"]:
                        c.function.returns = True
                    is_end = argv[:1] in (["exit"], ["return"]) or argv[:1] == ["exec"] and len(argv) > 1
                    is_sure = by not in ("&&", "||") or before is not None
                    if c.flow and (is_end or called and called.stops) and is_sure and "|" not in (by, op) and op != "&":
                        flow = DEAD
                    truth = {":": True, "true": True, "false": False}.get("".join(argv[:1]))
                    truth = not truth if truth is not None and lead[-1:] == ["!"] else truth
                    if by in ("&&", "||") and before is not (by == "&&") and truth is not (by == "||"):
                        truth = before
                    commands.append(c)
                    known["?"] = "$?%d" % c.number
                    if words[0] == "set":  # where it may not run, it only takes away
                        changed = with_set(options, words[1:])
                        options = options & changed if stack or by in ("&&", "||") else changed
                    given = words[1:] if words[0] in ("export", "readonly", "local", "declare") else words
                    if all(map(ASSIGNMENT.match, given)):
                        known.update(word.split("=", 1) for word in given)
                    lead, name = [], ""
            if op == "(":
                name = ""
                begin("(", ")", not words)
            elif op == ")" and stack and stack[-1].end == ")":
                close(op, False)
            words, raws, is_target, is_redirected = [], [], False, False
    return commands, top.spent


def is_gate(words):
    words = list(words)
    while words and ASSIGNMENT.match(words[0]):
        del words[0]
    if words[:1] == ["exec"]:
        del words[0]
    if words and os.path.basename(words[0]) == "env":
        del words[0]
        while words and ASSIGNMENT.match(words[0]):
            del words[0]
    if words and re.fullmatch(r"python3(?:\.\d+)?", os.path.basename(words[0])):
        del words[0]
        while words and re.fullmatch(r"-[BIESsu]+", words[0]):
            del words[0]
    return len(words) > 1 and os.path.basename(words[0]) == "circuit-breaker.py" and words[1] == "pre-push"


def in_subshell(c):  # where `exit` does not end the hook
    return any(g.is_sub or g.after in ("|", "&") for g in c.groups)


def reads(words, chain):
    return any(int(n) in chain for word in words for n in re.findall(r"\$\?(\d+)", word))


def says_refused(c, chain):
    """What `[ $? -ne 0 ]` tells of a command in `chain`: True when it holds for a failure, False when it holds for a
    success, as `[ $? -eq 0 ]` does, and None for any other command or comparison."""
    m = re.fullmatch(r"(?:\[\[?|test) \$\?(\d+) (-ne|!=|-eq|==?) 0(?: \]\]?)?", " ".join(c.words))
    if m is None or int(m.group(1)) not in chain:
        return None
    return (m.group(2) in ("-ne", "!=")) != (c.lead[-1:] == ["!"])


# How commands end when the gate among them fails (`mode`): "hook" are those of the script itself, which has to end with a
# failure; a function either ends the whole hook ("exit"), or at least fails, which its caller has to heed ("return").


def is_stop(c, chain, mode):
    """`exit`, or `return` in a function, with a nonzero number or with the exit code of one of the commands in `chain`.
    Outside of a function, bash only complains about `return`, and goes on."""
    stops = ("exit", "return") if mode == "return" else ("exit",)
    if c.words[0] not in stops or c.op in ("|", "&") or in_subshell(c):
        return False
    return reads(c.words[1:2], chain) or c.words[1].isdigit() and int(c.words[1]) % 256 > 0


def branch_stops(run, at, groups, chain, mode):
    """Whether the `then` branch or `{ ...; }` that begins here surely ends them with a failure."""
    body = []
    for c in run[at:]:
        is_other = c.base == len(groups) and c.lead[:1] in (["else"], ["elif"])
        if c.groups[: len(groups)] != groups or body and is_other:
            break
        body.append(c)
    exits = [i for i, c in enumerate(body) if c.flow and (c.words[0] in ("exit", "return") or c.argv[:1] == ["exec"] != c.argv)]
    return all(is_stop(body[i], chain, mode) for i in exits) and any(
        body[i].groups == groups and (i == 0 or body[i - 1].op in (";", "\n")) for i in exits
    )


def reacts(run, at, chain, mode):
    """Whether what stands behind `||` ends them with a failure."""
    if at >= len(run):
        return False
    c = run[at]
    if c.lead[:1] == ["{"]:
        return branch_stops(run, at, c.groups[: c.base + 1], chain, mode)
    return not c.lead and is_stop(c, chain, mode)


def aborts(run, at, mode):
    """Whether they end with a failure when the gate at this place does."""
    gate, head, end = run[at], at, at
    while head and run[head - 1].op == "|":
        head -= 1
    lead = run[head].lead
    if in_subshell(gate) or gate.op == "|" and "pipefail" not in gate.options:
        return False
    if gate.is_test:  # `$?` is 0 behind `if ! gate; then`, so only a number counts there
        return lead[-2:] == ["if", "!"] and gate.op in (";", "\n") and branch_stops(run, at + 1, gate.groups, (), mode)
    if "!" in lead:
        return False
    if gate.argv[:1] == ["exec"] and head == at and gate.op not in ("|", "&"):
        return True
    while run[end].op in ("|", "&&"):
        end += 1
        if end == len(run) or run[end].groups != gate.groups:
            return False
    last, behind, chain = run[end], end + 1, {c.number for c in run[at : end + 1]}
    if last.op == "&":
        return False
    is_alone = all(c.op == "|" for c in run[at:end])  # errexit ignores a failure in front of `&&`
    is_strict = mode == "hook" and "errexit" in gate.options and not any(g.after in ("||", "&&") for g in gate.groups)
    if last.op == "||":
        if reacts(run, behind, chain, mode):
            return True
    elif is_alone and is_strict:
        return True
    elif behind == len(run):
        return mode != "exit" and not any(g.end == "done" for g in gate.groups)
    for i in range(behind, len(run)):  # `rc=$?`, and what is made of it, on the way that leads on from the gate
        c = run[i]
        is_ahead = (c.groups[: c.base], c.arms[: c.base]) == (gate.groups[: c.base], gate.arms[: c.base])
        if not c.flow or not is_ahead or run[i - 1].op in ("|", "&&") or run[i - 1].op == "||" and i > behind:
            continue
        if reads(c.words, chain) and is_stop(c, chain, mode) and run[i - 1].op != "||":
            return True
        is_refused = says_refused(c, chain)
        if c.lead[:1] == ["if"]:
            if is_refused and c.op in (";", "\n") and branch_stops(run, i + 1, c.groups, chain, mode):
                return True
        elif (is_refused and c.op == "&&" or is_refused is False and c.op == "||") and reacts(run, i + 1, chain, mode):
            return True
    return False


asked = {}  # the answers of `has_gate` so far


def has_gate(name, mode, has_input, place):
    """What `guards` says of the body of a function; of two by the same name, either may be the one that is called. Each way
    to call it is looked into once, or nested helpers would take forever. Until the answer is known it is a no: no function
    has a gate because it calls itself."""
    key = (name, mode, has_input, place)
    if key not in asked:
        asked[key] = False
        bodies = [[c for c in commands if c.function is d] for d in defs if d.name == name and d.number <= place]
        asked[key] = all(guards(body, mode, has_input, place) for body in bodies)
    return asked[key]


def guards(run, mode, has_input=True, place=None):
    """Whether these commands, the script itself or the body of a function, come to a gate that gets what git has written to
    the hook, and end with a failure when that refuses. The functions that are defined up to `place` can be called."""
    for at, c in enumerate(run):
        limit = c.number if place is None else place
        is_call = any(c.argv[:1] == [d.name] and d.number <= limit for d in defs)
        if not c.flow or not is_call and not is_gate(c.words):
            continue
        is_left = has_input and c.flow == FRESH and not any(g.is_redirected for g in c.groups)
        is_fed = not c.is_redirected and (c.from_pipe or is_left)
        if not is_call:
            if is_fed and aborts(run, at, mode):
                return True
            continue
        # By the last function that can be called, so that all calls behind it share their answers.
        name, last = c.argv[0], max(d.number for d in defs if d.number <= limit)
        is_own = not in_subshell(c) and not c.from_pipe and c.op not in ("|", "&")
        if is_own and has_gate(name, "exit", is_fed, last) or has_gate(name, "return", is_fed, last) and aborts(run, at, mode):
            return True
    return False


def script_guards():
    """What `guards` says of the script itself. Where functions call each other, a no may rest on one whose answer was not
    known yet, so every no is asked again as long as that brings a new yes."""
    run = [c for c in commands if c.function is None]
    while True:
        before = sum(asked.values())
        if guards(run, "hook"):
            return True
        if sum(asked.values()) == before:
            return False
        for key in [key for key, answer in asked.items() if not answer]:
            del asked[key]


with open(sys.argv[1], encoding="utf-8", errors="replace") as f:
    text = f.read(1 << 20) + "\n"
options = frozenset(sys.argv[2:])
flags = re.match(r"#![^\n]*?\s(-(?!S\b)[A-Za-z][^\n]*)", text)  # `#!/bin/sh -e`, `#!/usr/bin/env -S bash -eu`
options = with_set(options, flags.group(1).split()) if flags else options
text = re.sub(r"(?m)(^|;)([ \t]*)function[ \t]+([\w.:-]+)[ \t]*(?:\([ \t]*\))?", r"\1\2\3() ", text)
# The text of a here-document is no command.
heredoc = r"(?<!<)(<<-?[ \t]*(['\"]?)([\w.-]+)\2[^\n]*\n)(?:.*?\n)??[ \t]*\3[ \t]*(?=\n)"
commands = commands_of(re.sub(heredoc, r"\1", text, flags=re.DOTALL), options)[0]
sys.exit(0 if script_guards() else 1)
PY
}
# Husky v9 has core.hooksPath lead to .husky/_, whose files it generates anew whenever it is installed. Each of them runs
# the hook of the user by the same name in .husky with `sh`, so that one need not be executable. Prints it for the wrapper
# $1, and nothing for any other hook.
husky_user_hook() {
  local dir=${1%/*}
  [ "${dir##*/}" = _ ] || return 0
  if [ -f "$dir/h" ] || [ -f "$dir/husky.sh" ] || [ "$(basename "${dir%/*}")" = .husky ]; then
    printf '%s/%s\n' "${dir%/*}" "${1##*/}"
  fi
}
is_gate() {
  is_gate_hook "$1" || has_manual_gate_line "$1"
}
# Whether the hook of the user behind the wrapper of Husky has the gate. `h` of Husky v9 runs it with `sh -e`, and will do
# so in a fresh worktree, where .husky/_ is not there yet.
is_husky_gate() {
  local dir=${eff_hook%/*} opts=''
  if [ ! -e "$dir" ] || grep -Eq '^[^#]*sh[[:space:]]+-e' "$dir/h" 2>/dev/null; then opts=errexit; fi
  [ -f "$user_hook" ] && { is_gate_hook "$user_hook" || has_manual_gate_line "$user_hook" "$opts"; }
}
is_effective_gate_hook() {
  [ -n "$1" ] && [ -f "$1" ] && [ -x "$1" ] || return 1
  if is_gate "$1"; then
    return 0
  fi
  [ -n "$user_hook" ] && grep -Eq '^[^#]*(/h([^[:alnum:]_.-]|$)|husky\.sh|dirname)' "$1" 2>/dev/null && is_husky_gate
}
# What to do when .husky/pre-push has the gate line already, and only the wrapper that runs it is at fault. Else it fails.
husky_wrapper_hint() {
  [ -n "$user_hook" ] && is_husky_gate || return 1
  if [ ! -e "$eff_hook" ]; then
    echo "The gate line is already in $user_hook, but the Husky wrapper $eff_hook is missing (it is not committed), so git runs no pre-push hook in this worktree."
    echo "Run the Husky install step in this worktree, e.g.:"
    echo "  (cd \"$REPO\" && npm install)"
  elif [ ! -x "$eff_hook" ]; then
    echo "The gate line is already in $user_hook, but the Husky wrapper $eff_hook is not executable, so git does not run it."
    echo "Make it executable, or remove ${eff_hook%/*} and run the Husky install step (e.g. npm install) in this worktree:"
    echo "  chmod +x \"$eff_hook\""
  else
    return 1
  fi
}
# The line that a hook of the user needs, where it belongs, and what to write when another command wants the same input.
gate_line_hint() {
  local line="python3 -B -I -S \"$CB\" pre-push --remote \"\$1\" --url \"\$2\" || exit \$?"
  printf '%s\n' "  $line" \
    "It belongs at the top of the hook, before any exit, exec, or command that reads standard input (e.g. git lfs pre-push)." \
    "When such a command runs in the hook as well, read the input once, and pass it on to both:" \
    "  input=\$(cat)" \
    "  printf '%s\\n' \"\$input\" | $line" \
    "  printf '%s\\n' \"\$input\" | git lfs pre-push \"\$@\" || exit \$?"
}
eff_hook=$(git -C "$REPO" rev-parse --path-format=absolute --git-path hooks/pre-push 2>/dev/null || echo "")
user_hook=$(husky_user_hook "$eff_hook")
if is_gate_hook "$GITDIR/hooks/pre-push"; then
  if ! is_effective_gate_hook "$eff_hook"; then
    log_event "REJECT" "hooks_path_bypass"
    echo "REJECT: hooks_path_bypass: git runs ${user_hook:-${eff_hook:-no hook}} before a push, and not the push gate in $GITDIR/hooks/pre-push; unset core.hooksPath, or run circuit-breaker.py install-hooks again" >&2
    husky_wrapper_hint >&2 || true
    exit 1
  fi
elif [ "$LOCAL_ONLY" = 0 ] && ! is_effective_gate_hook "$eff_hook"; then
  log_event "HOLD" "push_hook_missing"
  echo "HOLD: push_hook_missing: mandatory pre-push gate hook is not installed (${user_hook:-${eff_hook:-no effective hook}})"
  if husky_wrapper_hint; then
    :
  elif [ -n "$user_hook" ]; then
    echo "Husky runs $user_hook before a push. Add this line to that file, and not to the wrapper that Husky generates:"
    gate_line_hint
  else
    echo "Install it once in this repository (or add the pre-push line to your shared core.hooksPath hook):"
    echo "  python3 -B -I -S \"$CB\" install-hooks --cwd \"$REPO\""
    echo "The pre-push line for a shared hook is:"
    gate_line_hint
  fi
  exit 75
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
