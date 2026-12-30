#!/usr/bin/env python3
"""The push gate: one reviewed commit, one token, one push.

circuit-breaker.py loads this file for `push-token`, `install-hooks` and `pre-push`. What it asks of the breaker is in cb/.

`push-token issue` asks decide_approval() once more and writes $GITDIR/collab/push-tokens/<sha>.json, which is good for
two minutes. The pre-push hook that `install-hooks` writes lets a branch through only for such a token, and uses it up.
In a repository without swarm state the gate has nothing to say.

Exit codes:
  0  - issued, valid, pruned, installed, or the push may go on
  64 - invalid usage
  75 - HOLD (`push-token issue`): something else stands against this code
  1  - refused, no valid token, a hook that is not ours, or an internal error: what cannot be judged is not pushed

Standard library only (Python 3.9+), and runs under `python3 -B -I -S`.
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin

import json
import os
import re
import time

SCRIPTS = os.path.dirname(os.path.realpath(__file__))
if SCRIPTS not in sys.path:  # circuit-breaker.py has seen to that already
    sys.path.insert(0, SCRIPTS)

from cb.core import CLI_LOCK_TIMEOUT, EX_ERROR, EX_HOLD, EX_USAGE, PLUGIN_ROOT, PUSH_GATE_COMMANDS, SCRIPT_PATH
from cb.core import StateUnavailable, UsageError, _Lock, _collab, _is_full_sha, _is_int, _list_names, _need_text, _read_text
from cb.core import _sanitize_text, _warn, argument_parser, atomic_write, atomic_write_json, sanitize_message_token
from cb.gitctx import _git, _git_line, _has_replace_or_grafts, _has_shadowed_origin_ref, _head, _is_clean, _is_reftable
from cb.gitctx import _replace_text, _shadow_text, context_of_git_dir, norm_branch, resolve_git_context
from cb.state import _event, _log_event, has_swarm_state
from cb.rounds import _read_receipt, receipt_digest
from cb.view import _resolve_run
from cb.preflight import _need_gitdir
from cb.approval import decide_approval
from cb.evidence import ship_slices

TOKEN_VERSION = 1
PUSH_TOKEN_TTL = 120  # seconds; there is no way to ask for more
CLOCK_SKEW_MAX = 5
CHAINED_HOOK_MAX = 3600  # seconds that another pre-push hook may take while a token that was valid before it stays so
GATES_STATUSES = ("none_declared", "passed_head", "passed_merged")
MAX_TOKEN_BYTES = 1 << 20

HOOK_MARKER = "# ahoo-claude-swarm pre-push gate v1"
CHAINED_NAME = "pre-push.ahoo-chained"
# What a shared hook runs, on any clone: the hook of the repository that is pushed from, where one is installed, but never
# itself, when a link has made it that hook. ship-gate.sh prints the same line.
HOOK_DELEGATE = (
    'h=$(git rev-parse --git-common-dir)/hooks/pre-push; [ ! -x "$h" ] || [ "$h" -ef "$0" ] || "$h" "$@" || exit $?'
)

PROTECTED_BRANCHES = frozenset(("main", "master", "develop"))
SKIP_VARIABLE = "AHOO_SWARM_SKIP_PUSH_GATE"
LS_REMOTE_TIMEOUT = 30

HOOK_TEMPLATE = """#!/bin/sh
%(marker)s
# Written by `circuit-breaker.py install-hooks`, which replaces it. A hook of your own goes into %(chained)s
# beside this file: it runs first, and stops the push when it fails.
gate=%(script)s
export GIT_NO_REPLACE_OBJECTS=1

# All readers get what git says about the push, which can be read only once.
input=$(cat)
feed() {
  if [ -n "$input" ]; then
    printf '%%s\\n' "$input"
  else
    printf ''
  fi
}

can_judge=
if command -v python3 >/dev/null 2>&1 && [ -f "$gate" ]; then
  can_judge=1
fi

chained=$(dirname -- "$0")/%(chained)s
start_ts=
if [ -x "$chained" ] && [ ! -d "$chained" ]; then
  # The other hook may take longer than a token lasts. So the token is looked at before, and used up behind it, as of
  # the time when that began.
  if [ -n "$can_judge" ]; then
    start_ts=$(date +%%s 2>/dev/null || echo "")
    feed | python3 -B -I -S "$gate" pre-push --check-only --remote "$1" --url "$2" || exit $?
  fi
  feed | "$chained" "$1" "$2" || exit $?
fi

if [ -n "$can_judge" ]; then
  case $start_ts in
    '' | *[!0-9]*) feed | python3 -B -I -S "$gate" pre-push --remote "$1" --url "$2" ;;
    *) feed | python3 -B -I -S "$gate" pre-push --started-at "$start_ts" --remote "$1" --url "$2" ;;
  esac
  exit $?
fi

# Nobody can judge this push. That matters only where a swarm works.
gitdir=$(git rev-parse --git-common-dir 2>/dev/null) || gitdir=
[ -n "$gitdir" ] || gitdir=${GIT_DIR:-.git}
if [ -f "$gitdir/collab-gitdir" ]; then
  gitdir=$(cat "$gitdir/collab-gitdir")
fi
if [ ! -d "$gitdir" ]; then
  echo "PUSH_GATE ref=- reason=gate_unavailable" >&2
  echo "Next: python3 or $gate is missing, and the git directory was not found. Tell the user." >&2
  exit 1
fi
if [ -e "$gitdir/collab" ] && { [ ! -r "$gitdir/collab" ] || [ ! -x "$gitdir/collab" ]; }; then
  echo "PUSH_GATE ref=- reason=collab_unreadable" >&2
  echo "Next: $gitdir/collab is not readable/searchable; fix permissions and push with ship.sh." >&2
  exit 1
fi
for entry in "$gitdir"/collab/*; do
  [ -e "$entry" ] || [ -L "$entry" ] || continue
  echo "PUSH_GATE ref=- reason=gate_unavailable" >&2
  echo "Next: python3 or $gate is missing, so nobody can check the push token. Run install-hooks of the" >&2
  echo "circuit-breaker.py that is installed now, and push with ship.sh." >&2
  exit 1
done
exit 0
"""


# --------------------------------------------------------------------------------------------------
# The hook that is ours, and what a refused push says
# --------------------------------------------------------------------------------------------------


def _read_hook(path: str) -> bytes:
    """What the hook at `path` says, or b"" when it is no file that can be read."""
    import stat

    try:
        if not stat.S_ISREG(os.stat(path).st_mode):  # asked first: to open a pipe would wait for its writer
            return b""
        with open(path, "rb") as f:
            return f.read(1 << 20)
    except (OSError, ValueError):
        return b""


def is_our_pre_push_hook(path: str) -> bool:
    """Whether `path` is a file that install-hooks has written: its second line says so."""
    lines = _read_hook(path).split(b"\n", 2)
    return len(lines) > 1 and lines[1].rstrip(b"\r\n") == HOOK_MARKER.encode("ascii")


def format_refusals(refusals: list) -> str:
    """What a refused push says: a line for each ref, what to do instead, and then the details."""
    refusals = refusals or [{"ref": "-", "reason": "internal_error", "detail": ""}]
    lines = [
        "PUSH_GATE ref=%s reason=%s" % (sanitize_message_token(r.get("ref"), 200), sanitize_message_token(r.get("reason")))
        for r in refusals
    ]
    import shlex

    ship = shlex.quote(os.path.join(PLUGIN_ROOT, "skills", "pr-delivery", "scripts", "ship.sh"))
    lines.append(
        "Next: do not push by hand. ship.sh checks the reviewed commit, gets its push token and pushes it once: "
        "%s BASE RECEIPT TITLE BODY_FILE" % ship
    )
    for detail in dict.fromkeys(r.get("detail") or "" for r in refusals):
        if detail:
            lines.append("Detail: " + _sanitize_text(detail, 300))
    return "\n".join(lines)


# --------------------------------------------------------------------------------------------------
# Tokens
# --------------------------------------------------------------------------------------------------


def _token_path(gitdir: str, sha: str) -> str:
    return _collab(gitdir, "push-tokens", sha + ".json")


def _load_token(path: str) -> tuple:
    """(the JSON object in a token file, or None; why there is none: missing or unreadable)."""
    import stat

    if not os.path.lexists(path):
        return None, "missing"
    try:
        # A link would let another file pass for a token, and a pipe would wait for its writer.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None, "unreadable"
            raw = b""
            while len(raw) <= MAX_TOKEN_BYTES:
                block = os.read(fd, 1 << 16)
                if not block:
                    break
                raw += block
        finally:
            os.close(fd)
        data = json.loads(raw.decode("utf-8"))
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError, RecursionError):
        return None, "unreadable"
    return (data, "") if isinstance(data, dict) else (None, "unreadable")


def _check_token(path: str, sha: str, tree: str | None = None, branch: str | None = None, now: float | None = None) -> tuple:
    """(token, "") when the file allows to push this commit right now, else (None, the first reason why not).

    `now` is when the push began, if another hook has kept it waiting since. Only the end of the token is judged by it,
    and only when it is a time at which this token was there and that is not long past.
    """
    data, reason = _load_token(path)
    if data is None:
        return None, reason
    # Before the other fields: another version may have others.
    if not _is_int(data.get("token_version")) or data["token_version"] != TOKEN_VERSION:
        return None, "version"
    if not all(isinstance(data.get(field), str) for field in ("sha", "tree", "branch")):
        return None, "unreadable"
    if not all(_is_int(data.get(field)) for field in ("created_unix", "expires_unix")):
        return None, "unreadable"
    real_now, created = time.time(), data["created_unix"]
    if created > real_now + CLOCK_SKEW_MAX:
        return None, "not_yet_valid"
    check_now = real_now
    if now is not None and max(created - CLOCK_SKEW_MAX, real_now - CHAINED_HOOK_MAX) <= now <= real_now + CLOCK_SKEW_MAX:
        check_now = now
    if check_now >= data["expires_unix"]:
        return None, "expired"
    if data["sha"] != sha:
        return None, "sha_mismatch"
    if tree is not None and data["tree"] != tree:
        return None, "tree_mismatch"
    if branch is not None and norm_branch(data["branch"]) != norm_branch(branch):
        return None, "branch_mismatch"
    return data, ""


def _normal_url(url) -> str:
    """The URL of a remote in one spelling, without user and password: ssh://host/path for `git@host:path.git`.

    A path of this computer stays what it is, but for the end of its name.
    """
    text = url.strip() if isinstance(url, str) else ""
    m = re.match(r"([A-Za-z][A-Za-z0-9+.-]*)://([^/]*)(.*)\Z", text, re.DOTALL)
    if m:
        scheme, authority, path = m.group(1).lower(), m.group(2).rpartition("@")[2].lower(), m.group(3)
    else:
        m = re.match(r"(?:[^@/:\s]+@)?(\[[^\]/]+\]|[^:/\s]+):(.*)\Z", text, re.DOTALL)
        scheme, authority, path = ("ssh", m.group(1).lower(), "/" + m.group(2).lstrip("/")) if m else ("", "", text)
    path = path.rstrip("/")
    path = (path[: -len(".git")] if path.endswith(".git") else path).rstrip("/")
    return "%s://%s%s" % (scheme, authority, path) if scheme else path


def _push_url(root: str) -> str:
    """Where a push to origin goes, as _normal_url() has it; "" without such a remote."""
    url = _git_line(root, "remote", "get-url", "--push", "origin") or _git_line(root, "remote", "get-url", "origin")
    return _normal_url(url.partition("\n")[0])


def _utc(seconds: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def _need_sha(value, flag: str) -> str:
    if not _is_full_sha(value):
        raise UsageError("%s must be a full object id" % flag)
    return value


def _slice_labels(gitdir: str, cwd: str, branch: str, base: str, slice_id: str) -> dict:
    """`slice_id` and `tier` of what the branch ships under, as far as each is known.

    ship.sh notes them down when the push is out. They decide nothing: no check of a token looks at them, and that they
    cannot be found out refuses none.
    """
    try:
        primary = ship_slices(gitdir, _resolve_run(gitdir, branch, slice_id, "", cwd, base=base))[0]
    except (UsageError, StateUnavailable, OSError, ValueError, RecursionError):
        primary = None
    labels = {"slice_id": slice_id} if primary is None else {k: primary.get(k) for k in ("slice_id", "tier")}
    return {k: v for k, v in labels.items() if isinstance(v, str) and v and (k, v) != ("tier", "unspecified")}


def _cmd_issue(args) -> int:
    sha, tree = _need_sha(args.sha, "--sha"), _need_sha(args.tree, "--tree")
    branch = norm_branch(_need_text(args.branch, "--branch"))
    base = _need_text(args.base, "--base")
    receipt = _need_text(args.receipt, "--receipt")
    if not branch or branch.startswith("-") or base.startswith("-"):
        raise UsageError("--branch and --base must name branches")
    base_sha = _need_sha(args.base_sha, "--base-sha") if args.base_sha else ""
    pr = None
    if args.pr is not None:
        if not re.match(r"\A[1-9][0-9]{0,17}\Z", args.pr):
            raise UsageError("--pr must be a positive number")
        pr = int(args.pr)
    gitdir, cwd = _need_gitdir(args), args.cwd or os.getcwd()
    ctx = resolve_git_context(cwd)
    if ctx is None or ctx["git_common_dir"] != os.path.realpath(gitdir):
        raise UsageError("--cwd is no checkout of this repository: %s" % cwd)
    root = ctx["worktree_root"]

    def refuse(text: str) -> int:
        _warn("PUSH_TOKEN_REFUSED " + text)
        return EX_ERROR

    disguise = _has_replace_or_grafts(gitdir)
    if disguise:
        return refuse("reason=replace_or_grafts: " + _replace_text(disguise))
    shadow = _has_shadowed_origin_ref(gitdir, base)
    if shadow:
        return refuse("reason=shadowed_base_ref: " + _sanitize_text(_shadow_text(shadow), 300))

    def is_elsewhere() -> str:
        """What HEAD is instead of the commit that the token is asked for, or ""."""
        if _head(root) != sha:
            return "reason=head_moved: HEAD is not %s" % sha
        if _head(root, "HEAD^{tree}") != tree:
            return "reason=tree_mismatch: the tree of HEAD is not %s" % tree
        return ""

    elsewhere = is_elsewhere()
    if elsewhere:
        return refuse(elsewhere)
    if norm_branch(ctx["branch"]) != branch:
        names = (sanitize_message_token(ctx["branch"]), sanitize_message_token(branch))
        return refuse("reason=branch_mismatch: %s is checked out, and not %s" % names)
    if not _is_clean(root):
        return refuse("reason=dirty_tree: the worktree has changes, untracked files or index entries that are hidden from git")

    found = decide_approval(
        gitdir, cwd, branch=branch, slice_id=args.slice, slice_file=args.slice_file, base=base, receipt=receipt
    )
    if found["code"] != 0:
        head = "HOLD" if found["code"] == EX_HOLD else "REJECT"
        _warn("PUSH_TOKEN_REFUSED %s: %s\n%s" % (head, found["word"], found["text"]))
        return found["code"]
    try:
        digest = receipt_digest(_read_receipt(receipt))
    except (OSError, ValueError, RecursionError) as exc:
        return refuse("reason=unreadable_receipt: %s" % type(exc).__name__)

    import secrets

    remote_url = _push_url(root)
    labels = _slice_labels(gitdir, cwd, branch, base, args.slice)
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        elsewhere = is_elsewhere()
        if elsewhere:
            return refuse(elsewhere)
        created = int(time.time())
        token = {
            "token_version": TOKEN_VERSION,
            "sha": sha,
            "tree": tree,
            "branch": branch,
            "base": norm_branch(base),
            **({"base_sha": base_sha} if base_sha else {}),  # what the base was when the gate looked at it
            "receipt_sha256": digest,
            "created_at": _utc(created),
            "expires_at": _utc(created + PUSH_TOKEN_TTL),
            "created_unix": created,
            "expires_unix": created + PUSH_TOKEN_TTL,
            "nonce": secrets.token_hex(16),
            "pid": os.getpid(),
            "action": args.action,
            "pr": pr,
            "signoff": dict(found["signoff"], gates_status=args.gates_status),
            **({"remote_url": remote_url} if remote_url else {}),  # the only place that this commit may be pushed to
            **labels,
        }
        atomic_write_json(_token_path(gitdir, sha), token, mode=0o600)
    print(json.dumps(token))
    return 0


def _cmd_verify(args) -> int:
    sha = _need_sha(args.sha, "--sha")
    # An empty variable of a script must not turn into a check that is left out.
    for value, flag in ((args.tree, "--tree"), (args.branch, "--branch")):
        if value is not None:
            _need_text(value, flag)
    gitdir = _need_gitdir(args)
    path = _token_path(gitdir, sha)
    if args.consume and os.path.lexists(path):  # without a token there is nothing to lock, and no state to create
        with _Lock(gitdir, CLI_LOCK_TIMEOUT):
            token, reason = _check_token(path, sha, args.tree, args.branch)
            if token is not None:
                try:
                    os.unlink(path)  # before the lock is released: of two that ask at once, one gets it
                except FileNotFoundError:
                    token, reason = None, "missing"
    else:
        token, reason = _check_token(path, sha, args.tree, args.branch)
    if token is None:
        _warn("PUSH_TOKEN_INVALID reason=%s" % reason)
        return EX_ERROR
    print(json.dumps(token))
    return 0


def _cmd_prune(args) -> int:
    sha = "" if args.sha is None else _need_sha(args.sha, "--sha")
    gitdir = _need_gitdir(args)
    directory = _collab(gitdir, "push-tokens")
    if not os.path.isdir(directory):  # the lock would leave a trace where nobody works with a swarm
        return 0
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        if sha:
            paths = [_token_path(gitdir, sha)]
        else:
            now, paths = int(time.time()), []
            for name in _list_names(directory, ".json"):
                path = os.path.join(directory, name)
                data = _load_token(path)[0]
                if data is not None and _is_int(data.get("expires_unix")) and data["expires_unix"] <= now:
                    paths.append(path)
        for path in paths:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
    return 0


# --------------------------------------------------------------------------------------------------
# The hook of git
# --------------------------------------------------------------------------------------------------


def _hook_text() -> bytes:
    import shlex

    names = {"marker": HOOK_MARKER, "chained": CHAINED_NAME, "script": shlex.quote(SCRIPT_PATH)}
    return (HOOK_TEMPLATE % names).encode("utf-8", "surrogateescape")


def _is_below(path: str, root: str) -> bool:
    """Whether a path lies in `root` or is it, wherever symbolic links lead."""
    path, root = os.path.realpath(path), os.path.realpath(root)
    return path == root or path.startswith(root.rstrip("/") + "/")


def _is_private(directory: str, ctx: dict | None, gitdir: str) -> bool:
    """Whether a hooks directory belongs to this repository alone, and can neither be committed nor serve another one."""
    root = ctx["worktree_root"] if ctx else ""
    for private in {gitdir, ctx["git_dir"] if ctx else gitdir}:
        # A worktree may lie below the git directory (.git/collab/wt/x). What is in it can be committed all the same.
        if _is_below(directory, private) and not (root and _is_below(root, private) and _is_below(directory, root)):
            return True
    return False


def _husky_user_hook(hook_path: str) -> str:
    """The hook of the user that a wrapper of Husky runs: .husky/pre-push for .husky/_/pre-push; "" when it is no such
    wrapper. `husky` writes all that is in `_` anew, and a line that was added there is lost."""
    directory, name = os.path.split(hook_path)
    holder = os.path.dirname(directory)
    if os.path.basename(directory) != "_":
        return ""
    has_runner = any(os.path.isfile(os.path.join(directory, runner)) for runner in ("h", "husky.sh"))
    return os.path.join(holder, name) if has_runner or os.path.basename(holder) == ".husky" else ""


def _install_hook(hook_path: str, force: bool) -> int:
    """Write our hook to `hook_path`. With `force` another one that is there is kept beside it, and runs first."""
    text = _hook_text()
    if not os.path.lexists(hook_path):
        atomic_write(hook_path, text, 0o755)
        print("HOOK_INSTALLED %s" % hook_path)
        return 0
    if is_our_pre_push_hook(hook_path):
        if _read_hook(hook_path) == text:
            os.chmod(hook_path, 0o755)
            print("HOOK_CURRENT %s" % hook_path)
        else:
            atomic_write(hook_path, text, 0o755)
            print("HOOK_UPDATED %s" % hook_path)
        return 0
    if HOOK_DELEGATE.partition(";")[0].encode("ascii") in _read_hook(hook_path):
        _warn(
            "HOOK_EXISTS %s\nThat hook has the line of a shared one, which runs $GITDIR/hooks/pre-push. Kept beside the new "
            "hook, it would call that without end, so nothing was written. Take the line out first." % hook_path
        )
        return EX_ERROR
    if not force:
        _warn(
            "HOOK_EXISTS %s\nThere is another pre-push hook. install-hooks --force keeps it as %s beside the new one, which "
            "runs it first; that is a decision of the user." % (hook_path, CHAINED_NAME)
        )
        return EX_ERROR
    chained = os.path.join(os.path.dirname(hook_path), CHAINED_NAME)
    if os.path.lexists(chained):
        _warn("ERROR: %s exists already, and so does another hook at %s: join the two by hand" % (chained, hook_path))
        return EX_ERROR
    os.rename(hook_path, chained)
    try:
        atomic_write(hook_path, text, 0o755)
    except BaseException:
        os.rename(chained, hook_path)  # without the new hook, nothing would run the old one
        raise
    print("HOOK_INSTALLED %s chained=%s" % (hook_path, chained))
    return 0


def _cmd_install_hooks(args) -> int:
    """Write the hook of this repository, and nothing outside of its git directory, also not with --force. Shared hooks, to
    which core.hooksPath leads, need a line that runs it, and exit code 1 says that somebody has to add it."""
    gitdir = os.path.realpath(_need_gitdir(args))
    ctx = resolve_git_context(args.cwd or os.getcwd())
    if ctx is None or ctx["git_common_dir"] != gitdir:
        ctx = resolve_git_context(gitdir)  # with --gitdir alone: the checkout around it, if it has one
        if ctx is not None and ctx["git_common_dir"] != gitdir:
            ctx = None
    # From the root: git takes a relative core.hooksPath from there, but answers relative to where it was asked.
    place = ctx["worktree_root"] if ctx else gitdir
    hook_path = _git_line(place, "rev-parse", "--path-format=absolute", "--git-path", "hooks/pre-push")
    if not os.path.isabs(hook_path):
        _warn("ERROR: git does not tell where its hooks are (it takes git 2.31 or later)")
        return EX_ERROR
    is_shared = not _is_private(os.path.dirname(hook_path), ctx, gitdir)
    own_hook = os.path.join(gitdir, "hooks", "pre-push")
    # git may have followed links to its answer. So what is written is the path before them, once it is known to stay inside.
    if not is_shared and os.path.realpath(hook_path) != os.path.realpath(own_hook):
        own_hook = hook_path  # core.hooksPath leads to another place in the git directory
    leads_to = os.path.realpath(own_hook)
    if not _is_private(os.path.dirname(leads_to), ctx, gitdir):
        found = ("HOOK_EXISTS", own_hook, leads_to)
        if not _is_private(os.path.dirname(own_hook), ctx, gitdir):
            found = ("HOOK_DIR_SHARED", os.path.dirname(own_hook), os.path.dirname(leads_to))
        _warn(
            "%s %s\nThis is a symbolic link out of the git directory, to %s, which can be committed or serve other "
            "repositories as well. So nothing was written, and --force does not change that. Let the user put a copy in the "
            "place of the link, or remove it and lead git to the shared hooks with core.hooksPath. Then run install-hooks "
            "again." % found
        )
        return EX_ERROR
    code = _install_hook(own_hook, args.force)
    if code or not is_shared:
        return code

    leftover = ""
    if is_our_pre_push_hook(hook_path):
        leftover = "\nTake out what an earlier --force has written there: it would ask for the used-up token once more."
    user_hook, where = _husky_user_hook(hook_path), "the pre-push hook there"
    if user_hook:
        where = "%s, which Husky runs by way of that generated wrapper (do not edit the wrapper)" % user_hook
    fed_delegate = HOOK_DELEGATE.replace('|| "$h"', "|| printf '%s\\n' \"$input\" | \"$h\"")
    _warn(
        "HOOK_PATH_SHARED %s\n"
        "core.hooksPath leads out of the git directory, to hooks that are committed or that other repositories use as "
        "well, so nothing was written there. Add this line to %s, at the top of the hook, before any `exit`, `exec`, or "
        "command that reads standard input (e.g. `git lfs pre-push`), and keep its `|| exit $?`, without which a command "
        "behind it swallows a refusal. It names no path of this machine, and does nothing in a clone without the hook:\n"
        "  %s\n"
        "When such a command runs in the hook as well, read the input once, and pass it on to both:\n"
        "  input=$(cat)\n"
        "  %s\n"
        "  printf '%%s\\n' \"$input\" | git lfs pre-push \"$@\" || exit $?\n"
        "install-hooks --force does not write there either: it only keeps another hook that is at $GITDIR/hooks/pre-push, "
        "as %s beside the new one, which runs it first.%s"
        % (hook_path, where, HOOK_DELEGATE, fed_delegate, CHAINED_NAME, leftover)
    )
    return EX_ERROR


# --------------------------------------------------------------------------------------------------
# Judging a push
# --------------------------------------------------------------------------------------------------


class _Remote:
    """What a remote has as its default branch. Each question is asked once, and only when some ref depends on it."""

    def __init__(self, gitdir: str, cwd: str, remote: str, url: str, live: bool) -> None:
        self.gitdir, self.cwd, self.live = gitdir, cwd, live
        self.remote, self.places = remote, [p for p in dict.fromkeys((url, remote)) if p] or ["origin"]
        self._head = None

    def _ask(self, place: str, flag: str, *patterns: str) -> str | None:
        out = _git(
            self.cwd, "ls-remote", flag, "--", place, *patterns, timeout=LS_REMOTE_TIMEOUT,
            extra_env={"GIT_TERMINAL_PROMPT": "0"},
        )
        return None if out is None else out.decode("utf-8", "surrogateescape")

    def head(self) -> tuple:
        """(names that the default branch may have, its commit or ""), as the remote says right now."""
        if self._head is None:
            self._head = (frozenset(), "")
            for place in self.places:
                out = self._ask(place, "--symref", "HEAD")
                if out is not None:
                    self._head = self._parse(place, out)
                    break
        return self._head

    def _parse(self, place: str, out: str) -> tuple:
        names, sha = set(), ""
        for line in out.splitlines():
            value, _, ref = line.partition("\t")
            value = value.strip()
            if ref.strip() != "HEAD":
                continue
            if value.startswith("ref:"):
                full = value[len("ref:") :].strip()
                if full.startswith("refs/heads/"):
                    names.add(full[len("refs/heads/") :])
            elif _is_full_sha(value):
                sha = value
        if sha and not names:  # an old server does not say what HEAD points to: any branch on its commit may be it
            for line in (self._ask(place, "--heads") or "").splitlines():
                value, _, ref = line.partition("\t")
                if value.strip() == sha and ref.startswith("refs/heads/"):
                    names.add(ref.strip()[len("refs/heads/") :])
        return frozenset(names), sha

    def default_branches(self) -> frozenset:
        """What was fetched as the default branch and, when the network may be used, what is it now."""
        names = set(self.head()[0]) if self.live else set()
        for remote in dict.fromkeys((self.remote, "origin")):
            if not re.match(r"\A[A-Za-z0-9._][A-Za-z0-9._/-]*\Z", remote) or ".." in remote:
                continue  # a push by URL has no such ref
            prefix = "refs/remotes/%s/" % remote
            if _is_reftable(self.gitdir):
                target = _git_line(self.gitdir, "symbolic-ref", "--quiet", prefix + "HEAD")
            else:
                text = _read_text(os.path.join(self.gitdir, prefix + "HEAD")).strip()
                target = text[len("ref:") :].strip() if text.startswith("ref:") else ""
            if target.startswith(prefix):
                names.add(target[len(prefix) :])
        return frozenset(names)


def _is_zero(sha: str) -> bool:
    return bool(sha) and set(sha) == {"0"} and len(sha) in (40, 64)


def _token_fault(need: tuple, url: str, now: float | None) -> str:
    """Why the token of a branch does not let it through to `url`, or ""."""
    path, sha, tree, branch, ref = need
    token, reason = _check_token(path, sha, tree, branch, now)
    if token is None:
        return reason
    # norm_branch() takes origin/x for x, but they are two branches of a remote.
    if ref != "refs/heads/" + token["branch"]:
        return "branch_mismatch"
    # git tells its hook where the push really goes. A token that an earlier version has issued does not say where it may.
    there_url, noted_url = _normal_url(url), _normal_url(token.get("remote_url"))
    return "remote_mismatch" if there_url and noted_url and there_url != noted_url else ""


def judge_push(
    gitdir: str, cwd: str, updates: list, consume: bool = False, remote: str = "", url: str = "",
    use_ls_remote: bool | None = None, now: float | None = None,
) -> dict:
    """Whether these updates of refs may be pushed: {ok, refusals: [{ref, reason, detail}]}.

    An update is {local_ref, local_sha, remote_ref, remote_sha}, as git tells it to a pre-push hook. A branch needs a
    token for its very commit, tree and name. With `consume` the tokens are used up, all of them or, when anything is
    refused, none. The remote is asked for its default branch when a tag is pushed and, unless `use_ls_remote` says
    otherwise, when a branch is deleted with `consume`. `now` is that of _check_token().
    """
    if not updates or not has_swarm_state(gitdir):
        return {"ok": True, "refusals": []}
    disguise = _has_replace_or_grafts(gitdir)
    if disguise:
        detail = _replace_text(disguise)
        refs = dict.fromkeys(str(update.get("remote_ref") or "-") for update in updates)
        return {"ok": False, "refusals": [{"ref": ref, "reason": "replace_or_grafts", "detail": detail} for ref in refs]}
    cwd = cwd or gitdir
    there = _Remote(gitdir, cwd, remote, url, consume if use_ls_remote is None else use_ls_remote)
    refusals, needed = [], []

    def refuse(ref: str, reason: str, detail: str = "") -> None:
        refusals.append({"ref": ref or "-", "reason": reason, "detail": detail})

    for update in updates:
        ref, sha = str(update.get("remote_ref") or ""), str(update.get("local_sha") or "")
        is_deleted = _is_zero(sha)
        if not is_deleted and not _is_full_sha(sha):
            refuse(ref, "unresolved_ref", "it is not known which commit would be pushed")
        elif ref.startswith("refs/heads/") and len(ref) > len("refs/heads/"):
            branch = ref[len("refs/heads/") :]
            if not is_deleted:
                tree = _git_line(cwd, "rev-parse", "--verify", "--quiet", sha + "^{tree}")
                needed.append((_token_path(gitdir, sha), sha, tree or "unknown", branch, ref))
            elif branch in PROTECTED_BRANCHES or branch in there.default_branches():
                refuse(ref, "protected_branch_delete", "a default branch is not deleted")
        elif ref.startswith("refs/tags/") and len(ref) > len("refs/tags/"):
            if is_deleted:
                refuse(ref, "tag_delete_forbidden", "what was published under a tag stays there")
                continue
            commit = _git_line(cwd, "rev-parse", "--verify", "--quiet", sha + "^{commit}")
            tip = there.head()[1]
            if not commit or not tip or _git(cwd, "merge-base", "--is-ancestor", commit, tip) is None:
                text = "a tag is pushed only for a commit that the default branch of the remote has; fetch it when it is merged"
                refuse(ref, "unmerged_tag", text)
        else:
            refuse(ref, "unsupported_ref", "only branches and tags are pushed")
    for need in needed:
        reason = _token_fault(need, url, now)
        if reason:
            refuse(need[4], reason, "there is no valid push token for this commit on this branch")
    if refusals or not consume or not needed:
        return {"ok": not refusals, "refusals": refusals}

    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        for need in needed:  # again: another push may have used one up meanwhile
            reason = _token_fault(need, url, now)
            if reason:
                refuse(need[4], reason, "there is no valid push token for this commit on this branch")
        if not refusals:
            for path in dict.fromkeys(need[0] for need in needed):
                os.unlink(path)  # one that cannot be removed could be used twice, so an error refuses the push
    return {"ok": not refusals, "refusals": refusals}


def _pushing_context(args) -> tuple:
    """(common git directory, directory to ask git in) of the repository that is pushed from."""
    if args.gitdir or args.cwd:
        return _need_gitdir(args), args.cwd or args.gitdir
    here, ctx = os.getcwd(), None
    # git sets it for its hooks when it was told, or has found out, that the repository is another one than around here.
    git_dir = os.path.abspath(os.environ["GIT_DIR"]) if os.environ.get("GIT_DIR") else ""
    if git_dir and os.path.isfile(os.path.join(git_dir, "HEAD")):
        ctx = context_of_git_dir(git_dir, here)
    else:
        ctx = resolve_git_context(here)
        if ctx is None:  # a bare repository
            git_dir = _git_line(here, "rev-parse", "--absolute-git-dir")
            ctx = context_of_git_dir(git_dir, here) if git_dir else None
    if ctx is None:
        raise UsageError("not inside a git repository; pass --gitdir or --cwd")
    around = resolve_git_context(here)
    is_around = around is not None and around["git_dir"] == ctx["git_dir"]
    return ctx["git_common_dir"], here if is_around else ctx["git_dir"]


def _updates_of(text: str) -> list:
    """What git writes to a pre-push hook. A line that is none of its own becomes an update that is refused."""
    updates = []
    for line in text.split("\n"):
        line = line.strip("\r ")
        if not line:
            continue
        # From behind: the local ref is what the user has typed, as `HEAD@{1 day ago}`.
        fields = line.rsplit(" ", 3)
        if len(fields) != 4:
            fields = ["", "", "", ""]
        updates.append(dict(zip(("local_ref", "local_sha", "remote_ref", "remote_sha"), fields)))
    return updates


def _cmd_pre_push(args) -> int:
    """Decide on a push. With --check-only nothing is used up or put on record: the hook asks once more behind another one."""
    gitdir = ""
    # What is no plain time says nothing, and then the present one counts.
    started_at = float(args.started_at) if re.match(r"\A[0-9]{1,12}\Z", args.started_at or "") else None
    try:
        text = sys.stdin.buffer.read().decode("utf-8", "surrogateescape")
        gitdir, cwd = _pushing_context(args)
        collab = os.path.join(gitdir, "collab")
        is_unreadable = os.path.lexists(collab) and not os.access(collab, os.R_OK | os.X_OK)
        if not is_unreadable and not has_swarm_state(gitdir):
            return 0
        if os.environ.get(SKIP_VARIABLE) == "1":
            if args.check_only:
                return 0
            info = {"rule": "push_gate", "required_action": None, "round": 0}
            event = _event("override", "repo", "env", SKIP_VARIABLE + "=1", info)
            _log_event(gitdir, event)
            _warn("WARNING: %s=1 lets this push through without a token" % SKIP_VARIABLE)
            return 0
        if is_unreadable:
            detail = "%s cannot be read or searched, so nobody knows what stands against this push; fix its permissions" % collab
            _warn(format_refusals([{"ref": "-", "reason": "collab_unreadable", "detail": detail}]))
            return EX_ERROR
        found = judge_push(
            gitdir, cwd, _updates_of(text), consume=not args.check_only, remote=args.remote, url=args.url, now=started_at
        )
        if found["ok"]:
            return 0
        _warn(format_refusals(found["refusals"]))
        return EX_ERROR
    except Exception as exc:  # whatever it is, what cannot be judged is not pushed where a swarm works
        try:
            if gitdir and not has_swarm_state(gitdir):
                return 0
        except Exception:
            pass
        detail = "%s: %s" % (type(exc).__name__, exc)
        _warn(format_refusals([{"ref": "-", "reason": "internal_error", "detail": detail}]))
        return EX_ERROR


# --------------------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------------------


def _parser(command: str):
    def finish(p, handler):
        p.set_defaults(handler=handler)
        p.add_argument("--gitdir", default="", help="common git directory (default: that of --cwd)")
        p.add_argument("--cwd", default="", help="worktree to work on (default: current directory)")
        return p

    parser = argument_parser(prog="circuit-breaker.py " + command, description=PUSH_GATE_COMMANDS.get(command, ""))
    if command == "install-hooks":
        finish(parser, _cmd_install_hooks)
        parser.add_argument(
            "--force", action="store_true",
            help="keep another pre-push hook of this repository as %s and run it first" % CHAINED_NAME,
        )
        return parser
    if command == "pre-push":
        finish(parser, _cmd_pre_push)
        parser.add_argument("--remote", default="", help="name of the remote, as git passes it to the hook")
        parser.add_argument("--url", default="", help="URL of the remote, as git passes it to the hook")
        parser.add_argument("--check-only", action="store_true", help="only look at the tokens, and use none up")
        text = "Unix time at which the hook began to run another one, for a token that has expired meanwhile"
        parser.add_argument("--started-at", default=None, metavar="SECONDS", help=text)
        return parser

    commands = parser.add_subparsers(dest="token_command", metavar="issue|verify|prune", required=True)
    text = "Write the token for HEAD, once its review approves it. ship-gate.sh does this."
    p = finish(commands.add_parser("issue", help=text, description=text), _cmd_issue)
    p.add_argument("--sha", required=True, help="commit that is to be pushed; it has to be HEAD")
    p.add_argument("--tree", required=True, help="its tree")
    p.add_argument("--branch", required=True, help="branch that it is pushed to; it has to be checked out")
    p.add_argument("--base", required=True, help="base branch that it is to be merged into")
    p.add_argument("--base-sha", default="", metavar="SHA", help="commit of the base branch at gate time")
    p.add_argument("--receipt", required=True, metavar="FILE", help="receipt.json of the review")
    p.add_argument("--slice", default="", metavar="ID", help="slice id")
    p.add_argument("--slice-file", default="", metavar="FILE", help="slice.json that the branch ships under")
    p.add_argument("--action", default="create", choices=("create", "update"), help="what happens to the pull request")
    p.add_argument("--pr", default=None, metavar="N", help="number of the pull request")
    p.add_argument(
        "--gates-status", default="none_declared", choices=GATES_STATUSES,
        help="what `evidence --report-status` has said of the acceptance gates; it is noted down in the token",
    )

    text = "Print the token of a commit, or exit 1 and say why there is no valid one."
    p = finish(commands.add_parser("verify", help=text, description=text), _cmd_verify)
    p.add_argument("--sha", required=True, help="commit that is to be pushed")
    p.add_argument("--tree", default=None, help="tree that the token has to be for")
    p.add_argument("--branch", default=None, help="branch that the token has to be for")
    p.add_argument("--consume", action="store_true", help="use the token up")

    text = "Remove the tokens that have expired, or that of one commit."
    p = finish(commands.add_parser("prune", help=text, description=text), _cmd_prune)
    p.add_argument("--sha", default=None, help="commit whose token is removed, whether it has expired or not")
    return parser


def main(argv: list) -> int:
    """`argv` begins with the name of the subcommand. circuit-breaker.py turns what is raised here into its exit code."""
    try:
        args = _parser(argv[0]).parse_args(argv[1:])
    except SystemExit as exc:  # --help, or a wrong call
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else EX_USAGE)
    return args.handler(args)


if __name__ == "__main__":
    sys.stderr.write("ERROR: call circuit-breaker.py push-token, install-hooks or pre-push\n")
    sys.exit(64)
