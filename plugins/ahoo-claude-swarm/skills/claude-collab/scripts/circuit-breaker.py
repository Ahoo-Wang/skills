#!/usr/bin/env python3
"""Auto-trigger circuit breaker and T2 to T4 complexity routing guard for claude-run.sh.

`preflight` decides before a paid run whether the role may start, `record` feeds the outcome back into
the state machine, and the other subcommands inspect or resolve what is stored.

State lives in `$GITDIR/collab/` (shared by all linked worktrees, impossible to commit):
  breakers/_repo.json            breaker of the whole repository (CLI integrity; cleared by doctor.sh)
  breakers/<slug>-<hash>.json    one file per scope (branch, else slice, else session)
  slices/<id>.json               slice contracts, written by `slice-init`
  sessions/<session>             the role of a session, written by claude-run.sh before it starts one
  evidence/<tree>-<gate>-<cmd>.json
                                 what an acceptance gate said about a tree, with its output in the .log beside it
  critics/<id>.json              what a second model said about a tree, with its report in the .report beside it;
                                 written once and never replaced
  .prodfp/leases/<pid>.json      an implement run that is at work, for the hooks
  .prodfp/contracts/<id>.json    the worktree in which a T3/T4 contract was written, for a branch that gets renamed
  .tickets/<nonce>               a run that preflight has let start and that `record` has not counted yet
  telemetry/breaker_events.jsonl every transition

An isolated review tree names the $GITDIR of its author in `collab-gitdir`; that one counts for it.
Writers take breakers/.lock; every JSON file is replaced atomically, so readers take no lock.

Exit codes:
  0  - allowed / recorded / clear / approved
  64 - invalid usage or ambiguous scope
  75 - HOLD (`gate` and `approval`), or the contract of a T3/T4 slice is gone (`active-slice`)
  76 - refused or tripped: do what `required_action` says
  1  - internal error (state not readable, not lockable or not writable); nothing to override; the receipt is
       rejected (`approval`), evidence is missing (`evidence`) or the slice exists already (`slice-init`)

Standard library only (Python 3.9+), and runs under `python3 -B -I -S`. The functions under
"Helpers for hooks" are the interface for breaker-hook.py, which loads this file by its path.
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # before any sibling module is loaded: never leave __pycache__ in the plugin

import json
import os
import re
import time

SCHEMA = 1
TICKET_SCHEMA = 2  # of the ticket that `record` takes: since 2 it says which version of the plugin has issued it
EX_ERROR = 1
EX_USAGE = 64
EX_HOLD = 75
EX_REFUSED = 76

ROLES = ("architect", "review", "rereview", "implement", "audit")
REVIEW_ROLES = ("review", "rereview")
INTEGRITY_STATUSES = ("wrong_model", "tree_modified")
REVIEW_MODEL = "claude-opus-5-6"
REVIEW_EFFORT = "xhigh"
RECEIPT_VERSION = 2

# As in slice-check.py, which is not loaded for every question of a hook.
TIERS = {"T1-trivial": 1, "T2-localized": 2, "T3-cross-file": 3, "T4-high-risk": 4}
TIER_NAMES = {rank: name for name, rank in TIERS.items()}
ROUTED_MIN_TIER = 2  # from this tier on, production code comes from an implement run
# What a slice waits for before its production code is reviewed or shipped, and the run that provides it.
STAGE_ACTION = {"architect_routing": "architect", "tier_routing": "implement"}

# What a stored blocking breaker refuses, by its required_action. Any other action
# (`doctor`, or none for state_corrupt) refuses every role.
REFUSED_ROLES = {
    "implement": ("review", "rereview"),
    "architect": ("implement", "review", "rereview"),
}
ACTION_RANK = {"implement": 1, "architect": 2, "doctor": 3}
LEVEL_RANK = {"directive": 1, "block": 2}

MAX_SESSION_ALIASES = 20
MAX_REVIEW_LOG = 500
MAX_HEADS = 50
MAX_PATCHES = 500  # commits of one change that are looked at for a patch that was rebased
MAX_ADVERSE_CRITICS = 100
MAX_NOTED_FILES = 200  # of a worktree whose production code is noted down with the state of its branch
TICKET_MAX_AGE = 7 * 24 * 3600  # seconds after which nobody records a run any more
SEVERE = ("critical", "high")
MIN_RATIONALE = 20  # characters that a reviewer has to spend on why a finding is closed
MAX_STALLS = 2
# How an implement run ends that was only cut short: the next one goes on with it, and that is no stall yet.
CONTINUATION_STATUSES = ("timeout", "error_max_budget_usd")
MAX_CONTINUATIONS = 3
MAX_IMPLEMENTED = 500  # production files that are noted down behind an implement run
MAX_UNLISTED = 20  # changed files that a reviewer did not list, of which the log keeps the names
MAX_ROUNDS = 3
RED_DIRECTIVE = 1
RED_BLOCK = 2
# Exit codes of a gate that was killed, timed out or never began: red, but no word on the code.
NOT_RED_CODES = (124, 126, 127, 130, 137, 143)
CLI_LOCK_TIMEOUT = 5.0
# The breaker of production code that a shell command has written where the guard would have refused the edit.
SHELL_WRITE_RULE = "shell_write_bypass"

DUAL_CRITIC_MIN_TIER = 2  # from this tier on, a second model has to approve as well
CRITIC_RECORD_VERSION = 1
CRITIC_VERDICTS = ("approved", "changes_requested", "escalate_architecture")
CRITIC_MODEL_RE = re.compile(r"\A[a-z0-9][a-z0-9._:/@+-]{1,79}\Z")
# A second opinion of the family that wrote and reviewed the code is none, and neither is one of nobody in particular.
CRITIC_MODEL_FAMILY = ("claude", "anthropic", "opus", "sonnet", "haiku", "fable")
CRITIC_MODEL_NAMELESS = ("default", "best", "auto", "unknown", "none", "test", "human")
MAX_CRITIC_REPORT = 4 * 1024 * 1024

# Subcommands that push-gate.py implements.
PUSH_GATE_COMMANDS = {
    "push-token": "Issue or check the token that lets one reviewed commit be pushed.",
    "install-hooks": "Install the git hooks that ask for a push token.",
    "pre-push": "Decide on a push, as the pre-push hook of git.",
}

SCRIPT_PATH = os.path.abspath(__file__)
SCRIPT_DIR = os.path.dirname(SCRIPT_PATH)
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(SCRIPT_DIR)))


class UsageError(Exception):
    """Wrong call; exit 64."""


class StateUnavailable(Exception):
    """The breaker state could not be locked or written; exit 1."""


# --------------------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------------------


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _warn(text: str) -> None:
    sys.stderr.write(text.rstrip("\n") + "\n")


def _clone(value):
    return json.loads(json.dumps(value))


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
            return f.read()
    except OSError:
        return ""


def _is_synthetic() -> bool:
    return os.environ.get("AHOO_SWARM_NO_TELEMETRY", "0") == "1"


def norm_branch(name) -> str:
    """Short branch name: without refs/heads/, refs/remotes/origin/ or origin/."""
    b = name.strip() if isinstance(name, str) else ""
    for prefix in ("refs/heads/", "refs/remotes/origin/", "origin/"):
        if b.startswith(prefix):
            return b[len(prefix) :]
    return b


def tier_rank(tier) -> int:
    """1 to 4 for the four names of a tier. Anything else that a slice says is as strict as the highest one.

    None means that there is no slice file to ask, which decides nothing (0).
    """
    if tier is None:
        return 0
    return TIERS.get(tier, 4) if isinstance(tier, str) else 4


def _is_real(object_id) -> bool:
    """Whether a tree or patch id of a receipt names something, and does not only say why there is none."""
    return isinstance(object_id, str) and object_id not in ("", "empty", "unbound", "no-head", "non-git")


def _is_full_sha(value) -> bool:
    return isinstance(value, str) and re.match(r"\A[0-9a-f]{40,64}\Z", value) is not None


# They point git elsewhere, make it read other commits than those that it stores, or change what `git diff` prints
# whatever its flags are.
_GIT_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_DIFF_OPTS", "GIT_EXTERNAL_DIFF",
    "GIT_REPLACE_REF_BASE", "GIT_GRAFT_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR",
    "GIT_SHALLOW_FILE",
)


def _git_env(extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env.update(extra or {})
    return env


def _git(
    cwd: str, *args: str, data: bytes | None = None, timeout: int = 60, extra_env: dict | None = None
) -> bytes | None:
    """Output of a git command that reads `data`, or None when it failed."""
    import subprocess

    env = _git_env(extra_env)
    source = {"stdin": subprocess.DEVNULL} if data is None else {"input": data}
    try:
        proc = subprocess.run(
            ["git", "-C", cwd or ".", "-c", "core.quotePath=false", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=timeout,
            **source,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _git_line(cwd: str, *args: str) -> str:
    out = _git(cwd, *args)
    return out.decode("utf-8", "surrogateescape").strip() if out else ""


def atomic_write_json(path: str, obj, mode: int = 0o666) -> None:
    atomic_write(path, (json.dumps(obj, indent=2) + "\n").encode("utf-8"), mode)


def atomic_write(path: str, data: bytes, mode: int = 0o666) -> None:
    """Replace `path` by way of a synced temporary file in the same directory.

    Any other `mode` than the default holds exactly, whatever the umask is, and before the first byte is written.
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory, ".tmp-%d-%d-%s" % (os.getpid(), time.time_ns(), os.path.basename(path)))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            if mode != 0o666:
                os.fchmod(f.fileno(), mode)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------------------------------
# Git context without a git process (hooks run this on every tool call)
# --------------------------------------------------------------------------------------------------


def resolve_git_context(start_path: str) -> dict | None:
    """Find the worktree that holds `start_path` (which need not exist).

    Returns {worktree_root, git_dir, git_common_dir, branch}, or None outside of a repository.
    `git_dir` belongs to this worktree alone; `git_common_dir` is the $GITDIR that holds `collab/`, which for an
    isolated review tree is that of its author.
    `branch` is "" on a detached HEAD, unless review-tree.sh has left a `collab-branch` there.
    """
    cur = os.path.realpath(start_path or ".")
    while True:
        dot = os.path.join(cur, ".git")
        git_dir = ""
        if os.path.isdir(dot):
            if os.path.lexists(os.path.join(dot, "HEAD")):
                git_dir = os.path.realpath(dot)
        elif os.path.isfile(dot):
            text = _read_text(dot).strip()
            if text.startswith("gitdir:"):
                git_dir = os.path.realpath(os.path.join(cur, text[len("gitdir:") :].strip()))
        if git_dir:
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent
    return context_of_git_dir(git_dir, cur)


def context_of_git_dir(git_dir: str, worktree_root: str) -> dict:
    """The context of a git directory that is known already, as `git --git-dir` names it."""
    git_dir = os.path.realpath(git_dir)
    branch = ""
    head = _read_text(os.path.join(git_dir, "HEAD")).strip()
    if head.startswith("ref:"):
        ref = head[len("ref:") :].strip()
        # With the reftable format the file HEAD is a stub, and only git knows the branch.
        branch = _git_line(worktree_root, "branch", "--show-current") if ref == "refs/heads/.invalid" else norm_branch(ref)
    if not branch:
        branch = norm_branch(_read_text(os.path.join(git_dir, "collab-branch")))
    return {
        "worktree_root": worktree_root,
        "git_dir": git_dir,
        "git_common_dir": _common_dir(git_dir),
        "branch": branch,
    }


def _author_dir(git_dir: str) -> str:
    """The $GITDIR of the author, when review-tree.sh has made this repository to review a copy in; else ""."""
    author = _read_text(os.path.join(git_dir, "collab-gitdir")).strip()
    return os.path.realpath(author) if os.path.isabs(author) and os.path.isdir(author) else ""


def _common_dir(git_dir: str) -> str:
    author = _author_dir(git_dir)
    if author:
        return author
    rel = _read_text(os.path.join(git_dir, "commondir")).strip()
    return os.path.realpath(os.path.join(git_dir, rel)) if rel else os.path.realpath(git_dir)


def _list_names(directory: str, suffix: str = "") -> list[str]:
    try:
        return sorted(n for n in os.listdir(directory) if not n.startswith(".") and n.endswith(suffix))
    except OSError:
        return []


def _activity_names(git_common_dir: str) -> list[str]:
    """What lies in `collab/`.

    A directory that is there and that nobody can read is no empty one: it stands for activity itself.
    """
    try:
        names = os.listdir(os.path.join(git_common_dir, "collab"))
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError:
        return ["<unreadable>"]
    return sorted(name for name in names if not name.startswith("."))


def has_swarm_state(git_common_dir: str) -> bool:
    """Whether this repository takes part in the collaboration at all (cheap first question of a hook)."""
    return bool(_activity_names(git_common_dir))


def swarm_active(git_common_dir: str, own_run: str = "") -> bool:
    """has_swarm_state(), but for the output directory of the run that asks: it alone is no collaboration yet."""
    collab = os.path.join(git_common_dir, "collab")
    for name in _activity_names(git_common_dir):
        if name != "runs" or not own_run:
            return True
        runs = os.path.join(collab, name)
        if any(os.path.realpath(os.path.join(runs, n)) != os.path.realpath(own_run) for n in _list_names(runs)):
            return True
    return False


def has_slices_or_claims(git_common_dir: str) -> bool:
    """Whether a slice contract or a hotspot claim exists."""
    collab = os.path.join(git_common_dir, "collab")
    return bool(_list_names(os.path.join(collab, "slices"), ".json") or _list_names(os.path.join(collab, "claims")))


def _is_reftable(git_common_dir: str) -> bool:
    """Whether only git can read the refs of this repository."""
    return os.path.isdir(os.path.join(git_common_dir, "reftable"))


def _resolve_ref(git_common_dir: str, ref: str) -> str:
    """The commit that a full ref name leads to, read from its file or from packed-refs; "" when there is none.

    Only of a reftable git has to be asked.
    """
    for _ in range(5):  # a symbolic ref, like origin/HEAD, leads to another one
        if not ref.startswith("refs/") or "/../" in ref:
            return ""
        if _is_reftable(git_common_dir):
            return _git_line(git_common_dir, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
        text = _read_text(os.path.join(git_common_dir, ref)).strip()
        if not text:
            for line in _read_text(os.path.join(git_common_dir, "packed-refs")).splitlines():
                sha, _, name = line.partition(" ")
                if name == ref:
                    text = sha
                    break
        if not text.startswith("ref:"):
            return text if _is_full_sha(text) else ""
        ref = text[len("ref:") :].strip()
    return ""


def _symbolic_target(git_common_dir: str, ref: str) -> str:
    """The full name of the ref that a symbolic one, like origin/HEAD, leads to; "" when it is none."""
    if _is_reftable(git_common_dir):
        return _git_line(git_common_dir, "symbolic-ref", "--quiet", ref)
    text = _read_text(os.path.join(git_common_dir, ref)).strip()
    return text[len("ref:") :].strip() if text.startswith("ref:") else ""


def _has_replace_or_grafts(gitdir: str) -> str:
    """"replace_refs" or "grafts" when git may show another history here than the one that is pushed; else "".

    Nothing in here reads by way of them, but the reviewer and the user do. What cannot be read counts as there.
    """
    import stat

    try:
        info = os.lstat(os.path.join(gitdir, "info", "grafts"))
        if not stat.S_ISREG(info.st_mode) or info.st_size > 0:
            return "grafts"
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError:
        return "grafts"

    if _is_reftable(gitdir):
        return "" if _git(gitdir, "for-each-ref", "--count=1", "refs/replace") == b"" else "replace_refs"

    def failed(exc: OSError) -> None:
        raise exc

    directory = os.path.join(gitdir, "refs", "replace")
    try:
        if os.path.lexists(directory):
            for place, inner, files in os.walk(directory, onerror=failed):
                if files or any(os.path.islink(os.path.join(place, name)) for name in inner):
                    return "replace_refs"
        with open(os.path.join(gitdir, "packed-refs"), "rb") as f:
            if any(b" refs/replace/" in line for line in f):
                return "replace_refs"
    except FileNotFoundError:
        pass  # nothing is packed
    except OSError:
        return "replace_refs"
    return ""


def _replace_text(what: str) -> str:
    """What to say of a finding of _has_replace_or_grafts()."""
    where = "refs/replace/* holds replace refs" if what == "replace_refs" else "info/grafts is not empty"
    return where + ", so git may show another history than the one that is pushed; the user has to remove that first"


def _has_shadowed_origin_ref(gitdir: str, base: str) -> str:
    """The local branch or tag that git takes for `origin/<base>` before the remote-tracking branch of that name, or ""."""
    short = norm_branch(base)
    if not short or short.startswith("-") or _is_full_sha(short):
        return ""
    names = ("refs/heads/origin/" + short, "refs/tags/origin/" + short)
    return next((ref for ref in names if _resolve_ref(gitdir, ref)), "")


def _shadow_text(ref: str) -> str:
    """What to say of a finding of _has_shadowed_origin_ref()."""
    short = ref.split("/", 2)[2]
    return "%s shadows refs/remotes/%s; rename or delete that local ref first" % (ref, short)


def _remote_name(ref: str) -> str:
    """`origin/x` as the remote-tracking branch that it means. By the short name, git finds a local branch or tag first."""
    return "refs/remotes/" + ref if ref.startswith("origin/") else ref


def _checkout_head(ctx: dict) -> str:
    """The commit that is checked out, as a rule without a git process; "" before the first one."""
    text = _read_text(os.path.join(ctx["git_dir"], "HEAD")).strip()
    if _is_full_sha(text):
        return text
    rel = _read_text(os.path.join(ctx["git_dir"], "commondir")).strip()
    refs = os.path.realpath(os.path.join(ctx["git_dir"], rel)) if rel else ctx["git_dir"]
    found = _resolve_ref(refs, text[len("ref:") :].strip()) if text.startswith("ref:") else ""
    return found or _git_line(ctx["worktree_root"], "rev-parse", "--verify", "--quiet", "HEAD")


def _commit_of_tree(git_common_dir: str, branch: str, tree) -> str:
    """The newest commit of a branch that has this very tree, or ""."""
    if not branch or not _is_full_sha(tree):
        return ""
    log = ("log", "--no-show-signature", "-n", "200", "--format=%H %T", "refs/heads/" + branch, "--")
    for line in _git_line(git_common_dir, *log).splitlines():
        sha, _, found = line.strip().partition(" ")
        if found == tree and _is_full_sha(sha):
            return sha
    return ""


def _work_commit(git_common_dir: str, cwd: str) -> str:
    """The commit that `cwd` is on, when it is a checkout of this repository; else "".

    The commit of an isolated review tree is a neutral one, which no branch ever has. There it is the one of the author
    with the same tree.
    """
    ctx = resolve_git_context(cwd) if cwd else None
    if ctx is None or ctx["git_common_dir"] != os.path.realpath(git_common_dir):
        return ""
    if not _author_dir(ctx["git_dir"]):
        return _checkout_head(ctx)
    tree = _git_line(ctx["worktree_root"], "rev-parse", "--verify", "--quiet", "HEAD^{tree}")
    return _commit_of_tree(ctx["git_common_dir"], ctx["branch"], tree)


# --------------------------------------------------------------------------------------------------
# Production or test: the path classifier
# --------------------------------------------------------------------------------------------------

# Configuration that decides what is built, shipped, allowed or guarded. It is changed as production code is, although
# its extension is that of data. Each rule looks at a path in small letters.
SENSITIVE_RULES = (
    (
        "ci",
        re.compile(
            r"\A\.github/(?:workflows|actions)/.+|\A\.(?:gitea|forgejo)/workflows/.+|\A\.circleci/.+"
            r"|\A\.gitlab-ci\.ya?ml\Z|\Aazure-pipelines\.ya?ml\Z|(?:\A|/)jenkinsfile\Z",
            re.DOTALL,
        ),
    ),
    (
        "build",
        re.compile(
            r"(?:\A|/)(?:package\.json|pnpm-workspace\.yaml|pom\.xml|cargo\.toml|pyproject\.toml|go\.mod"
            r"|libs\.versions\.toml|(?:gnu)?makefile|(?:build|settings)\.gradle(?:\.kts)?|dockerfile(?:\.[\w-]+)?"
            r"|[\w.-]+\.dockerfile|containerfile|(?:docker-)?compose[\w.-]*\.ya?ml)\Z"
        ),
    ),
    ("infra", re.compile(r"\.(?:tf|tfvars)\Z|(?:\A|/)(?:k8s|helm)/.+", re.DOTALL)),
    (
        "control",
        re.compile(
            r"(?:\A|/)(?:hooks\.json|\.mcp\.json|schemas/.+\.(?:json|jsonc|ya?ml|toml|xsd|avsc)"
            r"|\.[\w-]+-plugin/[^/]+\.json|\.claude/settings[\w.-]*\.json)\Z",
            re.DOTALL,
        ),
    ),
    ("security", re.compile(r"(?:\A|/)codeowners\Z|\.(?:rego|cedar)\Z")),
)
# security.yml, app-auth.json and rbac.prod.toml, but neither author.json nor retry-policy.yaml.
SECURITY_CONFIG_RE = re.compile(
    r"\A(?:[\w.-]*[._-])?(?:security|auth|authn|authz|oauth2?|oidc|saml|rbac|acl|iam|permissions?|cors|csp)"
    r"(?:[._-][\w.-]*)?\.(?:json|jsonc|json5|ya?ml|toml|xml|properties|conf|ini|cfg)\Z"
)
# Of these, what a forge or a tool reads at this very place of the repository, whatever the file is called. deploy.test.yml
# is a workflow like any other, and no test.
ALWAYS_LIVE_RE = re.compile(
    r"\A\.github/(?:workflows|actions)/.+|\A\.(?:gitea|forgejo)/workflows/.+|\A\.circleci/.+"
    r"|\A\.gitlab-ci\.ya?ml\Z|\Aazure-pipelines\.ya?ml\Z|\A(?:\.github/)?codeowners\Z|\A\.claude/settings[\w.-]*\.json\Z",
    re.DOTALL,
)
TRANSLATION_DIRS = frozenset("locales locale i18n l10n lang langs translations".split())
DOCUMENT_EXTENSIONS = frozenset("md mdx markdown rst adoc txt png jpg jpeg gif svg webp".split())


def _lower_extension(lower: str) -> str:
    """The extension of a file name in small letters; "" for .gitignore, which has none."""
    return lower.rpartition(".")[2] if "." in lower.lstrip(".") else ""


def _rule_path(rel: str) -> str:
    """A path of the worktree as the rules of sensitive configuration look at it: in small letters, without a leading ./"""
    path = rel.lower()
    while path.startswith("./"):
        path = path[2:]
    return path


def sensitive_kind(rel: str) -> str:
    """What kind of sensitive configuration a path of the worktree is: ci, build, infra, control, security, or ""."""
    path = _rule_path(rel)
    *directories, base = path.split("/")
    if _lower_extension(base) in DOCUMENT_EXTENSIONS:
        return ""
    for kind, rule in SENSITIVE_RULES:
        if rule.search(path):
            return kind
    if SECURITY_CONFIG_RE.match(base) and not TRANSLATION_DIRS & set(directories):
        return "security"
    return ""


NON_SOURCE_EXTENSIONS = frozenset(
    # Documents, then data and configuration, lock files, and images, fonts and other assets.
    "md mdx markdown rst adoc asciidoc txt pdf log "
    "json jsonc json5 jsonl ndjson yaml yml toml xml ini cfg conf properties plist csv tsv "
    "lock lockfile sum mod "
    "png jpg jpeg gif svg webp ico bmp tiff avif woff woff2 ttf otf eot mp3 mp4 webm wav".split()
)
NON_SOURCE_NAMES = frozenset(
    "license licence notice readme changelog authors contributing copying codeowners .git .env .ds_store "
    ".gitattributes .gitmodules .gitkeep .editorconfig .mailmap .tool-versions .python-version .node-version "
    "gradlew gradlew.bat mvnw mvnw.cmd gemfile gemfile.lock".split()
)
# LICENSE-APACHE, LICENSE.MIT, license-mit and .env.local. But license.ts and license-check.py are code.
NON_SOURCE_NAME_RE = re.compile(r"\A(?:LICEN[CS]E[-.][\w.-]+|licen[cs]e-[\w-]+|\.env\.[\w.-]+)\Z")
BUILD_CONFIG_RE = re.compile(
    r"(?:\.gradle\.kts|\.gradle|\.sbt|\.cmake|\.mk|\.dockerfile"
    r"|\A\.[\w.-]+rc(?:\.[cm]?[jt]s)?|\A\.[\w.-]*ignore"
    r"|\A(?:gnu)?makefile|\Adockerfile(?:\.[\w-]+)?|\Ajenkinsfile)\Z"
)
# `*.config.ts` configures a tool at the root of the repository, or below it when it is named after one.
JS_CONFIG_RE = re.compile(r"\.config\.[cm]?[jt]s\Z")
JS_TOOLS = frozenset(
    "astro babel commitlint craco cypress docusaurus drizzle esbuild eslint gatsby jest karma knip lint-staged metro "
    "next nuxt playwright postcss prettier quasar release remix rolldown rollup rsbuild rspack storybook stylelint "
    "svelte tailwind tsdown tsup turbo typedoc uno unocss vite vitest vue wdio webpack".split()
)
JVM_LAYOUT_RE = re.compile(r"(?:^|/)src/([^/]+)/(?:java|kotlin|scala|groovy|resources)/")
TEST_DIRS = frozenset(
    "test tests __tests__ __mocks__ e2e spec specs fixtures testdata test_data testing".split()
)
TEST_DIR_SUFFIXES = (".tests", ".test", "-test", "-tests", "_test", "_tests")
TEST_NAME_GLOBS = (
    "*.test.* *.spec.* *.tests.* *_test.go *_test.py *_test.rs *_test.rb *_spec.rb test_*.py conftest.py "
    "*Test.kt *Tests.kt *Spec.kt *Test.java *Tests.java *Spec.java *Test.scala *Spec.scala "
    "*Test.groovy *Spec.groovy *Tests.cs *Test.cs *Test.swift *Tests.swift *Test.php *Test.cpp *Test.cc"
).split()
_TEST_NAME_RE = re.compile(
    "|".join("\\A" + ".*".join(re.escape(part) for part in glob.split("*")) + "\\Z" for glob in TEST_NAME_GLOBS)
    + r"|[a-z0-9]IT\.(?:java|kt)\Z",  # UserServiceIT.java, but neither AUDIT.java nor SPLIT.java
    re.DOTALL,
)

_slice_check_module = None


def _slice_check():
    """slice-check.py, loaded only when test_paths or gates have to be read; None when that fails."""
    global _slice_check_module
    if _slice_check_module is None:
        import importlib.util

        try:
            spec = importlib.util.spec_from_file_location("_slice_check", os.path.join(SCRIPT_DIR, "slice-check.py"))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except Exception as exc:  # the caller then treats every path as if test_paths were absent
            _warn("WARNING: slice-check.py cannot be loaded, test_paths are ignored: %s" % exc)
            return None
        _slice_check_module = module
    return _slice_check_module


_change_evidence_module = None


def _change_evidence():
    """change-evidence.py, loaded only when a slice is at stake.

    Raises StateUnavailable when that fails: without it nobody can tell what a change needs.
    """
    global _change_evidence_module
    if _change_evidence_module is None:
        import importlib.util

        path = os.path.join(SCRIPT_DIR, "change-evidence.py")
        try:
            spec = importlib.util.spec_from_file_location("_change_evidence", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except Exception as exc:
            raise StateUnavailable("change-evidence.py cannot be loaded: %s" % exc)
        _change_evidence_module = module
    return _change_evidence_module


def _matches_test_paths(rel: str, test_paths) -> bool:
    patterns = [p for p in (test_paths or []) if isinstance(p, str)]
    module = _slice_check() if patterns else None
    if module is None:
        return False
    for raw in patterns:
        try:
            compiled = module.CompiledPattern(raw, is_forbidden=False)
        except ValueError:
            continue
        # `**`, `*`, `**/*.kt` or `.` would declare the whole repository a test.
        if any(seg and not any(ch in seg for ch in "*?[") for seg in compiled.pat.split("/")) and compiled.matches(rel):
            return True
    return False


def _relative_to(path: str, root: str | None) -> str | None:
    """`path` below `root` ("" for the root itself), or None when it is elsewhere."""
    if not root:
        return None
    for p, r in ((path, os.path.normpath(root)), (os.path.realpath(path), os.path.realpath(root))):
        if p == r:
            return ""
        if p.startswith(r.rstrip("/") + "/"):
            return p[len(r.rstrip("/")) + 1 :]
    return None


def _by_layout(rel: str) -> str:
    """What the place and the name of a file say: jvm_source_set for production, the reason why it is a test, or ""."""
    # JVM source sets are final: src/main/kotlin/app/spec/Spec.kt is production, whatever comes behind them says.
    m = JVM_LAYOUT_RE.search(rel)
    if m:
        source_set = m.group(1).lower()
        is_test = source_set.startswith("test") or source_set.endswith("test") or source_set == "it"
        return "jvm_test_source_set" if is_test else "jvm_source_set"
    for seg in rel.lower().split("/")[:-1]:
        if seg in TEST_DIRS or seg.endswith(TEST_DIR_SUFFIXES):
            return "test_directory"
    return "test_name" if _TEST_NAME_RE.search(os.path.basename(rel)) else ""


def classify_path(
    path: str,
    worktree_root: str | None = None,
    gitdir: str | None = None,
    artifact_dir: str | None = None,
    test_paths: list[str] | None = None,
) -> tuple[bool, str]:
    """(is production source, which step decided). A relative path is relative to `worktree_root`.

    Pass `worktree_root` with an absolute path: without it, directories above the repository count too.
    """
    # 1. Runtime state, artifacts and everything outside of the guarded worktree.
    absolute = os.path.isabs(path)
    full = os.path.normpath(path if absolute else os.path.join(worktree_root or "", path))
    if absolute or worktree_root:
        # A worktree may lie below the git directory (.git/collab/wt/x). What is in it is no runtime state.
        if _relative_to(full, gitdir) is not None and (
            not worktree_root
            or _relative_to(os.path.normpath(worktree_root), gitdir) is None
            or _relative_to(full, worktree_root) is None
        ):
            return False, "gitdir"
        # An artifact directory that contains the worktree would exempt all of it.
        if _relative_to(full, artifact_dir) is not None and (
            not worktree_root or _relative_to(os.path.normpath(worktree_root), artifact_dir) is None
        ):
            return False, "artifact_dir"
    if worktree_root:
        inside = _relative_to(full, worktree_root)
        if inside is None:
            return False, "outside_worktree"
        rel = inside
    else:
        rel = full.lstrip("/")
        if rel == ".." or rel.startswith("../"):
            return False, "outside_worktree"
    base = os.path.basename(rel)
    lower = base.lower()

    # 2. Sensitive configuration, unless it lies among tests or is named like one, and is not live where it is all the same.
    # What a slice declares to be tests does not count here: a contract could take its own workflow out of sight with it.
    layout = _by_layout(rel)
    if sensitive_kind(rel):
        is_live = layout in ("", "jvm_source_set") or bool(ALWAYS_LIVE_RE.search(_rule_path(rel)))
        return (True, "sensitive_config") if is_live else (False, layout)

    # 3. Documents, data, configuration, and build scripts.
    if _lower_extension(lower) in NON_SOURCE_EXTENSIONS or lower in NON_SOURCE_NAMES or NON_SOURCE_NAME_RE.search(base):
        return False, "non_source"
    if BUILD_CONFIG_RE.search(lower):
        return False, "build_config"
    if JS_CONFIG_RE.search(lower) and ("/" not in rel or lower.split(".")[0] in JS_TOOLS):
        return False, "build_config"

    # 4. What the slice declares to be tests.
    if _matches_test_paths(rel, test_paths):
        return False, "test_paths"

    # 5. JVM source sets, then test directories, then the names of test files. Anything else is production.
    return layout in ("", "jvm_source_set"), layout or "production"


def is_production_source(
    path: str,
    worktree_root: str | None = None,
    gitdir: str | None = None,
    artifact_dir: str | None = None,
    test_paths: list[str] | None = None,
) -> bool:
    """Whether a change of `path` is what T2 to T4 slices leave to an `implement` run."""
    return classify_path(path, worktree_root, gitdir, artifact_dir, test_paths)[0]


# --------------------------------------------------------------------------------------------------
# State files
# --------------------------------------------------------------------------------------------------


def _collab(gitdir: str, *parts: str) -> str:
    return os.path.join(gitdir, "collab", *parts)


def _breakers_dir(gitdir: str) -> str:
    return _collab(gitdir, "breakers")


def _repo_path(gitdir: str) -> str:
    return os.path.join(_breakers_dir(gitdir), "_repo.json")


def _scope_file_name(scope_key: str) -> str:
    import hashlib

    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", scope_key).strip("-.")[:60]
    return "%s-%s.json" % (slug, hashlib.sha256(scope_key.encode("utf-8", "surrogateescape")).hexdigest()[:12])


def scope_path(gitdir: str, scope_key: str) -> str:
    return os.path.join(_breakers_dir(gitdir), _scope_file_name(scope_key))


def _fresh_implement() -> dict:
    return {"pending": None, "fix_ok": False, "stalls": 0}


def _fresh_fixes() -> dict:
    """Fix runs in a row whose review was blocked again. A gate that passes says nothing against these."""
    return {"unreviewed": False, "blocked": 0}


def _fresh_tests() -> dict:
    """`head` and `tree`: the commit that passed, and the tree that did when nothing uncommitted was there to help.

    While a hook counts reds (`fp` is set), `head` is the commit of the last one that counted.
    """
    return {"last": None, "reds": 0, "head": None, "tree": None, "fp": None}


def _new_scope_state(scope_key: str) -> dict:
    return {
        "schema": SCHEMA,
        "scope_key": scope_key,
        "aliases": [scope_key],
        "seq": 0,
        "cycle_id": 1,
        "reset_seq": 0,  # how many of the cycles an implement or architect run has begun, and no review
        "implement": _fresh_implement(),
        "continuation": None,  # {count, session_id, status, ts}: implement runs in a row that were only cut short
        "implemented": None,  # {head, files: {path: changed lines}}: the change when an implement run last finished
        "fixes": _fresh_fixes(),
        "rounds": [],
        "tests": _fresh_tests(),
        "slices": {},
        "current_slice": None,
        "findings_ledger": {},  # every blocking finding of this change, until a reviewer has accounted for it
        "review_log": [],  # the newest reviews, whatever cycle they belong to: `approval` reads it
        "session_roles": {},  # the role that each session began with
        # The newest commits that this work was seen on, the last one last: {sha, tree, patch_id, first_seen_ns} or its sha.
        "heads": [],
        # {sha, tree, patch_id, first_seen_ns} of those that it was only cut from: they are the work of another branch.
        "fork_heads": [],
        "lineage": _fresh_lineage(),
        "waivers": [],  # what the user has decided about one tree or patch: override --fresh and --critic
        # {paths: {file: what it was before}, prev_breaker, parked: whether git has more of it} while shell_write_bypass is open
        "shell_writes": None,
        "breaker": None,
        "updated_at": None,
    }


def _fresh_lineage() -> dict:
    """How many subjects were reviewed, and what the code was reworked for first, since a fresh review approved it.

    Such a review leaves `reset_base_sha`, where the change began that it has seen, and what it has ended in
    `prev_rounds` and `prev_rework`: they count again for whoever ships more than that, see _lineage_for().
    """
    return {"rounds": 0, "rework": None}


def _reset_lineage(lineage: dict, base_sha: str) -> dict:
    """The lineage behind a fresh review that approves all of a change which begins at `base_sha`."""
    return {
        "rounds": 0,
        "rework": None,
        "reset_base_sha": base_sha,
        "prev_rework": lineage.get("rework") or lineage.get("prev_rework"),
        "prev_rounds": lineage.get("rounds", 0) + lineage.get("prev_rounds", 0),
    }


def _lineage_for(lineage: dict, is_whole) -> dict:
    """The lineage as it counts for a change, of which `is_whole` tells whether a review from a commit on has seen it all."""
    if not lineage.get("reset_base_sha") or is_whole(lineage["reset_base_sha"]):
        return lineage
    return {
        "rounds": lineage.get("rounds", 0) + lineage.get("prev_rounds", 0),
        "rework": lineage.get("rework") or lineage.get("prev_rework"),
    }


def _new_repo_state() -> dict:
    return {"schema": SCHEMA, "scope_key": "repo", "seq": 0, "breaker": None, "updated_at": None}


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _need(ok: bool, what: str) -> None:
    if not ok:
        raise ValueError("malformed field: " + what)


def _checked_state(data, template: dict) -> dict:
    """Fill in what is missing, and raise ValueError on what this version cannot evaluate."""
    if not isinstance(data, dict):
        raise ValueError("root is not an object")
    if not _is_int(data.get("schema")) or data["schema"] != SCHEMA:
        raise ValueError("unsupported schema %r" % (data.get("schema"),))
    st = dict(template)
    st.update(data)
    _need(isinstance(st["scope_key"], str) and _is_int(st["seq"]), "scope_key or seq")
    br = st["breaker"]
    if br is not None:
        _need(isinstance(br, dict), "breaker")
        _need(br.get("level") in LEVEL_RANK and br.get("required_action") in ACTION_RANK, "breaker level or action")
        _need(_is_int(br.get("trip_seq")), "breaker trip_seq")
        said = br.get("reviewed")
        _need(said is None or (isinstance(said, dict) and isinstance(said.get("sha"), str)), "breaker reviewed")
    if "rounds" not in template:
        return st
    _need(_is_int(st["cycle_id"]) and _is_int(st["reset_seq"]), "cycle_id or reset_seq")
    _need(isinstance(st["aliases"], list) and all(isinstance(a, str) for a in st["aliases"]), "aliases")
    for field in ("implement", "fixes", "tests"):
        _need(isinstance(st[field], dict), field)
        st[field] = dict(template[field], **st[field])
    counters = (st["implement"]["stalls"], st["fixes"]["blocked"], st["tests"]["reds"])
    _need(all(_is_int(n) for n in counters), "counters")
    _need(isinstance(st["slices"], dict) and all(isinstance(s, dict) for s in st["slices"].values()), "slices")
    for asked in (s.get("arch_required") for s in st["slices"].values()):
        _need(asked is None or (isinstance(asked, list) and all(isinstance(r, str) for r in asked)), "arch_required")
    cut, built = st["continuation"], st["implemented"]
    _need(
        cut is None
        or (
            isinstance(cut, dict) and _is_int(cut.get("count"))
            and all(isinstance(cut.get(field), str) for field in ("session_id", "status", "ts"))
        ),
        "continuation",
    )
    _need(
        built is None
        or (
            isinstance(built, dict) and isinstance(built.get("head"), str) and isinstance(built.get("files"), dict)
            and all(lines is None or _is_int(lines) for lines in built["files"].values())
        ),
        "implemented",
    )
    ledger, log, roles = st["findings_ledger"], st["review_log"], st["session_roles"]

    def texts(row, *fields: str) -> bool:
        return isinstance(row, dict) and all(isinstance(row.get(f), str) for f in fields)

    _need(isinstance(ledger, dict) and all(texts(e, "id", "sid", "status") for e in ledger.values()), "findings_ledger")
    _need(isinstance(log, list) and all(texts(row, "session_id", "ts") for row in log), "review_log")
    _need(isinstance(roles, dict) and all(isinstance(r, str) for r in roles.values()), "session_roles")
    _need(isinstance(st["rounds"], list), "rounds")
    for rnd in st["rounds"]:
        _need(isinstance(rnd, dict) and isinstance(rnd.get("reviews"), dict) and "subject" in rnd, "round")
        for review in rnd["reviews"].values():
            _need(isinstance(review, dict) and isinstance(review.get("blockers"), list), "review")
            _need(all(isinstance(b, dict) and "id" in b and "file" in b for b in review["blockers"]), "blockers")
    if "findings_ledger" not in data and st["rounds"] and not converged(st["rounds"][-1]):
        st["findings_ledger"] = _seeded_ledger(st["rounds"])
    for field in ("heads", "fork_heads"):
        _need(isinstance(st[field], list) and all(isinstance(h, str) or texts(h, "sha") for h in st[field]), field)
    critics = st.get("adverse_critics", [])
    _need(isinstance(critics, list) and all(texts(c, "id", "head_sha") for c in critics), "adverse_critics")
    _need(isinstance(st["waivers"], list) and all(isinstance(w, dict) for w in st["waivers"]), "waivers")
    _need(st["shell_writes"] is None or isinstance(st["shell_writes"], dict), "shell_writes")
    _need(st.get("dirty") is None or isinstance(st["dirty"], dict), "dirty")
    if "lineage" not in data:
        st["lineage"] = _seeded_lineage(st)
    _need(isinstance(st["lineage"], dict), "lineage")
    st["lineage"] = dict(_fresh_lineage(), **st["lineage"])
    for rounds, rework in (("rounds", "rework"), ("prev_rounds", "prev_rework")):
        why = st["lineage"].get(rework)
        _need(_is_int(st["lineage"].get(rounds, 0)) and (why is None or isinstance(why, str)), "lineage")
    return st


def _seeded_lineage(st: dict) -> dict:
    """The lineage of a state that a version without one has written: whatever looks like rework counts as such."""
    reworked = (
        len(st["rounds"]) >= 2
        or any(map(_is_adverse, st["review_log"]))
        or bool(st["implement"]["fix_ok"])
        or st["fixes"]["blocked"] > 0
    )
    return {"rounds": len(st["rounds"]), "rework": "legacy" if reworked else None}


def _seeded_ledger(rounds: list) -> dict:
    """The ledger of a state that a version without one has written: what blocked its last round is still open."""
    ledger: dict = {}
    for sid, review in sorted(rounds[-1]["reviews"].items()):
        seen: dict = {}
        for b in review["blockers"]:
            fid = _numbered_id(seen, str(b["id"]))
            ledger[_opening_key(ledger, sid, fid)] = {
                "id": fid, "sid": sid, "status": "open", "severity": None,
                "file": b["file"] if isinstance(b["file"], str) else "",
                "reason": None, "held": None, "closed_by": None,
                "round": len(rounds), "tree": rounds[-1].get("subject"),
                "patch_id": None, "head_sha": None, "receipt": review.get("receipt"),
            }
    return ledger


def _load_entry(path: str, template: dict) -> dict:
    """{path, state, corrupt, scope_key}: `state` is None when the file is missing or corrupt."""
    entry = {"path": path, "state": None, "corrupt": None, "scope_key": template["scope_key"]}
    raw = b""
    try:
        with open(path, "rb") as f:
            raw = f.read()
        entry["state"] = _checked_state(json.loads(raw.decode("utf-8")), template)
        entry["scope_key"] = entry["state"]["scope_key"]
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RecursionError) as exc:
        entry["corrupt"] = "%s" % (exc or type(exc).__name__)
        if template["scope_key"] != "repo":
            # Name the scope if the file still says which one it is; its name holds the hash to check that.
            m = re.search(r'"scope_key"\s*:\s*("(?:[^"\\]|\\.)*")', raw.decode("utf-8", "replace"))
            try:
                key = json.loads(m.group(1)) if m else ""
            except ValueError:
                key = ""
            name = os.path.basename(path)
            entry["scope_key"] = key if key and _scope_file_name(key) == name else "file:" + name
    return entry


def _load_repo(gitdir: str) -> dict:
    return _load_entry(_repo_path(gitdir), _new_repo_state())


def _load_scopes(gitdir: str) -> list[dict]:
    directory = _breakers_dir(gitdir)
    names = [n for n in _list_names(directory, ".json") if not n.startswith("_")]
    return [_load_entry(os.path.join(directory, n), _new_scope_state("")) for n in names]


def _entry_at(entries: list[dict], path: str) -> dict | None:
    return next((e for e in entries if e["path"] == path), None)


class _Lock:
    """Exclusive lock over all breaker files of a repository, held for a few milliseconds."""

    def __init__(self, gitdir: str, timeout: float) -> None:
        self.gitdir, self.timeout, self.fd = gitdir, timeout, -1

    def __enter__(self) -> "_Lock":
        import fcntl

        path = os.path.join(_breakers_dir(self.gitdir), ".lock")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            self.fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
        except OSError as exc:
            raise StateUnavailable("cannot open breaker lock: %s" % exc)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except (BlockingIOError, InterruptedError):
                if time.monotonic() >= deadline:
                    os.close(self.fd)
                    raise StateUnavailable("breaker lock is held by another process (waited %.1fs)" % self.timeout)
                time.sleep(0.02)
            except OSError as exc:
                os.close(self.fd)
                raise StateUnavailable("cannot lock breaker state: %s" % exc)

    def __exit__(self, *_exc) -> None:
        os.close(self.fd)  # closing releases the lock


def _save_state(path: str, st: dict, loaded_seq: int) -> None:
    """Write one revision: `seq` grows by exactly one, which trip() may have done already."""
    if st["seq"] == loaded_seq:
        st["seq"] += 1
    st["updated_at"] = _now()
    try:
        atomic_write_json(path, st)
    except OSError as exc:
        raise StateUnavailable("cannot write breaker state: %s" % exc)


# --------------------------------------------------------------------------------------------------
# Telemetry
# --------------------------------------------------------------------------------------------------


def _plugin_version() -> str:
    for rel in ("plugin.json", ".antigravity-plugin/plugin.json", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json"):
        text = _read_text(os.path.join(PLUGIN_ROOT, rel))
        if text:
            try:
                return str(json.loads(text).get("version") or "unknown")
            except (ValueError, AttributeError):
                return "unknown"
    return "unknown"


def _repo_name(gitdir: str) -> str:
    return os.path.basename(os.path.dirname(gitdir.rstrip("/")))


def _redact_paths(text: str) -> str:
    text = re.sub(r"\S*[/\\]\S*", "<path>", text)
    return re.sub(r"[\w-]+(?:\.[\w-]+)*\.[A-Za-z][A-Za-z0-9]{0,9}\b", "<path>", text)


def _append_line(path: str, line: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
    try:
        os.write(fd, line.encode("utf-8") + b"\n")
    finally:
        os.close(fd)


def _event(event: str, scope_key: str, actor: str, reason: str = "", info: dict | None = None, seq: int = 0) -> dict:
    info = info or {}
    return {
        "event": event,
        "scope_key": scope_key,
        "rule": info.get("rule"),
        "required_action": info.get("required_action"),
        "round": info.get("round") or 0,
        "seq": seq,
        "actor": actor,
        "reason": reason,
    }


def _is_temp_path(path: str) -> bool:
    """Whether a path lies in a directory for temporary files. The same as is_temp_path in telemetry.py."""
    import tempfile

    bases = ["/tmp", "/private/tmp", "/var/folders", "/private/var/folders", os.environ.get("TMPDIR") or ""]
    try:
        found = tempfile.gettempdir()
        if os.path.realpath(found) != os.path.realpath(os.getcwd()):  # its last resort, which is no such directory
            bases.append(found)
    except OSError:
        pass
    real = os.path.realpath(path)
    for base in (os.path.realpath(base) for base in bases if base):
        if real == base or real.startswith(base + os.sep):
            return True
    return False


def _mirror_dir(gitdir: str) -> str:
    """Where the events of all repositories go, or nothing: AHOO_SWARM_STATE_DIR as it is, also when it is empty, else HOME.

    A repository among temporary files is a test or a scratch copy, and has no business in the HOME of a user.
    """
    if "AHOO_SWARM_STATE_DIR" in os.environ:
        return os.environ["AHOO_SWARM_STATE_DIR"]
    home = os.environ.get("HOME") or ""
    if not home or (_is_temp_path(gitdir) and not _is_temp_path(home)):
        return ""
    return os.path.join(home, ".gemini/config/state/ahoo-claude-swarm")


def _log_event(gitdir: str, ev: dict, must: bool = False) -> None:
    """Append to the ledger of the repository, then mirror it, without paths, to the global one.

    Best effort, except with `must`: then a ledger that cannot be written raises StateUnavailable.
    A synthetic run leaves no event, except with `must`: that one is put on record here, and is mirrored nowhere.
    """
    is_synthetic = _is_synthetic()
    if is_synthetic and not must:
        return
    row = {
        "ts": _now(),
        "plugin_version": _plugin_version(),
        "repo": _repo_name(gitdir),
        "scope_key": ev["scope_key"],
        "event": ev["event"],
        "rule": ev["rule"],
        "required_action": ev["required_action"],
        "round": ev["round"],
        "seq": ev["seq"],
        "actor": ev["actor"],
        "reason": ev["reason"],
    }
    try:
        _append_line(_collab(gitdir, "telemetry", "breaker_events.jsonl"), json.dumps(row))
    except OSError as exc:
        if must:
            raise StateUnavailable("cannot write breaker telemetry: %s" % exc)
        _warn("WARNING: breaker event not logged: %s" % exc)
    state_dir = "" if is_synthetic else _mirror_dir(gitdir)
    if not state_dir:
        return
    row["reason"] = _redact_paths(row["reason"])
    if row["scope_key"].startswith("file:"):
        row["scope_key"] = "unknown"
    try:
        _append_line(os.path.join(state_dir, "breaker_events.jsonl"), json.dumps(row))
    except OSError:
        pass


# --------------------------------------------------------------------------------------------------
# State machine
# --------------------------------------------------------------------------------------------------


def converged(rnd: dict) -> bool:
    """Every review of the round approved, and none has an open blocker. A review without -s never does."""
    return bool(rnd["reviews"]) and all(
        r.get("verdict") == "approved" and not r["blockers"] for r in rnd["reviews"].values()
    )


def open_blockers(rnd: dict) -> list[tuple[str, dict]]:
    return [(sid, b) for sid, r in rnd["reviews"].items() for b in r["blockers"]]


def regressed(prev: dict, cur: dict) -> str | None:
    """Why the second round is no progress over the first one, or None."""
    p, c = open_blockers(prev), open_blockers(cur)
    if not c:
        return None
    if len(c) >= len(p):
        return "round2_no_progress"
    files = {b["file"] for _, b in p if b["file"]}  # two findings that name no file are not in the same one

    def introduced(sid: str, b: dict) -> bool:
        old = prev["reviews"].get(sid)
        return old is None or b["id"] not in {x["id"] for x in old["blockers"]}

    if 2 * len(c) > len(p) and any(b["file"] in files and introduced(sid, b) for sid, b in c):
        return "round2_same_file"
    return None


def route(st: dict, rule: str) -> str:
    """Who has to act: the architect when the design is in question or an `implement` fix did not help."""
    if rule in ("escalate_architecture", "implement_stall") or st["implement"]["fix_ok"]:
        return "architect"
    return "implement"


def trip(
    st: dict, rule: str, action: str, level: str, reason: str = "", receipt: str | None = None,
    head_sha: str | None = None, where: str = "", reviewed: bool = False,
) -> dict:
    """Open the breaker, or tighten an open one. Neither its level nor its action is ever lowered.

    `head_sha` is the commit that it is about: whatever carries that one is held as well, on any other branch, also when
    it was amended or rebased meanwhile. For that its tree and its patch are noted down, which git tells in `where`.
    `reviewed` says that a review of that very commit has tripped it, and not a run that failed.
    """
    st["seq"] += 1
    rounds = st.get("rounds") or []
    about = _described([*(st.get("heads") or []), *(st.get("fork_heads") or [])], head_sha, where) if _is_full_sha(head_sha) else {}
    new = {
        "rule": rule,
        "required_action": action,
        "level": level,
        "round": len(rounds),
        "open_blocking": len(open_blockers(rounds[-1])) if rounds else 0,
        "trip_seq": st["seq"],
        "opened_at": _now(),
        "receipt": receipt,
        "reason": reason or rule,
        "head_sha": about.get("sha"),
        "head_tree": about.get("tree") or None,
        "head_patch_id": about.get("patch_id") or None,
    }
    if reviewed and about and about["sha"] in _fork_head_keys(st)[0]:
        new["reviewed"] = about  # said of a commit that this work was only cut from, and it stays said of that one
    old = st["breaker"]
    if old is not None:
        if old.get("reviewed") and not new.get("reviewed"):
            new["reviewed"] = old["reviewed"]
        plain = dict(new)
        new["opened_at"] = old.get("opened_at") or new["opened_at"]
        if not new["head_sha"]:
            new.update({field: old.get(field) for field in ("head_sha", "head_tree", "head_patch_id")})
        if LEVEL_RANK[old["level"]] > LEVEL_RANK[level]:
            new["level"] = old["level"]
        if ACTION_RANK[old["required_action"]] > ACTION_RANK[action]:
            # The rule has to explain the action that is still required.
            for field in ("required_action", "rule", "reason", "receipt"):
                new[field] = old.get(field)
            if new["rule"] == SHELL_WRITE_RULE and rule != SHELL_WRITE_RULE:
                for field in ("paths", "baseline_head"):
                    new[field] = old.get(field)
                _keep_behind_shell_writes(st, plain)
    st["breaker"] = new
    return new


def _keep_behind_shell_writes(st: dict, breaker: dict) -> None:
    """Remember a breaker that shell_write_bypass hides, for the time when the files are back to what they were."""
    writes = st.get("shell_writes")
    if not writes:
        return

    def order(b: dict) -> tuple[int, int]:
        return LEVEL_RANK[b["level"]], ACTION_RANK[b["required_action"]]

    hidden = writes.get("prev_breaker")
    if hidden is None or order(breaker) >= order(hidden):
        writes["prev_breaker"] = breaker


def _close_breaker(st: dict) -> None:
    """Close the breaker, and forget what a shell has written: whoever resolved the one has answered for the other."""
    st["breaker"] = None
    if "shell_writes" in st:
        st["shell_writes"] = None


def _head_sha(entry) -> str:
    """The commit of an entry of `heads`. Earlier versions wrote nothing else down."""
    sha = entry.get("sha") if isinstance(entry, dict) else entry
    return sha if isinstance(sha, str) else ""


def _head_tree(entry) -> str:
    tree = entry.get("tree") if isinstance(entry, dict) else ""
    return tree if isinstance(tree, str) else ""


def _head_patch_id(entry) -> str:
    patch_id = entry.get("patch_id") if isinstance(entry, dict) else ""
    return patch_id if isinstance(patch_id, str) else ""


def _described(heads: list, sha: str, where: str = "", tree: str = "", patch_id: str = "") -> dict:
    """{sha, tree, patch_id} of a commit, "" for what is unknown: as given, as `heads` knows it or as git says in `where`."""
    known = next((entry for entry in heads if _head_sha(entry) == sha), sha)
    tree, patch_id = tree or _head_tree(known), patch_id or _head_patch_id(known)
    if where and not tree:
        tree = _git_line(where, "rev-parse", "--verify", "--quiet", sha + "^{tree}")
        # Without a tree the commit is not here, and without a patch it has none of its own, like a merge.
        patch_id = patch_id or (next(iter(_commit_patch_ids(where, "--no-walk", sha)), "") if tree else "")
    return {"sha": sha, "tree": tree, "patch_id": patch_id}


def _first_seen(entry) -> int | None:
    """When a scope saw a commit of its `heads` first, in nanoseconds. Earlier versions did not write that down."""
    seen = entry.get("first_seen_ns") if isinstance(entry, dict) else None
    return seen if _is_int(seen) else None


def _fork_head_keys(st: dict) -> tuple[set[str], set[str], set[str]]:
    """(the commits, their trees, their patches) that the work of a scope was only cut from."""
    fork = st.get("fork_heads") or []
    return (
        {_head_sha(head) for head in fork if _is_full_sha(_head_sha(head))},
        {_head_tree(head) for head in fork if _is_real(_head_tree(head))},
        {_head_patch_id(head) for head in fork if _is_real(_head_patch_id(head))},
    )


def _owned_heads(st: dict) -> list:
    """The `heads` of a scope without those that it was only cut from, also when they were rebased since."""
    fork_shas, _, fork_patches = _fork_head_keys(st)
    return [head for head in st["heads"] if _head_sha(head) not in fork_shas and _head_patch_id(head) not in fork_patches]


def _record_fork_head(st: dict, entry: dict) -> None:
    """Remember a commit that this work was only cut from, and since when."""
    known = next((head for head in st.get("fork_heads") or [] if _head_sha(head) == entry["sha"]), None)
    noted = {field: entry.get(field) or "" for field in ("sha", "tree", "patch_id")}
    first_seen = time.time_ns() if known is None else _first_seen(known)
    if first_seen is not None:
        noted["first_seen_ns"] = first_seen
    others = [head for head in st.get("fork_heads") or [] if _head_sha(head) != noted["sha"]]
    st["fork_heads"] = (others + [noted])[-MAX_HEADS:]


def _is_ancestor_of(where: str, sha: str, ref: str) -> bool:
    """Whether `ref` has a commit. What git cannot tell is a no."""
    if not ref or ref.startswith("-"):
        return False
    return _git(where, "merge-base", "--is-ancestor", sha, ref) is not None


def _branch_log(gitdir: str, branch: str) -> list[tuple[str, int, str]]:
    """[(commit, seconds, message)] of the reflog of a local branch, the oldest first; [] without one that can be read."""
    rows = []
    if _is_reftable(gitdir):
        walk = ("log", "--walk-reflogs", "--no-show-signature", "--date=unix", "--format=%H%x09%gd%x09%gs")
        for line in reversed(_git_line(gitdir, *walk, "refs/heads/" + branch, "--").splitlines()):
            sha, _, rest = line.partition("\t")
            selector, _, message = rest.partition("\t")
            rows.append((sha, selector.rpartition("@{")[2].rstrip("}"), message))
    else:
        for line in _read_text(os.path.join(gitdir, "logs", "refs", "heads", branch)).splitlines():
            head, _, message = line.partition("\t")
            fields = head.split()  # <old> <new> <name> <<email>> <seconds> <zone>
            rows.append((fields[1], fields[-2], message) if len(fields) >= 5 else ("", "", ""))
    if not all(_is_full_sha(sha) and seconds.isdigit() for sha, seconds, _ in rows):
        return []  # who cannot read all of it knows nothing
    return [(sha, int(seconds), message) for sha, seconds, message in rows]


def _logged_branches(gitdir: str) -> set[str]:
    """The names of the local branches that have a reflog, found without git. Not for a reftable, which has no such files."""
    top = os.path.join(gitdir, "logs", "refs", "heads")
    return {os.path.join(place, name)[len(top) + 1 :] for place, _, names in os.walk(top) for name in names}


# What the reflog of a branch may say of a commit that was made there, for _is_making() alone. A cherry-pick copies one that
# is there already, also when `git commit` has to finish it.
_AUTHORED_RE = re.compile(r"(?:commit(?! \(cherry-pick\))|revert|rebase|am|merge|pull)\b")


def _is_making(message: str, sha: str) -> bool:
    """Whether a line of a reflog, which has brought a branch to `sha`, says that this commit was made there.

    That a branch was moved to one, as by `git reset`, `git branch -f`, a fast-forward or a rebase onto this very commit,
    does not tell who has made it.
    """
    return bool(_AUTHORED_RE.match(message)) and not message.lower().endswith((": fast-forward", " onto " + sha))


def _was_cut_here(gitdir: str, sha: str, own_branches: set[str]) -> bool:
    """Whether this work was only cut from another local branch at a commit, and has made none of its own since.

    That another branch has the commit proves nothing: `git branch tmp` makes one of any. So the reflogs have to tell. That
    of this branch knows nothing but that it was created at this very commit, and another branch has had it before: it was
    made there, or lay there at an earlier time. What the reflogs do not tell, or not for sure, is a no.
    """
    logs = [_branch_log(gitdir, name) for name in sorted(own_branches) if _resolve_ref(gitdir, "refs/heads/" + name)]
    entries = [entry for log in logs for entry in log]
    if not entries or not all(logs):
        return False
    if any(at != sha or not message.startswith("branch: Created from ") for at, _, message in entries):
        return False
    created = min(seconds for _, seconds, _ in entries)
    from_here = {"branch: Created from " + prefix + name for name in own_branches for prefix in ("", "refs/heads/")}
    listing = _git_line(gitdir, "for-each-ref", "--contains", sha, "--format=%(refname)", "refs/heads")
    for name in sorted({norm_branch(line) for line in listing.splitlines()} - own_branches - {""}):
        for at, seconds, message in _branch_log(gitdir, name):
            if at != sha or message in from_here:
                continue
            # Within one second nobody can tell which of two branches was created first.
            if seconds < created or (seconds == created and _is_making(message, sha)):
                return True
    return False


# A branch that was renamed or copied has the reflog of the other one, and so what was made there.
_MOVED_RE = re.compile(r"Branch: (?:renamed|copied) refs/heads/(\S+) to ")


def _was_made_here(
    gitdir: str, sha: str, own_branches: set[str], their_branches: set[str], logs: dict | None = None, alone: bool = True
) -> bool:
    """Whether the reflogs prove that a commit was made on one of `own_branches`, and that the others only came to it.

    Who records a commit first need not have made it. A branch has made it only when that is how it came to it at first:
    one that was cut or reset there may land there once more, by a rebase that drops what was built since. No line before
    that one may be newer, and the branch has to be there before the others came to it, because GIT_COMMITTER_DATE dates a
    line as one likes. With `alone`, no third branch that is still there may say that it was made there either. What the
    reflogs do not tell is a no. `logs` keeps what was read.
    """
    logs = {} if logs is None else logs

    def log_of(name: str) -> list[tuple[str, int, str]]:
        if name not in logs:
            logs[name] = _branch_log(gitdir, name)
        return logs[name]

    own = [log_of(name) for name in sorted(own_branches)]
    created, made = [], []
    for log in own:
        first = next((n for n, (at, _, _) in enumerate(log) if at == sha), None)
        if first is None:
            continue
        times = [seconds for _, seconds, _ in log[: first + 1]]
        if not _is_making(log[first][2], sha) or times != sorted(times):
            return False
        created.append(times[0])
        made.append(times[-1])
    if not made:
        return False
    theirs = [log_of(name) for name in sorted(their_branches)]
    if not theirs or not all(theirs):
        return False
    moved = (_MOVED_RE.match(message) for log in own for _, _, message in log)
    if any(m is not None and m.group(1) in their_branches for m in moved):
        return False
    came = [(seconds, message) for log in theirs for at, seconds, message in log if at == sha]
    if not came or any(seconds < min(made) or _is_making(message, sha) for seconds, message in came):
        return False
    if max(created) > min(seconds for seconds, _ in came):
        return False
    if not alone:
        return True
    # Hooks ask this on every call, so git runs only where nobody else can read the reflogs.
    is_reftable = _is_reftable(gitdir)
    key = ("contains", sha) if is_reftable else ("logged",)
    if key not in logs:
        if is_reftable:
            listing = _git_line(gitdir, "for-each-ref", "--contains", sha, "--format=%(refname)", "refs/heads")
            logs[key] = {norm_branch(line) for line in listing.splitlines()}
        else:
            logs[key] = _logged_branches(gitdir)
    for name in sorted(logs[key] - own_branches - {""}):
        if any(at == sha and _is_making(message, sha) for at, _, message in log_of(name)):
            if is_reftable or _resolve_ref(gitdir, "refs/heads/" + name):  # a branch that is gone may leave its reflog behind
                return False
    return True


def _is_work_of_another(scopes: list[dict], own_path: str, entry: dict, where: str, own_branches: set[str]) -> bool:
    """Whether another scope has a commit, or its patch, among its work, and has not only recorded it first."""
    sha, patch_id, logs = entry["sha"], entry["patch_id"], {}
    for scope in scopes:
        st = scope["state"]
        if st is None or scope["path"] == own_path:
            continue
        for head in _owned_heads(st):
            if _head_sha(head) != sha and not (_is_real(patch_id) and _head_patch_id(head) == patch_id):
                continue
            # Asked of the commit that they name: what was cherry-picked from there has its patch only.
            if not where or not _was_made_here(where, _head_sha(head), own_branches, _branches_of(st), logs):
                return True
    return False


def _named_base_has(gitdir: str, sha: str, base: str, own_branches: set[str]) -> bool:
    """Whether the base that a run names (-M) has a commit already, and is one that this work can only be cut from.

    That is a remote-tracking branch, or a local one that a remote-tracking branch confirms. Neither a raw commit, nor what
    is counted from another name, nor this very branch is one, and a local branch alone may have been made of the very
    commit that it is to explain. Only where there is no origin that could confirm it, a trunk or a release branch counts
    by itself, unless it was created with that commit.
    """
    if norm_branch(base) in ("", "HEAD", "@") or base.startswith("-"):
        return False

    def full_name(name: str) -> str:
        return _git_line(gitdir, "rev-parse", "--verify", "--quiet", "--symbolic-full-name", _remote_name(name))

    def is_confirmed(full: str) -> bool:
        if not full.startswith("refs/remotes/"):
            return False
        remote, _, short = full[len("refs/remotes/") :].partition("/")
        if not short or short in own_branches or _is_request_ref(short):
            return False
        # The hooks watch over the refs of origin. Those of any other remote need the name of a base branch at least.
        return (remote == "origin" or _is_base_branch(short)) and _is_ancestor_of(gitdir, sha, full)

    full = full_name(base)
    if is_confirmed(full):
        return True
    local = full[len("refs/heads/") :] if full.startswith("refs/heads/") else ""
    if not local or local in own_branches:
        return False
    if any(map(is_confirmed, dict.fromkeys((full_name(local + "@{upstream}"), "refs/remotes/origin/" + local)))):
        return True
    if not _is_base_branch(local) or _git_line(gitdir, "for-each-ref", "--count=1", "refs/remotes/origin"):
        return False
    log = _branch_log(gitdir, local)
    if not log or not _is_ancestor_of(gitdir, sha, full):
        return False
    first, _, message = log[0]
    return message.startswith("commit (initial)") or not _is_ancestor_of(gitdir, sha, first)


# Who sees a commit before this work can have put one of its own on top of it: a run that writes nothing, whoever writes a
# contract, a hook, and a test.
_FORK_ROLES = ("architect", "slice-init", "hook-guard", "test")


def _is_fork_point(
    st: dict, entry: dict, where: str, base: str, other_scopes: list[dict], own_path: str, role: str, own_branches: set[str]
) -> bool:
    """Whether a commit that is not among the `heads` of this scope is one that its work was only cut from.

    So it is when that is noted already, when it is the work of another scope, and when the base of this run has it, as
    _named_base_has() says. What a slice names as its base counts for nothing: a contract could retire itself with it. A
    branch that never ran anything has no scope that could say so. Therefore a commit where this branch _was_cut_here()
    counts too, when one of _FORK_ROLES is the first to see it.

    Any other commit is the work of this one, whichever role sees it first. Or else a commit could be made before its
    contract is, and a new name for the branch would leave the contract behind.
    """
    sha, patch_id = entry["sha"], entry["patch_id"]
    fork_shas, _, fork_patches = _fork_head_keys(st)
    if sha in fork_shas or patch_id in fork_patches:
        return True
    # A patch that is the work of this scope stays that after a rebase, whoever else has it by now.
    is_ours = _is_real(patch_id) and any(_head_patch_id(head) == patch_id for head in _owned_heads(st))
    if not is_ours and _is_work_of_another(other_scopes, own_path, entry, where, own_branches):
        return True
    if not where:
        return False
    return _named_base_has(where, sha, base, own_branches) or (role in _FORK_ROLES and _was_cut_here(where, sha, own_branches))


def _add_head(
    st: dict,
    sha,
    tree: str = "",
    patch_id: str = "",
    cwd: str = "",
    base: str = "",
    *,
    other_scopes: list[dict] | None = None,
    own_path: str = "",
    role: str = "",
    own_branches: set[str] | frozenset[str] = frozenset(),
) -> None:
    """Remember a commit that this work was seen on. `cwd` is where git knows it.

    A commit that a base branch of origin has already is only where this work begins, and is noted nowhere. But any other
    ref there, like that of a pull request, may have it because of this work.

    One that _is_fork_point() goes to `fork_heads` for good. Nobody is held to what is open here because of it: whoever
    has made that commit has none of this work. `other_scopes` are all scopes, `own_path` the file of this one, `base` is
    what the run names as its base, `role` who has seen the commit, and `own_branches` what else this branch is called.
    """
    if not _is_full_sha(sha):
        return
    known = next((head for head in st["heads"] if _head_sha(head) == sha), None)
    own = _branches_of(st) | own_branches
    if cwd and known is None:
        default = {_origin_default_branch(cwd)} - {""}
        if any(_is_base_branch(name, default) for name in _origin_branches_with(cwd, sha) - own):
            return
    entry = _described([*st["heads"], *(st.get("fork_heads") or [])], sha, cwd, tree, patch_id)
    if known is None and _is_fork_point(st, entry, cwd, base, other_scopes or [], own_path, role, own):
        _record_fork_head(st, entry)
        return
    first_seen = time.time_ns() if known is None else _first_seen(known)
    if first_seen is not None:
        entry["first_seen_ns"] = first_seen
    st["heads"] = ([head for head in st["heads"] if _head_sha(head) != sha] + [entry])[-MAX_HEADS:]


def _worktree_note(ctx: dict, gitdir: str, test_paths: list[str] | None = None) -> dict | None:
    """{worktree, branch, head, files}: a checkout, and what its production code holds where that differs from HEAD.

    None on a detached HEAD, in an isolated review tree, where nobody works, and when git cannot tell.
    """
    if not ctx["branch"] or ctx["git_common_dir"] != os.path.realpath(gitdir) or _author_dir(ctx["git_dir"]):
        return None
    found = production_fingerprint(ctx["worktree_root"], gitdir, test_paths)
    if found is None:
        return None
    files = dict(sorted(found["files"].items())[:MAX_NOTED_FILES])
    return {"worktree": ctx["worktree_root"], "branch": ctx["branch"], "head": found["head"], "files": files}


def _note_worktree(st: dict, cwd: str, gitdir: str) -> None:
    """Remember where this work is done, which finds it again without any commit: see _left_in_worktree().

    Only where a branch of this scope is checked out. For whoever is about to save `st`: that alone is no reason to.
    """
    ctx = resolve_git_context(cwd) if cwd else None
    if ctx is None or ctx["branch"] not in _branches_of(st):
        return
    tests = (st["slices"].get(st["current_slice"] or "") or {}).get("test_paths")
    note = _worktree_note(ctx, gitdir, tests if isinstance(tests, list) else None)
    if note is not None:
        st["dirty"] = note


def _mark_rework(st: dict, why: str) -> None:
    """Note what the code is reworked for. The first reason stays until a fresh review has approved it."""
    st["lineage"]["rework"] = st["lineage"].get("rework") or why


def _new_cycle(st: dict, settled: bool) -> None:
    """Begin anew. Only when the findings so far are `settled` are they forgotten as well."""
    st["cycle_id"] += 1
    st["rounds"] = []
    if settled:
        st["findings_ledger"] = {}
    st["implement"] = _fresh_implement()
    st["fixes"] = _fresh_fixes()
    st["tests"] = _fresh_tests()


def _is_blocking(breaker: dict | None) -> bool:
    return breaker is not None and breaker["level"] == "block"


def _add_aliases(st: dict, aliases: list[str]) -> None:
    """Remember the names of this scope: all branches and slices, and the newest sessions."""
    merged = [a for a in st["aliases"] if a not in aliases or not a.startswith("session:")]
    merged += [a for a in aliases if a not in merged]
    sessions = [a for a in merged if a.startswith("session:")]
    dropped = set(sessions[:-MAX_SESSION_ALIASES])
    st["aliases"] = [a for a in merged if a not in dropped]


# --------------------------------------------------------------------------------------------------
# Slices and complexity routing
# --------------------------------------------------------------------------------------------------


def _slice_info(path: str) -> dict:
    """What the guard needs of a slice file; raises OSError or ValueError."""
    import hashlib

    with open(path, "rb") as f:
        raw = f.read()
        mtime_ns = os.fstat(f.fileno()).st_mtime_ns
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("root must be a JSON object")
    sid = data.get("slice_id")
    tests, allowed = data.get("test_paths"), data.get("allowed_paths")
    base_sha = data.get("base_sha")
    return {
        "slice_id": sid if isinstance(sid, str) and sid else os.path.basename(path)[: -len(".json")],
        "branch": norm_branch(data.get("branch")),
        "tier": data.get("tier") if isinstance(data.get("tier"), str) else "",
        "test_paths": [p for p in tests if isinstance(p, str)] if isinstance(tests, list) else [],
        "requires_architect": data.get("requires_architect") is True,
        "allowed_paths": allowed if isinstance(allowed, list) else [],
        "base_sha": base_sha.strip() if isinstance(base_sha, str) else "",
        "file": path,
        "mtime_ns": mtime_ns,
        "contract_sha256": hashlib.sha256(raw).hexdigest(),
    }


def load_slices_detailed(gitdir: str) -> tuple[list[dict], list[str], list[str]]:
    """The readable slice files of $GITDIR/collab/slices, and of each of the others a warning and its name."""
    directory = _collab(gitdir, "slices")
    found, warnings, invalid_files = [], [], []
    for name in _list_names(directory, ".json"):
        try:
            found.append(_slice_info(os.path.join(directory, name)))
        except (OSError, ValueError, RecursionError) as exc:
            warnings.append("WARNING: slice file %s ignored: %s" % (sanitize_message_token(name), exc))
            invalid_files.append(name)
    return found, warnings, invalid_files


def load_slices(gitdir: str) -> tuple[list[dict], list[str]]:
    """load_slices_detailed() without the names."""
    return load_slices_detailed(gitdir)[:2]


def _claimable(info: dict, branches: set) -> bool:
    """An explicit claim counts unless the slice says that it belongs to another branch."""
    return not info["branch"] or not branches or info["branch"] in branches


def _on_branch(info: dict, branches: set) -> bool:
    return bool(info["branch"]) and info["branch"] in branches


def _in_force(st: dict, info: dict, branches: set) -> bool:
    """Whether a slice file is a contract of this branch: it names it, or it names none and holds the scope."""
    return _on_branch(info, branches) or (info["slice_id"] == st["current_slice"] and _claimable(info, branches))


def _declared(info: dict) -> list[str]:
    """Why a slice needs a design by what its file says; looked up once for each time that the file is read."""
    if "declared" not in info:
        says_something = info.get("requires_architect") is True or bool(info.get("allowed_paths"))
        look = _change_evidence().declared_evidence
        info["declared"] = look(info, sensitive_kind, lambda path: classify_path(path)[0]) if says_something else []
    return info["declared"]


def _arch_required(entry: dict, info: dict) -> list[str]:
    """What asks for a design of a slice: all that its snapshot knows of already, and what its file says now."""
    return list(dict.fromkeys([*(entry.get("arch_required") or []), *(info.get("arch_required") or []), *_declared(info)]))


def _wants_architect(rank: int, reasons) -> bool:
    """Whether a slice of this rank begins with a design: T4 always, T3 for a reason, any other when its contract says so."""
    return rank >= 4 or "explicit" in reasons or (rank >= 3 and bool(reasons))


def _stage(rank: int, entry: dict, diff_reasons=()) -> str:
    """What a slice of this rank waits for: a design if it wants one, then an implementation (T2 to T4), then nothing ("").

    `diff_reasons` are what the change itself says for a design. They are never stored. Below T4, they and the paths of the
    contract ask for one only until the implement run: whatever is designed after it does not guide it any more. A contract
    that says so by itself is held to that at any time. A slice that a review has closed is not opened again for what its
    contract has said all along, and neither is a T2 slice that went without an implement run when none was asked of it.
    Whoever changes the contract opens both. That is about a slice which is T2 by itself: a closed T1 slice whose change has
    grown to T2 since was never let go without one.
    """
    reasons = [*([] if entry.get("closed") else entry.get("arch_required") or []), *diff_reasons]
    is_late = rank < 4 and "explicit" not in reasons and bool(entry.get("routed"))
    if _wants_architect(rank, reasons) and not entry.get("arch_routed") and not is_late:
        return "architect_routing"
    if rank < ROUTED_MIN_TIER or entry.get("routed"):
        return ""
    if rank == 2 and _entry_rank(entry) == 2 and entry.get("closed"):
        return ""
    return "tier_routing"


def _entry_rank(entry: dict) -> int:
    return tier_rank(entry.get("tier") or "")


def _needs_routing(st: dict, slice_id: str) -> bool:
    entry = st["slices"].get(slice_id)
    return entry is not None and bool(_stage(_entry_rank(entry), entry))


def _rank_of(st: dict, info: dict) -> int:
    """The tier of a slice file, or that of its snapshot when it is higher."""
    entry = st["slices"].get(info["slice_id"])
    return max(tier_rank(info["tier"]), _entry_rank(entry) if entry is not None else 0)


def _is_pending(st: dict, info: dict) -> bool:
    entry = dict(st["slices"].get(info["slice_id"]) or {})
    if entry and _entry_rank(entry) < 4 <= tier_rank(info["tier"]):
        entry["routed"] = None  # as _touch_slice() will do
    entry["arch_required"] = _arch_required(entry, info)
    return bool(_stage(_rank_of(st, info), entry))


def _is_closed(st: dict, info: dict) -> bool:
    """Whether an approved review has closed this slice, and its file asks for no further run since."""
    return bool(st["slices"].get(info["slice_id"], {}).get("closed")) and not _is_pending(st, info)


def _forget_closing(entry: dict) -> None:
    """Nothing says any more which commit has closed a slice."""
    for field in ("closed_head", "closed_tree", "closed_patch_id"):
        entry.pop(field, None)


def _sync_contract(entry: dict, info: dict) -> None:
    """Note in `entry` which contract it is about. A closed slice whose contract has changed since is open again.

    One that a version without digests has closed stays closed, but nothing proves that its file is still the same.
    """
    digest = info.get("contract_sha256")
    if not digest or entry.get("contract_sha256") == digest:
        return
    if entry.get("closed"):
        if not entry.get("contract_sha256"):
            return
        entry["closed"] = False
        _forget_closing(entry)
    entry["contract_sha256"] = digest


def _own_base(run: dict) -> tuple[str, str]:
    """(where the history is, the commit that this change starts from) of the checkout of a run; "" for what is unknown.

    The base is never the one that a slice names: a contract could retire itself with it. What git says is kept in
    `run`, so that asking again while the lock is held starts no git.
    """
    cache = run.setdefault("_merged_cache", {})
    if "base" not in cache:
        ctx = resolve_git_context(run["cwd"])
        cache["base"] = (_history_dir(ctx), _change_base(ctx, run["base"], "")) if ctx else ("", "")
    return cache["base"]


def _own_base_tip(run: dict) -> tuple[str, str]:
    """(where the history is, _base_tip()) of the checkout of a run; "" for what is unknown. Asked once per run too."""
    cache = run.setdefault("_merged_cache", {})
    if "base_tip" not in cache:
        ctx = resolve_git_context(run["cwd"])
        cache["base_tip"] = (_history_dir(ctx), _base_tip(ctx, run["base"])) if ctx else ("", "")
    return cache["base_tip"]


def _has_commit(run: dict, history_dir: str, tip: str, sha: str) -> bool:
    """Whether `tip` is or descends from `sha`, asked once per run as well."""
    cache, key = run.setdefault("_merged_cache", {}), (history_dir, tip, sha)
    if key not in cache:
        cache[key] = _git(history_dir, "merge-base", "--is-ancestor", sha, tip) is not None
    return cache[key]


def _tree_in_base(run: dict, history_dir: str, base_tip: str, sha: str) -> bool:
    """Whether merging `sha` into `base_tip` changes nothing there, as after a squash merge. Asked once per run as well.

    A conflict, unrelated histories, a commit that is gone and a git without `merge-tree --write-tree` all mean no.
    """
    cache, key = run.setdefault("_merged_cache", {}), ("tree", history_dir, base_tip, sha)
    if key not in cache:
        merged = _git_line(history_dir, "merge-tree", "--write-tree", base_tip, sha).partition("\n")[0].strip()
        tree = _git_line(history_dir, "rev-parse", "--verify", "--quiet", base_tip + "^{tree}")
        cache[key] = _is_full_sha(merged) and merged == tree
    return cache[key]


def _checkout(run: dict) -> dict | None:
    """The checkout that a run looks at, if it is one of this repository and has the branch of the run, or none."""
    ctx = resolve_git_context(run["cwd"]) if run.get("cwd") else None
    if ctx is None or ctx["git_common_dir"] != run["gitdir"]:
        return None
    return ctx if not ctx["branch"] or not run["branch"] or ctx["branch"] == run["branch"] else None


def _change_tip(run: dict) -> tuple[str, str]:
    """(where the history is, what names the newest commit of this change); "" for what is unknown.

    In an isolated review tree that is the branch of its author, whose commits the tree does not have. Without a
    checkout it is the branch that the run names.
    """
    ctx = _checkout(run)
    if ctx is not None and not _author_dir(ctx["git_dir"]):
        return ctx["worktree_root"], "HEAD"
    branch = (ctx["branch"] if ctx is not None else "") or run["branch"]
    return (run["gitdir"], "refs/heads/" + branch) if branch else ("", "")


def _carry_base(run: dict) -> tuple[str, str]:
    """_own_base_tip(), or without a checkout (the git directory, the tip of the first trunk that there is)."""
    if _checkout(run) is not None:
        return _own_base_tip(run)
    trunks = (_resolve_ref(run["gitdir"], ref) for ref in _trunks(run["branch"]))
    return run["gitdir"], next((sha for sha in trunks if sha), "")


def _is_request_ref(name: str) -> bool:
    """Whether a branch of origin only mirrors what somebody asks to merge, as `git fetch` can be told to do it."""
    return name.lower().startswith(("pr/", "pull/", "merge-requests/"))


# What releases are made from: release/1.2, releases/x, stable/2026, 1.2.x, v3.x.
_RELEASE_BRANCH_RE = re.compile(r"(?:releases?|stable|support|maintenance)/.+|v?\d+(?:\.\d+)*\.x")


def _is_base_branch(name: str, extra: set[str] | frozenset[str] = frozenset()) -> bool:
    """Whether a branch of origin, by its short name, is one that changes are cut from. `extra` are more of them.

    Any other may have been pushed or fetched there with the very commit that was stopped, and proves nothing about it.
    """
    if not name or name == "HEAD" or _is_request_ref(name):
        return False
    return name in ("main", "master", "develop") or _RELEASE_BRANCH_RE.fullmatch(name) is not None or name in extra


def _origin_default_branch(gitdir: str) -> str:
    """The short name of the branch that origin/HEAD leads to; "" without one, or when it is no branch to start from."""
    remote = "refs/remotes/origin/"
    full = _symbolic_target(gitdir, remote + "HEAD")
    name = full[len(remote) :] if full.startswith(remote) else ""
    return "" if _is_request_ref(name) else name


def _extra_bases(run: dict) -> frozenset[str]:
    """What else is a base branch for a run: what origin/HEAD names, unless some scope works on it, and its own base."""
    default = _origin_default_branch(run["gitdir"])
    if default == run["branch"] or default in run.setdefault("_merged_cache", {}).get("scoped", set()):
        default = ""
    return frozenset((default, norm_branch(run.get("base") or ""))) - {""}


def _other_remote_refs(
    gitdir: str, own_branches: set[str], extra_bases: set[str] | frozenset[str] = frozenset()
) -> list[str]:
    """The tips of all base branches of origin but `own_branches`. origin/HEAD is only another name of one of them.

    The refs are read from their files. Only of a reftable git has to be asked.
    """
    place, tips = "refs/remotes/origin/", {}

    def is_wanted(name: str) -> bool:
        return _is_base_branch(name, extra_bases) and name not in own_branches

    if _is_reftable(gitdir):
        listing = _git_line(gitdir, "for-each-ref", "--format=%(objectname) %(refname)", place.rstrip("/"))
    else:
        listing = _read_text(os.path.join(gitdir, "packed-refs"))
    for line in listing.splitlines():
        sha, _, ref = line.strip().partition(" ")
        if ref.startswith(place) and is_wanted(ref[len(place) :]):
            tips[ref[len(place) :]] = sha
    top = os.path.join(gitdir, place)
    for directory, _, files in os.walk(top):  # what is there by itself is newer than what was packed
        for file in files:
            name = os.path.relpath(os.path.join(directory, file), top).replace(os.sep, "/")
            if is_wanted(name) and not name.endswith(".lock"):
                tips[name] = _resolve_ref(gitdir, place + name)
    return list(dict.fromkeys(sha for sha in tips.values() if _is_full_sha(sha)))


def _origin_branches_with(where: str, sha: str) -> set[str]:
    """The names of all branches of origin that have a commit already, as far as they were fetched."""
    listing = _git_line(where, "for-each-ref", "--contains", sha, "--format=%(refname)", "refs/remotes/origin")
    names = {line.strip()[len("refs/remotes/origin/") :] for line in listing.splitlines()}
    return names - {"HEAD", ""}


def _is_published(run: dict, sha: str) -> bool:
    """Whether a base branch of origin has a commit already that neither this run nor any scope is about.

    What a release or integration branch has is where a change begins, whoever was seen on it, and no part of it. But to
    push a commit that was stopped, and then to rename its branch, does not make it such a one, and neither does a pull
    request that has it. Asked once per run.
    """
    cache, key = run.setdefault("_merged_cache", {}), ("origin", sha)
    if key not in cache:
        cache[key] = _origin_branches_with(run["gitdir"], sha)
    names, extra = cache[key] - cache.get("scoped", set()) - {run["branch"]}, _extra_bases(run)
    return any(_is_base_branch(name, extra) for name in names)


def _patch_ids_by_commit(where: str, *revisions: str) -> list[tuple[str, str]]:
    """[(verbatim patch id, commit)] of the commits that `git log` lists for these arguments, in its order."""
    clean_env = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    log = ("-c", "diff.suppressBlankEmpty=false", "-c", "log.showRoot=true", "log", "--no-show-signature", "--no-merges")
    log += ("-n", str(MAX_PATCHES), "--format=commit %H", "-p", *DIFF_FLAGS)
    diff = _git(where, *log, *revisions, "--", extra_env=clean_env)
    out = _git(where, "patch-id", "--verbatim", data=diff, extra_env=clean_env) if diff else None
    pairs = (line.strip().partition(" ")[::2] for line in (out or b"").decode("ascii", "replace").splitlines())
    return [(patch_id, sha) for patch_id, sha in pairs if _is_full_sha(patch_id) and _is_full_sha(sha)]


def _commit_patch_ids(where: str, *revisions: str) -> dict[str, str]:
    """{verbatim patch id: the newest commit that has it} of the commits that `git log` lists for these arguments."""
    found: dict[str, str] = {}
    for patch_id, sha in _patch_ids_by_commit(where, *revisions):
        found.setdefault(patch_id, sha)
    return found


def _carried(run: dict) -> tuple[frozenset, frozenset]:
    """(the commits, their trees) that this change brings to its base. Asks git at most once per run.

    Without a known base that is all of the history: what somebody has stopped is not let go for that. But a trunk
    without a remote one is no change of anything. When nobody has named the base, neither is what another base branch of
    origin has: this one may be cut from a release branch. As in _is_published(), those with a scope do not count.
    """
    cache = run.setdefault("_merged_cache", {})
    if "carried" not in cache:
        where, tip = _change_tip(run)
        base = _carry_base(run)[1] if where else ""
        lines: list[str] = []
        if where and (base or run["branch"] not in ("main", "master")):
            log = ("log", "--no-show-signature", "--topo-order", "--format=%H %T", tip)
            own = {run["branch"]} | cache.get("scoped", set())
            others = [] if run.get("base") else _other_remote_refs(run["gitdir"], own, _extra_bases(run))
            out = _git(where, *log, "--not", *([base] if base else []), *others, "--") if others else None
            if out is None:
                out = _git(where, *log, *(("--not", base) if base else ()), "--")
            lines = (out or b"").decode("utf-8", "surrogateescape").splitlines()
        pairs = [line.split() for line in lines]
        pairs = [p for p in pairs if len(p) == 2 and all(map(_is_full_sha, p))]
        cache["carried"] = (frozenset(p[0] for p in pairs), frozenset(p[1] for p in pairs))
        cache["carried_order"] = {p[0]: n for n, p in enumerate(pairs)}  # no commit before what builds on it
        cache["carried_trees"] = {tree: sha for sha, tree in reversed(pairs)}  # the newest commit of each tree
        cache["carried_log"] = (where, tip, base)
    return cache["carried"]


def _carried_patch_ids(run: dict) -> dict[str, str]:
    """{verbatim patch id: commit} of the commits that this change brings. Slower than _carried(), so only on demand."""
    cache, commits = run.setdefault("_merged_cache", {}), _carried(run)[0]
    if "patch_ids" not in cache:
        where, tip, base = cache["carried_log"]
        found = _commit_patch_ids(where, tip, *(("--not", base) if base else ())) if commits else {}
        cache["patch_ids"] = {patch_id: sha for patch_id, sha in found.items() if sha in commits}
    return cache["patch_ids"]


def _is_in_base(run: dict, sha: str) -> bool:
    """Whether the base has all that a commit changes already, as after a squash merge."""
    where, base = _carry_base(run)
    return bool(base) and _tree_in_base(run, where, base, sha)


def _blob_digests(where: str, commit: str, names: list[str]) -> dict[str, str]:
    """{path: SHA-256 of what a commit has for it, or GONE}, by one question to git. What that cannot tell is left out."""
    import hashlib

    names = [name for name in names if "\n" not in name]
    if not commit or not names:
        return {}
    asked = "".join("%s:%s\n" % (commit, name) for name in names).encode("utf-8", "surrogateescape")
    out, found, at = _git(where, "cat-file", "--batch", data=asked), {}, 0
    for name in names if out is not None else []:
        end = out.find(b"\n", at)
        if end < 0:
            break
        fields, at = out[at:end].rsplit(b" ", 2), end + 1
        if len(fields) != 3 or not fields[2].isdigit():  # `<name> missing`
            found[name] = GONE
            continue
        size = int(fields[2])
        if fields[1] == b"blob":
            found[name] = hashlib.sha256(out[at : at + size]).hexdigest()
        at += size + 1
    return found


def _was_renamed(gitdir: str, old: str, new: str) -> bool:
    """Whether the branch `old` is gone because it is called `new` by now.

    One that was deleted says nothing about the next branch in its worktree. Without a reflog nobody can tell the two
    apart, and then it counts as renamed.
    """
    if _resolve_ref(gitdir, "refs/heads/" + old):
        return False
    if _is_reftable(gitdir):
        walk = ("log", "--walk-reflogs", "--no-show-signature", "-n", "200", "--format=%gs", "refs/heads/" + new, "--")
        log = _git_line(gitdir, *walk)
    else:
        log = _read_text(os.path.join(gitdir, "logs", "refs", "heads", new))
    return not log.strip() or "Branch: renamed refs/heads/%s to " % old in log


def _has_noted_files(run: dict, ctx: dict, files) -> bool:
    """Whether some production file still holds what was noted down of it, committed or not, unless the base has it so.

    Asked once per run as well.
    """
    noted = {rel: d for rel, d in files.items() if isinstance(d, str) and d} if isinstance(files, dict) else {}
    cache, key = run.setdefault("_merged_cache", {}), ("noted", tuple(sorted(noted.items())))
    if key not in cache:
        root = ctx["worktree_root"]
        left = {rel for rel, digest in noted.items() if _content_digest(root, rel) == digest}
        rest = [rel for rel in noted if rel not in left]
        held = _blob_digests(root, "HEAD", rest)
        left.update(rel for rel in rest if held.get(rel) == noted[rel])
        if left:
            where, tip = _carry_base(run)
            if not tip and run["branch"] in ("main", "master"):
                where, tip = root, "HEAD"  # as in _carried(): what a trunk without a remote one has is no change
            held = _blob_digests(where, tip, sorted(left))
            left = {rel for rel in left if held.get(rel) != noted[rel]}
        if left:
            # The base may have gone on since this branch was cut from it. What was there then, this one has not brought.
            where, fork = _own_base(run)
            held = _blob_digests(where, fork, sorted(left))
            left = {rel for rel in left if held.get(rel) != noted[rel]}
        cache[key] = bool(left)
    return cache[key]


def _is_left_here(run: dict, ctx: dict, note, scope_key: str) -> bool:
    """Whether the work that a note of _worktree_note() is about goes on in this checkout, under another branch."""
    if not isinstance(note, dict) or note.get("worktree") != ctx["worktree_root"]:
        return False
    kind, _, own = scope_key.partition(":")
    names = (note.get("branch"), own if kind == "branch" else "")
    old = [name for name in dict.fromkeys(names) if isinstance(name, str) and name and name != ctx["branch"]]
    if not old:
        return False
    if ctx["branch"] and any(_was_renamed(run["gitdir"], name, ctx["branch"]) for name in old):
        return True
    return _has_noted_files(run, ctx, note.get("files"))


def _contract_notes(gitdir: str) -> list[dict]:
    """What slice-init has noted down of the worktrees in which T3/T4 contracts were written."""
    directory, found = _collab(gitdir, ".prodfp", "contracts"), []
    for name in _list_names(directory, ".json"):
        try:
            row = json.loads(_read_text(os.path.join(directory, name)))
        except (ValueError, RecursionError):
            continue
        fields = ("slice_id", "tier", "branch")
        is_note = isinstance(row, dict) and all(isinstance(row.get(field), str) and row[field] for field in fields)
        if is_note and row["slice_id"] + ".json" == name and tier_rank(row["tier"]) >= 3:
            found.append(row)
    return found


def _left_in_worktree(run: dict, scopes: list[dict], path: str, related) -> tuple[list[dict], list[dict]]:
    """_inherited() for what no commit tells: what is open of the scopes that have worked in the worktree of this run.

    A branch that is renamed before its first commit has none by which it could be found, and neither has one that takes
    over what another one has written and not committed.
    """
    ctx = _checkout(run)
    if ctx is None or _author_dir(ctx["git_dir"]):
        return [], []
    breakers, contracts = [], []

    def add(scope: dict, sid: str, entry: dict) -> None:
        contracts.append({
            "slice_id": sid, "tier": entry.get("tier") or "", "stage": _stage(_entry_rank(entry), entry),
            "scope_key": scope["scope_key"], "head_sha": "", "entry": entry, "scope": scope, "via": "worktree",
        })

    for scope in scopes:
        st = scope["state"]
        if st is None or scope["path"] == path:
            continue
        is_open = _is_blocking(st["breaker"]) and scope["path"] not in related
        waiting = [
            (sid, entry) for sid, entry in sorted(st["slices"].items())
            if _entry_rank(entry) >= 3 and not entry.get("contract_waived") and not entry.get("closed")
        ]
        if not (is_open or waiting) or not _is_left_here(run, ctx, st.get("dirty"), scope["scope_key"]):
            continue
        if is_open:
            breakers.append({"scope": scope, "head_sha": "", "via": "worktree"})
        for sid, entry in waiting:
            add(scope, sid, entry)
    for note in _contract_notes(run["gitdir"]):
        sid, key = note["slice_id"], "branch:" + note["branch"]
        place = scope_path(run["gitdir"], key)
        scope = _entry_at(scopes, place)
        if place == path or (scope is not None and scope["state"] is not None and sid in scope["state"]["slices"]):
            continue  # it is of this very branch, or was worked on: then the state of its scope has spoken above
        if not _is_left_here(run, ctx, note, key):
            continue
        if scope is None or scope["state"] is None:
            scope = {"path": place, "state": _new_scope_state(key), "corrupt": None, "scope_key": key}
        tests = note.get("test_paths")
        tests = tests if isinstance(tests, list) else []
        add(scope, sid, {"tier": note["tier"], "routed": None, "closed": False, "test_paths": tests})
    return breakers, contracts


def _inherited(run: dict, scopes: list[dict], path: str, related=frozenset()) -> tuple[list[dict], list[dict]]:
    """What other scopes have left open in what this change carries: (breakers, T3/T4 contracts).

    A breaker is {scope, head_sha}, a contract {slice_id, tier, stage, scope_key, head_sha, entry, scope}. `path` is
    the file of the scope of this run, and the breakers of `related` files apply anyway. Most are found by a commit. For
    those that _left_in_worktree() adds there is none: `head_sha` is "" and `via` is "worktree".

    A new branch, or one on top of another, takes over what was stopped or promised in the commits that it is made of.
    So does one whose commit has the tree of such a commit, as after an amended message, or its patch, as after a rebase.
    But what another scope was only cut from is none of its commits, and neither is one that this scope has made first: a
    branch takes nothing over from those that are cut from it. Only when it takes a commit back that was made there, a
    contract that no review has closed yet is `taken_back`, and holds a review also when it waits for no run any more.
    The scopes in whose commits a critic has found something are left in the cache of the run, as `critic_scopes`.
    Hooks ask this on every call, so git runs only when some scope has something open in a commit that is not simply
    the tip of a trunk.
    """
    cache = run.setdefault("_merged_cache", {})
    cache["critic_scopes"] = []
    cache["scoped"] = set()
    current = (_entry_at(scopes, path) or {}).get("state")
    # The commits that are the work of this scope, and when it saw them or their patch first; None when nobody knows.
    own_heads = sorted(_owned_heads(current), key=lambda head: _first_seen(head) or 0) if current else []
    own_shas: dict[str, int | None] = {}
    own_patches: dict[str, int | None] = {}
    for head in own_heads:
        own_shas.setdefault(_head_sha(head), _first_seen(head))
        if _is_real(_head_patch_id(head)):
            own_patches.setdefault(_head_patch_id(head), _first_seen(head))
    cut_from_here: dict[str, int] = {}  # the files of the scopes that were cut from these: when the first of them was seen
    found = []  # (scope, slice id, None for its breaker or "" for what a critic has found, the commits that it is about)
    own_branches = ({run["branch"]} | (_branches_of(current) if current else set())) - {""}
    gitdir, logs = run["gitdir"], cache.setdefault("branch_logs", {})
    for scope in scopes:
        st = scope["state"]
        if st is None:
            if scope["scope_key"].startswith("branch:"):
                cache["scoped"].add(scope["scope_key"][len("branch:") :])
            continue
        cache["scoped"] |= _branches_of(st)
        if scope["path"] == path:
            continue
        is_open = _is_blocking(st["breaker"]) and scope["path"] not in related
        promised = [
            (sid, entry) for sid, entry in sorted(st["slices"].items())
            if _entry_rank(entry) >= 3 and not entry.get("contract_waived")
        ]
        if not (is_open or promised or st.get("adverse_critics")):
            continue  # hooks ask this on every call, and what follows may read reflogs
        fork_shas, fork_trees, fork_patches = _fork_head_keys(st)
        their_branches = _branches_of(st)

        def is_made_here(head) -> bool:
            return _was_made_here(gitdir, _head_sha(head), own_branches, their_branches, logs)

        def is_ours(head) -> bool:
            """Whether a commit that this scope was seen on was the work of the asking one before."""
            sha, patch_id = _head_sha(head), _head_patch_id(head)
            if sha in own_shas or patch_id in own_patches:
                mine = own_patches[patch_id] if patch_id in own_patches else own_shas[sha]
                # Without a time it is from an earlier version, and so before any that has one.
                if (mine or 0) < (_first_seen(head) or 0) or (fork_shas and mine is None):
                    # Seen here first, but made there: then it is this branch that was cut from the other one. Whether a
                    # third branch claims it as well does not matter: `git branch -c` makes one, and it is not ours for that.
                    return not _was_made_here(gitdir, sha, their_branches, own_branches, logs, alone=False)
            return is_made_here(head)

        def is_foreign(head) -> bool:
            """Whether a commit that this scope was seen on is none of its work, or was that of the asking one before."""
            if _head_sha(head) in fork_shas or _head_tree(head) in fork_trees or _head_patch_id(head) in fork_patches:
                return True
            return is_ours(head)

        shared = [h for h in own_heads if _head_sha(h) in fork_shas or _head_patch_id(h) in fork_patches]
        shared += [h for h in st["heads"] if is_made_here(h)]
        if shared:
            cut_from_here[scope["path"]] = min(_first_seen(h) or 0 for h in shared)

        seen = [entry for entry in st["heads"] if _is_full_sha(_head_sha(entry)) and not is_foreign(entry)]

        def about(row: dict, sha_field: str, tree_field: str, patch_field: str) -> list:
            """The one commit that a row names, else all that its scope was seen on, without those that are foreign."""
            sha, heads = row.get(sha_field), seen
            if _is_full_sha(sha):
                named = _described(st["heads"], sha, "", row.get(tree_field) or "", row.get(patch_field) or "")
                known = next((h for h in st["heads"] if _head_sha(h) == sha), None)
                # Of one that is not among the heads nobody knows the time, and then it is not let go for that.
                heads = [dict(named, first_seen_ns=_first_seen(known) if known is not None else 0)]
            return [h for h in heads if not is_foreign(h)]

        if is_open:
            breaker = st["breaker"]
            # Whoever was stopped before the first commit of its own is stopped with all that came since.
            is_early = breaker.get("head_sha") in fork_shas
            stopped = seen if is_early else about(breaker, "head_sha", "head_tree", "head_patch_id")
            verdict = breaker.get("reviewed")
            if verdict:  # what a review has said of a commit goes with it, but not back to whoever has made it
                known = next((h for h in st.get("fork_heads") or [] if _head_sha(h) == verdict["sha"]), None)
                verdict = dict(verdict, first_seen_ns=_first_seen(known) if known is not None else 0)
                stopped = stopped + ([] if is_ours(verdict) else [verdict])
            found.append((scope, None, stopped))
        for sid, entry in promised:
            closed = entry if entry.get("closed") else {}
            found.append((scope, sid, about(closed, "closed_head", "closed_tree", "closed_patch_id")))
        critics = [head for c in st.get("adverse_critics") or [] for head in about(c, "head_sha", "tree", "commit_patch_id")]
        if critics:
            found.append((scope, "", critics + seen))
    found = [f for f in found if f[2]]
    left = _left_in_worktree(run, scopes, path, related)
    if found and not _is_reftable(run["gitdir"]):
        trunks = {_resolve_ref(run["gitdir"], ref) for ref in _trunks(run["branch"])} - {""}
        if run["branch"] in ("main", "master") and not trunks and not run["base"]:
            return left  # as _carried() would find out, no commit there is a change
        found = [f for f in found if not set(map(_head_sha, f[2])) <= trunks]
    commits = _carried(run)[0] if found else frozenset()
    order = cache["carried_order"] if found else {}

    def newest(matches: list[tuple[str, str]]) -> str:
        """The newest commit of this change among (commit of the scope, commit of this change), or "".

        Only that one tells whether all of it was merged: squashed, the older ones conflict with what followed.
        """
        fresh = [m for m in matches if not any(_is_published(run, sha) for sha in dict.fromkeys(m))]
        sha = min((mine for _, mine in fresh), key=order.__getitem__, default="")
        return "" if not sha or _is_in_base(run, sha) else sha

    breakers, contracts = [], []
    for scope, sid, heads in found if commits else []:
        same = [(_head_sha(h), _head_sha(h)) for h in heads if _head_sha(h) in commits]
        trees = cache["carried_trees"]
        same += [(_head_sha(h), trees[_head_tree(h)]) for h in heads if _is_real(_head_tree(h)) and _head_tree(h) in trees]
        sha = newest(same)
        patches = [(_head_sha(h), _head_patch_id(h)) for h in heads if _is_real(_head_patch_id(h))]
        if not sha and patches:
            carried = _carried_patch_ids(run)
            sha = newest([(theirs, carried[patch]) for theirs, patch in patches if patch in carried])
        if not sha:
            continue
        if sid is None:
            breakers.append({"scope": scope, "head_sha": sha})
            continue
        if sid == "":
            cache["critic_scopes"].append(scope)
            continue
        entry = scope["state"]["slices"][sid]
        # Of a branch that was cut from this one, `sha` may be a commit that it has made since, and that came back here.
        patch_ids, cut_at = cache.get("patch_ids") or {}, cut_from_here.get(scope["path"])
        theirs = [h for h in heads if sha in (_head_sha(h), trees.get(_head_tree(h)), patch_ids.get(_head_patch_id(h)))]
        is_newer = cut_at is not None and any((_first_seen(h) or 0) > cut_at for h in theirs)
        contracts.append({
            "slice_id": sid, "tier": entry.get("tier") or "", "stage": _stage(_entry_rank(entry), entry),
            "scope_key": scope["scope_key"], "head_sha": sha, "entry": entry, "scope": scope,
            "taken_back": is_newer and not entry.get("closed"),
        })
    # A commit says more than a worktree: what one has found already is not added again.
    stopped = {b["scope"]["path"] for b in breakers}
    promised = {(c["scope"]["path"], c["slice_id"]) for c in contracts}
    breakers += [b for b in left[0] if b["scope"]["path"] not in stopped]
    contracts += [c for c in left[1] if (c["scope"]["path"], c["slice_id"]) not in promised]
    return breakers, contracts


def _adopt(st: dict, contract: dict) -> None:
    """Hold a slice of this branch to what was promised under its name in the commits that the branch carries.

    To write the contract anew never lowers its tier, and the runs that the higher tier had count for it here as well.
    An implement run comes with the change that it has left: whatever was written since is held against that here, too.
    """
    sid, theirs = contract["slice_id"], contract["entry"]
    entry = st["slices"].get(sid)

    def adopt_baseline() -> None:
        built = ((contract.get("scope") or {}).get("state") or {}).get("implemented")
        if st.get("implemented") is None and isinstance(built, dict):
            st["implemented"] = _clone(built)

    if entry is None:
        entry = {"tier": theirs.get("tier"), "routed": theirs.get("routed"), "closed": False}
        if theirs.get("arch_routed"):
            entry["arch_routed"] = theirs["arch_routed"]
        for field in ("test_paths", "arch_required"):
            if isinstance(theirs.get(field), list):
                entry[field] = list(theirs[field])
        st["slices"][sid] = entry
        if theirs.get("routed"):
            adopt_baseline()
        return
    known = entry.get("arch_required") or []
    asked = [reason for reason in theirs.get("arch_required") or [] if reason not in known]
    if asked:  # what was promised a design there needs one here too, and the one that it had counts
        entry["arch_required"] = known + asked
        if theirs.get("arch_routed") and not entry.get("arch_routed"):
            entry["arch_routed"] = theirs["arch_routed"]
    old_rank, new_rank = _entry_rank(entry), _entry_rank(theirs)
    if new_rank <= old_rank:
        return
    entry["tier"] = theirs.get("tier")
    if old_rank < 4 <= new_rank:
        entry["routed"] = None  # as _touch_slice() does it
        st["implement"]["pending"] = None
    for field in ("routed", "arch_routed"):
        if theirs.get(field) and not entry.get(field):
            entry[field] = theirs[field]
            if field == "routed":
                adopt_baseline()
    if _stage(new_rank, entry):
        entry["closed"] = False
        _forget_closing(entry)


def _absent_contracts(st: dict | None, contracts: list[dict], present: set) -> list[dict]:
    """Those of _inherited() contracts that are neither `present` here nor waived, one of each slice id."""
    absent: dict[str, dict] = {}
    for c in contracts:
        sid = c["slice_id"]
        if sid in present or (st is not None and st["slices"].get(sid, {}).get("contract_waived")):
            continue
        # Of two scopes the stricter one speaks for the slice.
        if sid not in absent or (tier_rank(c["tier"]), bool(c["stage"])) > (tier_rank(absent[sid]["tier"]), bool(absent[sid]["stage"])):
            absent[sid] = c
    return [absent[sid] for sid in sorted(absent)]


def _merged_slices(st: dict, infos: list[dict], run: dict) -> set[str]:
    """The ids of the closed slices among `infos` whose reviewed commit the base of this checkout has already.

    Nothing of such a slice is left to ship, so it stands for no further change.
    """
    for info in infos:
        if info["slice_id"] in st["slices"]:
            _sync_contract(st["slices"][info["slice_id"]], info)
    heads = {}
    for info in infos:
        entry = st["slices"].get(info["slice_id"]) or {}
        digest = entry.get("contract_sha256")
        same = bool(digest) and digest == info.get("contract_sha256")
        if same and _is_closed(st, info) and _is_full_sha(entry.get("closed_head")):
            heads[info["slice_id"]] = entry["closed_head"]
    if not heads or not run.get("cwd"):
        return set()

    history_dir, base = _own_base(run)
    if not base:
        return set()
    return {sid for sid, sha in heads.items() if _has_commit(run, history_dir, base, sha)}


def _missing_contracts(
    st: dict | None, in_force: list[dict], retired: set[str], run: dict, branches: set
) -> list[dict]:
    """The T3/T4 slices that this scope has worked on and whose contract is gone, as {slice_id, tier}.

    Without the file nobody enforces the gates and forbidden paths of a slice, so neither deleting it nor moving it to
    another branch may release what it stands for. Only a closed slice whose reviewed commit, or all that it changes, is
    in the tip of the base branch already is not missed: to clean up after a merge, squashed or not, is no loss. What
    HEAD holds does not matter, because a rebase or an amended commit merges nothing. Whatever git cannot tell counts
    as not merged; the user can waive that.
    """
    if st is None:
        return []
    known = {s["slice_id"] for s in in_force} | set(retired)
    claimed = run.get("slice_file")
    if claimed is not None and _claimable(claimed, branches):
        known.add(claimed["slice_id"])

    def is_merged(sha) -> bool:
        if not _is_full_sha(sha) or not run.get("cwd"):
            return False
        history_dir, tip = _own_base_tip(run)
        if not _is_full_sha(tip):
            return False
        return _has_commit(run, history_dir, tip, sha) or _tree_in_base(run, history_dir, tip, sha)

    missing = []
    for sid, entry in sorted(st["slices"].items()):
        if sid in known or _entry_rank(entry) < 3 or entry.get("contract_waived"):
            continue
        if not entry.get("closed") or not is_merged(entry.get("closed_head")):
            missing.append({"slice_id": sid, "tier": entry.get("tier") or ""})
    return missing


def _locked_slice(st: dict) -> str:
    """The current slice while it holds this scope until it is routed or waived, or ""."""
    current = st["current_slice"]
    return current if current and _needs_routing(st, current) else ""


def _holding_slice(st: dict, live: list[dict], branches: set, claim: dict | None = None) -> dict | None:
    """The slice of this branch that waits for a run, and everything else for it, touched before or not; None without one.

    The highest tier comes first, then the slice that holds the scope already, then the one that a run claims.
    """
    current, found = st["current_slice"], {}
    for info in sorted((s for s in live if _on_branch(s, branches)), key=lambda s: s["mtime_ns"]):
        found[info["slice_id"]] = info
    if current and current not in found:
        # Its file is gone, lies elsewhere or names another branch by now. The snapshot holds: neither to
        # delete a contract nor to move it away lowers a tier.
        stored = _stored_slice(st, current)
        if stored is not None:
            found[current] = stored
    if claim is not None:
        found[claim["slice_id"]] = claim
    claimed = claim["slice_id"] if claim is not None else None

    def order(s: dict) -> tuple:
        sid = s["slice_id"]
        return -_rank_of(st, s), sid != current, sid != claimed, -s["mtime_ns"], sid

    return min((s for s in found.values() if _is_pending(st, s)), key=order, default=None)


def _live_slice(live: list[dict], branches: set, slice_id: str) -> dict | None:
    """The slice file that a claim by id means: one of this branch before any other, then the newest."""
    named = [s for s in live if s["slice_id"] == slice_id and _claimable(s, branches)]
    return max(named, key=lambda s: (_on_branch(s, branches), s["mtime_ns"])) if named else None


def _stored_slice(st: dict, slice_id: str) -> dict | None:
    """A slice whose file cannot be used, for _touch_slice() to fill in from its snapshot; None without one."""
    if slice_id not in st["slices"]:
        return None
    return {
        "slice_id": slice_id, "branch": "", "tier": None, "test_paths": [], "base_sha": "", "file": None, "mtime_ns": 0,
        "requires_architect": False, "allowed_paths": [], "contract_sha256": "",
    }


def select_active_slice(
    st: dict, live: list[dict], branches: set, slice_file: dict | None = None, slice_id: str = ""
) -> dict | None:
    """The slice that the guard looks at, as its live description, or None."""

    def is_open(info: dict) -> bool:
        return not _is_closed(st, info)

    matching = [s for s in live if _on_branch(s, branches) and is_open(s)]
    current = st["current_slice"]

    def current_info() -> dict | None:
        if not current:
            return None
        for info in matching:
            if info["slice_id"] == current:
                return info
        stored = _stored_slice(st, current)
        return stored if stored is not None and is_open(stored) else None

    named = slice_file if slice_file is not None and _claimable(slice_file, branches) else None
    if named is None and slice_id:
        named = _live_slice(live, branches, slice_id)
    # While a T3/T4 slice of this branch is unrouted, claiming another slice cannot release the branch from it.
    holder = _holding_slice(st, live, branches, named)
    if holder is not None:
        return holder
    if named is not None:
        return named

    found = current_info()
    if found is not None:
        return found
    if not matching:
        return None
    return min(matching, key=lambda s: (-_rank_of(st, s), -s["mtime_ns"], s["slice_id"]))


def _settled_slice(st: dict, live: list[dict], branches: set) -> dict | None:
    """The closed slice that still stands for a branch on which select_active_slice() finds none, or None.

    A review has approved what there was. Until that is merged the change may go on growing, and what it is by then is held
    against this slice as against an open one. `live` has to be without the slices that are merged. The current one comes
    first, then the highest tier.
    """
    closed = [s for s in live if _in_force(st, s, branches) and _is_closed(st, s)]

    def order(s: dict) -> tuple:
        return s["slice_id"] != st["current_slice"], -_rank_of(st, s), -s["mtime_ns"], s["slice_id"]

    return min(closed, key=order, default=None)


def _pick_slice(
    st: dict, live: list[dict], gitdir: str, branches: set, slice_file: dict | None = None, slice_id: str = ""
) -> tuple[dict | None, str]:
    """(select_active_slice(), its id when it holds the scope, else ""). What holds the scope is snapshotted.

    A slice that nobody has touched yet may be routed already, by a run in the ledger. Then the next one is asked.
    """
    while True:
        info = select_active_slice(st, live, branches, slice_file, slice_id)
        if info is None or not _is_pending(st, info):
            return info, ""
        if _touch_slice(st, info, gitdir, branches)["stage"]:
            return info, info["slice_id"]


def _ran_before(gitdir: str, role: str, slice_id: str, branches: set, alone: bool) -> bool:
    """Whether the run ledger has a finished `role` run of this slice, on one of `branches` as far as both are known.

    A run that names no slice, and whose receipt does not say either which one it was routed to, was one for the
    first slice of its branch, and for no later one: it counts only for a slice that is `alone`.
    """
    for line in _read_text(_collab(gitdir, "telemetry", "runs.jsonl")).splitlines():
        if '"%s"' % role not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("role") != role or row.get("status") != "ok":
            continue
        cb = row.get("circuit_breaker") if isinstance(row.get("circuit_breaker"), dict) else {}
        if cb.get("synthetic") is True:
            continue
        routing = cb.get("routing") if isinstance(cb.get("routing"), dict) else {}
        label = row.get("slice_id") or routing.get("slice_id")
        row_branch = norm_branch(row.get("branch"))
        if label == slice_id and (not branches or not row_branch or row_branch in branches):
            return True
        if not label and alone and row_branch in branches - {""}:
            return True
    return False


def _touch_slice(st: dict, info: dict, gitdir: str, branches: set, set_current: bool = True) -> dict:
    """Snapshot the slice in `st` (which the caller may or may not save), and describe it.

    From the first touch on, the tier can only be raised, and `test_paths` and `base_sha` stay what they were. A base that
    is named only when this work was seen on some commit already is not noted down any more, and counts for nothing: it
    could hide what was committed before it. A slice that waits for a run is open, whatever has closed it before.
    Without `set_current`, the slice that holds the scope goes on holding it.
    """
    sid = info["slice_id"]
    entry = st["slices"].get(sid)
    alone = set(st["slices"]) <= {sid}
    if entry is None:
        rank = tier_rank(info["tier"] or "")
        is_wanted = _wants_architect(rank, _arch_required({}, info))
        designed = is_wanted and _ran_before(gitdir, "architect", sid, branches, alone)
        # An implementation without a design is not the one that a T4 slice waits for.
        built = (rank < 4 or designed) and _ran_before(gitdir, "implement", sid, branches, alone)
        entry = {"tier": info["tier"], "routed": "implement" if built else None, "closed": False}
        if designed:
            entry["arch_routed"] = "architect"
        if info.get("contract_sha256"):
            entry["contract_sha256"] = info["contract_sha256"]
        st["slices"][sid] = entry
    else:
        _sync_contract(entry, info)
        old_rank = _entry_rank(entry)
        new_rank = tier_rank(info["tier"])
        if new_rank > old_rank:
            entry["tier"] = info["tier"]
            if old_rank < 4 <= new_rank:
                entry["routed"] = None  # what was built while it was no T4 slice does not implement its design
                st["implement"]["pending"] = None
        if _wants_architect(_entry_rank(entry), _arch_required(entry, info)) and not entry.get("arch_routed"):
            if _ran_before(gitdir, "architect", sid, branches, alone):
                entry["arch_routed"] = "architect"
    required = _arch_required(entry, info)
    if required:
        entry["arch_required"] = required  # it only ever grows, as the tier does
    if not isinstance(entry.get("test_paths"), list):  # a new entry, or one that an older version has written
        entry["test_paths"] = list(info.get("test_paths") or [])
    if _is_full_sha(info.get("base_sha")) and not entry.get("base_sha") and not st.get("heads"):
        entry["base_sha"] = info["base_sha"]
    if set_current:
        st["current_slice"] = sid
    stage = _stage(_entry_rank(entry), entry)
    if stage:
        entry["closed"] = False
        _forget_closing(entry)
    return {
        "slice_id": sid,
        "tier": entry.get("tier") or "",
        "routed": entry.get("routed"),
        "arch_routed": entry.get("arch_routed"),
        **({"arch_required": list(entry["arch_required"])} if entry.get("arch_required") else {}),
        "stage": stage,
        "closed": bool(entry.get("closed")),
        "live_tier": info["tier"],
        "test_paths": entry["test_paths"],
        "base_sha": entry.get("base_sha") or "",  # never that of the file, which may be a later one by now
        "file": info.get("file"),
        "contract_sha256": info.get("contract_sha256") or "",
    }


def routing_required(active: dict | None) -> bool:
    """Whether production changes of this slice still need an `architect` or `implement` run (or a waiver)."""
    return active is not None and bool(active["stage"])


def _history_dir(ctx: dict) -> str:
    """Where the branches are that a change can start from: an isolated review tree has hardly any of its own."""
    return _author_dir(ctx["git_dir"]) or ctx["worktree_root"]


def _trunks(branch: str) -> list[str]:
    """What a branch starts from by default. A local trunk is no base of itself."""
    trunks = ["refs/remotes/origin/HEAD", "refs/remotes/origin/main", "refs/remotes/origin/master"]
    return trunks + (["refs/heads/main", "refs/heads/master"] if branch not in ("main", "master") else [])


def _merge_base(root: str, head: str, ref: str) -> str:
    """The merge base of `ref` and `head`, or ""."""
    if not ref or not head or ref.startswith("-"):
        return ""
    return _git_line(root, "merge-base", head if ref in ("HEAD", "@") else _remote_name(ref), head)


def _names_base(ctx: dict, root: str, head: str, ref: str, given: str) -> bool:
    """Whether `ref`, whose merge base with HEAD is `given`, names a base branch as _change_base() describes it."""

    def full_name(name: str) -> str:
        if not name or name.startswith("-") or name in ("HEAD", "@"):
            return ""
        return _git_line(root, "rev-parse", "--verify", "--quiet", "--symbolic-full-name", _remote_name(name))

    def is_remote_base(full: str) -> bool:
        """Whether this is a remote-tracking branch, and not the one of the current branch."""
        short = "/".join(full.split("/")[3:])  # what follows refs/remotes/<remote>/
        return full.startswith("refs/remotes/") and not (short and short == ctx["branch"])

    full = full_name(ref)
    local = full[len("refs/heads/") :] if full.startswith("refs/heads/") else ""
    if not is_remote_base(full) and (not local or local == ctx["branch"]):
        return False
    if given != head:
        return True
    if not ctx["branch"]:
        return False  # a detached HEAD does not tell whether this is the branch under review itself
    remotes = [full_name(local + "@{upstream}"), "refs/remotes/origin/" + local] if local else [full]
    return any(is_remote_base(remote) and _merge_base(root, head, remote) == given for remote in remotes)


def _base_tip(ctx: dict, base_ref: str) -> str:
    """The commit at the tip of the base branch of this checkout, or "" when that is not certain.

    That is the branch that _change_base() trusts by its name, else the first trunk. What a slice or `collab-base` has
    noted down, or a raw commit, never counts: a contract could retire itself with it.
    """
    root = _history_dir(ctx)
    head = _git_line(ctx["worktree_root"], "rev-parse", "--verify", "--quiet", "HEAD")

    def tip(ref: str) -> str:
        if head and not _merge_base(root, head, ref):
            return ""  # it shares no history with HEAD
        return _git_line(root, "rev-parse", "--verify", "--quiet", _remote_name(ref) + "^{commit}")

    named = [base_ref] if _names_base(ctx, root, head, base_ref, _merge_base(root, head, base_ref)) else []
    return next((found for found in map(tip, named + _trunks(ctx["branch"])) if found), "")


def _change_base(ctx: dict, base_ref: str, slice_base: str, dirty: bool = False) -> str:
    """The commit that this change starts from, or "" when that is not certain.

    A named base branch (-M <branch> or gate --base <branch>) stands on its own, except the current branch
    itself. A local one that holds HEAD needs a remote-tracking branch to confirm it, because `git branch tmp`
    makes one of any commit. Relative revisions and raw commits (HEAD, HEAD^) can only widen the change, never
    hide commits.
    """
    del dirty  # uncommitted files never prove that HEAD has no committed production changes below it
    root = _history_dir(ctx)
    head = _git_line(ctx["worktree_root"], "rev-parse", "--verify", "--quiet", "HEAD")

    def merge_base(ref: str) -> str:
        return _merge_base(root, head, ref)

    given = merge_base(base_ref)
    if base_ref and not given:
        _warn("WARNING: base %s has no merge base with HEAD" % sanitize_message_token(base_ref))
        return ""
    if _names_base(ctx, root, head, base_ref, given):
        return given
    trunk = next((found for found in map(merge_base, _trunks(ctx["branch"])) if found), "")
    # What the trunk holds is no part of this change, however old the base is that somebody has noted down.
    noted = [] if trunk else [slice_base, _read_text(os.path.join(ctx["git_dir"], "collab-base")).strip()]
    known = [found for found in [trunk, given] + [merge_base(ref) for ref in noted] if found]
    if not known:
        return ""
    base = _git_line(root, "merge-base", "--octopus", *known)  # the oldest of them
    if given == head or (base == head and not trunk):
        # HEAD as its own base is valid only when a trunk confirms it or HEAD has no parent.
        if base != head or (not trunk and _git_line(root, "rev-parse", "--verify", "--quiet", head + "^")):
            return ""
    return base


# The names of all files that differ between two commits, whatever diff.relative and submodule.<name>.ignore say.
NAME_FLAGS = ("--no-relative", "--no-renames", "--ignore-submodules=none", "--name-only", "-z")


# The same with the number of added and deleted lines of each, whatever a repository has set for its diffs.
COUNT_FLAGS = (
    "--no-ext-diff", "--no-textconv", "--no-relative", "--no-renames", "--ignore-submodules=none", "--numstat", "-z",
)
STATUS_FLAGS = ("--porcelain=v1", "--no-renames", "-z", "-uall", "--ignore-submodules=none")
MAX_COUNTED_BYTES = 1 << 20  # of an untracked file whose lines are counted


def _counted(out: bytes) -> dict[str, int | None]:
    """{path: added and deleted lines} of what `git diff --numstat -z` prints; None for a binary file."""
    found: dict[str, int | None] = {}
    for row in out.split(b"\0"):
        added, _, rest = row.partition(b"\t")
        deleted, _, name = rest.partition(b"\t")
        if name:
            is_text = added.isdigit() and deleted.isdigit()
            found[name.decode("utf-8", "surrogateescape")] = int(added) + int(deleted) if is_text else None
    return found


def _untracked_lines(path: str) -> int | None:
    """The lines of a file that git does not track yet, as it would count them; None for what is large, binary or none."""
    import stat

    try:
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            return 1
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_COUNTED_BYTES:
            return None
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    if b"\0" in data:
        return None
    return data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)


def _count_change(
    root: str, history_dir: str, base: str, head: str, status: bytes, timeout: int = 60
) -> dict[str, int | None] | None:
    """{path: changed lines} between `base` and what lies in the worktree, committed or not.

    That is one comparison: a line that a commit has written and the worktree writes anew counts once, and as much as it
    does behind the next commit. A file that the worktree has taken back is there with no lines. An isolated review tree
    does not have every `base`: there `history_dir` tells what is committed up to `head`, and what is not counts on top
    of it. Without a `base` it is only what is not committed. None when git cannot tell.
    """
    parts = []
    if base and os.path.realpath(history_dir) == os.path.realpath(root):
        parts.append(_git(root, "diff", *COUNT_FLAGS, base, "--", timeout=timeout))
    else:
        if base:
            parts.append(_git(history_dir, "diff", *COUNT_FLAGS, base, head, "--", timeout=timeout))
        if status or not base:
            parts.append(_git(root, "diff", *COUNT_FLAGS, "HEAD", "--", timeout=timeout))
    if None in parts:
        return None
    lines: dict[str, int | None] = {}
    for part in parts:
        for rel, count in _counted(part).items():
            before = lines.get(rel, 0)
            lines[rel] = None if count is None or before is None else before + count
    for item in status.split(b"\0"):
        if len(item) < 4:
            continue
        rel = item[3:].decode("utf-8", "surrogateescape").rstrip("/")
        if item[:2] == b"??":
            lines[rel] = _untracked_lines(os.path.join(root, rel))
        else:
            lines.setdefault(rel, 0)  # it differs from HEAD, and is what `base` has
    return lines


def _change_lines(cwd: str, base_ref: str, slice_base: str = "") -> tuple[str, dict[str, int | None] | None]:
    """(worktree root, {path: changed lines} since the merge base, uncommitted ones included).

    The second is None when git cannot tell, which the guard has to treat as a production change.
    """
    ctx = resolve_git_context(cwd)
    if ctx is None:
        return "", None
    root = ctx["worktree_root"]
    status = _git(root, "status", *STATUS_FLAGS)
    base = _change_base(ctx, base_ref, slice_base, bool(status)) if status is not None else ""
    head = _git_line(root, "rev-parse", "--verify", "--quiet", "HEAD")
    if not base or not head:
        return root, None
    return root, _count_change(root, _history_dir(ctx), base, head, status)


def _grade(lines: dict, root: str, gitdir: str, test_paths: list[str] | None) -> dict[str, dict]:
    """{path: {grade, lines}} of the production files among changed ones, as change-evidence.py takes them."""
    files = {}
    for rel in sorted(lines):
        is_production, why = classify_path(rel, root, gitdir, None, test_paths)
        if is_production:
            grade = "sensitive:" + sensitive_kind(rel) if why == "sensitive_config" else "prod"
            files[rel] = {"grade": grade, "lines": lines[rel]}
    return files


def _changed_production_files(
    cwd: str, gitdir: str, base_ref: str, slice_base: str = "", test_paths: list[str] | None = None
) -> tuple[str, dict[str, dict] | None]:
    """(worktree root, {path: {grade, lines}} of the production files that differ from the base of this change).

    The second is None when git cannot tell.
    """
    root, lines = _change_lines(cwd, base_ref, slice_base)
    return root, None if lines is None else _grade(lines, root, gitdir, test_paths)


# --------------------------------------------------------------------------------------------------
# One view of all state that concerns a run
# --------------------------------------------------------------------------------------------------


def _breaker_info(path: str, scope_key: str, breaker: dict | None, corrupt: str | None = None) -> dict:
    """The flat description of an open breaker, or of a corrupt file, that every reader here works with."""
    if corrupt is not None:
        breaker = {"rule": "state_corrupt", "level": "block", "reason": corrupt}
    info = {"scope_key": scope_key, "breaker_file": path, "corrupt": corrupt is not None}
    for field in ("rule", "required_action", "level", "round", "open_blocking", "trip_seq", "opened_at", "receipt", "reason"):
        info[field] = breaker.get(field)
    info["round"] = info["round"] or 0
    info["open_blocking"] = info["open_blocking"] or 0
    return info


def _entry_info(entry: dict | None) -> dict | None:
    if entry is None:
        return None
    if entry["corrupt"] is not None:
        return _breaker_info(entry["path"], entry["scope_key"], None, entry["corrupt"])
    breaker = entry["state"]["breaker"] if entry["state"] else None
    return _breaker_info(entry["path"], entry["scope_key"], breaker) if breaker else None


def _strictest(infos: list[dict]) -> dict | None:
    """state_corrupt and doctor before architect before implement; what blocks before what only directs."""
    if not infos:
        return None
    return max(
        infos,
        key=lambda i: (LEVEL_RANK[i["level"]], 3 if i["corrupt"] else ACTION_RANK[i["required_action"]], i["corrupt"]),
    )


def _run(
    branch: str = "", slice_id: str = "", slice_file: dict | None = None, resume: str = "", session_id: str = "",
    role: str = "", tier: str = "", cwd: str = "", base: str = "", synthetic: bool = False, claimed_branch: str = "",
    own_run: str = "",
) -> dict:
    """The identity of a run (or of a question about one), with the branch and slice already resolved.

    `own_run` is the directory that the run writes to. _view() fills in `gitdir`.
    """
    return {
        "role": role, "branch": norm_branch(branch), "claimed_branch": claimed_branch, "slice_id": slice_id,
        "slice_file": slice_file, "resume": resume, "session_id": session_id, "tier": tier, "cwd": cwd, "base": base,
        "synthetic": synthetic, "own_run": own_run, "gitdir": "",
    }


def _resolve_run(gitdir: str, branch: str, slice_id: str, slice_path: str, cwd: str, **more) -> dict:
    """Fill in the branch from the checkout, else from `branch` or the slice file, and the slice id from its file.

    A run works on what is checked out in `cwd`. Another `branch` (-B) does not move it to another scope: it
    is kept as `claimed_branch`, whose open breakers apply as well. Without `cwd` only `branch` counts.
    """
    slice_file, claimed, branch = None, "", norm_branch(branch)
    if slice_path:
        try:
            slice_file = _slice_info(os.path.abspath(slice_path))
        except (OSError, ValueError, RecursionError) as exc:
            raise UsageError("invalid slice file (%s): %s" % (slice_path, exc))
        slice_id = slice_id or slice_file["slice_id"]
    ctx = resolve_git_context(cwd or ".") if cwd or not branch else None
    # A checkout of another repository says nothing about this one, and a detached HEAD has no branch.
    if ctx and ctx["branch"] and ctx["git_common_dir"] == os.path.realpath(gitdir):
        claimed, branch = branch if branch != ctx["branch"] else "", ctx["branch"]
    if not branch and slice_file is not None:
        branch = slice_file["branch"]
    if not branch and slice_id:
        named = [s for s in load_slices(gitdir)[0] if s["slice_id"] == slice_id and s["branch"]]
        branch = max(named, key=lambda s: s["mtime_ns"])["branch"] if named else ""
    return _run(branch, slice_id, slice_file, cwd=cwd, claimed_branch=claimed, **more)


def _view(gitdir: str, run: dict, alias_fallback: bool = False) -> dict:
    """Read all breaker files once and work out which ones concern this run.

    Keys: scope_key ("" when unknown), path, state (a private copy, or None when that file is corrupt),
    loaded (its JSON before this run touched it), infos (open breakers that apply), claimed (the files of
    those that apply only because of the branch that -B claims), active, settled (_settled_slice() as _touch_slice()
    describes it, or None: there is one only without an open slice), holder ({slice_id, tier, stage} of the slice
    that holds the scope, whatever the run claims, or None), in_force (the slice files of this branch, without those
    that are merged already), retired (the ids of these), missing_contracts (_missing_contracts() of this branch, and
    after them inherited_contracts, which say the scope and the commit that they come from), inherited_contracts (those
    of _inherited() that nothing here stands for), inherited (the breaker files that apply because of a commit that this
    change carries), inherited_states (the states of all scopes that something was inherited from, or in whose commits a
    critic has found something), invalid_files (the names of the slice files nobody can read), has_slice (whether any
    contract is about this work), warnings, ambiguous.
    `alias_fallback` lets commands without a session find the scope of a renamed branch.

    What is inherited marks an info with `inherited`, and with `branch_gone` when nobody can work on its branch any more.
    """
    run["gitdir"] = os.path.realpath(gitdir)
    repo, scopes = _load_repo(gitdir), _load_scopes(gitdir)
    own = ["%s:%s" % (kind, value) for kind, value in (("branch", run["branch"]), ("slice", run["slice_id"])) if value]
    sid = run["resume"] or run["session_id"]
    aliases = own + (["session:" + sid] if sid else [])

    def having(alias: str) -> list[dict]:
        hits = [e for e in scopes if e["state"] and alias in e["state"]["aliases"]]
        return sorted(hits, key=lambda e: e["state"]["updated_at"] or "")

    resumed = having("session:" + run["resume"]) if run["resume"] else []
    scope_key = own[0] if own else (aliases[0] if aliases else "")
    path = scope_path(gitdir, scope_key) if scope_key else ""
    if resumed:
        scope_key, path = resumed[-1]["scope_key"], resumed[-1]["path"]
    elif alias_fallback and own and _entry_at(scopes, path) is None and having(own[0]):
        hit = having(own[0])[-1]
        scope_key, path = hit["scope_key"], hit["path"]

    warnings, infos, claimed = [], [_entry_info(repo)], set()
    claimed_key = "branch:" + run["claimed_branch"] if run["claimed_branch"] else ""
    if claimed_key:
        names = (sanitize_message_token(run["claimed_branch"]), sanitize_message_token(run["branch"]))
        warnings.append("WARNING: branch %s is not the one checked out: this counts for %s" % names)
    related = set()
    for e in scopes:
        info = _entry_info(e)
        known = e["state"]["aliases"] if e["state"] else []
        if e["path"] == path or set(aliases) & set(known):
            infos.append(info)
            related.add(e["path"])
        elif claimed_key and (claimed_key in known or e["path"] == scope_path(gitdir, claimed_key)):
            infos.append(info)
            claimed.add(e["path"])
        elif e["corrupt"] is not None:
            warnings.append(
                "WARNING: breaker state of another scope is corrupt: %s (see `circuit-breaker.py status`)"
                % sanitize_message_token(os.path.basename(e["path"]))
            )
    everything = [_entry_info(e) for e in [repo] + scopes]
    infos = [i for i in infos if i]
    # Before anything that needs a scope of this run: a detached HEAD has none, but it carries commits all the same.
    breakers, contracts = _inherited(run, scopes, path, related)
    for b in breakers:
        e = b["scope"]
        info = next((i for i in infos if i["breaker_file"] == e["path"]), None)  # there because -B claims its branch
        if info is None:
            info = _entry_info(e)
            infos.append(info)
        gone = not any(_resolve_ref(run["gitdir"], "refs/heads/" + name) for name in _branches_of(e["state"]))
        info.update(inherited=True, branch_gone=gone)
        why = "this change carries its commit %s" % b["head_sha"][:12]
        if b.get("via") == "worktree":
            why = "what it has stopped was done in this very worktree"
        warnings.append("WARNING: the breaker of %s applies here as well: %s" % (sanitize_message_token(e["scope_key"]), why))

    entry = _entry_at(scopes, path)
    st = None
    if scope_key and not (entry and entry["corrupt"] is not None):
        st = _clone(entry["state"]) if entry else _new_scope_state(scope_key)
    live, slice_warnings, invalid_files = load_slices_detailed(gitdir)
    critic_scopes = run["_merged_cache"]["critic_scopes"]
    inherited_from = {e["path"]: e["state"] for e in [found["scope"] for found in breakers + contracts] + critic_scopes}
    view = {
        "scope_key": scope_key, "path": path, "state": st, "loaded": json.dumps(st),
        "infos": infos, "claimed": claimed, "active": None, "settled": None, "branches": set(), "warnings": warnings,
        "ambiguous": not own and not resumed and any(i and i["level"] == "block" for i in everything),
        "aliases": aliases, "holder": None, "has_slice": True, "in_force": [], "invalid_files": invalid_files,
        "missing_contracts": [], "inherited_contracts": [], "retired": set(),
        "inherited": [b["scope"]["path"] for b in breakers], "inherited_states": list(inherited_from.values()),
    }

    def miss(own_missing: list[dict], present: set) -> None:
        """Fill in what is missing: what this scope has worked on itself, then what its commits have brought along."""
        absent = _absent_contracts(st, contracts, present | {m["slice_id"] for m in own_missing})
        view["inherited_contracts"] = absent
        fields = ("slice_id", "tier", "scope_key", "head_sha", "via")  # `via` is there only when no commit is
        view["missing_contracts"] = own_missing + [{field: c[field] for field in fields if field in c} for c in absent]

    if st is None:
        miss([], set())
        return view

    branches = {run["branch"]} if run["branch"] else set()
    if (resumed or alias_fallback or not branches) and scope_key.startswith("branch:"):
        branches.add(scope_key[len("branch:") :])
    warnings += slice_warnings
    slice_file, slice_id = run["slice_file"], run["slice_id"]
    claim = slice_file["slice_id"] if slice_file else slice_id
    foreign = slice_file is not None and not _claimable(slice_file, branches)
    if foreign:
        warnings.append("WARNING: slice file ignored, it belongs to another branch than this run")
    # A slice that is merged covers no further change of this branch, not even for a run that claims it.
    candidates = [s for s in live if _claimable(s, branches)]
    if slice_file is not None and not foreign:
        candidates.append(slice_file)
    retired = _merged_slices(st, candidates, run)
    live = [s for s in live if s["slice_id"] not in retired]
    for sid in sorted({claim, slice_id} & retired):
        text = "WARNING: slice %s is merged already and covers no further change (slice-init --force opens it again)"
        warnings.append(text % sanitize_message_token(sid))
    if slice_file is not None and slice_file["slice_id"] in retired:
        slice_file = None
    if slice_id in retired:
        slice_id = ""
    present = {s["slice_id"] for s in live if _in_force(st, s, branches)}
    if slice_file is not None and not foreign:
        present.add(slice_file["slice_id"])
    elif slice_id and _live_slice(live, branches, slice_id) is not None:
        present.add(slice_id)
    for contract in contracts:
        if contract["slice_id"] in present:
            _adopt(st, contract)
    info, locked = _pick_slice(st, live, gitdir, branches, slice_file, slice_id)
    if locked:
        entry = st["slices"][locked]
        view["holder"] = {"slice_id": locked, "tier": entry.get("tier") or "", "stage": _stage(_entry_rank(entry), entry)}
    settled = _settled_slice(st, live, branches) if info is None else None
    if settled is not None:
        # On a copy: to look at what is closed is no work on it. A review leaves it closed as well, whatever it says of the
        # change. But a run that the change needs by now, and that claims no slice, has to count for this one: there is no
        # other, and the change would wait for that run forever.
        view["settled"] = _touch_slice(_clone(st), settled, gitdir, branches)
        if run["role"] in ("architect", "implement") and not claim:
            view["active"] = view["settled"]
    # Claiming another slice does not release the scope from the one that holds it. But an architect or implement
    # run works on what it claims: that slice gets the credit, and no other one does when it is not known here.
    superseded = bool(locked and claim and claim != locked)
    aside = superseded and run["role"] in ("architect", "implement")
    if aside and claim in retired:
        info = None
    elif aside and slice_file:
        info = None if foreign else slice_file
    elif aside:
        info = _live_slice(live, branches, claim) or _stored_slice(st, claim)
    if info is not None:
        view["active"] = _touch_slice(st, info, gitdir, branches, set_current=not aside)
    if superseded and (info is None or not (aside or foreign)):
        text = "WARNING: slice %s is superseded by locked unrouted %s slice %s on this branch"
        if aside:
            text = "WARNING: slice %s is not known on this branch: the run counts for no slice, and %s slice %s stays unrouted"
            if claim in retired:
                text = text.replace("not known on this branch", "merged already")
        warnings.append(text % tuple(map(sanitize_message_token, (claim, st["slices"][locked]["tier"], locked))))
    view["branches"], view["retired"] = branches, retired
    view["in_force"] = [s for s in live if _in_force(st, s, branches)]
    miss(_missing_contracts(st, view["in_force"], retired, run, branches), present | {s["slice_id"] for s in view["in_force"]})
    active = view["active"]
    view["has_slice"] = bool(view["in_force"]) or (active is not None and bool(active["file"] or active["stage"]))
    return view


# --------------------------------------------------------------------------------------------------
# Preflight
# --------------------------------------------------------------------------------------------------


UNKNOWN_BASE = "cannot determine the base of this change; pass -M <base>"


def _graded_change(gitdir: str, run: dict, active: dict | None, evidence: dict) -> dict[str, dict] | None:
    """The second of _changed_production_files() for a run, by the tests of the slice; git is asked once per `evidence`."""
    if "changed" not in evidence:
        evidence["changed"] = _change_lines(run["cwd"], run["base"], active["base_sha"] if active else "")
    root, lines = evidence["changed"]
    if lines is None:
        return None
    test_paths = active["test_paths"] if active else None
    graded, key = evidence.setdefault("graded", {}), json.dumps(test_paths or [])
    if key not in graded:
        graded[key] = _grade(lines, root, gitdir, test_paths)
    return graded[key]


def _names_of(files: dict) -> str:
    """Changed files in short, or ""."""
    more = " and %d more" % (len(files) - 1) if len(files) > 1 else ""
    return next(iter(files)) + more if files else ""


def _production_change(gitdir: str, run: dict, active: dict | None, evidence: dict) -> str:
    """The production files that this change touches, in short; "" for none, and UNKNOWN_BASE when git cannot tell."""
    files = _graded_change(gitdir, run, active, evidence)
    return UNKNOWN_BASE if files is None else _names_of(files)


def _asked_by(reasons) -> str:
    """Behind the statement that there is no architect run: what asks for one below T4."""
    first = next(iter(reasons or []), "")
    return ", which %s asks for" % ("its contract" if first == "explicit" else first) if first else ""


def _live_routing(
    gitdir: str, run: dict, st: dict, active: dict | None, evidence: dict, shipping: bool = False
) -> tuple[str, str]:
    """(the stage that a slice is held at, why), ("", "") for none, by its snapshot and by what has changed so far.

    A contract can name too low a tier, and a change can outgrow the one that it began with. So the change itself has a
    say: it has a lowest tier of its own, it may ask for a design, and it may have gone far beyond the last implement
    run. Nothing of that is stored, so what is taken back does not count. When the change raises the tier, `active` says
    so in `effective_tier`.

    With `shipping`, a T1 slice whose change nobody can tell is held as well.
    """
    if active is None:
        return "", ""
    stage, own = active["stage"], tier_rank(active["tier"] or "")
    # Without a checkout of this repository nobody knows here what has changed.
    files = _graded_change(gitdir, run, active, evidence) if stage or shipping or _checkout(run) is not None else None
    if files is None:
        if stage or (shipping and own < ROUTED_MIN_TIER and not active["routed"]):
            return stage or "tier_routing", UNKNOWN_BASE
        return "", ""
    if not files:
        return "", ""
    change, root = _change_evidence(), evidence["changed"][0]
    floor, reasons = change.tier_floor(files, root)
    rank = max(own, floor)
    if rank > own:
        active["effective_tier"] = TIER_NAMES[rank]
    asked = [] if active.get("routed") else change.architect_evidence(files, root)
    outgrown = change.relock_reason(files, st.get("implemented"))
    stage = _stage(rank, active, asked)
    if not stage and not outgrown:
        return "", ""
    tier, names = active["tier"] or "tierless", _names_of(files)
    if stage:
        why = "%s slice changes production code (%s) without an %s run" % (tier, names, STAGE_ACTION[stage])
        if stage == "architect_routing" and rank < 4:
            why += _asked_by([*(active.get("arch_required") or []), *asked])
    else:
        why = "%s slice has outgrown its implement run, %s (%s)" % (tier, outgrown, names)
    if rank > own:
        why += ", and counts as %s by %s" % (TIER_NAMES[rank], ", ".join(reasons[:3]))
    return stage or "tier_routing", why


def _missing_slice(gitdir: str, run: dict, view: dict, evidence: dict, shipping: bool = False) -> str:
    """Why this change needs a slice contract first, or "".

    Only where a swarm works, and only for what is checked out from this repository. A base that nobody knows
    does not refuse a run, whose receipt then approves nothing either; but it does hold what is to be shipped.
    """
    ctx = resolve_git_context(run["cwd"] or ".")
    here = ctx is not None and ctx["git_common_dir"] == os.path.realpath(gitdir)
    if view["has_slice"] or not here or not swarm_active(gitdir, run["own_run"]):
        return ""
    names = _production_change(gitdir, run, None, evidence)
    if names in ("", UNKNOWN_BASE):
        return names if shipping else ""
    return "production code changed (%s), and no slice contract names this branch" % names


def _evaluate(gitdir: str, run: dict, evidence: dict) -> dict:
    """Decide on a run without writing anything.

    Returns {view, allow, state, tripped, info, reason}. `info` describes what refused; the state in
    `view` holds what preflight has to save. `evidence` caches the changed files between two calls,
    so that git does not run while the lock is held.
    """
    view = _view(gitdir, run)
    st, active, role = view["state"], view["active"], run["role"]
    decision = {"view": view, "allow": True, "state": "CLOSED", "tripped": False, "info": None, "reason": ""}

    def refuse(state: str, info: dict, tripped: bool = False) -> dict:
        decision.update(allow=False, state=state, info=info, reason=info["reason"], tripped=tripped)
        return decision

    if view["ambiguous"]:
        raise UsageError("ambiguous scope; pass -B <branch>")

    worst = _strictest(view["infos"])
    if worst is not None:
        decision.update(state="OPEN", info=worst, reason=worst["reason"])
        if worst["level"] == "block" and role in REFUSED_ROLES.get(worst["required_action"], ROLES):
            # Refused before it touched anything: what stays to be saved is what was there.
            view["state"] = json.loads(view["loaded"])
            return refuse("OPEN", worst)
    if run["synthetic"] or st is None:
        return decision

    def guard(rule: str, action: str, reason: str, about: dict | None = active) -> dict:
        info = _breaker_info(view["path"], view["scope_key"], {"rule": rule, "required_action": action, "reason": reason})
        info.update(round=len(st["rounds"]), slice_id=about["slice_id"] if about else "", tier=about["tier"] if about else "")
        if about and about.get("effective_tier"):
            info["effective_tier"] = about["effective_tier"]
        return refuse("GUARD", info)

    # A run that claims a slice which nobody knows here does not get past the one that holds this branch.
    waiting = active if active is not None else view["holder"]
    if role == "implement" and waiting is not None and waiting["stage"] == "architect_routing":
        # Whatever has changed so far: an implementation without a design is what this tier rules out.
        reason = "%s slice has no architect run yet" % (waiting["tier"] or "tierless")
        if tier_rank(waiting["tier"] or "") < 4:
            reason += _asked_by(waiting.get("arch_required"))
        return guard("architect_routing", "architect", reason, waiting)
    held = active if active is not None else view["settled"]
    # Whoever goes on with the run that was only cut short finds in the worktree what that one has built, and was let go for.
    cut = st.get("continuation")
    goes_on = bool(run.get("resume")) and isinstance(cut, dict) and run["resume"] == cut.get("session_id")
    is_unbuilt = held is not None and not held["routed"] and tier_rank(held["tier"]) < 4
    if role == "implement" and is_unbuilt and not goes_on and _checkout(run) is not None:
        # What was changed before the first implement run may ask for a design as well, whatever tier the contract names. On
        # a copy: a run that is let go keeps the tier of its slice. Whatever git cannot tell asks for nothing.
        about = dict(held)
        stage, why = _live_routing(gitdir, run, st, about, evidence)
        if stage == "architect_routing":
            view["active"] = about  # for the receipt, which says what the refusal is about
            return guard(stage, STAGE_ACTION[stage], why, about)
    if role == "implement" and st["implement"]["pending"] is not None:
        last = st["tests"]["last"]
        if last == "red":
            # One red counts once: not again for a retry that never got to work, nor after an override.
            st["implement"]["pending"] = None
            st["implement"]["stalls"] += 1
            if st["implement"]["stalls"] >= MAX_STALLS:
                reason = "implement left the tests red %d times" % st["implement"]["stalls"]
                head = _work_commit(gitdir, run["cwd"])
                trip(st, "implement_stall", "architect", "block", reason, head_sha=head, where=gitdir)
                return refuse("OPEN", _breaker_info(view["path"], view["scope_key"], st["breaker"]), tripped=True)
        elif last != "pass":
            return guard("implement_unverified", "verify", "the last implement run was neither tested nor reviewed")

    if role not in REVIEW_ROLES:
        return decision
    stage, why = _live_routing(gitdir, run, st, held, evidence)
    if stage:
        view["active"] = held  # for the receipt, which says what the refusal is about
        return guard(stage, STAGE_ACTION[stage], why, held)
    # Without a checkout of this repository, nobody knows here what has changed.
    for contract in view["inherited_contracts"] if _checkout(run) is not None else []:
        reason = _absent_reason(contract)
        if not contract["stage"] and not contract.get("taken_back"):
            view["warnings"].append("WARNING: %s; it holds back what is shipped" % reason)
            continue
        names = _production_change(gitdir, run, _contract_scope(contract), evidence)
        if names:
            left = "it still waits for a run" if contract["stage"] else "no review has approved it yet"
            refused = guard("missing_contract", "restore_slice", "%s, and %s: %s" % (reason, left, names), contract)
            refused["info"].update(inherited_from=contract["scope_key"], branch=run["branch"])
            return refused
    why = _missing_slice(gitdir, run, view, evidence)
    return guard("slice_missing", "slice_init", why) if why else decision


def _absent_reason(missing: dict) -> str:
    """Why a contract of view["missing_contracts"] is missed."""
    names = (missing["tier"] or "tierless", sanitize_message_token(missing["slice_id"]))
    if not missing.get("scope_key"):
        return "%s slice %s was worked on here, but no slice file has its contract for this branch any more" % names
    if missing.get("via") == "worktree":
        text = "%s slice %s of %s was begun in this very worktree, but no slice file has its contract for this branch"
        return text % (names + (sanitize_message_token(missing["scope_key"]),))
    where = (sanitize_message_token(missing["scope_key"]), missing["head_sha"][:12])
    return "%s slice %s of %s is part of this change (commit %s), but no slice file has its contract for this branch" % (names + where)


def _contract_scope(contract: dict) -> dict:
    """What _production_change() asks of an active slice, for one of _inherited()."""
    tests = contract["entry"].get("test_paths")
    return {"base_sha": "", "test_paths": tests if isinstance(tests, list) else []}


def _routing_field(active: dict | None) -> dict | None:
    """What a ticket and a receipt say of the slice.

    `arch_routed` is there only once the slice has it, `arch_required` only when something asks for a design, and
    `effective_tier` only when the change raises the tier.
    """
    if not active:
        return None
    field = {k: active[k] for k in ("slice_id", "tier", "routed")}
    field.update({k: active[k] for k in ("arch_routed", "arch_required", "effective_tier") if active.get(k)})
    return field


def _circuit_field(
    phase: str, synthetic: bool, state: str, view: dict, info: dict | None, reason: str, tripped: bool = False
) -> dict:
    """The `circuit_breaker` object of receipt.json."""
    st = view.get("state")
    return {
        "phase": phase,
        "synthetic": synthetic,
        "state": state,
        "tripped": tripped,
        "rule": info["rule"] if info else None,
        "required_action": info["required_action"] if info else None,
        "round": len(st["rounds"]) if st else (info["round"] if info else 0),
        "cycle_id": st["cycle_id"] if st else 1,
        "reason": reason,
        "scope_key": view.get("scope_key") or None,
        "breaker_file": (info or {}).get("breaker_file") or view.get("path") or None,
        "routing": _routing_field(view.get("active")),
        "ledger_open": len(ledger_open(st)) if st and "findings_ledger" in st else 0,
    }


def _refused_receipt(args, gitdir: str, run: dict, circuit: dict) -> dict:
    """receipt.json of a run that never started, with the fields that claude-run.sh writes."""
    row = {
        "receipt_version": RECEIPT_VERSION,
        "ts": _now(), "plugin_version": _plugin_version(), "repo": _repo_name(gitdir), "branch": run["branch"],
        "slice_id": run["slice_id"], "tier": run["tier"] or "unspecified", "role": run["role"],
        "status": "breaker_refused", "scope_violated": None, "scope_check": None, "verdict": None,
        "session_id": run["resume"] or run["session_id"], "model": args.model, "effort": args.effort,
        "independence": "resumed" if run["resume"] else "fresh", "session_origin_role": None,
        "head_sha": None, "base_sha": None, "tree": None, "patch_id": None,
        "schema_sha256": None, "cli_exit_code": None,
        "resume_gap_sec": None, "duration_ms": 0, "session_cost_usd": 0,
        "input_tokens": 0, "cache_read_tokens": 0, "cache_creation_tokens": 0, "cache_hit_pct": None,
        "output_tokens": 0, "thinking_tokens": 0, "actual_models": [], "open_blocking": None, "open_minor": None,
        "findings_total": None, "findings_confirmed": None, "findings_suspected": None,
        "not_checked_count": None, "not_checked_material": None,
        "reviewed_files_count": None, "minor_undisposed": None, "open_suspected": None, "cli_version": None,
    }
    row["circuit_breaker"] = circuit
    return row


_LEASE_SHELLS = ("sh", "bash", "zsh", "dash", "env")


def _is_runner(words: list[str]) -> bool:
    """Whether a command line is that of claude-run.sh, or of claude itself, behind at most a shell and its options.

    What only names one of them, like `sleep 9 claude-run.sh`, is none.
    """
    words = list(words)
    while words and os.path.basename(words[0]) in _LEASE_SHELLS:
        words.pop(0)
        while words and words[0][:1] in ("-", "+"):
            option = words.pop(0)
            if option == "--":
                break
            if option.startswith("--"):
                continue
            if "c" in option:
                return False  # the program is a text, and no file
            if option[-1] in "oO":
                words = words[1:]  # `-o pipefail`
        while words and re.match(r"[A-Za-z_]\w*=", words[0]):
            words.pop(0)
    return bool(words) and os.path.basename(words[0]) in ("claude-run.sh", "claude")


def _check_lease_pid(pid: int) -> None:
    """Refuse a lease to anything but a running claude-run.sh of this user.

    While that process lives, the hooks let production code change. Who could name any other one would be rid of them.
    """
    import subprocess

    if pid <= 0:
        raise UsageError("--lease-pid takes the number of a process, not %d" % pid)
    try:
        os.kill(pid, 0)
    except (OSError, OverflowError):
        raise UsageError("--lease-pid %d is no running process of this user" % pid)
    words: list[str] = []
    is_foreign = False
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            words = [word.decode("utf-8", "surrogateescape") for word in f.read().split(b"\0") if word]
        is_foreign = os.stat("/proc/%d" % pid).st_uid != os.getuid()
    except OSError:
        words = []  # a Mac has no /proc
    if is_foreign:
        raise UsageError("--lease-pid %d is a process of another user" % pid)
    is_runner = _is_runner(words)
    if not words:
        command = ["/bin/ps", "-ww", "-p", str(pid), "-o", "command="]
        try:
            proc = subprocess.run(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5
            )
            text = proc.stdout.decode("utf-8", "surrogateescape").strip() if proc.returncode == 0 else ""
        except (OSError, ValueError, subprocess.SubprocessError):
            text = ""
        if not text:
            raise StateUnavailable("cannot tell what process %d is, because `%s` says nothing" % (pid, " ".join(command)))
        # ps quotes nothing, so a path with a space in it counts only when there is such a file.
        spaced = re.match(r"(?:\S*/)?(?:sh|bash|zsh|dash)(?:\s+-[abd-zA-Z]+)*\s+(/.*?/claude-run\.sh)(?:\s|\Z)", text)
        is_runner = _is_runner(text.split()) or bool(spaced and os.path.isfile(spaced.group(1)))
    if not is_runner:
        raise UsageError("--lease-pid %d is no claude-run.sh, so it gets no lease to write production code" % pid)


def _ticket_digest(ticket: dict) -> bytes:
    """The SHA-256 of what a ticket says, without its nonce."""
    import hashlib

    body = json.dumps({k: v for k, v in ticket.items() if k != "nonce"}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("ascii")).hexdigest().encode("ascii")


def _mint_ticket(gitdir: str, body: dict) -> str:
    """The nonce of a ticket that says `body`: with it `record` counts this one run, once.

    It names a file that holds the digest of the ticket. So nobody can make up a run, count one twice or move the nonce
    onto a ticket that says something else. Raises StateUnavailable.
    """
    import secrets
    import stat

    directory, nonce = _collab(gitdir, ".tickets"), secrets.token_hex(16)
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError("%s is no directory" % directory)
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.chmod(directory, 0o700)
        for name in _list_names(directory):  # those of runs that never came back
            path = os.path.join(directory, name)
            try:
                if time.time() - os.lstat(path).st_mtime > TICKET_MAX_AGE:
                    os.unlink(path)
            except OSError:
                pass
        _write_once(os.path.join(directory, nonce), _ticket_digest(body) + b"\n")
    except OSError as exc:
        raise StateUnavailable("cannot write the nonce of a ticket: %s" % exc)
    return nonce


def _checked_ticket(gitdir: str, ticket: dict) -> str:
    """The file of the nonce, when preflight has issued this very ticket and nobody has used it; else StateUnavailable.

    The ticket of another version of the plugin is refused like a forged one, but the message names both versions.
    """
    import stat

    nonce, tschema = ticket.get("nonce"), ticket.get("ticket_schema")
    skew = "plugin version skew: preflight=%s, current=%s, ticket_schema=%s, expected=%d" % (
        sanitize_message_token(ticket.get("plugin_version") or "unknown"),
        _plugin_version(),
        sanitize_message_token(str(tschema)) if tschema is not None else "legacy",
        TICKET_SCHEMA,
    )
    if not isinstance(nonce, str) or not re.match(r"\A[0-9a-f]{32}\Z", nonce):
        raise StateUnavailable("this ticket has no nonce of preflight (%s)" % skew)
    if tschema != TICKET_SCHEMA:
        raise StateUnavailable("ticket schema mismatch (%s)" % skew)
    path = _collab(gitdir, ".tickets", nonce)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            noted = os.read(fd, 256) if stat.S_ISREG(os.fstat(fd).st_mode) else b""
        finally:
            os.close(fd)
    except FileNotFoundError:
        raise StateUnavailable("this ticket was used already, or preflight has never issued it")
    except OSError as exc:
        raise StateUnavailable("cannot read the nonce of this ticket: %s" % exc)
    if noted.strip() != _ticket_digest(ticket):
        raise StateUnavailable("this ticket does not say what preflight has issued")
    return path


def cmd_preflight(args) -> int:
    gitdir = _cli_gitdir(args)
    if not gitdir:
        # Nothing to guard and nowhere to store it: the run goes on, and its receipt says so.
        row = {"schema": SCHEMA, "unavailable": "not a git repository", "role": args.role}
        atomic_write_json(args.ticket, row)
        return 0
    synthetic = _is_synthetic()
    has_lease = args.role == "implement" and not synthetic and args.lease_pid != 0
    if has_lease:
        _check_lease_pid(args.lease_pid)
    run = _resolve_run(
        gitdir, args.branch, args.slice, args.slice_file, args.cwd or os.getcwd(),
        role=args.role, tier=args.tier, base=args.base, resume=args.resume, session_id=args.session_id,
        synthetic=synthetic, own_run=os.path.dirname(os.path.abspath(args.receipt)),
    )
    evidence: dict = {}
    decision = _evaluate(gitdir, run, evidence)

    def changed(d: dict) -> bool:
        return not synthetic and json.dumps(d["view"]["state"]) != d["view"]["loaded"]

    def give_up(exc: StateUnavailable) -> None:
        """Refuse before paying: the outcome of this run could not be counted either."""
        circuit = _circuit_field("preflight", synthetic, "UNAVAILABLE", decision["view"], None, str(exc))
        atomic_write_json(args.receipt, _refused_receipt(args, gitdir, run, circuit), mode=0o600)

    try:
        if changed(decision):
            head = _work_commit(gitdir, run["cwd"])
            with _Lock(gitdir, CLI_LOCK_TIMEOUT):
                decision = _evaluate(gitdir, run, evidence)  # again, on what is there now
                if changed(decision):
                    view = decision["view"]
                    _add_head(  # that alone is no reason to write anything
                        view["state"], head, cwd=gitdir, base=run["base"], other_scopes=_load_scopes(gitdir),
                        own_path=view["path"], role=run["role"], own_branches=view["branches"],
                    )
                    _note_worktree(view["state"], run["cwd"], gitdir)
                    _save_state(view["path"], view["state"], json.loads(view["loaded"])["seq"])
    except StateUnavailable as exc:
        give_up(exc)
        raise

    view, info = decision["view"], decision["info"]
    for text in view["warnings"]:
        _warn(text)
    if not decision["allow"]:
        circuit = _circuit_field("preflight", synthetic, decision["state"], view, info, decision["reason"], decision["tripped"])
        atomic_write_json(args.receipt, _refused_receipt(args, gitdir, run, circuit), mode=0o600)
        if not synthetic:
            seq = view["state"]["seq"] if view["state"] else 0
            for event in (["trip"] if decision["tripped"] else []) + ["refuse"]:
                _log_event(gitdir, _event(event, info["scope_key"], "runner:" + run["role"], info["reason"], info, seq))
        _warn(_refusal_message(decision["state"], info))
        return EX_REFUSED

    active = view["active"]
    lease = _lease_path(gitdir, args.lease_pid) if has_lease else ""
    ticket = {
        "schema": SCHEMA,
        "ticket_schema": TICKET_SCHEMA,
        "plugin_version": _plugin_version(),
        "gitdir": gitdir,
        "role": run["role"],
        "resume": args.resume or None,
        **({"lease_path": lease} if lease else {}),
        "synthetic": synthetic,
        "scope_key": view["scope_key"],
        "breaker_file": view["path"],
        "cycle_id": view["state"]["cycle_id"] if view["state"] else 1,
        "reset_seq": view["state"]["reset_seq"] if view["state"] else 0,
        "aliases": view["aliases"],
        "session_id": run["resume"] or run["session_id"],
        "cwd": os.path.realpath(run["cwd"]),
        "base": run["base"],
        "routing": _routing_field(active),
        "contract_sha256": (active.get("contract_sha256") or "") if active else "",
        # Every contract of this branch: a review looks at the whole change, and so settles all of them.
        "in_force": [
            {"slice_id": s["slice_id"], "tier": s.get("tier") or "", "contract_sha256": s.get("contract_sha256") or ""}
            for s in view["in_force"]
        ],
        # Blocking breakers of the same branch, slice or session that are stored under another scope.
        # They refused other roles, so the run that they asked for has to be able to resolve them.
        "related": [
            {"file": os.path.basename(i["breaker_file"]), "trip_seq": i["trip_seq"]}
            for i in view["infos"]
            if not i["corrupt"] and i["level"] == "block" and i["scope_key"] != "repo" and i["breaker_file"] != view["path"]
            # A design can be made from any checkout, but a fix only where its branch is checked out. That branch may
            # be gone, and then whoever carries its commits is the only one left to mend them.
            and (
                run["role"] == "architect"
                or (i["branch_gone"] if i.get("inherited") else i["breaker_file"] not in view["claimed"])
            )
        ],
        "issued_at": _now(),
    }
    if not synthetic:  # nobody counts a synthetic run, so nothing would use its nonce up
        try:
            ticket["nonce"] = _mint_ticket(gitdir, ticket)
        except StateUnavailable as exc:
            give_up(exc)
            raise
    if lease:
        # While this process lives, the hooks know that the production code which changes is that of an implement run.
        row = {"pid": args.lease_pid, "ts": _now(), "ts_unix": int(time.time()), "branch": run["branch"]}
        atomic_write_json(lease, dict(row, cwd=ticket["cwd"]), mode=0o600)
    atomic_write_json(args.ticket, ticket)
    return 0


def _lease_path(gitdir: str, pid: int) -> str:
    """Where an implement run says that it is at work. The name begins with a dot, so it is no activity by itself."""
    return _collab(gitdir, ".prodfp", "leases", "%d.json" % pid)


def _end_lease(ticket: dict) -> None:
    """The run is over. claude-run.sh removes the file as well, when it ends without a record."""
    path = ticket.get("lease_path")
    gitdir = ticket.get("gitdir")
    if not isinstance(path, str) or not isinstance(gitdir, str):
        return
    if os.path.dirname(path) != os.path.dirname(_lease_path(gitdir, 0)):
        return
    try:
        os.unlink(path)
    except OSError:
        pass


# --------------------------------------------------------------------------------------------------
# Record
# --------------------------------------------------------------------------------------------------


def _norm_finding_file(name, cwd: str) -> str:
    """The file of a finding as a path below the worktree: without its line, `./` and the -C directory."""
    f = re.sub(r"(?::\d+)+\Z", "", name.strip()) if isinstance(name, str) else ""
    for root in (cwd, os.path.realpath(cwd)) if cwd else ():
        if f.startswith(root.rstrip("/") + "/"):
            f = f[len(root.rstrip("/")) + 1 :]
            break
    while f.startswith("./"):
        f = f[2:]
    return f


def _read_review(raw, receipt: dict, cwd: str, receipt_path: str) -> dict:
    """What the state keeps of a review: verdict, open blockers and where the rest is."""
    output = raw.get("structured_output") if isinstance(raw, dict) else None
    output = output if isinstance(output, dict) else {}
    findings = output.get("findings")
    if isinstance(findings, list):
        blockers = [
            {"id": str(f.get("id")), "file": _norm_finding_file(f.get("file"), cwd)}
            for f in findings
            if isinstance(f, dict) and f.get("status") == "open" and f.get("severity") != "minor"
        ]
        total = len(findings)
    else:
        # Without the findings only their number is known. It must not get lost.
        count = receipt.get("open_blocking")
        blockers = [{"id": "unlisted-%d" % (n + 1), "file": ""} for n in range(count if _is_int(count) else 0)]
        total = receipt.get("findings_total") if _is_int(receipt.get("findings_total")) else 0
    verdict = output.get("verdict", receipt.get("verdict"))
    return {
        "verdict": verdict if isinstance(verdict, str) else None,
        "blockers": blockers,
        "findings_total": total,
        "receipt": receipt_path,
        "ts": _now(),
    }


def ledger_open(st: dict) -> list[str]:
    """The keys of all blocking findings that no reviewer has accounted for yet."""
    return sorted(k for k, e in st["findings_ledger"].items() if e["status"] == "open")


def _open_note(st: dict) -> str:
    """What to say of the findings that are still open, or ""."""
    keys = ledger_open(st)
    if not keys:
        return ""
    return "%d finding(s) stay open until a reviewer accounts for them: %s" % (len(keys), ", ".join(keys[:20]))


def _numbered_id(seen: dict, fid: str) -> str:
    """`fid`, or `fid#2` and so on when one review uses it again for another finding. `seen` counts them."""
    seen[fid] = seen.get(fid, 0) + 1
    return fid if seen[fid] == 1 else "%s#%d" % (fid, seen[fid])


def _opening_key(ledger: dict, sid: str, fid: str) -> str:
    """Where a review puts a finding that blocks. The ids of two reviewers have nothing to do with each other."""
    for key, e in ledger.items():
        if e["sid"] == sid and e["id"] == fid:
            return key
    if fid in ledger:
        return fid  # that of another reviewer, by its key
    short = "%s@%s" % (fid, sid[:8])
    return short if short not in ledger else "%s@%s" % (fid, sid)


def _closing_key(ledger: dict, sid: str, fid: str) -> str | None:
    """The finding that a reviewer accounts for: its own (by bare id), or any finding by its full ledger key."""
    for key, e in ledger.items():
        if e["sid"] == sid and e["id"] == fid:
            return key
    if fid in ledger:
        return fid
    for key, e in ledger.items():
        if fid == "%s@%s" % (e["id"], e["sid"]):
            return key
    return None


def _why_held(e: dict, f: dict, sid: str, tree: str, patch_id) -> str:
    """Why the word of a reviewer does not close a finding, or ""."""
    rationale = f.get("disposition_rationale")
    if len(" ".join(rationale.split()) if isinstance(rationale, str) else "") < MIN_RATIONALE:
        return "no_rationale"
    if f.get("evidence") not in ("executed", "traced"):
        return "weak_evidence"
    if f["status"] == "fixed":
        same = tree == e.get("tree") or (_is_real(patch_id) and patch_id == e.get("patch_id"))
        return "same_code" if same else ""
    return "" if sid == e["sid"] else "not_its_reviewer"


def _apply_ledger(
    st: dict, sid: str, raw, review: dict, receipt: dict, subject: str, cwd: str, open_only: bool = False
) -> None:
    """Open what a review blocks on, and close what it accounts for.

    With `open_only` it closes nothing: a review that comes late knows nothing of what was found since.

    An approval as such closes nothing, or a fresh reviewer that never heard of a finding would settle it. A
    finding is closed by `fixed` (other code than it was found in), or by `withdrawn` or a lower severity (the
    reviewer that found it), each with a rationale and evidence. `held` says why an open one is still open.
    """
    ledger = st["findings_ledger"]
    tree = receipt["tree"] if _is_real(receipt.get("tree")) else subject
    patch_id = receipt.get("patch_id")
    output = raw.get("structured_output") if isinstance(raw, dict) else None
    findings = output.get("findings") if isinstance(output, dict) else None
    if isinstance(findings, list):
        # Now that this session says what it found, the numbers that stood for it are of no use any more.
        numbers = [k for k, e in ledger.items() if e["sid"] == sid and e["id"].startswith("unlisted-")]
        for key in numbers if not open_only else []:
            del ledger[key]
        findings = [f for f in findings if isinstance(f, dict)]
    else:
        findings = [dict(b, status="open", severity=None) for b in review["blockers"]]

    named = set()
    seen_open: dict[str, int] = {}
    for f in findings:
        if f.get("status") != "open" or f.get("severity") == "minor":
            continue
        fid = _numbered_id(seen_open, str(f.get("id")))
        key = _opening_key(ledger, sid, fid)
        named.add(key)
        old = ledger.get(key) or {"id": fid, "sid": sid}
        ledger[key] = dict(
            old, status="open", severity=f.get("severity"),
            file=_norm_finding_file(f.get("file"), cwd), reason=None, closed_by=None,
            held=old.get("held") if open_only else None,
            round=len(st["rounds"]), tree=tree, patch_id=patch_id, head_sha=receipt.get("head_sha"),
            receipt=review["receipt"],
        )
    if open_only:
        return
    for f in findings:
        word = f.get("status")
        if word == "open" and f.get("severity") == "minor":
            word = "downgraded"
        if word not in ("fixed", "withdrawn", "downgraded"):
            continue  # open and blocking, which is done, or no word that closes anything
        key = _closing_key(ledger, sid, str(f.get("id")))
        if key is None or key in named or ledger[key]["status"] != "open":
            continue
        named.add(key)
        why = _why_held(ledger[key], f, sid, tree, patch_id)
        if why:
            ledger[key]["held"] = why
        else:
            ledger[key].update(status=word, reason=f["disposition_rationale"][:500], closed_by=sid, held=None)
    for key, e in ledger.items():
        if e["status"] == "open" and key not in named:
            e["held"] = "omitted"


def receipt_digest(receipt: dict) -> str:
    """The identity of a receipt, whatever `record` has added to it."""
    import hashlib

    body = {k: v for k, v in receipt.items() if k != "circuit_breaker"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _log_review(
    st: dict, sid: str, receipt: dict, review: dict, receipt_path: str, ticket: dict | None = None,
    head_sha: str | None = None,
) -> dict:
    """Append a review to the log, and return its row.

    `sound` says that nothing is wrong with the receipt itself, whatever code it is about, and `independence` is that of
    the reviewer: whoever goes on with a session knows what was said there.
    """
    ticket = ticket or {}
    role = ticket.get("role") or receipt.get("role")
    resumed = bool(ticket.get("resume")) or role == "rereview" or receipt.get("independence") != "fresh"
    row = {
        "session_id": sid, "tree": receipt.get("tree"), "patch_id": receipt.get("patch_id"), "base_sha": receipt.get("base_sha"),
        "verdict": review["verdict"], "open_blocking": len(review["blockers"]),
        "not_checked_material": receipt.get("not_checked_material"),
        "receipt": receipt_path, "receipt_sha256": receipt_digest(receipt), "waived": False, "ts": _now(),
        "ts_ns": time.time_ns(),  # tells apart what one reviewer said twice within a second
        "role": role, "independence": "resumed" if resumed else "fresh", "head_sha": head_sha or None,
        "sound": _intrinsic_rejection(receipt) is None,
    }
    st["review_log"] = (st["review_log"] + [row])[-MAX_REVIEW_LOG:]
    return row


def _is_adverse(row: dict) -> bool:
    """Whether a logged review has found something to say against the code, waived or not."""
    return bool(row.get("verdict") != "approved" or row.get("open_blocking") or row.get("not_checked_material"))


def _is_veto(row: dict) -> bool:
    """Whether a logged review stands against the code that it is about."""
    return not row.get("waived") and _is_adverse(row)


def _is_new_subject(st: dict, previous: dict | None, receipt: dict, subject: str) -> bool:
    """Whether a review is about other code than the one before it, which is `previous` in the log."""
    if st["rounds"]:
        return st["rounds"][-1]["subject"] != subject
    # An implement run has begun a new cycle since. When it has changed nothing, this is no other code.
    return previous is None or not _is_real(receipt.get("tree")) or previous.get("tree") != receipt["tree"]


def _new_severe(before: dict, st: dict) -> list[str]:
    """The open critical and high findings that nobody knew `before` a review, which are the ones that were open then.

    One that was known as a lesser finding is new as a severe one. The id of another reviewer means the same finding only
    when it names the same file.
    """
    known = [b for b in before.values() if b.get("severity") in SEVERE]
    return sorted(
        k for k, e in st["findings_ledger"].items()
        if e["status"] == "open"
        and e.get("severity") in SEVERE
        and not (k in before and before[k].get("severity") in SEVERE)
        and not any(
            b["id"] == e["id"] and (b["sid"] == e["sid"] or (b.get("file") and b.get("file") == e.get("file"))) for b in known
        )
    )


def _add_to_round(st: dict, sid: str, review: dict, subject: str) -> None:
    """Reviews of the same subject are one round. After an approved one that left nothing open, a new cycle begins."""
    rounds = st["rounds"]
    if rounds and rounds[-1]["subject"] == subject:
        rounds[-1]["reviews"][sid] = review
        return
    if rounds and converged(rounds[-1]) and not ledger_open(st):
        _new_cycle(st, settled=True)
    st["rounds"].append({"subject": subject, "reviews": {sid: review}})


def _reviewed_commit(gitdir: str, receipt: dict, aliases: list[str]) -> str:
    """The commit that a review was about, or "" when the receipt names none.

    That of an isolated review tree is a neutral one, which never gets merged. So the tip of the branch comes first,
    when it has the very tree that was reviewed.
    """
    if _is_real(receipt.get("tree")):
        for name in [a[len("branch:") :] for a in aliases if a.startswith("branch:")]:
            tip = _git_line(gitdir, "rev-parse", "--verify", "--quiet", "refs/heads/" + name)
            if tip and _git_line(gitdir, "rev-parse", "--verify", "--quiet", tip + "^{tree}") == receipt["tree"]:
                return tip
    head = receipt.get("head_sha")
    return head if isinstance(head, str) else ""


def _seen_commit(gitdir: str, ticket: dict, receipt: dict, aliases: list[str]) -> str:
    """The commit that a finished run was about, or "" when nobody can tell.

    Never the neutral one of an isolated review tree, which no branch will ever carry.
    """
    cwd = ticket.get("cwd") or ""
    found = _reviewed_commit(gitdir, receipt, aliases)
    ctx = resolve_git_context(cwd) if cwd else None
    if ctx is not None and _author_dir(ctx["git_dir"]) and found == (receipt.get("head_sha") or ""):
        return _commit_of_tree(gitdir, ctx["branch"], receipt.get("tree"))
    return found if _is_full_sha(found) else _work_commit(gitdir, cwd)


def _closing_head(gitdir: str, receipt: dict, aliases: list[str]) -> str | None:
    """The commit with which an approved review closes its slice.

    None when the review saw no change, which closes nothing, and "" when git cannot tell which commit it was.
    """
    if receipt.get("patch_id") == "empty":
        return None
    head, base_sha = _reviewed_commit(gitdir, receipt, aliases), receipt.get("base_sha")
    for sha in (head, base_sha):
        if not _is_full_sha(sha) or not _git_line(gitdir, "rev-parse", "--verify", "--quiet", sha + "^{commit}"):
            return ""
    return None if _git(gitdir, "merge-base", "--is-ancestor", head, base_sha) is not None else head


def _judge_round(
    st: dict, active: dict | None, review: dict, log, closed_head: str | None = "", contract_sha256: str = "",
    in_force: list[dict] | None = None, severe_new=(), head_sha: str | None = None, where: str = "",
) -> bool:
    """What the last round means now that `review` is in it; True when it tripped the breaker.

    `closed_head` is that of _closing_head(): a slice that this closes is done once that commit is merged.
    `contract_sha256` is the contract that the review was started under, and `in_force` are all of its branch then, as
    {slice_id, tier, contract_sha256}: the review settles, or opens again, each of them and not only the active one.
    `severe_new` is what _new_severe() says of it, and `head_sha` the commit that it is about, which git knows in `where`.
    """
    rounds = st["rounds"]
    targets = [(s["slice_id"], s.get("tier") or "", s.get("contract_sha256") or "") for s in in_force or []]
    own = active["slice_id"] if active else None
    if active:
        targets = [(sid, tier, digest or (contract_sha256 if sid == own else "")) for sid, tier, digest in targets]
        if own not in {sid for sid, _, _ in targets}:
            targets.append((own, active.get("tier") or "", contract_sha256))

    if converged(rounds[-1]):
        st["implement"]["pending"] = None
        if ledger_open(st):
            return False  # approved, but nobody has accounted for what was found before: nothing is settled
        if st["breaker"] is not None and not _is_blocking(st["breaker"]):
            log("clear", "review approved", st["breaker"])
            _close_breaker(st)
        for sid, tier, digest in targets if closed_head is not None else []:
            entry = st["slices"].get(sid)
            if entry is None:
                if sid != own or tier_rank(tier) >= 3:
                    continue  # only planned so far, or nobody has noted down yet which runs it had
                entry = st["slices"][sid] = {"tier": tier, "routed": None}
            rank = max(_entry_rank(entry), tier_rank(tier))  # its file may have raised the tier since
            if sid != own and rank < 3:
                continue
            is_closed = not _stage(rank, entry)
            entry["closed"] = is_closed
            _forget_closing(entry)
            if is_closed and closed_head:
                entry["closed_head"] = closed_head
                about = _described(st["heads"], closed_head, where)
                entry.update({k: v for k, v in (("closed_tree", about["tree"]), ("closed_patch_id", about["patch_id"])) if v})
            if is_closed and digest:
                entry["contract_sha256"] = digest
        return False

    for sid, tier, _ in targets:
        entry = st["slices"].get(sid)
        # As above: a review says nothing about a slice below T3 that is not the active one.
        if entry is None or (sid != own and max(_entry_rank(entry), tier_rank(tier)) < 3):
            continue
        entry["closed"] = False
        _forget_closing(entry)
    if st["implement"]["pending"] == "fix":
        st["implement"]["stalls"] += 1
    st["implement"]["pending"] = None
    if st["fixes"]["unreviewed"]:
        st["fixes"] = {"unreviewed": False, "blocked": st["fixes"]["blocked"] + 1}

    rule = None
    if any(r.get("verdict") == "escalate_architecture" for r in rounds[-1]["reviews"].values()):
        rule = "escalate_architecture"
    elif max(st["implement"]["stalls"], st["fixes"]["blocked"]) >= MAX_STALLS:
        rule = "implement_stall"
    elif len(rounds) >= MAX_ROUNDS:
        rule = "round3_non_convergence"
    elif len(rounds) == 2:
        rule = regressed(rounds[0], rounds[1])
    if rule is None and len(rounds) >= 2 and severe_new:
        rule = "new_severe_blocker"  # fewer blockers, but the last fix has brought or uncovered one that weighs
    if rule is None:
        return False
    reason = "open blockers per round: " + " -> ".join(str(len(open_blockers(r))) for r in rounds)
    if rule == "new_severe_blocker":
        reason += ", new critical or high: " + ", ".join(list(severe_new)[:5])
    log("trip", "", trip(st, rule, route(st, rule), "block", reason, review["receipt"], head_sha, where, reviewed=True))
    return True


def _record_implement(
    st: dict, active: dict | None, receipt: dict, receipt_path: str, resolved_related: bool, log,
    head_sha: str | None = None, where: str = "", implemented: dict | None = None,
) -> bool:
    """Count a finished implement run; True when it tripped the breaker.

    `implemented` is what _implemented() says of the change now that the run is over. A run that was only cut short is no
    stall: the next one goes on with it. But it has built nothing yet that could be verified or reviewed either.
    """
    is_scope = receipt.get("status") == "scope_violation" or receipt.get("scope_violated") is True
    try:
        paid = float(receipt.get("session_cost_usd") or 0) > 0
    except (TypeError, ValueError):
        paid = False
    status = receipt.get("status")
    if not (is_scope or paid or status == "ok" or status in CONTINUATION_STATUSES):
        return False  # it never got to work, so it did not stall either
    settled = bool(st["rounds"]) and converged(st["rounds"][-1]) and not ledger_open(st)
    if settled and st["breaker"] is None and not resolved_related:
        # What follows an approved review builds something new. It is no fix, and inherits no stall.
        st["rounds"], st["implement"], st["fixes"] = [], _fresh_implement(), _fresh_fixes()
        st["continuation"] = None

    if status in CONTINUATION_STATUSES and not is_scope:
        count = (st["continuation"]["count"] if st["continuation"] else 0) + 1
        sid = str(receipt.get("session_id") or "")
        st["implement"]["pending"] = None
        st["continuation"] = {"count": count, "session_id": sid, "status": status, "ts": _now()}
        if count < MAX_CONTINUATIONS:
            text = "IMPLEMENT_CONTINUES %d/%d status=%s: resume with claude-run.sh implement -r %s, or start a fresh implement run"
            _warn(text % (count, MAX_CONTINUATIONS, status, sanitize_message_token(sid)))
            return False
        reason = "%d continuations in a row, and no implement run has finished (last: %s)" % (count, status)
        log("trip", "", trip(st, "implement_runaway", "architect", "block", reason, receipt_path, head_sha, where))
        return True
    st["continuation"] = None

    if status == "ok" and not is_scope:
        fixes_something = bool(st["rounds"]) or st["breaker"] is not None or st["implement"]["fix_ok"] or resolved_related
        if fixes_something or ledger_open(st):
            _mark_rework(st, "implement")
        if st["breaker"] is not None:
            log("clear", "implement finished", st["breaker"])
            _close_breaker(st)
        st["cycle_id"] += 1
        st["reset_seq"] += 1
        st["rounds"] = []
        st["tests"] = _fresh_tests()
        st["implement"]["pending"] = "fix" if fixes_something else "build"
        st["fixes"]["unreviewed"] = fixes_something
        st["implemented"] = implemented
        if fixes_something:
            st["implement"]["fix_ok"] = True
        if active:
            st["slices"][active["slice_id"]]["routed"] = "implement"
        return False

    st["implement"]["stalls"] += 1
    stalls = st["implement"]["stalls"]
    if is_scope:
        action = "architect" if stalls >= MAX_STALLS else route(st, "scope_violation")
        breaker = trip(st, "scope_violation", action, "block", "implement left its slice", receipt_path, head_sha, where)
    elif stalls >= MAX_STALLS:
        reason = "implement ended without a result %d times (last: %s)" % (stalls, status)
        breaker = trip(st, "implement_stall", "architect", "block", reason, receipt_path, head_sha, where)
    else:
        return False
    log("trip", "", breaker)
    return True


def _tests_of(st: dict, active: dict | None) -> list[str] | None:
    """What the slice of a ticket has declared to be tests, as its snapshot knows it."""
    tests = (st["slices"].get(active["slice_id"]) or {}).get("test_paths") if active else None
    return tests if isinstance(tests, list) else None


def _change_of_ticket(gitdir: str, ticket: dict, tests: list[str] | None) -> dict[str, dict] | None:
    """The production files that the checkout of a finished run has changed, as _changed_production_files() says it."""
    cwd = ticket.get("cwd") or ""
    ctx = resolve_git_context(cwd) if cwd else None
    if ctx is None or ctx["git_common_dir"] != os.path.realpath(gitdir):
        return None
    return _changed_production_files(cwd, gitdir, ticket.get("base") or "", "", tests)[1]


def _implemented(gitdir: str, ticket: dict, tests: list[str] | None, head_sha: str) -> dict | None:
    """{head, files: {path: changed lines}} of the whole change behind an implement run, or None when git cannot tell.

    What comes later is held against it: see relock_reason() in change-evidence.py. `more` says how many files are not
    listed any more.
    """
    files = _change_of_ticket(gitdir, ticket, tests)
    if files is None:
        return None
    kept = {rel: files[rel]["lines"] for rel in sorted(files)[:MAX_IMPLEMENTED]}
    more = len(files) - len(kept)
    return {"head": head_sha, "files": kept, **({"more": more} if more else {})}


def _unlisted_files(gitdir: str, ticket: dict, raw, tests: list[str] | None) -> list[str]:
    """The changed production files that a review does not name among those it has read; [] when it names none at all."""
    output = raw.get("structured_output") if isinstance(raw, dict) else None
    listed = output.get("reviewed_files") if isinstance(output, dict) else None
    if not isinstance(listed, list):
        return []
    named = {_norm_finding_file(name, ticket.get("cwd") or "") for name in listed if isinstance(name, str)}
    return [rel for rel in _change_of_ticket(gitdir, ticket, tests) or {} if rel not in named]


def _record_architect(st: dict, active: dict | None, resolved_related: list, log) -> None:
    """A slice has its design now. It starts over as well, but only when a breaker had asked for it."""
    if active:
        entry = st["slices"][active["slice_id"]]
        if _entry_rank(entry) >= 4 and not entry.get("arch_routed"):
            entry["routed"] = None  # what was built before the first design of a T4 slice does not implement it
            st["implement"]["pending"] = None
        entry["arch_routed"] = "architect"
    st["continuation"] = None  # whatever was cut short, it goes on by this design
    if st["breaker"] is None and not resolved_related:
        return
    # What reviews have run into is moot in another design. A breaker armed by hand says nothing about findings, and
    # one that only directs has not stopped anybody because of them.
    rules = list(resolved_related) + ([st["breaker"]["rule"]] if _is_blocking(st["breaker"]) else [])
    _mark_rework(st, "architect")
    if st["breaker"] is not None:
        log("clear", "architect finished", st["breaker"])
        _close_breaker(st)
    st["reset_seq"] += 1
    _new_cycle(st, settled=any(rule != "manual" for rule in rules))
    if active:
        st["slices"][active["slice_id"]]["routed"] = None


def _resolve_related(gitdir: str, ticket: dict, role: str, events: list) -> list:
    """Clear the breakers that preflight found under another scope of this work, if `role` is their action.

    Returns their rules.
    """
    resolved = []
    for rel in ticket.get("related") or []:
        entry = _load_entry(os.path.join(_breakers_dir(gitdir), os.path.basename(rel["file"])), _new_scope_state(""))
        st = entry["state"]
        breaker = st["breaker"] if st else None
        if breaker is None or breaker["trip_seq"] != rel["trip_seq"]:
            continue
        if role == "implement" and breaker["required_action"] != "implement":
            continue
        loaded_seq = st["seq"]
        _close_breaker(st)
        st["reset_seq"] += 1
        _new_cycle(st, settled=role == "architect" and breaker["rule"] != "manual")
        _mark_rework(st, role)
        if role == "implement":
            st["implement"]["fix_ok"] = True
        _save_state(entry["path"], st, loaded_seq)
        events.append(_event("clear", st["scope_key"], "runner:" + role, role + " finished", breaker, st["seq"]))
        resolved.append(breaker["rule"])
    return resolved


def _has_seen_whole_change(gitdir: str, ticket: dict, receipt: dict) -> bool:
    """Whether a review was about all that its branch changes, and not only about some of its commits or about nothing.

    Where the branch starts says its checkout, by the base that the run was given, else by the trunk. When nobody can
    tell that, or which commit the review began at, the answer is no.
    """
    if not _is_real(receipt.get("patch_id")) or not _is_full_sha(receipt.get("base_sha")):
        return False
    cwd = ticket.get("cwd") or ""
    ctx = resolve_git_context(cwd) if cwd else None
    if ctx is None or ctx["git_common_dir"] != os.path.realpath(gitdir):
        return False
    base = _change_base(ctx, ticket.get("base") or "", "")
    places = dict.fromkeys((ctx["worktree_root"], _history_dir(ctx)))
    return bool(base) and any(_is_whole_change(place, base, receipt["base_sha"]) for place in places)


def _record_locked(
    gitdir: str, ticket: dict, receipt: dict, raw, subject: str, receipt_path: str
) -> tuple[int, dict, dict | None]:
    """Apply a finished run to the state. Returns the exit code, the `circuit_breaker` field and its breaker."""
    role, status = ticket["role"], receipt.get("status")
    sid = str(receipt.get("session_id") or ticket.get("session_id") or "")
    actor = "runner:" + role
    scope_key = ticket.get("scope_key") or ("session:" + sid if sid else "")
    if not scope_key:
        raise StateUnavailable("neither the ticket nor the receipt names a scope")
    name = os.path.basename(ticket.get("breaker_file") or "") or _scope_file_name(scope_key)
    path = os.path.join(_breakers_dir(gitdir), name)
    entry = _load_entry(path, _new_scope_state(scope_key))
    view = {"scope_key": scope_key, "path": path, "state": entry["state"], "active": None}
    events: list = []

    def finish(code: int, tripped: bool, info: dict | None, reason: str = "") -> tuple[int, dict, dict | None]:
        for ev in events:
            _log_event(gitdir, ev)
        reason = reason or (info["reason"] if info else "")
        return code, _circuit_field("record", False, "OPEN" if info else "CLOSED", view, info, reason, tripped), info

    # The CLI ran another model or wrote where it must not: nothing it says can be trusted, in any scope.
    if status in INTEGRITY_STATUSES:
        repo = _load_repo(gitdir)
        if repo["corrupt"] is None:
            rst = repo["state"] or _new_repo_state()
            loaded_seq = rst["seq"]
            head_sha = _work_commit(gitdir, ticket.get("cwd") or "")
            breaker = trip(rst, "cli_integrity", "doctor", "block", status, receipt_path, head_sha, gitdir)
            _save_state(repo["path"], rst, loaded_seq)
            repo["state"] = rst
            events.append(_event("trip", "repo", actor, status, breaker, rst["seq"]))
        return finish(EX_REFUSED, repo["corrupt"] is None, _entry_info(repo))

    if entry["corrupt"] is not None:
        return finish(EX_REFUSED, False, _entry_info(entry))
    st = entry["state"] or _new_scope_state(scope_key)
    loaded_seq = st["seq"]
    view["state"] = st

    def log(event: str, reason: str, breaker: dict | None) -> None:
        events.append(_event(event, scope_key, actor, reason or (breaker or {}).get("reason") or "", breaker, st["seq"]))

    # The slice that preflight chose. Its snapshot is there, unless the state file was moved aside meanwhile.
    active = ticket.get("routing")
    if active:
        # What the change has raised the tier to is asked of the change each time, and never stored.
        known = {k: v for k, v in active.items() if k not in ("slice_id", "effective_tier")}
        st["slices"].setdefault(active["slice_id"], dict(known, closed=False))
        view["active"] = active

    names = [a for a in ticket.get("aliases") or [] if not a.startswith("session:")]
    _add_aliases(st, names + (["session:" + sid] if sid else []))
    # The branch of this run before any other name of the scope.
    known_as = list(dict.fromkeys(names + st["aliases"]))
    head_sha = _seen_commit(gitdir, ticket, receipt, known_as)
    _add_head(
        st, head_sha, cwd=gitdir, base=ticket.get("base") or "", other_scopes=_load_scopes(gitdir), own_path=path, role=role,
    )
    stale = False
    if st["cycle_id"] != ticket.get("cycle_id"):
        if role in REVIEW_ROLES:
            if st["reset_seq"] != ticket.get("reset_seq", 0):
                stale = True
            else:
                # Only reviews were counted since: the first one of a new tree began the cycle that this one belongs to.
                stale = not st["rounds"] or st["rounds"][-1]["subject"] != subject
        elif role == "implement":
            stale = st["reset_seq"] != ticket.get("reset_seq", 0)
    ok = status == "ok"
    tripped, reason, left = False, "", ""
    if ok and sid:
        st["session_roles"].setdefault(sid, "review" if role == "rereview" else role)
    if ok and role in REVIEW_ROLES:
        # Also when it is stale for the rounds: what it says about this very code stays said.
        review = _read_review(raw, receipt, ticket.get("cwd") or "", receipt_path)
        previous = st["review_log"][-1] if st["review_log"] else None
        row = _log_review(st, sid, receipt, review, receipt_path, ticket, head_sha)
        if _is_adverse(row):
            _mark_rework(st, "blocked_review")
        unlisted = _unlisted_files(gitdir, ticket, raw, _tests_of(st, active))
        if unlisted:  # worth knowing, but no reason to hold anything
            row["missing_reviewed_files"] = unlisted[:MAX_UNLISTED]
            _warn("REVIEW_COVERAGE: %d changed production file(s) not listed" % len(unlisted))
    if role in REVIEW_ROLES and not ok:
        reason = "not counted: status %s" % status
    elif stale:
        reason = "not counted: it belongs to cycle %s, now is %s" % (ticket.get("cycle_id"), st["cycle_id"])
        log("stale", reason, None)
        if role in REVIEW_ROLES:
            # It counts for no round, but what it has found does not get lost.
            _apply_ledger(st, sid, raw, review, receipt, subject, ticket.get("cwd") or "", open_only=True)
            left = _open_note(st)
            if left:
                _warn("REVIEW_NOT_SETTLED: " + _sanitize_text(left, 600))
    elif role in REVIEW_ROLES:
        if _is_new_subject(st, previous, receipt, subject):
            st["lineage"]["rounds"] += 1
            if st["lineage"]["rounds"] >= 2:
                _mark_rework(st, "round2")
        _add_to_round(st, sid, review, subject)
        before = {k: dict(e) for k, e in st["findings_ledger"].items() if e["status"] == "open"}
        _apply_ledger(st, sid, raw, review, receipt, subject, ticket.get("cwd") or "")
        closed_head = _closing_head(gitdir, receipt, known_as)
        tripped = _judge_round(
            st, active, review, log, closed_head, ticket.get("contract_sha256") or "", in_force=ticket.get("in_force"),
            severe_new=_new_severe(before, st), head_sha=head_sha, where=gitdir,
        )
        # Only somebody who has never seen this code before, has looked at all of it now, and has nothing to say against
        # it, ends its history.
        is_fresh = row["role"] == "review" and row["independence"] == "fresh" and row["sound"]
        is_settled = converged(st["rounds"][-1]) and not ledger_open(st)
        if is_fresh and is_settled and _has_seen_whole_change(gitdir, ticket, receipt):
            st["lineage"] = _reset_lineage(st["lineage"], receipt["base_sha"])
        left = _open_note(st)
        if left and converged(st["rounds"][-1]):
            _warn("REVIEW_NOT_SETTLED: " + _sanitize_text(left, 600))
    elif role == "implement":
        escalated = _is_blocking(st["breaker"]) and st["breaker"]["required_action"] == "architect"
        if ok and escalated:
            reason = "escalated to the architect while implement was running"
        else:
            related = ok and bool(_resolve_related(gitdir, ticket, role, events))
            built = _implemented(gitdir, ticket, _tests_of(st, active), head_sha) if ok else None
            tripped = _record_implement(st, active, receipt, receipt_path, related, log, head_sha, gitdir, built)
    elif role == "architect" and ok:
        _record_architect(st, active, _resolve_related(gitdir, ticket, role, events), log)

    _note_worktree(st, ticket.get("cwd") or "", gitdir)
    _save_state(path, st, loaded_seq)
    for ev in events:
        if ev["scope_key"] == scope_key:
            ev["seq"] = st["seq"]
    if active:
        view["active"] = dict(st["slices"][active["slice_id"]], slice_id=active["slice_id"])
        view["active"]["effective_tier"] = active.get("effective_tier")  # as preflight has found it
    info = _entry_info({"path": path, "state": st, "corrupt": None, "scope_key": scope_key})
    if tripped:
        return finish(EX_REFUSED, True, info, reason)
    # Tripped by another run meanwhile: a run that finished says so as well. One that failed by itself does
    # not: its status is the news, and claude-run.sh exits with 1 for that.
    blocked = [i for i in (info, _entry_info(_load_repo(gitdir))) if i and i["level"] == "block"]
    if blocked and ((ok and role in REVIEW_ROLES + ("implement",)) or (stale and role == "implement")):
        return finish(EX_REFUSED, False, _strictest(blocked), reason)
    return finish(0, False, info, reason or ("" if info else left))


def _read_receipt(path: str) -> dict:
    """Raises OSError or ValueError."""
    with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
        receipt = json.load(f)
    if not isinstance(receipt, dict):
        raise ValueError("root is not an object")
    return receipt


def cmd_record(args) -> int:
    receipt_path = os.path.abspath(args.receipt)
    try:
        receipt = _read_receipt(receipt_path)
    except (OSError, ValueError) as exc:
        raise StateUnavailable("cannot read receipt %s: %s" % (receipt_path, exc))

    def store(circuit: dict) -> None:
        receipt["circuit_breaker"] = circuit
        try:
            atomic_write_json(receipt_path, receipt, mode=0o600)
        except OSError as exc:
            raise StateUnavailable("cannot write receipt %s: %s" % (receipt_path, exc))

    synthetic = _is_synthetic()
    try:
        with open(args.ticket, "r", encoding="utf-8") as f:
            ticket = json.load(f)
        if not isinstance(ticket, dict) or ticket.get("role") not in ROLES:
            raise ValueError("not a ticket of preflight")
    except (OSError, ValueError) as exc:
        reason = "cannot read ticket: %s" % exc
        store(_circuit_field("record", synthetic, "UNAVAILABLE", {}, None, reason))
        raise StateUnavailable(reason)
    _end_lease(ticket)
    synthetic = synthetic or ticket.get("synthetic") is True
    if ticket.get("unavailable"):
        store(_circuit_field("record", synthetic, "UNAVAILABLE", {}, None, ticket["unavailable"]))
        return 0

    view = {"scope_key": ticket.get("scope_key"), "path": ticket.get("breaker_file"), "active": ticket.get("routing")}
    if synthetic:
        entry = _load_entry(view["path"], _new_scope_state(view["scope_key"])) if view["path"] else None
        info = _entry_info(entry)
        view["state"] = entry["state"] if entry else None
        reason = info["reason"] if info else "synthetic run, not counted"
        store(_circuit_field("record", True, "OPEN" if info else "CLOSED", view, info, reason))
        return 0

    raw = None
    if args.raw:
        try:
            with open(args.raw, "r", encoding="utf-8", errors="surrogateescape") as f:
                raw = json.load(f)
        except (OSError, ValueError) as exc:
            _warn("WARNING: findings not readable, counting them by the receipt: %s" % exc)
    try:
        gitdir = ticket.get("gitdir")
        if not isinstance(gitdir, str) or not os.path.isdir(gitdir):
            raise StateUnavailable("this ticket names no git directory")
        with _Lock(gitdir, CLI_LOCK_TIMEOUT):
            nonce_file = _checked_ticket(gitdir, ticket)
            code, circuit, info = _record_locked(gitdir, ticket, receipt, raw, args.subject, receipt_path)
            try:
                os.unlink(nonce_file)  # not before: when the state could not be written, this ticket may try again
            except OSError as exc:
                raise StateUnavailable("cannot use up the nonce of this ticket: %s" % exc)
    except StateUnavailable as exc:
        store(_circuit_field("record", False, "UNAVAILABLE", view, None, str(exc)))
        raise
    store(circuit)
    if code == EX_REFUSED:
        _warn(format_breaker_directive(info))
    return code


# --------------------------------------------------------------------------------------------------
# Messages. They reach a model as instructions, so names that others chose are reduced to plain tokens.
# --------------------------------------------------------------------------------------------------


def sanitize_message_token(text: str, max_len: int = 80) -> str:
    """One word without quotes, spaces, control characters or shell syntax."""
    token = re.sub(r"[^A-Za-z0-9_./:@+=,#-]+", "_", str(text or ""))
    if len(token) > max_len:
        token = token[: max(0, max_len - 3)] + "..."
    return token or "-"


def _sanitize_text(text, max_len: int = 200) -> str:
    """One line of plain text."""
    line = re.sub(r"[^\w ./:@+=,#()%-]+", " ", str(text or ""))
    line = re.sub(r" {2,}", " ", line).strip()
    return line if len(line) <= max_len else line[: max_len - 3] + "..."


def _scope_argument(info: dict) -> str:
    """How to name the scope in a command: by its key, or by its file when the key is no plain word."""
    key = info.get("scope_key") or ""
    if key and sanitize_message_token(key, 1000) == key:
        return key
    return "file:" + os.path.basename(info.get("breaker_file") or "")


def _script(name: str) -> str:
    """A script of this plugin, as it is called in a command that is printed for later.

    claude-run.sh runs a copy of this file, which is gone by then, and says where the installed scripts are.
    """
    import shlex

    installed = os.environ.get("AHOO_SWARM_SCRIPTS_DIR") or ""
    directory = installed if os.path.isabs(installed) and os.path.isdir(installed) else SCRIPT_DIR
    return shlex.quote(os.path.join(directory, name))


def _resolve_commands(info: dict) -> list[str]:
    """What resolves a breaker, best first. The last one is a decision of the user."""
    scope = _scope_argument(info)
    flag = {"branch": "-B ", "slice": "-S ", "session": "-r "}.get(scope.partition(":")[0])
    target = " " + flag + scope.partition(":")[2] if flag else ""
    action = info.get("required_action")
    commands = []
    if action in ("implement", "architect"):
        commands.append("%s %s%s -C <worktree> -p <prompt.md> -o <outdir>" % (_script("claude-run.sh"), action, target))
    elif action == "doctor":
        commands.append(_script("doctor.sh"))
    commands.append("%s override --scope %s --reason <why>" % (_script("circuit-breaker.py"), scope))
    return commands


_NEXT_STEP = {
    "implement": "Stop patching and reviewing this scope. Hand all open findings to one implement run",
    "architect": "Stop patching, implementing and reviewing this scope. Have the architect redesign it, "
    "with the refuted patches and their counterexamples",
    "doctor": "The Claude CLI ran another model or changed a read-only tree. Start no role until doctor.sh passes",
}


def format_breaker_directive(info: dict) -> str:
    """The instruction for a stored breaker: an info of this module, or a dict that holds one as `breaker`."""
    if isinstance(info.get("breaker"), dict):
        info = dict(info, **info["breaker"])  # it may be stored under another scope than the one asked for
    action = info.get("required_action")
    head = "CIRCUIT_BREAKER_%s scope=%s rule=%s required_action=%s round=%s open_blocking=%s" % (
        "DIRECTIVE" if info.get("level") == "directive" else "OPEN",
        sanitize_message_token(info.get("scope_key")),
        sanitize_message_token(info.get("rule")),
        action or "none",
        info.get("round") or 0,
        info.get("open_blocking") or 0,
    )
    commands = _resolve_commands(info)
    lines = [head, "Reason: " + _sanitize_text(info.get("reason"))]
    if len(commands) > 1:
        lines.append("Next: %s: %s" % (_NEXT_STEP[action], commands[0]))
    else:
        lines.append("Next: the stored state cannot be evaluated, so no run may start. Report it to the user.")
    lines.append("Only when the user explicitly decides to waive it: " + commands[-1])
    return "\n".join(lines)


def format_routing_directive(info: dict) -> str:
    """The instruction for a slice that still needs a run: an inspect_scope() result or a guard info."""
    nested = info.get("slice") if isinstance(info.get("slice"), dict) else {}
    slice_id = info.get("slice_id") or nested.get("slice_id")
    # The rule of an inspect_scope() result is that of a stored breaker, and says nothing about the slice.
    rule = info["rule"] if info.get("rule") in STAGE_ACTION else nested.get("stage") or "tier_routing"
    tier, effective = info.get("tier") or nested.get("tier"), info.get("effective_tier") or nested.get("effective_tier")
    head = "CIRCUIT_BREAKER_GUARD scope=%s rule=%s required_action=%s slice=%s tier=%s" % (
        sanitize_message_token(info.get("scope_key")),
        rule,
        STAGE_ACTION[rule],
        sanitize_message_token(slice_id),
        sanitize_message_token(tier),
    )
    lines = [head + (" effective_tier=" + sanitize_message_token(effective) if effective else "")]
    if info.get("reason"):
        lines.append("Reason: " + _sanitize_text(info["reason"]))
    commands = _resolve_commands(dict(info, required_action=STAGE_ACTION[rule]))
    if rule == "architect_routing":
        who = "a T4 slice" if tier_rank(tier or "") >= 4 else "a slice with such a surface"
        what = who + " begins with an architect run, before anybody implements, edits or reviews production code: "
    else:
        what = "leave the production code of a T2/T3/T4 slice to an implement run (tests and docs need none): "
    lines.append("Next: " + what + commands[0])
    waive = "%s --slice %s" % (commands[-1], sanitize_message_token(slice_id))
    lines.append("Only when the user explicitly decides to waive it: " + waive)
    return "\n".join(lines)


def _slice_missing_message(info: dict) -> str:
    """The instruction for production code without a contract."""
    create = "%s slice-init --id <id> --tier <tier> --allowed <glob> --gate <id>=<command>" % _script("circuit-breaker.py")
    return "\n".join(
        [
            "CIRCUIT_BREAKER_GUARD scope=%s rule=slice_missing required_action=slice_init"
            % sanitize_message_token(info["scope_key"]),
            "Reason: " + _sanitize_text(info["reason"]),
            "Next: write the contract of this branch before it is reviewed or shipped: " + create,
        ]
    )


def _inherited_contract_message(info: dict) -> str:
    """The instruction for a contract that came with the commits of another scope. Both ways out act on this branch."""
    slice_id, tier = sanitize_message_token(info["slice_id"]), sanitize_message_token(info["tier"])
    branch = info.get("branch") or ""
    branch = branch if branch and sanitize_message_token(branch, 1000) == branch else "<branch>"
    script = _script("circuit-breaker.py")
    create = "%s slice-init --force --id %s --tier %s --branch %s --allowed <glob> --gate <id>=<command>"
    # A tier that is none counts as the highest one.
    create %= (script, slice_id, tier if tier in TIERS else "T4-high-risk", branch)
    waive = "%s override --scope branch:%s --slice %s --reason <why>" % (script, branch, slice_id)
    return "\n".join(
        [
            "CIRCUIT_BREAKER_GUARD scope=%s rule=missing_contract required_action=restore_slice slice=%s tier=%s"
            % (sanitize_message_token(info["scope_key"]), slice_id, tier),
            "Reason: " + _sanitize_text(info["reason"], 400),
            "Next: write the contract of these commits for this branch as well: " + create,
            "Only when the user explicitly decides to retire it: " + waive,
        ]
    )


def _refusal_message(state: str, info: dict) -> str:
    if state != "GUARD":
        return format_breaker_directive(info)
    if info["rule"] in STAGE_ACTION:
        return format_routing_directive(info)
    if info["rule"] == "slice_missing":
        return _slice_missing_message(info)
    if info["rule"] == "missing_contract" and info.get("inherited_from"):
        return _inherited_contract_message(info)
    if info["rule"] == "missing_contract":
        slice_id = sanitize_message_token(info["slice_id"])
        waive = "%s override --scope %s --slice %s --reason <why>" % (_script("circuit-breaker.py"), _scope_argument(info), slice_id)
        return "\n".join(
            [
                "CIRCUIT_BREAKER_GUARD scope=%s rule=missing_contract required_action=restore_slice slice=%s tier=%s"
                % (sanitize_message_token(info["scope_key"]), slice_id, sanitize_message_token(info["tier"])),
                "Reason: " + _sanitize_text(info["reason"]),
                "Next: restore the missing slice contract file in $GITDIR/collab/slices/%s.json before shipping." % slice_id,
                "Only when the user explicitly decides to retire it: " + waive,
            ]
        )
    return "\n".join(
        [
            "CIRCUIT_BREAKER_GUARD scope=%s rule=%s required_action=verify round=%s"
            % (sanitize_message_token(info["scope_key"]), info["rule"], info["round"]),
            "Reason: " + _sanitize_text(info["reason"]),
            "Next: run the gates on it: %s test -- <gate command>, or start a review." % _script("circuit-breaker.py"),
        ]
    )


# --------------------------------------------------------------------------------------------------
# Helpers for hooks
# --------------------------------------------------------------------------------------------------


def inspect_scope(
    gitdir: str,
    branch: str = "",
    slice_id: str = "",
    cwd: str | None = None,
    record_touch: bool = False,
    lock_timeout: float = 1.0,
) -> dict:
    """What applies to a branch or slice right now. With `cwd`, the branch that is checked out there comes first.

    Keys: scope_key, breaker_file, state (CLOSED, OPEN), blocking, corrupt, breaker (the strictest one, or
    None), rule, required_action, level, round, open_blocking, reason, cycle_id, implement, tests, slice
    ({slice_id, tier, routed, arch_routed, stage, closed, live_tier, test_paths, file}, and arch_required when something
    asks for a design; or None), settled (the same of a closed slice that is not merged yet, when no other is open; or
    None), routing_required, warnings, inherited, guard. The `stage` of a slice is what it waits for: architect_routing,
    tier_routing or "". `inherited` are the files of the breakers that apply because of a commit that HEAD carries.
    `guard` is why production code may not be written here now, as {rule, required_action, message}, or None. State that
    cannot be read and the breaker of the repository are none: they refuse runs, and no edit.
    With `record_touch` a slice that needs routing is snapshotted, so that its tier cannot be lowered any more.
    """
    run = _resolve_run(gitdir, branch, slice_id, "", cwd or "")
    view = _view(gitdir, run, alias_fallback=True)
    st, info = view["state"], _strictest(view["infos"])
    if record_touch and routing_required(view["active"]):
        record_guard_touch(gitdir, run["branch"], view["active"], lock_timeout, cwd or "")
    result = {
        "scope_key": view["scope_key"],
        "breaker_file": view["path"],
        "state": "OPEN" if info else "CLOSED",
        "blocking": bool(info and info["level"] == "block"),
        "corrupt": bool(info and info["corrupt"]),
        "breaker": info,
        "round": len(st["rounds"]) if st else 0,
        "cycle_id": st["cycle_id"] if st else 1,
        "implement": st["implement"] if st else _fresh_implement(),
        "tests": st["tests"] if st else _fresh_tests(),
        "slice": view["active"],
        "settled": view["settled"],
        "routing_required": routing_required(view["active"]),
        "warnings": view["warnings"],
        "inherited": view["inherited"],
    }
    for field in ("rule", "required_action", "level", "open_blocking", "reason"):
        result[field] = info[field] if info else None
    result["guard"] = _edit_guard(gitdir, run, view, result)
    return result


def _edit_guard(gitdir: str, run: dict, view: dict, result: dict) -> dict | None:
    """The `guard` of inspect_scope(), whose other fields are in `result` already."""

    def because(rule: str, action: str, message: str) -> dict:
        return {"rule": rule, "required_action": action, "message": message}

    open_here = [i for i in view["infos"] if i["level"] == "block" and not i["corrupt"] and i["scope_key"] != "repo"]
    worst = _strictest(open_here)
    if worst is not None:
        return because(worst["rule"], worst["required_action"], format_breaker_directive(worst))
    if result["routing_required"]:
        stage = view["active"]["stage"]
        return because(stage, STAGE_ACTION[stage], format_routing_directive(result))
    waiting = next((c for c in view["inherited_contracts"] if c["stage"]), None)
    if waiting is not None:
        return because("missing_contract", "restore_slice", _missing_contract_message(view, run, waiting))
    if run["branch"] and not view["has_slice"] and has_slices_or_claims(gitdir):
        info = {"scope_key": view["scope_key"], "reason": "no slice contract names this branch"}
        return because("slice_missing", "slice_init", _slice_missing_message(info))
    return None


def _nearest_base(ctx: dict) -> str:
    """The commit from which HEAD has left the first trunk or a base branch of origin, whichever is the nearest one.

    A hotfix of a release branch is no change of all that the release has beyond the trunk. "" without any such branch, and
    when one of them has HEAD already: then there is no commit that counts. For hooks: as a rule git runs once.
    """
    root, refs, own = ctx["worktree_root"], ctx["git_common_dir"], ctx["branch"]
    trunk = next((sha for sha in (_resolve_ref(refs, ref) for ref in _trunks(own)) if sha), "")
    default = {_origin_default_branch(refs)} - {"", own}
    bases = list(dict.fromkeys([*([trunk] if trunk else []), *_other_remote_refs(refs, {own}, default)]))
    if len(bases) > 1:
        # What is behind the commits that no base has. Without a merge that is one commit, the nearest that some base has.
        out = _git(root, "rev-list", "--boundary", "HEAD", "--not", *bases, "--", timeout=10)
        lines = (out or b"").decode("ascii", "replace").split()
        edge = [line[1:] for line in lines if line.startswith("-")]
        if out is not None and not lines:
            return ""
        if len(edge) > 1:  # a base was merged since: the newest of these, if it has all the others
            edge = _git_line(root, "merge-base", "--independent", *edge).split()
        if len(edge) == 1:
            return edge[0]
    return _git_line(root, "merge-base", bases[0], "HEAD") if bases else ""


def floor_guard(gitdir: str, ctx: dict, info: dict, target: str) -> dict | None:
    """Why `target` may not be edited although its T1 slice asks for no run: with it, the change is none of T1 any more.

    That a review has closed the slice changes nothing about it, as long as the slice is not merged.
    `ctx` is that of resolve_git_context(), and `info` that of inspect_scope(). For a hook that has found no other guard:
    the refs are read from their files, and git runs at most four times, or six when a base was merged into the branch.
    Without a base branch only what is not committed counts. Returns {rule, required_action, message} and what
    format_routing_directive() takes, or None.
    """
    found = info.get("slice") or info.get("settled")
    if not isinstance(found, dict) or info.get("guard") or found.get("routed"):
        return None
    if tier_rank(found.get("tier") or "") >= ROUTED_MIN_TIER:
        return None  # it has been asked for its implement run already
    root, tests = ctx["worktree_root"], found.get("test_paths")
    rel = _relative_to(os.path.normpath(target if os.path.isabs(target) else os.path.join(root, target)), root)
    if not rel or not classify_path(rel, root, gitdir, None, tests)[0]:
        return None
    status = _git(root, "status", *STATUS_FLAGS, timeout=10)
    lines = _count_change(root, root, _nearest_base(ctx), "HEAD", status, timeout=10) if status is not None else None
    if lines is None:
        return None
    lines.setdefault(rel, 1)
    files, change = _grade(lines, root, gitdir, tests), _change_evidence()
    floor, reasons = change.tier_floor(files, root)
    asked = change.architect_evidence(files, root)
    stage = _stage(floor, found, asked) if floor >= ROUTED_MIN_TIER else ""
    if not stage:
        return None
    reason = "to edit %s makes this change %s by %s" % (rel, TIER_NAMES[floor], ", ".join(reasons[:3]))
    if stage == "architect_routing":
        reason += ", without an architect run" + _asked_by([*(found.get("arch_required") or []), *asked])
    guard = {
        "scope_key": info.get("scope_key"), "breaker_file": info.get("breaker_file"), "round": info.get("round") or 0,
        "rule": stage, "required_action": STAGE_ACTION[stage], "slice_id": found.get("slice_id"),
        "tier": found.get("tier"), "effective_tier": TIER_NAMES[floor], "reason": reason,
    }
    return dict(guard, message=format_routing_directive(guard))


def record_hook_denial(gitdir: str, scope_key: str, rule: str, required_action: str | None, tool: str) -> None:
    """Put on record that a hook has denied a tool call. Of the call only the name of the tool, and never what it was to do.

    Only where somebody works with a swarm, for which the output of a run alone is no sign. Whatever goes wrong here does
    not matter to the hook.
    """
    try:
        if _is_synthetic() or not gitdir or not set(_activity_names(gitdir)) - {"runs"}:
            return
        info = {"rule": rule, "required_action": required_action, "round": 0}
        _log_event(gitdir, _event("deny", scope_key or "repo", "hook", sanitize_message_token(tool, 60), info))
    except Exception:
        pass


def record_guard_touch(
    gitdir: str, branch: str, slice_info: dict, lock_timeout: float = 1.0, cwd: str = ""
) -> dict | None:
    """Snapshot a slice (the `slice` of inspect_scope) at its first touch by a hook that denies an edit in `cwd`.

    Returns its stored entry {tier, routed, closed, ...}, or None when there is nothing to store or no way to.
    """
    branch = norm_branch(branch)
    if _is_synthetic() or not slice_info or not (branch or slice_info.get("slice_id")):
        return None
    run = _run(branch, slice_info["slice_id"])
    try:
        with _Lock(gitdir, lock_timeout):
            view = _view(gitdir, run, alias_fallback=True)
            st = view["state"]
            if st is None:
                return None
            sid = slice_info["slice_id"]
            if view["active"] is None or view["active"]["slice_id"] != sid:
                live = dict(slice_info, tier=slice_info.get("live_tier") or slice_info.get("tier") or "")
                # _view() has made the slice that holds this scope, if any, the current one.
                _touch_slice(st, live, gitdir, view["branches"], set_current=not _locked_slice(st))
            tip = _resolve_ref(run["gitdir"], "refs/heads/" + branch) if branch else ""
            _add_head(
                st, tip, cwd=run["gitdir"], other_scopes=_load_scopes(gitdir), own_path=view["path"], role="hook-guard",
                own_branches=view["branches"],
            )
            if json.dumps(st) != view["loaded"]:
                _note_worktree(st, cwd, run["gitdir"])
                _save_state(view["path"], st, json.loads(view["loaded"])["seq"])
            return st["slices"][sid]
    except StateUnavailable:
        return None


_TEST_CLASS_REASONS = frozenset({"test_paths", "jvm_test_source_set", "test_directory", "test_name"})


def _is_non_test_worktree_path(rel: str, root: str, gitdir: str | None, test_paths: list[str] | None) -> bool:
    _, reason = classify_path(rel, root, gitdir, None, test_paths)
    return reason not in _TEST_CLASS_REASONS


def _non_test_worktree_fingerprint(
    cwd: str, gitdir: str | None = None, test_paths: list[str] | None = None
) -> tuple[str, str, str]:
    """(HEAD, repo_root, sha256 of uncommitted non-test files). Never the same twice when git cannot tell."""
    import hashlib

    head = _git_line(cwd, "rev-parse", "--verify", "--quiet", "HEAD")
    root = _git_line(cwd, "rev-parse", "--show-toplevel")
    listing = ("status", "--porcelain=v1", "--no-renames", "-z", "-uall", "--ignore-submodules=none")
    status = _git(root, *listing) if root else None
    if status is None:
        return head, root, "unknown-%d" % time.time_ns()
    digest = hashlib.sha256()
    non_test_dirty: list[tuple[bytes, bytes]] = []
    for item in status.split(b"\0"):
        if len(item) < 4:
            continue
        code = item[:2]
        raw_rel = item[3:]
        rel = raw_rel.decode("utf-8", "surrogateescape")
        if not _is_non_test_worktree_path(rel, root, gitdir, test_paths):
            continue
        non_test_dirty.append((code, raw_rel))
    non_test_dirty.sort()
    for code, raw_rel in non_test_dirty:
        digest.update(code + b"\0" + raw_rel + b"\0")
        full = os.path.join(os.fsencode(root), raw_rel)
        try:
            info = os.lstat(full)
            if os.path.islink(full):
                digest.update(b"L:" + os.readlink(full) + b"\0")
            elif os.path.isfile(full) and info.st_size <= 1 << 20:
                with open(full, "rb") as f:
                    digest.update(b"F:" + hashlib.sha256(f.read()).digest() + b"\0")
            else:
                digest.update(b"M:%d:%d\0" % (info.st_size, info.st_mtime_ns))
        except OSError:
            digest.update(b"X\0")
    return head, root, digest.hexdigest()


def _committed_non_test_changed(
    root: str, old_head: str, new_head: str, gitdir: str | None, test_paths: list[str] | None
) -> bool:
    if not root or not new_head or old_head == new_head:
        return False
    if not old_head:
        out = _git(root, "-c", "core.quotePath=false", "ls-tree", "-r", "-z", "--name-only", new_head)
    else:
        out = _git(root, "-c", "core.quotePath=false", "diff", *NAME_FLAGS, old_head, new_head)
    if out is None:
        return True
    for raw in out.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode("utf-8", "surrogateescape")
        if _is_non_test_worktree_path(rel, root, gitdir, test_paths):
            return True
    return False


def _count_red(st: dict, gitdir: str, cwd: str, test_paths: list[str] | None, seen: str) -> dict:
    """Count a red test run, whoever saw it: {baseline, counted, breaker}, the last when this one tripped it.

    The first red is free: it is the failing test one starts from. After it every red where a file that is no test has
    changed counts. The first of them trips a directive (`neon_test_stall`), and the second one a block. `seen` is the
    commit that this work is on.
    """
    tests, found = st["tests"], {"baseline": False, "counted": False, "breaker": None}
    head, root, fp = _non_test_worktree_fingerprint(cwd, gitdir, test_paths)
    tests["tree"] = None  # something fails, whatever has passed on it before
    if tests["fp"] is None:
        # The failing test that the next step starts from. It says nothing against the last one, so `last` stays what it
        # was.
        found["baseline"] = True
        tests.update(reds=0, head=head, fp=fp)
        return found
    tests["last"] = "red"
    if tests["fp"] == fp and not _committed_non_test_changed(root, tests.get("head") or "", head, gitdir, test_paths):
        return found
    found["counted"] = True
    tests.update(reds=tests["reds"] + 1, head=head, fp=fp)
    reds, old = tests["reds"], st["breaker"]
    level = "block" if reds >= RED_BLOCK else "directive" if reds >= RED_DIRECTIVE else ""
    if level and (old is None or LEVEL_RANK[old["level"]] < LEVEL_RANK[level]):
        rule, reason = "neon_test_stall", "tests still red after %d fixes" % reds
        found["breaker"] = trip(st, rule, route(st, rule), level, reason, head_sha=seen, where=gitdir)
    return found


def record_hook_test_result(
    gitdir: str, branch: str, cwd: str, is_red: bool, lock_timeout: float = 1.0
) -> dict | None:
    """Count what a hook saw of a test command.

    What a red counts for says _count_red(), which `circuit-breaker.py test` shares with this. A run
    without errors resets the counter, but closes nothing: a hook does not see what a pipe swallowed.
    `circuit-breaker.py test` does.

    Returns {scope_key, last, reds, baseline, counted, tripped, breaker}, or None when nothing was stored.
    """
    branch = norm_branch(branch)
    if not branch or _is_synthetic():
        return None
    try:
        with _Lock(gitdir, lock_timeout):
            view = _view(gitdir, _run(branch), alias_fallback=True)
            if view["state"] is None:
                return None
            test_paths = view["active"]["test_paths"] if view["active"] else None
            seen = _work_commit(gitdir, cwd)
            st = json.loads(view["loaded"])  # a test run is not work on a slice: leave the slices alone
            tests = st["tests"]
            result = {"baseline": False, "counted": False, "tripped": False}
            events = []
            if not is_red:
                tests.update(reds=0, fp=None)
                if tests["last"] == "red":
                    tests.update(last=None, head=None, tree=None)  # not red any more, but not proven either
            else:
                found = _count_red(st, gitdir, cwd, test_paths, seen)
                result.update(baseline=found["baseline"], counted=found["counted"])
                if found["breaker"] is not None:
                    events.append(("trip", found["breaker"]["reason"], found["breaker"]))
                    result["tripped"] = True
            is_news = json.dumps(st) != view["loaded"]
            _add_head(
                st, seen, cwd=gitdir, other_scopes=_load_scopes(gitdir), own_path=view["path"], role="test",
                own_branches=view["branches"],
            )
            if json.dumps(st) != view["loaded"]:
                _note_worktree(st, cwd, gitdir)
                _save_state(view["path"], st, json.loads(view["loaded"])["seq"])
            if is_news:  # that the work was seen on another commit is none
                events.insert(0, ("test", "red" if is_red else "no error seen", None))
            for event, reason, breaker in events:
                _log_event(gitdir, _event(event, view["scope_key"], "hook", reason, breaker, st["seq"]))
    except StateUnavailable:
        return None
    result.update(
        scope_key=view["scope_key"],
        last=tests["last"],
        reds=tests["reds"],
        breaker=_breaker_info(view["path"], view["scope_key"], st["breaker"]) if st["breaker"] else None,
    )
    return result


GONE = "DELETED"  # what production_fingerprint() says of a file that is not there
UNCHANGED = "HEAD"  # what a file was before a shell wrote it, when git had nothing to say about it


def _content_digest(root: str, rel: str) -> str:
    """The SHA-256 of what a path of a worktree holds, or GONE. A symbolic link holds the name of its target."""
    import hashlib
    import stat

    full = os.path.join(root, rel)
    try:
        info = os.lstat(full)
        if stat.S_ISLNK(info.st_mode):
            return hashlib.sha256(os.fsencode(os.readlink(full))).hexdigest()
        if stat.S_ISREG(info.st_mode):
            digest = hashlib.sha256()
            with open(full, "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    digest.update(block)
            return digest.hexdigest()
    except FileNotFoundError:
        return GONE
    except NotADirectoryError:
        return GONE  # a directory above it has become a file
    except OSError:
        return hashlib.sha256(b"unreadable-%d" % time.time_ns()).hexdigest()  # never the same twice
    # A submodule, or a repository that is not tracked: its commit, and what is not committed there.
    listing = ("status", "--porcelain=v1", "--no-renames", "-z", "-uall", "--ignore-submodules=none")
    inside = _git(full, *listing) if stat.S_ISDIR(info.st_mode) else b""
    head = _head(full) if stat.S_ISDIR(info.st_mode) else ""
    return hashlib.sha256(b"other-%d\0%s\0%s" % (stat.S_IFMT(info.st_mode), head.encode("ascii", "replace"), inside or b"")).hexdigest()


def production_fingerprint(cwd: str, gitdir: str, test_paths: list[str] | None = None) -> dict | None:
    """What production code of a worktree differs from HEAD right now: {head, root, files, hidden}.

    `files` maps each such path to the SHA-256 of what it holds, or to GONE. `hidden` says that git was told to keep
    quiet about some file, so that `files` may lack it. None outside of a repository, and when git cannot tell.
    """
    ctx = resolve_git_context(cwd) if cwd else None
    if ctx is None:
        return None
    root = ctx["worktree_root"]
    status = _git(root, "status", "--porcelain=v1", "--no-renames", "-z", "-uall", "--ignore-submodules=none")
    if status is None:
        return None
    files = {}
    for item in status.split(b"\0"):
        if len(item) < 4:
            continue
        rel = item[3:].decode("utf-8", "surrogateescape").rstrip("/")
        if classify_path(rel, worktree_root=root, gitdir=gitdir, test_paths=test_paths)[0]:
            files[rel] = _content_digest(root, rel)
    return {"head": _head(root) or None, "root": root, "files": files, "hidden": _has_hidden_index_entries(cwd)}


def _own_entry(gitdir: str, branch: str, cwd: str) -> dict | None:
    """The state file of the scope that is worked on in `cwd`, else on `branch`; None without any branch."""
    ctx = resolve_git_context(cwd) if cwd else None
    if ctx is not None and ctx["git_common_dir"] == os.path.realpath(gitdir) and ctx["branch"]:
        branch = ctx["branch"]
    branch = norm_branch(branch)
    return _scope_entry(gitdir, "branch:" + branch) if branch else None


def record_shell_write_bypass(
    gitdir: str, branch: str, cwd: str, guard: dict | None, before: dict | None, after: dict | None, paths,
    lock_timeout: float = 1.0, parked: bool = False,
) -> dict | None:
    """Block a scope in which a shell command has written production code that `guard` refuses to edit.

    `guard` is that of inspect_scope(), `before` and `after` are production_fingerprint() around the command, and `paths`
    are the files that it has written. What each of them was before the first such command is kept, for
    settle_shell_writes(). `parked` says that a stash or a commit beside HEAD has some of it, from where git brings it
    back at any time. Returns the breaker, or None when nothing was stored.
    """
    del after  # `paths` says what has changed; the files themselves tell what they are when it is settled
    written = sorted({p for p in paths or () if isinstance(p, str) and p})
    if not written or _is_synthetic():
        return None
    wants_architect = isinstance(guard, dict) and guard.get("required_action") == "architect"
    action = "architect" if wants_architect else "implement"
    known = before.get("files") if isinstance(before, dict) else None
    known = known if isinstance(known, dict) else {}
    try:
        with _Lock(gitdir, lock_timeout):
            entry = _own_entry(gitdir, branch, cwd)
            if entry is None or entry["corrupt"] is not None:
                return None
            st = entry["state"] or _new_scope_state(entry["scope_key"])
            loaded_seq, old = st["seq"], st["breaker"]
            writes = st["shell_writes"] if isinstance(st["shell_writes"], dict) else {}
            # Files of earlier commands stay listed, or writing another one would make these forgotten.
            paths_map = dict(writes.get("paths") or {})
            for path in written:
                paths_map.setdefault(path, known.get(path) or UNCHANGED)
            again = bool(writes) and old is not None and old["rule"] == SHELL_WRITE_RULE
            prev_breaker = writes.get("prev_breaker") if again else old
            head = _work_commit(gitdir, cwd)
            baseline = (old.get("baseline_head") if again else None) or (before or {}).get("head") or head or None
            if old is not None and ACTION_RANK[old["required_action"]] > ACTION_RANK[action]:
                action = old["required_action"]  # so that the rule of this breaker is the one that is stored
            names = ", ".join(written[:5]) + (" and %d more" % (len(written) - 5) if len(written) > 5 else "")
            reason = "a shell command has written production code past the guard: " + names
            breaker = trip(st, SHELL_WRITE_RULE, action, "block", reason, head_sha=head, where=gitdir)
            breaker.update(paths=sorted(paths_map), baseline_head=baseline)
            # Once parked, it stays so, whatever later commands write: only _close_breaker() forgets it.
            is_parked = bool(writes.get("parked") or parked)
            st["shell_writes"] = {"paths": paths_map, "prev_breaker": prev_breaker, "parked": is_parked}
            _mark_rework(st, "shell_write")
            _add_head(
                st, head, cwd=gitdir, other_scopes=_load_scopes(gitdir), own_path=entry["path"], role="hook-guard",
                own_branches=_scope_branches(st),
            )
            _note_worktree(st, cwd, gitdir)
            _save_state(entry["path"], st, loaded_seq)
            _log_event(gitdir, _event("trip", st["scope_key"], "hook", breaker["reason"], breaker, st["seq"]))
            return st["breaker"]
    except StateUnavailable:
        return None


def _tracked_entry(root: str, commit: str, rel: str) -> bytes | None:
    """`<mode> <type> <id>` of a path in a commit, b"" when it has none, and None when git cannot tell."""
    out = _git(root, "--literal-pathspecs", "ls-tree", "-z", commit, "--", rel) if commit else b""
    return out if out is None else out.split(b"\0")[0].partition(b"\t")[0]


def _is_as_committed(root: str, rel: str, head: str, baseline: str) -> bool:
    """Whether a file holds what HEAD has for it, and HEAD still has what it had at `baseline`.

    To commit what a shell has written does not make it undone.
    """
    entry = _tracked_entry(root, head, rel)
    if entry is None or (baseline and baseline != head and _tracked_entry(root, baseline, rel) != entry):
        return False
    full = os.path.join(root, rel)
    if not entry:
        return not os.path.lexists(full)
    mode, kind, object_id = (entry.decode("ascii", "replace").split() + ["", "", ""])[:3]
    if kind == "blob":
        blob = _git(root, "cat-file", "blob", object_id)
        try:
            if os.path.islink(full):
                return mode == "120000" and blob == os.fsencode(os.readlink(full))
            if mode == "120000" or not os.path.isfile(full):
                return False
            with open(full, "rb") as f:
                if blob is not None and f.read() == blob:
                    return True
        except OSError:
            return False
    # A submodule, or a file that git writes otherwise than it stores it, as with other line ends.
    status = ("status", "--porcelain", "--no-renames", "-uall", "--ignore-submodules=none", "--", rel)
    return os.path.lexists(full) and _git(root, "--literal-pathspecs", *status) == b""


def settle_shell_writes(gitdir: str, branch: str, cwd: str, lock_timeout: float = 1.0) -> bool:
    """Close shell_write_bypass once every file is back to what it was before a shell wrote it; whether it did.

    The breaker that was open before, if any, is open again then. What was parked in a commit or a stash leaves the
    worktree as it was, and comes back with one `git cherry-pick` or `git stash pop`: that is for an implement run or the
    user to resolve.
    """

    def is_pending(entry: dict | None) -> bool:
        st = entry["state"] if entry else None
        breaker = st["breaker"] if st else None
        if not breaker or breaker["rule"] != SHELL_WRITE_RULE or not st["shell_writes"]:
            return False
        return not st["shell_writes"].get("parked")

    if _is_synthetic() or not is_pending(_own_entry(gitdir, branch, cwd)):
        return False
    ctx = resolve_git_context(cwd)
    if ctx is None or ctx["git_common_dir"] != os.path.realpath(gitdir):
        return False
    try:
        with _Lock(gitdir, lock_timeout):
            entry = _own_entry(gitdir, branch, cwd)
            if not is_pending(entry) or _has_hidden_index_entries(cwd):
                return False
            st, root = entry["state"], ctx["worktree_root"]
            breaker, paths = st["breaker"], st["shell_writes"].get("paths")
            if not isinstance(paths, dict) or not paths:
                return False
            head, baseline = _head(root), breaker.get("baseline_head")
            baseline = baseline if _is_full_sha(baseline) else ""
            for rel, expected in paths.items():
                if expected == UNCHANGED:
                    if not _is_as_committed(root, rel, head, baseline):
                        return False
                elif _content_digest(root, rel) != expected:
                    return False
            loaded_seq, hidden = st["seq"], st["shell_writes"].get("prev_breaker")
            _close_breaker(st)
            st["breaker"] = hidden
            _save_state(entry["path"], st, loaded_seq)
            reason = "every file is back to what it was"
            _log_event(gitdir, _event("clear", st["scope_key"], "hook", reason, breaker, st["seq"]))
            return True
    except StateUnavailable:
        return False


def check_preflight_decision(
    gitdir: str, role: str, branch: str = "", slice_id: str = "", cwd: str | None = None, base_ref: str = "",
    resume: str = "", slice_path: str = "", own_run: str = "",
) -> dict:
    """What `preflight` would say now, without storing anything. `slice_path` is the slice file that the run claims.

    `own_run` is the directory that the run is to write to, which alone does not make a swarm of a repository.

    Returns {allow, exit_code, state, tripped, rule, required_action, scope_key, breaker_file, reason, message}.
    With `tripped` it is `preflight` itself that would open the breaker: nothing is stored yet that an
    architect run or an override could resolve, so whoever asks here has to let `preflight` say no.
    """
    result = {"allow": True, "exit_code": 0, "state": "CLOSED", "tripped": False, "rule": None, "required_action": None}
    result.update(scope_key=None, breaker_file=None, reason="", message="")
    try:
        if role not in ROLES:
            raise UsageError("unknown role: " + sanitize_message_token(role))
        synthetic = _is_synthetic()
        run = _resolve_run(
            gitdir, branch, slice_id, slice_path, cwd or "", role=role, base=base_ref, resume=resume, synthetic=synthetic,
            own_run=os.path.abspath(own_run) if own_run else "",
        )
        decision = _evaluate(gitdir, run, {})
    except UsageError as exc:
        result.update(allow=False, exit_code=EX_USAGE, state="UNAVAILABLE", reason=str(exc), message="ERROR: %s" % exc)
        return result
    info = decision["info"]
    result.update(state=decision["state"], tripped=decision["tripped"])
    result.update(scope_key=decision["view"]["scope_key"], breaker_file=decision["view"]["path"])
    if info is not None:
        result.update({k: info[k] for k in ("rule", "required_action", "scope_key", "breaker_file", "reason")})
    if not decision["allow"]:
        result.update(allow=False, exit_code=EX_REFUSED, message=_refusal_message(decision["state"], info))
    return result


def list_open_breakers(gitdir: str) -> list[dict]:
    """Every open breaker and corrupt file, the repository first; each with the commands that resolve it."""
    infos = [_entry_info(e) for e in [_load_repo(gitdir)] + _load_scopes(gitdir)]
    return [dict(i, state="OPEN", resolve=_resolve_commands(i)) for i in infos if i]


# --------------------------------------------------------------------------------------------------
# Other subcommands
# --------------------------------------------------------------------------------------------------


def _cli_gitdir(args) -> str:
    """The common git directory from --gitdir, --cwd or the current directory; "" outside of a repository."""
    if args.gitdir:
        if not os.path.isdir(args.gitdir):
            raise UsageError("no such directory: --gitdir %s" % args.gitdir)
        return _common_dir(args.gitdir)
    ctx = resolve_git_context(args.cwd or os.getcwd())
    return ctx["git_common_dir"] if ctx else ""


def _need_gitdir(args) -> str:
    gitdir = _cli_gitdir(args)
    if not gitdir:
        raise UsageError("not inside a git repository; pass --gitdir or --cwd")
    return gitdir


def _need_text(value: str, flag: str) -> str:
    if not value or not value.strip():
        raise UsageError("%s must not be empty" % flag)
    return value.strip()


def cmd_gate(args) -> int:
    gitdir, cwd = _cli_gitdir(args), args.cwd or os.getcwd()
    if not gitdir:
        return 0
    run = _resolve_run(gitdir, args.branch, args.slice, args.slice_file, cwd, base=args.base)
    view = _view(gitdir, run, alias_fallback=True)
    worst = _strictest(view["infos"])
    is_open = worst is not None and worst["level"] == "block"
    # What was stopped in a commit that HEAD carries holds it by whatever name it is shipped.
    if view["ambiguous"] and not (is_open and worst.get("inherited")):
        raise UsageError("ambiguous scope; pass --branch <branch>")
    for text in view["warnings"]:
        _warn(text)
    if is_open:
        print("HOLD: circuit breaker is OPEN")
        print(format_breaker_directive(worst))
        return EX_HOLD
    if worst is not None:  # it lets the work go on, but nothing is shipped before somebody has answered it
        print("HOLD: circuit breaker directive is unresolved")
        print(format_breaker_directive(worst))
        return EX_HOLD
    # However the review came about: production code of a T2 to T4 slice does not ship without the runs that it needs,
    # nor without the contract that it was built under, and none ships without any contract. An unrouted slice
    # counts as one, so the first and the last of these never apply together. What names a contract that is gone comes
    # before the last, which would ask for a new one. A closed slice stands for its branch until it is merged.
    active, evidence = view["active"] if view["active"] is not None else view["settled"], {}
    about = {"scope_key": view["scope_key"], "breaker_file": view["path"], "round": 0}
    stage, why = _live_routing(gitdir, run, view["state"], active, evidence, shipping=True)
    if stage:
        if why == UNKNOWN_BASE and not active["stage"]:
            print("HOLD: " + UNKNOWN_BASE)  # the slice itself asks for nothing, but nobody knows whether the change does
        elif stage == "architect_routing":
            print("HOLD: T3/T4 slice without an architect run")
        else:
            print("HOLD: T2/T3/T4 slice without an implement run")
        info = dict(about, rule=stage, reason=why, slice_id=active["slice_id"], tier=active["tier"])
        print(_refusal_message("GUARD", dict(info, effective_tier=active.get("effective_tier"))))
        return EX_HOLD
    missing = view["missing_contracts"]
    if missing:
        print("HOLD: " + _missing_contracts_text(missing))
        print(_missing_contract_message(view, run, missing[0]))
        return EX_HOLD
    why = _missing_slice(gitdir, run, view, evidence, shipping=True)
    if why:
        print("HOLD: slice_missing production code without a slice contract")
        print(_slice_missing_message(dict(about, reason=why)))
        return EX_HOLD
    return 0


def _missing_contract_message(view: dict, run: dict, missing: dict) -> str:
    """The instruction for one of view["missing_contracts"]."""
    info = {"scope_key": view["scope_key"], "breaker_file": view["path"], "round": 0, "rule": "missing_contract"}
    info.update(slice_id=missing["slice_id"], tier=missing["tier"], reason=_absent_reason(missing))
    info.update(inherited_from=missing.get("scope_key"), branch=run["branch"])
    return _refusal_message("GUARD", info)


def _missing_contracts_text(missing: list[dict]) -> str:
    return "missing T3/T4 slice contract(s): " + ", ".join(sanitize_message_token(m["slice_id"]) for m in missing)


# --------------------------------------------------------------------------------------------------
# What a receipt is about, and whether it approves
# --------------------------------------------------------------------------------------------------

# Every option that a user, a repository or a version of git may have set otherwise. The same change has to get the
# same patch id wherever it is computed.
DIFF_FLAGS = (
    "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "--full-index", "--src-prefix=a/", "--dst-prefix=b/",
    "-U3", "--inter-hunk-context=0", "--diff-algorithm=myers", "--indent-heuristic", "--submodule=short", "-O/dev/null",
    "--ignore-submodules=none", "--no-relative",
)


def _patch_id(root: str, base: str, tip: str) -> str:
    """The verbatim patch id of a change, "empty" when there is none, or "unbound" when one id cannot stand for it."""
    clean_env = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    # For this option `git diff` has no flag.
    diff = _git(root, "-c", "diff.suppressBlankEmpty=false", "diff", *DIFF_FLAGS, base, tip, extra_env=clean_env)
    if diff is None:
        return "unbound"
    if not diff:
        return "empty"
    if b"\x00" in diff:
        return "unbound"  # git patch-id reads a line no further than to its first NUL
    out = _git(root, "patch-id", "--verbatim", data=diff, extra_env=clean_env)
    lines = [ln for ln in out.splitlines() if ln.strip()] if out is not None else []
    if len(lines) != 1:
        return "unbound"  # a diff that looks like several patches has an id for each, and none for all of it
    return lines[0].split()[0].decode("ascii", "replace")


def binding(cwd: str, base_ref: str = "", branch: str = "") -> dict:
    """What the HEAD of a checkout is: {head_sha, tree, base_sha, patch_id}.

    The base is `base_ref`, else what review-tree.sh has noted down, else a trunk.
    """
    ctx = resolve_git_context(cwd)
    if ctx is None:
        raise UsageError("not inside a git repository: %s" % cwd)
    root = ctx["worktree_root"]
    head = _git_line(root, "rev-parse", "--verify", "--quiet", "HEAD")
    if not head:
        return {"head_sha": None, "tree": "no-head", "base_sha": None, "patch_id": "empty"}
    noted = _read_text(os.path.join(ctx["git_dir"], "collab-base")).strip()
    refs = [base_ref] if base_ref else ([noted] if noted else []) + _trunks(norm_branch(branch) or ctx["branch"])
    # An isolated review tree has the commits, but not every ref, of its author.
    places = list(dict.fromkeys([root, _history_dir(ctx)]))
    tries = (
        (place, _git_line(place, "merge-base", _remote_name(ref), head))
        for ref in refs if not ref.startswith("-") for place in places
    )
    # The place that knows the base has its commit, which the other one may lack.
    base_place, base = next(((place, found) for place, found in tries if found), ("", ""))
    return {
        "head_sha": head,
        "tree": _git_line(root, "rev-parse", "--verify", "--quiet", "HEAD^{tree}"),
        "base_sha": base or None,
        "patch_id": _patch_id(base_place, base, head) if base else "unbound",
    }


def cmd_binding(args) -> int:
    print(json.dumps(binding(args.cwd or os.getcwd(), args.base, args.branch)))
    return 0


def session_origin(gitdir: str, sid: str, ledgers: list[str], role: str = "") -> str:
    """The role that a session began with, or "unknown".

    What this repository has recorded comes first, then what claude-run.sh noted down before it started the session,
    which is all that an interrupted run leaves, then the run ledger of this repository. The `ledgers` of others count
    outside of a repository, and against a `role` that builds or designs: to go on as a reviewer, a session has to be
    known here.
    """
    known = {e["state"]["session_roles"].get(sid) for e in (_load_scopes(gitdir) if gitdir else []) if e["state"]}
    known.discard(None)
    if known:
        return known.pop() if len(known) == 1 else "unknown"
    if gitdir and re.match(r"\A[A-Za-z0-9._-]{1,128}\Z", sid):
        noted = _read_text(_collab(gitdir, "sessions", sid)).strip()
        if noted in ROLES:
            return "review" if noted == "rereview" else noted
    paths = [_collab(gitdir, "telemetry", "runs.jsonl")] if gitdir else []
    if not gitdir or (role and role != "rereview"):
        paths += ledgers
    for path in paths:
        for line in _read_text(path).splitlines():
            if sid not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("session_id") != sid or row.get("role") not in ROLES:
                continue
            if row.get("status") == "breaker_refused":
                continue  # it never started
            # Only a runner that knew the origin wrote it down. A rereview without it has continued something.
            return str(row.get("session_origin_role") or ("unknown" if row["role"] == "rereview" else row["role"]))
    return "unknown"


def cmd_session_origin(args) -> int:
    sid, ledgers = _need_text(args.session, "--session"), [p for p in args.ledger if p]
    print(session_origin(_cli_gitdir(args), sid, ledgers, args.role))
    return 0


def _intrinsic_checks(r: dict) -> tuple:
    """What has to hold for a receipt itself, as (code, whether it does, what is wrong otherwise)."""
    import hashlib

    models = r.get("actual_models") if isinstance(r.get("actual_models"), list) else []
    models = [m for m in models if isinstance(m, str) and re.search("opus|sonnet|fable", m)]
    is_model = re.compile(re.escape(REVIEW_MODEL) + r"(?!\d)").match
    try:
        with open(os.path.join(os.path.dirname(SCRIPT_DIR), "schemas", "findings.json"), "rb") as f:
            schema = hashlib.sha256(f.read()).hexdigest()
    except OSError:
        schema = ""

    def number(field: str, wanted: int) -> bool:
        return _is_int(r.get(field)) and r[field] == wanted

    return (
        ("receipt_version", number("receipt_version", RECEIPT_VERSION), "it is no receipt of version %d" % RECEIPT_VERSION),
        (
            "role",
            r.get("role") in REVIEW_ROLES and r.get("session_origin_role") == "review",
            "it is no review, or its session did not begin as one",
        ),
        ("status", r.get("status") == "ok", "the run did not finish"),
        ("cli_exit_code", number("cli_exit_code", 0), "the CLI failed"),
        ("verdict", r.get("verdict") == "approved", "the reviewer did not approve"),
        ("open_blocking", number("open_blocking", 0), "it has open findings"),
        (
            "model",
            r.get("model") == REVIEW_MODEL and bool(models) and all(map(is_model, models)),
            "it was not reviewed by %s" % REVIEW_MODEL,
        ),
        ("effort", r.get("effort") == REVIEW_EFFORT, "it was not reviewed with effort %s" % REVIEW_EFFORT),
        ("schema_mismatch", bool(schema) and r.get("schema_sha256") == schema, "it was not asked by this findings schema"),
        ("material_unchecked", number("not_checked_material", 0), "the reviewer left something material unchecked"),
        (
            "reviewed_files_missing",
            r.get("patch_id") == "empty" or (_is_int(r.get("reviewed_files_count")) and r["reviewed_files_count"] >= 1),
            "the reviewer did not list any reviewed files",
        ),
    )


def _first_fault(checks) -> tuple[str, str] | None:
    return next(((code, text) for code, ok, text in checks if not ok), None)


def _intrinsic_rejection(r: dict) -> tuple[str, str] | None:
    """Why a receipt approves nothing at all, whatever code it is about and whoever has recorded it; else None."""
    return _first_fault(_intrinsic_checks(r))


def _is_about(row: dict, tree, patch_id) -> bool:
    """Whether a receipt, a logged review, a critic record or a waiver is about this very code."""
    return bool(
        (_is_real(tree) and row.get("tree") == tree) or (_is_real(patch_id) and row.get("patch_id") == patch_id)
    )


def _rejection(r: dict, tree, patch_id) -> tuple[str, str] | None:
    """Why a receipt cannot approve the tree in question whatever is known besides, as (code, text); else None."""
    cb = r.get("circuit_breaker") if isinstance(r.get("circuit_breaker"), dict) else {}
    version, *others = _intrinsic_checks(r)
    recorded = cb.get("phase") == "record" and cb.get("state") in ("CLOSED", "OPEN")
    return _first_fault([
        version,
        ("synthetic_receipt", cb.get("synthetic") is False, "the circuit breaker did not count this run"),
        ("unrecorded_receipt", recorded, "the circuit breaker has not recorded this run"),
        *others,
        ("unbound_receipt", _is_about(r, tree, patch_id), "it is about another tree and another patch"),
    ])


def _is_whole_change(cwd: str, base_ref: str, reviewed_from) -> bool:
    """Whether the reviewed range reaches back to where the change leaves `base_ref`, or further."""
    now = _git_line(cwd, "merge-base", _remote_name(base_ref), "HEAD") if not base_ref.startswith("-") else ""
    if not now or not isinstance(reviewed_from, str) or not re.match(r"\A[0-9a-f]{40,64}\Z", reviewed_from):
        return False
    return _git(cwd, "merge-base", "--is-ancestor", reviewed_from, now) is not None


def _findings_against(
    states: list[dict], related: list[dict], names, cwd: str, base_ref: str, branch_slices=(), own: dict | None = None
) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """The open findings that concern HEAD: those of the `related` scopes, and of every other one that is about it.

    That is one which shares a name with them or with this run (`names`), which has worked on a slice of them or of
    this branch (`branch_slices`), or which has an open finding in a commit of this change: neither a new name for the
    branch nor another commit on top leaves a finding behind.

    Returns their keys, and of each scope but `own` that holds some its key and the sessions that found them.
    """
    aliases = set(names).union(*(st["aliases"] for st in related))
    slice_ids = set(branch_slices).union(*(st["slices"] for st in related))
    slice_ids.update(a[len("slice:") :] for a in aliases if a.startswith("slice:"))
    fork = _git_line(cwd, "merge-base", _remote_name(base_ref), "HEAD") if not base_ref.startswith("-") else ""
    # A review in an isolated tree names the neutral commit there, and only its tree is that of a commit here.
    trees = set(_git_line(cwd, "log", "--format=%T", fork + "..HEAD").split()) if fork else set()
    known: dict[str, bool] = {}

    def is_ancestor(sha: str, tip: str) -> bool:
        return _git(cwd, "merge-base", "--is-ancestor", sha, tip) is not None

    def is_ours(e: dict) -> bool:
        if _is_real(e.get("tree")) and e["tree"] in trees:
            return True
        sha = e.get("head_sha")
        if not isinstance(sha, str) or not re.match(r"\A[0-9a-f]{40,64}\Z", sha):
            return False
        if sha not in known:
            known[sha] = is_ancestor(sha, "HEAD") and not (fork and is_ancestor(sha, fork))
        return known[sha]

    keys = {key for st in related for key in ledger_open(st)}
    foreign = []
    for st in states:
        found = ledger_open(st)
        if not found:
            continue
        ledger = st["findings_ledger"]
        named = aliases & set(st["aliases"]) or slice_ids & set(st["slices"])
        if not named and not any(is_ours(ledger[key]) for key in found):
            continue
        keys.update(found)
        if own is None or st["scope_key"] != own["scope_key"]:
            foreign.append((st["scope_key"], sorted({ledger[key]["sid"] for key in found if ledger[key]["sid"]})))
    return sorted(keys), foreign


def _critic_model_fault(model: str) -> str:
    """Why this name of a model cannot stand for a second opinion, or ""."""
    if not CRITIC_MODEL_RE.match(model):
        return "it must be 2 to 80 plain characters: a-z, 0-9 and . _ : / @ + -"
    family = next((name for name in CRITIC_MODEL_FAMILY if name in model), "")
    if family:
        return "a model of the family that reviews already (%s) is no second opinion" % family
    return "it names no model" if model in CRITIC_MODEL_NAMELESS else ""


def _critics_dir(gitdir: str) -> str:
    return _collab(gitdir, "critics")


def _is_critic_record(row, name: str) -> bool:
    """Whether `row` is what record-critic has written into the file `name`."""
    texts = ("id", "ts", "model", "verdict", "tree", "patch_id", "base_sha", "report_sha256")
    return (
        isinstance(row, dict)
        and _is_int(row.get("record_version"))
        and row["record_version"] == CRITIC_RECORD_VERSION
        and all(isinstance(row.get(field), str) and row[field] for field in texts)
        and row["id"] + ".json" == name
        and row["verdict"] in CRITIC_VERDICTS
        and not _critic_model_fault(row["model"])
        and _is_int(row.get("ts_ns"))
        and _is_int(row.get("open_blocking"))
        and row["open_blocking"] >= 0
    )


def _critic_records(gitdir: str) -> tuple[list[dict], list[tuple[str, bytes | None]]]:
    """(the records of all critics, (name, content) of each file that is none; None when nobody can read it)."""
    records, broken = [], []
    directory = _critics_dir(gitdir)
    try:
        names = sorted(n for n in os.listdir(directory) if n.endswith(".json") and not n.startswith("."))
    except FileNotFoundError:
        return [], []
    except OSError:
        return [], [("critics", None)]
    for name in names:
        raw = None
        try:
            with open(os.path.join(directory, name), "rb") as f:
                raw = f.read()
            row = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError, RecursionError):
            row = None
        if _is_critic_record(row, name):
            records.append(row)
        else:
            broken.append((name, raw))
    return records, broken


def _effective_tier(view: dict, run: dict) -> tuple[int, str, str]:
    """(rank, tier, slice id) of the strictest contract that this change ships under; (0, "", "") without any.

    What a receipt calls itself does not count, nor does a contract that was waived or is merged already. What the change
    itself amounts to raises the tier that its contract names, but is no contract where there is none.
    """
    st, infos = view["state"], list(view["in_force"])
    claimed = run["slice_file"]
    if claimed is not None and claimed["slice_id"] not in view["retired"] and _claimable(claimed, view["branches"]):
        infos.append(claimed)
    found = [(tier_rank(m["tier"] or ""), m["tier"] or "", m["slice_id"]) for m in view["missing_contracts"]]
    for info in infos:
        rank, tier = _rank_of(st, info) if st else tier_rank(info["tier"]), info["tier"]
        if tier_rank(tier) != rank:
            tier = st["slices"][info["slice_id"]].get("tier") or ""  # that of its snapshot, which is higher
        found.append((rank, tier, info["slice_id"]))
    rank, tier, slice_id = max(found, key=lambda f: f[0], default=(0, "", ""))
    if 0 < rank < 3 and _checkout(run) is not None:
        tests = _tests_of(st, {"slice_id": slice_id}) if st else None
        if tests is None:
            tests = next((info["test_paths"] for info in infos if info["slice_id"] == slice_id), None)
        root, files = _changed_production_files(run["cwd"], run["gitdir"], run["base"], "", tests)
        floor = _change_evidence().tier_floor(files, root)[0] if files else 1
        if floor > rank:
            return floor, TIER_NAMES[floor], slice_id
    return rank, tier, slice_id


def _fresh_needed(rank: int, lineages: list[dict]) -> bool:
    """Whether the last word has to be that of a reviewer who has never seen this code before."""
    return rank >= 3 or any(lineage.get("rework") for lineage in lineages)


def decide_approval(
    gitdir: str, cwd: str, branch: str = "", slice_id: str = "", slice_file: str = "", base: str = "", receipt: str = "",
    tree: str | None = None, patch_id: str | None = None,
) -> dict:
    """Whether the review in the file `receipt` lets HEAD of `cwd` be shipped to `base`: {code, word, text, signoff}.

    `code` is 0, 1 (rejected: this receipt approves nothing here) or 75 (something else stands against this code), `word`
    says why in one word, and `text` in plain words, which may be several lines. `signoff` is None unless it is approved.
    Without `tree` and `patch_id` it is about what binding() says that HEAD is. Raises UsageError on a wrong call.
    """
    cwd = cwd or os.getcwd()

    def answer(code: int, word: str, text: str = "", signoff: dict | None = None) -> dict:
        return {"code": code, "word": word, "text": text, "signoff": signoff}

    def reject(word: str, text: str) -> dict:
        return answer(EX_ERROR, word, _sanitize_text(text, 600))

    def hold(word: str, text: str) -> dict:
        return answer(EX_HOLD, word, _sanitize_text(text, 600))

    # Before anything that is asked of a commit or of the base: these make git answer about another one.
    disguise = _has_replace_or_grafts(gitdir)
    if disguise:
        return reject("replace_or_grafts", _replace_text(disguise))
    shadow = _has_shadowed_origin_ref(gitdir, base)
    if shadow:
        return reject("shadowed_base_ref", _shadow_text(shadow))

    if tree is None and patch_id is None:
        bound = binding(cwd, base, branch)
        tree, patch_id = bound["tree"], bound["patch_id"]
    run = _resolve_run(gitdir, branch, slice_id, slice_file or "", cwd, base=base)
    view = _view(gitdir, run, alias_fallback=True)
    for warning in view["warnings"]:
        _warn(warning)
    own = view["state"]

    # 1 to 3: the receipt.
    try:
        r = _read_receipt(receipt)
    except (OSError, ValueError, RecursionError):
        return reject("unreadable_receipt", "it cannot be read")
    refused = _rejection(r, tree, patch_id)
    if refused:
        return reject(*refused)
    ranges: dict = {}

    def is_whole(base_sha) -> bool:
        key = base_sha if isinstance(base_sha, str) else ""
        if key not in ranges:
            ranges[key] = _is_whole_change(cwd, base, key)
        return ranges[key]

    if not is_whole(r.get("base_sha")):
        return reject("partial_diff", "the reviewed range does not reach back to the merge base with the base branch")
    scopes = _load_scopes(gitdir)
    states = [e["state"] for e in scopes if e["state"]]
    digest = receipt_digest(r)
    holding = [e for e in scopes if e["state"] and any(row.get("receipt_sha256") == digest for row in e["state"]["review_log"])]
    corrupt = _strictest([i for i in view["infos"] if i["corrupt"]])
    if not holding:
        if corrupt is not None:  # it may be what has recorded this receipt
            return answer(EX_HOLD, "circuit_breaker", format_breaker_directive(corrupt))
        return reject("unrecorded_receipt", "no breaker state of this repository knows it")

    # 4: the last word of every reviewer who has seen this code counts, wherever it was recorded.
    latest: dict = {}

    def said_at(row: dict) -> tuple[str, int]:
        return row["ts"], row["ts_ns"] if _is_int(row.get("ts_ns")) else 0

    for st in states:
        for row in st["review_log"]:
            if not _is_about(row, tree, patch_id):
                continue
            sid = row["session_id"]
            if sid not in latest or said_at(row) >= said_at(latest[sid]):
                latest[sid] = row
    against = sorted(sid for sid, row in latest.items() if _is_veto(row))
    if against:
        text = "of this code by session %s; only that session or the user can lift it" % ", ".join(against[:5])
        return hold("review_disagreement", text)

    # 5: a breaker of this scope, of one that has recorded the receipt, or of one whose commits this change carries.
    if corrupt is not None:
        return answer(EX_HOLD, "circuit_breaker", format_breaker_directive(corrupt))
    # A state that cannot be evaluated may hold a veto as well. It counts when it names this code, or when nobody can
    # even see whether it does.
    subjects = [s.encode("utf-8", "surrogateescape") for s in (tree, patch_id) if _is_real(s)]
    for e in scopes:
        if e["corrupt"] is None:
            continue
        try:
            with open(e["path"], "rb") as f:
                raw = f.read()
        except OSError:
            raw = None
        if raw is None or any(subject in raw for subject in subjects):
            text = "rule=state_corrupt corrupt breaker state in %s; inspect with `circuit-breaker.py status`"
            return hold("circuit_breaker", text % sanitize_message_token(os.path.basename(e["path"])))
    is_open = _strictest([i for i in view["infos"] + [_entry_info(e) for e in holding] if i and i["level"] == "block"])
    if is_open is not None:
        return answer(EX_HOLD, "circuit_breaker", "HOLD: circuit breaker is OPEN\n" + format_breaker_directive(is_open))

    # 6: findings that nobody has accounted for.
    slice_ids = {s["slice_id"] for s in view["in_force"]} | ({run["slice_id"]} - {""})
    if run["slice_file"] is not None:
        slice_ids.add(run["slice_file"]["slice_id"])
    related = [e["state"] for e in holding] + ([own] if own else [])
    keys, foreign = _findings_against(states, related, view["aliases"], cwd, base, slice_ids, own)
    if keys:
        text = "%d: %s" % (len(keys), ", ".join(keys[:20]))
        if foreign:
            # Nobody finds these in the state of this branch, so say where they are and who can settle them.
            owners = ", ".join("%s session %s" % (key, "/".join(sids[:3]) or "unknown") for key, sids in foreign[:3])
            first = next((sid for _, sids in foreign for sid in sids), "SID")
            text += " (from %s: resolve with rereview -r %s or override --review %s)" % (owners, first, first)
        return hold("open_findings", text)
    # What does not block has to be decided on all the same, and what is only suspected has to be looked into.
    for word, field, what in (
        ("minor_undisposed", "minor_undisposed", "open minor findings without a decision and its reason"),
        ("suspected_open", "open_suspected", "open findings that are only suspected"),
    ):
        count = r.get(field)
        if not (_is_int(count) and count == 0):
            text = "%s %s; go on with the reviewer: claude-run.sh rereview -r %s"
            many = str(count) if _is_int(count) else "the receipt does not say how many"
            return hold(word, text % (many, what, sanitize_message_token(r.get("session_id"))))

    # 7: contracts that are gone, whoever has worked on them.
    if view["missing_contracts"]:
        first = _missing_contract_message(view, run, view["missing_contracts"][0])
        return answer(EX_HOLD, "missing_contract", "HOLD: %s\n%s" % (_missing_contracts_text(view["missing_contracts"]), first))

    # 8 to 10 can be waived, but only for this very code: the next commit needs another decision.
    aliases = set(view["aliases"])
    waiver_states = related + [st for st in states if aliases & set(st["aliases"])]
    waivers = [
        w for st in waiver_states for w in st["waivers"]
        if (_is_real(tree) and w.get("tree") == tree)
        or (_is_about(w, tree, patch_id) and (not w.get("base_sha") or is_whole(w["base_sha"])))
    ]
    waived = {w.get("kind") for w in waivers}
    waived_records = {w.get("record_id") for w in waivers if w.get("kind") == "critic_record"}

    # 8: what a second model has against this code, or had against an older state of it. That one is lifted when the
    # same model approves the present one; what it says of the present one, only the user can waive.
    records, broken = _critic_records(gitdir)

    lineage_states = related + view["inherited_states"]
    branches = {norm_branch(name) for name in view["branches"]} | {norm_branch(run["branch"])}
    branches = (branches | (_branches_of(own) if own else set())) - {""}
    noted = {row["id"] for st in lineage_states for row in st.get("adverse_critics") or []}

    def is_yes(c: dict) -> bool:
        return c["verdict"] == "approved" and c["open_blocking"] == 0

    def in_base(c: dict) -> bool:
        """Whether the base has already what a critic has judged. A commit that was amended away is in no base."""
        where, tip = _carry_base(run)
        sha = c.get("head_sha")
        if not _is_full_sha(tip) or not _is_full_sha(sha):
            return False
        return _has_commit(run, where, tip, sha) or _tree_in_base(run, where, tip, sha)

    def is_settled(c: dict) -> bool:
        """Whether an objection is history: the base has that code, or a later state that the same critic has approved.

        The second one is what a squash merge leaves of a branch whose name is used again: what was objected to was
        mended before the merge, so no base has ever had it.
        """
        if in_base(c):
            return True
        name, sid = norm_branch(c.get("branch")), c.get("slice_id")
        return any(
            s["model"] == c["model"]
            and (s["ts_ns"], s["id"]) > (c["ts_ns"], c["id"])
            and is_yes(s)
            and (bool(name and norm_branch(s.get("branch")) == name) or bool(sid and s.get("slice_id") == sid))
            and in_base(s)
            for s in records
        )

    def is_ours(c: dict) -> bool:
        commits, trees = _carried(run)
        if c.get("head_sha") in commits or c["tree"] in trees or bool(c.get("slice_id") and c["slice_id"] in slice_ids):
            return True
        # To amend the commit does not take back what was said of it, and neither does a new name for the branch.
        return (norm_branch(c.get("branch")) in branches or c["id"] in noted) and not is_settled(c)

    signed = [c for c in records if is_yes(c) and _is_about(c, tree, patch_id) and is_whole(c["base_sha"])]
    objections = []
    for c in records:
        if is_yes(c) or c["id"] in waived_records:
            continue
        lifted = any(s["model"] == c["model"] and (s["ts_ns"], s["id"]) > (c["ts_ns"], c["id"]) for s in signed)
        if _is_about(c, tree, patch_id) or (not lifted and is_ours(c)):
            objections.append("%s %s, %d blocking, record %s" % (c["model"], c["verdict"], c["open_blocking"], c["id"]))
    marks = subjects + ([tree[:12].encode("utf-8", "surrogateescape")] if _is_real(tree) else [])
    for name, raw in broken:
        if name[: -len(".json")] in waived_records:
            continue
        if raw is None or any(mark in raw or mark in os.fsencode(name) for mark in marks):
            objections.append("unreadable record %s" % sanitize_message_token(name, 120))
    # To delete a record takes nothing back: the state of its branch says that there was one. No later approval lifts it,
    # because nobody can read any more what has to be mended.
    commits, trees = _carried(run)
    present = {c["id"] for c in records} | {name[: -len(".json")] for name, _ in broken}
    deleted: dict = {}
    for is_ours_anyway, st in [(True, st) for st in lineage_states] + [(False, st) for st in states]:
        for note in st.get("adverse_critics") or []:
            if note["id"] in present or note["id"] in waived_records or note["id"] in deleted:
                continue
            is_carried = note["head_sha"] in commits or note.get("tree") in trees
            if (is_ours_anyway or is_carried or _is_about(note, tree, patch_id)) and not in_base(note):
                deleted[note["id"]] = "deleted record %s" % sanitize_message_token(note["id"], 120)
    objections += deleted.values()
    if objections:
        text = "%d: %s; the same model has to approve a later commit, or the user waives it: override --critic RECORD"
        return hold("critic_disagreement", text % (len(objections), "; ".join(objections[:5])))

    # 9: from some tier on, a second model has to approve this code as well.
    rank = _effective_tier(view, run)[0]
    is_due = rank >= DUAL_CRITIC_MIN_TIER
    if is_due and not signed and "critic_missing" not in waived:
        text = "a T%d change needs the approval of a second model for this very code: circuit-breaker.py "
        text += "record-critic --model M --verdict V --open-blocking N --report FILE"
        return hold("critic_missing", text % rank)

    # 10: after rework, or for a high tier, the last word is that of a reviewer who has never seen the code before.
    is_fresh = any(
        _is_about(row, tree, patch_id)
        and row.get("role") == "review"
        and row.get("independence") == "fresh"
        and row.get("sound") is True
        and not _is_veto(row)
        and is_whole(row.get("base_sha"))
        for st in states for row in st["review_log"]
    )
    lineages = [_lineage_for(st["lineage"], is_whole) for st in lineage_states]
    if any(not is_yes(c) and not _is_about(c, tree, patch_id) and is_ours(c) for c in records):
        lineages.append({"rounds": 0, "rework": "critic_objection"})  # also when that critic is content by now
    if not is_fresh and "fresh" not in waived and _fresh_needed(rank, lineages):
        reworked = next((lineage["rework"] for lineage in lineages if lineage.get("rework")), None)
        subject = "a T%d change" % rank if rank > 0 else "this change"
        text = "%s (rework: %s) needs an approving fresh review of this very code: claude-run.sh review"
        return hold("fresh_review_required", text % (subject, reworked or "none"))

    critic_status = "approved" if signed else "waived" if is_due else "not_required"
    signoff = {
        "tier_rank": rank, "fresh": is_fresh, "critic_status": critic_status, "critics": sorted(c["id"] for c in signed),
        "verdict": "approved",
    }
    return answer(0, "approved", "", signoff)


def cmd_approval(args) -> int:
    gitdir = _need_gitdir(args)
    found = decide_approval(
        gitdir, args.cwd or os.getcwd(), args.branch, args.slice, args.slice_file, args.base, args.receipt,
        tree=args.tree, patch_id=args.patch_id,
    )
    head = {0: "APPROVED", EX_ERROR: "REJECT", EX_HOLD: "HOLD"}[found["code"]]
    separator = "\n" if "\n" in found["text"] else " "
    print(("%s: %s%s%s" % (head, found["word"], separator, found["text"])).rstrip())
    if found["signoff"] is not None:
        print("SIGNOFF " + json.dumps(found["signoff"], separators=(",", ":")))
    return found["code"]


def _critic_reuse(gitdir: str, report_sha256: str, tree: str, patch_id: str) -> str:
    """The id of a record that has this very report for other code, or "": a report is about what its author has read."""
    for c in _critic_records(gitdir)[0]:
        if c["report_sha256"] == report_sha256 and c["tree"] != tree and c["patch_id"] != patch_id:
            return c["id"]
    return ""


def _read_critic_report(path: str) -> bytes:
    """The report of a critic; raises UsageError when there is none, or nothing in it."""
    import stat

    try:
        # Without waiting for somebody at the other end, should it be a pipe.
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise UsageError("--report is no regular file: %s" % path)
            raw = f.read(MAX_CRITIC_REPORT + 1)
    except OSError as exc:
        raise UsageError("--report cannot be read: %s" % exc)
    if len(raw) > MAX_CRITIC_REPORT:
        raise UsageError("--report is larger than %d bytes: %s" % (MAX_CRITIC_REPORT, path))
    if not raw.strip():
        raise UsageError("--report is empty: %s" % path)
    return raw


def _write_once(path: str, data: bytes) -> None:
    """Create a file for its owner alone. One that is there already is never replaced."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        try:
            os.unlink(path)  # half a record says nothing
        except OSError:
            pass
        raise


def _critic_contract(gitdir: str, args, cwd: str) -> tuple[str, str]:
    """(slice id, tier) that a critic record names. Also when the breaker state cannot be read: then the files tell."""
    run = _resolve_run(gitdir, args.branch, args.slice, "", cwd, base=args.base)
    view = _view(gitdir, run, alias_fallback=True)
    _, tier, slice_id = _effective_tier(view, run)
    if view["state"] is None:
        branches = {run["branch"]} if run["branch"] else set()
        infos = [s for s in load_slices(gitdir)[0] if _on_branch(s, branches) or s["slice_id"] == run["slice_id"]]
        best = max(infos, key=lambda s: tier_rank(s["tier"]), default=None)
        tier, slice_id = (best["tier"], best["slice_id"]) if best else ("", "")
    return run["slice_id"] or slice_id, tier or "unspecified"


def cmd_record_critic(args) -> int:
    """Store what a second model says of HEAD, with its report. Nobody has to believe which code it was about: that is
    what is checked out here, clean, and bound as a review is."""
    import hashlib

    gitdir, cwd = _need_gitdir(args), args.cwd or os.getcwd()
    given = args.model.strip()
    model = given.lower()
    fault = _critic_model_fault(model) if given.isascii() else "it must be plain ASCII"
    if fault:
        raise UsageError("--model %s: %s" % (sanitize_message_token(given), fault))
    if args.verdict not in CRITIC_VERDICTS:
        raise UsageError("--verdict must be one of %s" % ", ".join(CRITIC_VERDICTS))
    if not re.match(r"\A[0-9]{1,9}\Z", args.open_blocking):
        raise UsageError("--open-blocking takes the number of open blocking findings")
    open_blocking = int(args.open_blocking)
    if args.verdict == "approved" and open_blocking:
        raise UsageError("--verdict approved contradicts --open-blocking %d" % open_blocking)
    report = _read_critic_report(args.report)
    digest = hashlib.sha256(report).hexdigest()

    ctx = resolve_git_context(cwd)
    if ctx is None or ctx["git_common_dir"] != gitdir:
        raise UsageError("%s is no worktree of this repository" % cwd)
    if not _is_clean(ctx["worktree_root"]):
        raise UsageError("a critic judges a commit; commit or remove what is uncommitted in %s" % ctx["worktree_root"])
    bound = binding(cwd, args.base, args.branch)
    tree, patch_id = bound["tree"], bound["patch_id"]
    if not bound["base_sha"] or not _is_real(tree) or not _is_real(patch_id):
        raise UsageError("HEAD is no change of a known base (patch_id=%s); pass --base <branch>" % patch_id)

    def refuse_reuse() -> None:
        other = _critic_reuse(gitdir, digest, tree, patch_id)
        if other:
            raise UsageError("this very report was recorded for other code already (%s)" % other)

    refuse_reuse()
    if _head(ctx["worktree_root"]) != bound["head_sha"]:
        _warn("ERROR: HEAD moved meanwhile, nothing was recorded")
        return EX_ERROR
    slice_id, tier = _critic_contract(gitdir, args, cwd)
    slug = re.sub(r"[^a-z0-9._-]+", "-", model).strip("-.")[:32] or "model"
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        refuse_reuse()  # again, now that nobody else writes
        ts_ns = time.time_ns()
        record_id = "%s-%s-%d-%s" % (tree[:12], slug, ts_ns, os.urandom(4).hex())
        path = os.path.join(_critics_dir(gitdir), record_id)
        row = {
            "record_version": CRITIC_RECORD_VERSION, "id": record_id, "ts": _now(), "ts_ns": ts_ns, "model": model,
            "verdict": args.verdict, "open_blocking": open_blocking, "head_sha": bound["head_sha"], "tree": tree,
            "patch_id": patch_id, "base_sha": bound["base_sha"], "branch": norm_branch(args.branch) or ctx["branch"],
            "slice_id": slice_id, "tier": tier, "report_path": path + ".report",
            "report_sha256": digest, "report_bytes": len(report),
        }
        os.makedirs(_critics_dir(gitdir), exist_ok=True)
        _write_once(path + ".report", report)
        _write_once(path + ".json", (json.dumps(row, indent=2) + "\n").encode("utf-8"))
        if args.verdict != "approved" or open_blocking > 0:
            _note_adverse_critic(gitdir, row)
    print("CRITIC_RECORDED %s tree=%s" % (record_id, tree))
    return 0


def _note_adverse_critic(gitdir: str, row: dict) -> None:
    """Note in the state of its branch what a critic has against a commit, so that it follows the work to another branch.

    The record itself holds without that, so a state that cannot be read or written fails nothing. The caller holds the
    lock.
    """
    entry = _scope_entry(gitdir, "branch:" + row["branch"]) if row["branch"] else None
    if entry is None or entry["corrupt"] is not None:
        return
    st = entry["state"] or _new_scope_state(entry["scope_key"])
    loaded_seq = st["seq"]
    _add_head(
        st, row["head_sha"], cwd=gitdir, other_scopes=_load_scopes(gitdir), own_path=entry["path"], role="hook-guard",
        own_branches={row["branch"]},
    )
    # `patch_id` is that of the whole change, and `commit_patch_id` that of the commit, by which a rebased one is found.
    # What the critic has said is here as well, in case somebody deletes the record.
    fields = ("id", "head_sha", "tree", "patch_id", "branch", "model", "verdict", "open_blocking", "ts_ns", "slice_id", "base_sha")
    note = {field: row[field] for field in fields}
    note["commit_patch_id"] = _described(st["heads"], row["head_sha"], gitdir)["patch_id"]
    st["adverse_critics"] = ((st.get("adverse_critics") or []) + [note])[-MAX_ADVERSE_CRITICS:]
    try:
        _save_state(entry["path"], st, loaded_seq)
    except StateUnavailable as exc:
        _warn("WARNING: the record is stored, but the state of its branch does not name it: %s" % exc)


# --------------------------------------------------------------------------------------------------
# Slice contracts and the evidence of their gates
# --------------------------------------------------------------------------------------------------


def _contracts():
    """slice-check.py, which knows what a contract may hold."""
    module = _slice_check()
    if module is None:
        raise StateUnavailable("slice-check.py cannot be loaded")
    return module


def ship_slices(gitdir: str, run: dict) -> tuple[dict | None, list[dict], list[str], list[dict]]:
    """(the slice that a branch ships under, all slices of the branch, the names of the slice files nobody can read,
    the T3/T4 slices whose contract is gone).

    The first one is what still needs a run, else what is open before what is closed, and then the highest tier. A
    file that cannot be read may be a contract of this branch, so whoever ships has to stop at it, and at a contract
    that is gone. A closed slice whose reviewed commit the base has already is left out: nothing of it is shipped any
    more.
    """
    view = _view(gitdir, run, alias_fallback=True)
    st, branches, in_force, invalid_files = view["state"], view["branches"], view["in_force"], view["invalid_files"]
    missing_contracts = view["missing_contracts"]
    if st is None:
        return None, [], invalid_files, missing_contracts

    def order(s: dict) -> tuple:
        return _is_closed(st, s), -_rank_of(st, s), s["slice_id"] != st["current_slice"], -s["mtime_ns"], s["slice_id"]

    ordered = sorted(in_force, key=order)
    entries = [dict({k: s[k] for k in ("slice_id", "tier", "file")}, closed=_is_closed(st, s)) for s in ordered]
    holder = _holding_slice(st, in_force, branches)
    if holder is not None and holder["file"]:
        return holder, entries, invalid_files, missing_contracts
    return ordered[0] if ordered else None, entries, invalid_files, missing_contracts


def ship_slice(gitdir: str, run: dict) -> dict | None:
    """The first of ship_slices()."""
    return ship_slices(gitdir, run)[0]


def cmd_active_slice(args) -> int:
    gitdir = _need_gitdir(args)
    run = _resolve_run(gitdir, args.branch, args.slice, "", args.cwd or os.getcwd(), base=args.base)
    primary, entries, invalid_files, missing_contracts = ship_slices(gitdir, run)
    payload: dict = {}
    if primary is not None:
        payload = {k: primary[k] for k in ("slice_id", "tier", "file")}
    if primary is not None or invalid_files or missing_contracts:
        payload.update(slices=entries, invalid_files=invalid_files)
    if missing_contracts:
        payload["missing_contracts"] = missing_contracts
    print(json.dumps(payload))
    if invalid_files:
        _warn("ERROR: invalid slice file(s): " + ", ".join(map(sanitize_message_token, invalid_files)))
        return EX_ERROR
    if missing_contracts:
        _warn("ERROR: " + _missing_contracts_text(missing_contracts))
        return EX_HOLD
    return 0


def _gate_of_flag(module, text: str) -> dict:
    """--gate <id>=<command>, for a command that needs no shell."""
    gid, eq, command = text.partition("=")
    argv = module.split_command(command) if eq else None
    if argv is None:
        raise UsageError(
            "--gate takes <id>=<plain command>, without shell syntax or an open quote. Anything else goes into "
            '--gate-json \'{"id": "<id>", "argv": ["bash", "-c", "<script>"]}\''
        )
    return {"id": gid, "argv": argv}


def _gate_of_json(text: str) -> dict:
    try:
        gate = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise UsageError("--gate-json is no JSON: %s" % exc)
    if not isinstance(gate, dict):
        raise UsageError('--gate-json must be an object: {"id": "<id>", "argv": ["<program>", "<argument>"]}')
    return gate


def cmd_slice_init(args) -> int:
    gitdir, module = _need_gitdir(args), _contracts()
    ctx = resolve_git_context(args.cwd or os.getcwd())
    here = ctx["branch"] if ctx and ctx["git_common_dir"] == gitdir else ""
    row = {"slice_id": args.id, "tier": args.tier, "branch": norm_branch(args.branch) or here}
    if args.base_sha.strip():
        row["base_sha"] = args.base_sha.strip()
        if not _is_full_sha(row["base_sha"]):
            raise UsageError("--base-sha must be a full object id")
    if args.requires_architect:
        row["requires_architect"] = True
    for field, groups in (("allowed_paths", args.allowed), ("forbidden_paths", args.forbidden), ("test_paths", args.test_path)):
        row[field] = [p for group in groups for p in group]
    row["acceptance_gates"] = [_gate_of_flag(module, g) for g in args.gate] + [_gate_of_json(g) for g in args.gate_json]
    if TIERS.get(args.tier, 0) >= 3 and not row["acceptance_gates"]:
        raise UsageError("a %s slice needs at least one acceptance gate: pass --gate or --gate-json" % args.tier)
    try:
        module.check_contract(row, strict=True)
        for raw in row["allowed_paths"] + row["forbidden_paths"] + row["test_paths"]:
            module.norm_pattern(raw)
    except ValueError as exc:
        raise UsageError("invalid slice: %s" % exc)
    if args.tier == "T3-cross-file" and not args.requires_architect:
        if not any(map(_change_evidence().literal_prefix, row["allowed_paths"])):
            _warn(
                "WARNING: allowed_paths names no surface, so architect evidence cannot be read from it; "
                "pass --requires-architect or narrow the paths"
            )
    path = _collab(gitdir, "slices", args.id + ".json")
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        if os.path.lexists(path) and not args.force:
            _warn("ERROR: slice exists: %s (pass --force to replace it)" % path)
            return EX_ERROR
        # Whatever a slice of this name was closed for, this contract is a new one. The state comes first: when only
        # that gets written, the old contract is open again, which hides nothing.
        scopes = _load_scopes(gitdir)
        for scope in scopes:
            st = scope["state"]
            if st is None or args.id not in st["slices"]:
                continue
            loaded_seq, entry = st["seq"], st["slices"][args.id]
            entry["closed"] = False
            # An earlier version has noted that commit down nowhere else.
            _add_head(
                st, entry.get("closed_head"), entry.get("closed_tree") or "", entry.get("closed_patch_id") or "", gitdir,
                other_scopes=scopes, own_path=scope["path"], role="slice-init",
            )
            _forget_closing(entry)
            for field in ("contract_sha256", "contract_waived", "inherited_from"):
                entry.pop(field, None)
            _save_state(scope["path"], st, loaded_seq)
        _adopt_on_init(gitdir, row["slice_id"], norm_branch(row["branch"]), args.cwd or os.getcwd())
        _note_contract(gitdir, row, ctx)
        atomic_write_json(path, row)
    print("SLICE_CREATED %s" % path)
    return 0


def _note_contract(gitdir: str, row: dict, ctx: dict | None) -> None:
    """Note down in which worktree a T3/T4 contract is written, so that a new name for its branch does not lose it.

    That is not for the state of the branch: until somebody touches the slice, another contract may still lower its tier.
    """
    path, branch = _collab(gitdir, ".prodfp", "contracts", row["slice_id"] + ".json"), norm_branch(row["branch"])
    here = ctx if ctx is not None and ctx["branch"] == branch else None
    if tier_rank(row["tier"]) >= 3:
        note = _worktree_note(here, gitdir, row["test_paths"]) if here is not None else None
        if note is not None:
            about = {"schema": SCHEMA, "slice_id": row["slice_id"], "tier": row["tier"], "test_paths": row["test_paths"]}
            atomic_write_json(path, dict(about, **note), mode=0o600)
        return
    old = next((note for note in _contract_notes(gitdir) if note["slice_id"] == row["slice_id"]), None)
    if old is not None and (old["branch"] == branch or (here is not None and old.get("worktree") == here["worktree_root"])):
        try:
            os.unlink(path)  # _adopt_on_init() has taken over by now what it was there for
        except FileNotFoundError:
            pass


def _adopt_on_init(gitdir: str, slice_id: str, branch: str, cwd: str) -> None:
    """Keep a contract that is written anew as strict as the one in the commits that its branch carries already."""
    entry = _scope_entry(gitdir, "branch:" + branch)
    if entry["corrupt"] is not None:
        return  # that blocks the branch already
    run = _run_on(gitdir, branch, cwd)
    contracts = [c for c in _inherited(run, _load_scopes(gitdir), entry["path"])[1] if c["slice_id"] == slice_id]
    if not contracts:
        return
    st = entry["state"] or _new_scope_state(entry["scope_key"])
    loaded_seq = st["seq"]
    for contract in contracts:
        _adopt(st, contract)
    _save_state(entry["path"], st, loaded_seq)


def _run_on(gitdir: str, branch: str, cwd: str) -> dict:
    """A question about `branch`, which is looked at in `cwd` when it is checked out there."""
    ctx = resolve_git_context(cwd)
    here = ctx is not None and ctx["git_common_dir"] == os.path.realpath(gitdir) and ctx["branch"] == branch
    run = _run(branch, cwd=cwd if here else "")
    run["gitdir"] = os.path.realpath(gitdir)
    return run


def _slice_data_and_gates(path: str) -> tuple[dict, list[dict]]:
    """(content, gates) of a slice file; raises OSError or ValueError."""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("root must be a JSON object")
    return data, _contracts().parse_gates(data)


def _gates_of(path: str) -> list[dict]:
    """The gates of a slice file; raises OSError or ValueError."""
    return _slice_data_and_gates(path)[1]


def _evidence_path(gitdir: str, tree: str, gate_id: str, cmd_sha256: str = "", suffix: str = ".json") -> str:
    """Where the evidence of a gate is. Two slices may use one id for two commands, so the command is in the name.

    Earlier versions wrote it without: that is the name when `cmd_sha256` is empty.
    """
    command = "-" + cmd_sha256[:12] if cmd_sha256 else ""
    return _collab(gitdir, "evidence", "%s-%s%s%s" % (tree, gate_id, command, suffix))


def _merged_tree(cwd: str, base: str) -> str:
    """The tree that HEAD gives when it is merged into `base`, or "" when that does not go without a conflict."""
    if not base or base.startswith("-"):
        return ""
    return _git_line(cwd, "merge-tree", "--write-tree", _remote_name(base), "HEAD").split("\n")[0]


def _touches_same_files(cwd: str, base: str) -> bool:
    """Whether HEAD and `base` have both changed some file since they parted. True as well when git cannot tell."""
    base = _remote_name(base)
    fork = _git_line(cwd, "merge-base", base, "HEAD")
    names = [_git(cwd, "diff", *NAME_FLAGS, fork, tip) if fork else None for tip in (base, "HEAD")]
    if None in names:
        return True
    theirs, ours = (set(n.split(b"\0")) - {b""} for n in names)
    return bool(theirs & ours)


def _inspect_tree_evidence(gitdir: str, tree: str, gate_id: str, digest: str, slice_id: str) -> str:
    """What is known of a gate command on a tree: pass, failed, stale_command (only of another command) or missing."""

    def read(path: str) -> dict:
        try:
            row = json.loads(_read_text(path) or "null")
        except (ValueError, RecursionError):
            row = None
        return row if isinstance(row, dict) and row.get("tree") == tree and row.get("gate_id") == gate_id else {}

    exact = _evidence_path(gitdir, tree, gate_id, digest)
    plain = "%s-%s" % (tree, gate_id)
    names = [n for n in _list_names(_collab(gitdir, "evidence"), ".json") if n == plain + ".json" or n.startswith(plain + "-")]
    is_stale = False
    for path in [exact] + [_collab(gitdir, "evidence", n) for n in names]:
        row = read(path)
        if row and row.get("cmd_sha256") == digest:
            return "pass" if _is_int(row.get("exit_code")) and row["exit_code"] == 0 else "failed"
        # The gate of another slice may have the same id. That says nothing about this one.
        if row and (not slice_id or not row.get("slice_id") or row["slice_id"] == slice_id):
            is_stale = True
    return "stale_command" if is_stale else "missing"


def _why_no_evidence(
    gitdir: str, gate: dict, tree: str, merged: str, overlap: bool, slice_id: str = ""
) -> tuple[str, bool]:
    """(why a gate is not proven on `tree`, or on what its merge gives, or ""; whether the merge is what proves it).

    The merged tree has the first word: it is what the base branch will be, so what fails there does not ship. With
    `overlap` it has the only one.
    """
    if gate["argv"] is None:
        return "invalid_slice", False  # only a shell could run it, and `test --gate` uses none
    digest, on_merged = _contracts().gate_digest(gate["argv"]), "missing"
    if merged and merged != tree:
        on_merged = _inspect_tree_evidence(gitdir, merged, gate["id"], digest, slice_id)
        if on_merged in ("pass", "failed"):
            return ("", True) if on_merged == "pass" else ("failed", False)
        if overlap:
            return "stale_command" if on_merged == "stale_command" else "needs_merged_tree", False
    on_head = _inspect_tree_evidence(gitdir, tree, gate["id"], digest, slice_id)
    if on_head in ("pass", "failed"):
        return "" if on_head == "pass" else "failed", False
    return "stale_command" if "stale_command" in (on_head, on_merged) else "missing", False


def cmd_evidence(args) -> int:
    """All gates of these slices have to have passed on the tree of HEAD, or on what its merge gives.

    When both sides have changed the same file, only the merged tree says how they get along. A T3/T4 slice without
    any gate is proven by nothing, and it stays one when its file names a lower tier by now. A change that is one across
    files by what it changes needs at least one gate as well, of whichever slice.
    """
    gitdir, cwd = _need_gitdir(args), args.cwd or os.getcwd()
    tree = _git_line(cwd, "rev-parse", "--verify", "--quiet", "HEAD^{tree}")
    if not tree:
        raise UsageError("no commit in %s" % cwd)
    disguise, shadow = _has_replace_or_grafts(gitdir), _has_shadowed_origin_ref(gitdir, args.base)
    if disguise or shadow:
        word, text = ("replace_or_grafts", _replace_text(disguise)) if disguise else ("shadowed_base_ref", _shadow_text(shadow))
        print("MISSING_GATE_EVIDENCE gate=- reason=%s tree=%s slice=-" % (word, tree))
        _warn("ERROR: %s: %s" % (word, _sanitize_text(text, 600)))
        return EX_ERROR
    if not args.base or args.base.startswith("-") or not _head(cwd, _remote_name(args.base) + "^{commit}"):
        raise UsageError("base %s does not resolve to a commit" % sanitize_message_token(args.base))
    merged = _merged_tree(cwd, args.base)
    if not merged:
        print("MISSING_GATE_EVIDENCE gate=- reason=merge_conflict tree=%s slice=-" % tree)
        return EX_ERROR
    overlap = merged != tree and _touches_same_files(cwd, args.base)
    known = [e["state"]["slices"] for e in _load_scopes(gitdir) if e["state"]]
    missing, gate_count, used_merged, gateless = [], 0, False, []
    for path in [p for group in args.slice_file for p in group]:
        name = os.path.basename(path)
        try:
            data, gates = _slice_data_and_gates(path)
        except (OSError, ValueError, RecursionError) as exc:
            _warn("ERROR: invalid slice file (%s): %s" % (path, exc))
            missing.append(("-", "invalid_slice", name))
            continue
        slice_id = data.get("slice_id")
        if not isinstance(slice_id, str) or not slice_id:
            slice_id = name[: -len(".json")] if name.endswith(".json") else name
        # A slice that names no tier is as strict as the highest one, and so is one that says null. What any scope has
        # locked it at counts as well.
        locked = max((_entry_rank(slices[slice_id]) for slices in known if slice_id in slices), default=0)
        if max(tier_rank(data.get("tier") or ""), locked) >= 3 and not gates:
            missing.append(("-", "missing_gates", slice_id))
            continue
        if not gates:
            tests = next((s[slice_id]["test_paths"] for s in known if isinstance(s.get(slice_id, {}).get("test_paths"), list)), None)
            tests = data.get("test_paths") if tests is None else tests
            gateless.append((slice_id, tests if isinstance(tests, list) else None))
        for gate in gates:
            why, on_merged = _why_no_evidence(gitdir, gate, tree, merged, overlap, slice_id)
            gate_count, used_merged = gate_count + 1, used_merged or on_merged
            if why:
                missing.append((gate["id"], why, slice_id))
    if gateless and not gate_count:
        root, lines = _change_lines(cwd, args.base)
        for slice_id, tests in gateless if lines else []:
            files = _grade(lines, root, gitdir, tests)
            if files and _change_evidence().tier_floor(files, root)[0] >= 3:
                missing.append(("-", "missing_gates", slice_id))
    for gate_id, why, label in missing:
        about = (gate_id, why, merged if overlap else tree, sanitize_message_token(label))
        print("MISSING_GATE_EVIDENCE gate=%s reason=%s tree=%s slice=%s" % about)
    if missing:
        return EX_ERROR
    print("GATE_EVIDENCE_OK tree=%s" % tree)
    if args.report_status:
        print("GATES_STATUS %s" % ("none_declared" if not gate_count else "passed_merged" if used_merged else "passed_head"))
    return 0


def cmd_repo_ticket(args) -> int:
    gitdir = _cli_gitdir(args)
    entry = _load_repo(gitdir) if gitdir else None
    breaker = entry["state"]["breaker"] if entry and entry["state"] else None
    trip_seq = breaker["trip_seq"] if breaker else 0
    corrupt = bool(entry and entry["corrupt"] is not None)
    if corrupt:
        _warn("WARNING: %s is corrupt; doctor.sh cannot clear it" % entry["path"])
    if args.json:
        print(json.dumps({"open": breaker is not None or corrupt, "trip_seq": trip_seq, "corrupt": corrupt}))
    else:
        print(trip_seq)
    return 0


def cmd_doctor_passed(args) -> int:
    """Compare and clear: a doctor that started before the latest trip proves nothing about it."""
    gitdir = _cli_gitdir(args)
    if not gitdir or not os.path.lexists(_repo_path(gitdir)):
        print("NOTHING_TO_CLEAR")
        return 0
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        entry = _load_repo(gitdir)
        info = _entry_info(entry)
        if info is None:
            print("NOTHING_TO_CLEAR")
            return 0
        if info["corrupt"] or info["trip_seq"] != args.trip_seq:
            why = "state is corrupt"
            if not info["corrupt"]:
                why = "it tripped again (trip_seq %d, not %d)" % (info["trip_seq"], args.trip_seq)
            print("STILL_OPEN repo: " + why)
            _warn(format_breaker_directive(info))
            return 0
        st = entry["state"]
        loaded_seq = st["seq"]
        _close_breaker(st)
        _save_state(entry["path"], st, loaded_seq)
        _log_event(gitdir, _event("clear", "repo", "doctor", "doctor passed", info, st["seq"]))
    print("CLEARED repo")
    return 0


def cmd_status(args) -> int:
    gitdir = _cli_gitdir(args)
    rows = list_open_breakers(gitdir) if gitdir else []
    entries = [_load_repo(gitdir)] + _load_scopes(gitdir) if gitdir else []
    for row in rows:
        entry = _entry_at(entries, row["breaker_file"])
        if entry and entry["state"] and "findings_ledger" in entry["state"]:
            row["ledger_open"] = ledger_open(entry["state"])
    for entry in entries if not args.open else []:
        st = entry["state"]
        if st is None or st["breaker"] is not None:
            continue
        row = {"scope_key": st["scope_key"], "breaker_file": entry["path"], "state": "CLOSED", "corrupt": False}
        if "rounds" in st:
            row.update(
                round=len(st["rounds"]), cycle_id=st["cycle_id"], implement=st["implement"], tests=st["tests"],
                slices=st["slices"], current_slice=st["current_slice"], ledger_open=ledger_open(st),
            )
        rows.append(row)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0

    def print_ledger(row: dict) -> None:
        keys = row.get("ledger_open")
        if keys:
            shown = [sanitize_message_token(key) for key in keys[:20]] + (["..."] if len(keys) > 20 else [])
            print("        LEDGER open=%d: %s" % (len(keys), ", ".join(shown)))

    for row in rows:
        scope = sanitize_message_token(row["scope_key"])
        if row["state"] == "CLOSED":
            detail = ""
            if "implement" in row:
                detail = " round=%d cycle=%d stalls=%d" % (row["round"], row["cycle_id"], row["implement"]["stalls"])
            print("CLOSED  %s%s" % (scope, detail))
            print_ledger(row)
            continue
        print(
            "%-7s %s rule=%s required_action=%s level=%s round=%d open_blocking=%d since=%s"
            % (
                "CORRUPT" if row["corrupt"] else "OPEN", scope, row["rule"], row["required_action"] or "none",
                row["level"], row["round"], row["open_blocking"], row["opened_at"] or "?",
            )
        )
        print("        file: %s" % row["breaker_file"])
        print("        reason: %s" % _sanitize_text(row["reason"]))
        print_ledger(row)
        for command in row["resolve"]:
            print("        resolve: %s" % command)
    if not rows:
        print("NO_OPEN_BREAKERS" if args.open else "NO_BREAKERS")
    return 0


def _has_hidden_index_entries(cwd: str) -> bool:
    """Whether `git status` was told to say nothing about some file. True as well when git cannot tell.

    That is one marked --assume-unchanged, which `ls-files -v` prints with a small letter, or --skip-worktree (S). A
    sparse checkout marks what it leaves out with S too, but then there is no such file. In any other checkout a file
    that is marked and gone was deleted.
    """
    root = _git_line(cwd, "rev-parse", "--show-toplevel") or cwd
    out = _git(root, "ls-files", "-v", "-z")
    if out is None:
        return True
    sparse = _git_line(root, "config", "--bool", "core.sparseCheckout") == "true"
    for item in out.split(b"\0"):
        if len(item) < 3 or item[1:2] != b" ":
            continue
        tag = chr(item[0])
        if tag.islower() or tag == "?":
            return True
        if tag == "S" and (not sparse or os.path.lexists(os.path.join(root, item[2:].decode("utf-8", "surrogateescape")))):
            return True
    return False


def _is_clean(cwd: str, untracked: bool = True) -> bool:
    status = _git(cwd, "status", "--porcelain", "--ignore-submodules=none", "-uall" if untracked else "-uno")
    return status == b"" and not _has_hidden_index_entries(cwd)


def _head(cwd: str, what: str = "HEAD") -> str:
    return _git_line(cwd, "rev-parse", "--verify", "--quiet", what)


def _cannot_run(command: list[str], exc: OSError) -> int:
    """The gate did not run, so it says nothing about the code."""
    _warn("ERROR: cannot run %s: %s" % (command[0], exc))
    return 127 if isinstance(exc, FileNotFoundError) else 126


def _show(data: bytes) -> bool:
    """Pass output on at once; False when nobody reads it any more."""
    try:
        while data:
            try:
                data = data[os.write(1, data) :]
            except BlockingIOError:
                time.sleep(0.01)
    except OSError:
        return False
    return True


class _GateSignal(BaseException):
    """A signal that ends this process came while a gate was prepared or ran."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


class _GateSignals:
    """Turns the first SIGTERM, SIGHUP or SIGINT into a _GateSignal, so that what a gate has made is cleaned up.

    Every later one is only swallowed, and so is the first one once `cleaning` is set (`caught` tells): nothing may
    interrupt the cleanup. What is ignored already, as SIGHUP is under nohup, stays ignored.
    """

    def __init__(self) -> None:
        self.caught, self.cleaning, self.previous = 0, False, {}

    def _handle(self, signum: int, _frame) -> None:
        if self.caught:
            return
        self.caught = signum
        if not self.cleaning:
            raise _GateSignal(signum)

    def __enter__(self) -> "_GateSignals":
        import signal

        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            if signal.getsignal(signum) != signal.SIG_IGN:
                self.previous[signum] = signal.signal(signum, self._handle)
        return self

    def __exit__(self, *_exc) -> None:
        import signal

        for signum, handler in self.previous.items():
            signal.signal(signum, signal.SIG_DFL if handler is None else handler)


def _end_group(child, signum: int) -> None:
    """End a command that leads a process group of its own, with all that it has started there."""
    import signal

    def send(sig: int) -> bool:
        try:
            os.killpg(child.pid, sig)
        except OSError:
            return False  # nobody is left
        return True

    send(signum)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        child.poll()  # a leader that has ended counts as one of the group until somebody asks for its code
        if not send(0):
            break
        time.sleep(0.05)
    send(signal.SIGKILL)
    child.wait()


def _run_tailed(argv: list[str], cwd: str, timeout: float = 0.0) -> tuple[int, bytes | None]:
    """(exit code, output) of a command that runs without a shell; no output (None) when it did not run to its end.

    It writes to a file, which is shown as it grows. A daemon that it leaves behind would hold a pipe open for as
    long as it lives. A signal (see _GateSignals) or the `timeout` in seconds ends it and all that it has started.
    """
    import signal
    import subprocess
    import tempfile

    fd, log = tempfile.mkstemp(prefix="gate-", suffix=".log")
    child = None
    try:
        with os.fdopen(fd, "wb") as sink, open(log, "rb") as tail:
            try:
                child = subprocess.Popen(
                    argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT, start_new_session=True
                )
            except OSError as exc:
                return _cannot_run(argv, exc), None
            deadline = time.monotonic() + timeout if timeout > 0 else None
            output, running, watched = [], True, True
            sys.stdout.flush()
            while running:
                try:
                    child.wait(timeout=0.2)
                    running = False
                except subprocess.TimeoutExpired:
                    pass
                late = running and deadline is not None and time.monotonic() >= deadline
                if late:
                    _end_group(child, signal.SIGTERM)
                output.append(tail.read())
                watched = watched and _show(output[-1])
                if late:
                    _warn("ERROR: %s was killed after %g seconds" % (argv[0], timeout))
                    return 124, None
        code = child.returncode
        return 128 - code if code < 0 else code, b"".join(output)
    except _GateSignal as exc:
        if child is not None:
            _end_group(child, exc.signum)
        return 128 + exc.signum, None
    finally:
        os.unlink(log)


def _add_worktree(root: str, where: str, commit: str) -> bool:
    """Check out `commit` in a new worktree, without the hooks of the repository; False when that fails.

    git runs in a process group of its own: a signal has to end the checkout that it starts as well, or that would go
    on writing while the worktree is removed.
    """
    import signal
    import subprocess

    command = ["git", "-C", root, "-c", "core.hooksPath=" + os.devnull, "worktree", "add", "-q", "--detach", where, commit]
    child = None
    try:
        child = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=_git_env(),
            start_new_session=True,
        )
        return child.wait(timeout=600) == 0
    except OSError:
        return False
    except subprocess.TimeoutExpired:
        _end_group(child, signal.SIGTERM)
        return False
    except _GateSignal as exc:
        if child is not None:
            _end_group(child, exc.signum)
        raise


def _find_gate(gitdir: str, args, cwd: str) -> tuple[dict, list[str]]:
    """(slice, argv) of --gate: in --slice-file, else in the slice that --slice names or the branch ships under."""
    run = _resolve_run(gitdir, args.branch, args.slice, args.slice_file, cwd)
    if run["slice_file"] is not None:
        found = run["slice_file"]
    elif args.slice:
        found = _live_slice(load_slices(gitdir)[0], {run["branch"]} if run["branch"] else set(), args.slice)
    else:
        found = ship_slice(gitdir, run)
    if found is None:
        raise UsageError("no slice contract to take gate %s from; pass --slice <id>, or write one with slice-init" % args.gate)
    try:
        gates = {g["id"]: g["argv"] for g in _gates_of(found["file"])}
    except (OSError, ValueError, RecursionError) as exc:
        raise UsageError("invalid slice file (%s): %s" % (found["file"], exc))
    if args.gate not in gates:
        names = ", ".join(gates) or "none"
        raise UsageError("slice %s has no gate %s; it has: %s" % (found["slice_id"], args.gate, names))
    if gates[args.gate] is None:
        raise UsageError('gate %s needs a shell; write it as {"id": "<id>", "argv": ["bash", "-c", "<script>"]}' % args.gate)
    return found, gates[args.gate]


def _run_gate(gitdir: str, args, cwd: str) -> tuple[int, bool, str]:
    """(exit code, whether it ran, the tree that it was proven on or "") of an acceptance gate.

    A gate runs at the root of the worktree. What it says is evidence only when nothing but the commit was there
    to help, and when the commit was still there afterwards. With --merged it runs in a worktree of its own, on what
    a merge into --base gives. That worktree is removed also when a signal ends the gate.
    """
    import hashlib
    import shutil
    import tempfile

    ctx = resolve_git_context(cwd)
    if ctx is None or ctx["git_common_dir"] != gitdir:
        raise UsageError("%s is no worktree of this repository" % cwd)
    found, argv = _find_gate(gitdir, args, cwd)
    root = ctx["worktree_root"]
    head, tree = _head(root), _head(root, "HEAD^{tree}")
    if not head:
        raise UsageError("no commit in %s" % root)
    bases = [args.base] if args.base else _trunks(ctx["branch"])
    merged = next((t for t in (_merged_tree(root, base) for base in bases) if t), "")
    clean, where, commit, place = _is_clean(root), root, head, ""
    signals = _GateSignals()
    try:
        with signals:
            try:
                if args.merged:
                    base = _head(root, _remote_name(args.base) + "^{commit}") if merged else ""
                    if not base:
                        raise UsageError("HEAD does not merge cleanly into %s" % sanitize_message_token(args.base))
                    identity = ("-c", "user.name=gate", "-c", "user.email=gate@local")
                    parents = ("-p", base, "-p", head)
                    commit = _git_line(root, *identity, "commit-tree", merged, *parents, "-m", "merged tree under test")
                    place = os.path.realpath(tempfile.mkdtemp(prefix="gate-merged-"))
                    where, tree = os.path.join(place, "tree"), merged
                    if not commit or not _add_worktree(root, where, commit):
                        raise StateUnavailable("cannot check out the merged tree in %s" % where)
                    clean = clean and _is_clean(where)
                code, output = _run_tailed(argv, where, args.timeout)
                untouched = _is_clean(where, untracked=False) and _head(where) == commit and _head(root) == head
            finally:
                signals.cleaning = True
                if place:
                    # Not `git worktree prune`: that forgets every worktree which is out of reach at the moment. Forced
                    # twice, because git locks a worktree until it is checked out, which a signal may have cut short.
                    remove = ("worktree", "remove", "--force", "--force", os.path.join(place, "tree"))
                    removed = _git(root, *remove)
                    shutil.rmtree(place, ignore_errors=True)
                    if removed is None:
                        _git(root, *remove)
    except _GateSignal as exc:
        return 128 + exc.signum, False, ""
    if signals.caught:
        return 128 + signals.caught, False, ""
    if output is None:
        return code, False, ""
    if _is_synthetic():
        return code, True, ""
    if not clean or not untouched:
        _warn("GATE_EVIDENCE_SKIPPED gate=%s reason=dirty_tree" % args.gate)
        return code, True, ""
    cmd_sha = _contracts().gate_digest(argv)
    row = {
        "schema": 1, "tree": tree, "merge_tree": merged or None, "gate_id": args.gate,
        "cmd_sha256": cmd_sha, "exit_code": code, "log_sha256": hashlib.sha256(output).hexdigest(),
        "ts": _now(), "branch": found["branch"] or ctx["branch"], "slice_id": found["slice_id"],
    }
    try:
        atomic_write(_evidence_path(gitdir, tree, args.gate, cmd_sha, ".log"), output, mode=0o600)
        atomic_write_json(_evidence_path(gitdir, tree, args.gate, cmd_sha), row, mode=0o600)
    except OSError as exc:
        _warn("GATE_EVIDENCE_SKIPPED gate=%s reason=not_writable: %s" % (args.gate, exc))
    return code, True, tree


def cmd_test(args) -> int:
    import subprocess

    cwd = args.cwd or os.getcwd()
    if not args.timeout >= 0:  # which no comparison with NaN is either
        raise UsageError("--timeout takes a number of seconds, or 0 for no limit")
    if args.gate:
        if args.command:
            raise UsageError("test --gate runs the command of the slice; leave out what follows --")
        if args.merged and not args.base:
            raise UsageError("--merged needs --base <branch>")
        gitdir = _need_gitdir(args)
        code, ran, tree = _run_gate(gitdir, args, cwd)
        return _count_test(args, gitdir, cwd, code, tree) if ran else code
    if args.merged or args.base or args.timeout:
        raise UsageError("--merged, --base and --timeout go with --gate")
    if not args.command:
        raise UsageError("test needs a command: circuit-breaker.py test -- CMD..., or test --gate ID")
    gitdir = _cli_gitdir(args)
    before = _head(cwd, "HEAD^{tree}") if gitdir and _is_clean(cwd) else ""
    try:
        code = subprocess.run(args.command, cwd=cwd).returncode
    except KeyboardInterrupt:
        return 130
    except OSError as exc:
        return _cannot_run(args.command, exc)
    code = 128 - code if code < 0 else code
    untouched = before and _is_clean(cwd, untracked=False) and _head(cwd, "HEAD^{tree}") == before
    return _count_test(args, gitdir, cwd, code, before if untouched else "")


def _count_test(args, gitdir: str, cwd: str, code: int, tree: str) -> int:
    """Tell the breaker what a gate said, and return its code. `tree` is what it ran on, "" when that was dirty.

    A red behind an implement run counts against that run, once the next one begins. Any other one counts as a hook would
    count it.
    """
    if _is_synthetic():
        return code
    tripped = None
    # From here on nothing may change the exit code: the caller asked for that of the command.
    try:
        run = _resolve_run(gitdir, args.branch, args.slice, args.slice_file, cwd) if gitdir else _run()
        if not run["branch"] and not run["slice_id"]:
            _warn("WARNING: test result not recorded: unknown scope, pass --branch <branch>")
            return code
        with _Lock(gitdir, CLI_LOCK_TIMEOUT):
            view = _view(gitdir, run, alias_fallback=True)
            if view["state"] is None:
                raise StateUnavailable("breaker state of this scope is corrupt")
            st = json.loads(view["loaded"])
            events = [("test", "pass" if code == 0 else "red (exit %d)" % code, None)]
            if code == 0:
                st["tests"] = dict(_fresh_tests(), last="pass", head=_head(cwd) or None, tree=tree or None)
                st["implement"]["pending"] = None  # it is verified; st["fixes"] still waits for the review
                if not _is_blocking(st["breaker"]):
                    st["implement"]["stalls"] = 0
                    if st["breaker"] is not None:
                        events.append(("clear", "tests pass", st["breaker"]))
                        _close_breaker(st)
            else:
                if st["implement"]["pending"] is None and code not in NOT_RED_CODES:
                    tests = view["active"]["test_paths"] if view["active"] else None
                    tripped = _count_red(st, gitdir, cwd, tests, _work_commit(gitdir, cwd))["breaker"]
                    if tripped is not None:
                        events.append(("trip", tripped["reason"], tripped))
                st["tests"].update(last="red", tree=None)
            seen = _work_commit(gitdir, cwd)
            _add_head(
                st, seen, cwd=gitdir, other_scopes=_load_scopes(gitdir), own_path=view["path"], role="test",
                own_branches=view["branches"],
            )
            _save_state(view["path"], st, json.loads(view["loaded"])["seq"])
            for event, reason, breaker in events:
                _log_event(gitdir, _event(event, view["scope_key"], "cli:test", reason, breaker, st["seq"]))
        if tripped is not None:
            _warn(format_breaker_directive(_breaker_info(view["path"], view["scope_key"], tripped)))
    except (StateUnavailable, UsageError) as exc:
        _warn("WARNING: test result not recorded: %s" % exc)
    return code


def _scope_entry(gitdir: str, key: str) -> dict:
    """The state file that --scope names, which need not exist for a branch, slice or session."""
    key = _need_text(key, "--scope")
    if key == "repo":
        return _load_repo(gitdir)
    kind, _, value = key.partition(":")
    if kind == "file" and re.match(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\.json\Z", value):
        entry = _entry_at(_load_scopes(gitdir), os.path.join(_breakers_dir(gitdir), value))
        if entry is None:
            raise UsageError("no such breaker file: " + value)
        return entry
    if kind not in ("branch", "slice", "session") or not value.strip():
        raise UsageError("--scope must be repo, branch:<name>, slice:<id>, session:<id> or file:<name>.json")
    key = "branch:" + norm_branch(value) if kind == "branch" else key
    path = scope_path(gitdir, key)
    scopes = _load_scopes(gitdir)
    entry = _entry_at(scopes, path)
    if entry is None:
        hits = [e for e in scopes if e["state"] and key in e["state"]["aliases"]]
        entry = max(hits, key=lambda e: e["state"]["updated_at"] or "") if hits else None
    return entry or {"path": path, "state": None, "corrupt": None, "scope_key": key}


def _branches_of(st: dict) -> set[str]:
    return {a[len("branch:") :] for a in st["aliases"] if a.startswith("branch:")}


def _scope_branches(st: dict, branch: str = "") -> set[str]:
    """The branches whose contracts `gate` looks at on `branch`: as in _view(), itself and the one that names the scope.

    An older name of the scope is none of them, so a contract that was moved there is missing.
    """
    name = norm_branch(branch)
    branches = {name} if name else set()
    if st["scope_key"].startswith("branch:"):
        branches.add(st["scope_key"][len("branch:") :])
    return branches


def _override_branches(gitdir: str, st: dict, scope_branch: str, cwd: str) -> set[str]:
    """_scope_branches() of the branch that --scope names, else of the one checked out in `cwd` if this scope is its.

    A --scope that names the scope itself says no more than none does: as in _view(), the checked-out alias counts too.
    """
    branch = norm_branch(scope_branch)
    scope_own = st["scope_key"][len("branch:") :] if st["scope_key"].startswith("branch:") else ""
    if not branch or branch == scope_own:
        ctx = resolve_git_context(cwd)
        if ctx and ctx["git_common_dir"] == os.path.realpath(gitdir) and ctx["branch"]:
            if ctx["branch"] in _branches_of(st) or not st["scope_key"].startswith("branch:"):
                branch = ctx["branch"]
    return _scope_branches(st, branch)


def _lacks_contract(st: dict, live: list[dict], slice_id: str, branches: set | None = None) -> bool:
    """Whether a T3/T4 slice of this scope has no slice file for `branches` any more, which nobody has waived yet."""
    entry, branches = st["slices"].get(slice_id), _scope_branches(st) if branches is None else branches
    if entry is None or _entry_rank(entry) < 3 or entry.get("contract_waived"):
        return False
    return not any(s["slice_id"] == slice_id and _in_force(st, s, branches) for s in live)


def _contract_to_waive(
    gitdir: str, st: dict, live: list[dict], slice_id: str, cwd: str, branches: set | None = None
) -> str:
    """The slice whose missing contract an override means: the one that it names, else the first one; "" for none.

    Where a branch of this scope is checked out, git tells which contracts were only cleaned up after a merge.
    """
    branches = _scope_branches(st) if branches is None else branches
    wanted = [slice_id] if slice_id else sorted(st["slices"])
    lacking = [sid for sid in wanted if _lacks_contract(st, live, sid, branches)]
    ctx = resolve_git_context(cwd) if lacking and not slice_id else None
    if ctx and ctx["git_common_dir"] == os.path.realpath(gitdir) and ctx["branch"] in branches | _branches_of(st):
        in_force = [s for s in live if _in_force(st, s, branches)]
        missing = _missing_contracts(st, in_force, set(), _run(ctx["branch"], cwd=cwd), branches)
        lacking = [m["slice_id"] for m in missing]
    return lacking[0] if lacking else ""


def _scope_of_slice(gitdir: str, slice_id: str, entry: dict, cwd: str) -> dict:
    """Where the routing of a slice is checked, and so has to be waived: in the scope of the branch it is worked on.

    `entry` is that of `slice:<id>`, which holds breakers of the slice, but seldom the slice itself. When no scope waits
    for a run of it, it is the scope that misses its contract, as `gate` in `cwd` sees it.
    """

    def lacking(e: dict) -> bool:
        st = e["state"]
        return st is not None and _lacks_contract(st, slices, slice_id, _override_branches(gitdir, st, "", cwd))

    def unrouted(e: dict) -> bool:
        return e["state"] is not None and _needs_routing(e["state"], slice_id)

    if unrouted(entry):
        return entry
    slices, scopes = load_slices(gitdir)[0], _load_scopes(gitdir)
    live = [s for s in slices if s["slice_id"] == slice_id and s["branch"]]
    named = _scope_entry(gitdir, "branch:" + max(live, key=lambda s: s["mtime_ns"])["branch"]) if live else entry
    if unrouted(named):
        return named
    # Before its file was deleted or moved to `named`.
    touched = [e for e in scopes if unrouted(e)]
    if not touched:
        touched = [e for e in scopes if lacking(e)]
    return max(touched, key=lambda e: e["state"]["updated_at"] or "") if touched else named


def cmd_arm(args) -> int:
    gitdir = _need_gitdir(args)
    reason = _need_text(args.reason, "--reason")
    if args.scope == "repo":
        raise UsageError("the repository breaker is armed by claude-run.sh and cleared by doctor.sh")
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        entry = _scope_entry(gitdir, args.scope)
        if entry["corrupt"] is not None:
            raise StateUnavailable("breaker state is corrupt and blocks already: %s" % entry["path"])
        st = entry["state"] or _new_scope_state(entry["scope_key"])
        loaded_seq = st["seq"]
        branch = st["scope_key"][len("branch:") :] if st["scope_key"].startswith("branch:") else ""
        tip = _resolve_ref(gitdir, "refs/heads/" + branch) if branch else ""
        breaker = trip(st, "manual", args.action, args.level, reason, head_sha=tip, where=gitdir)
        _note_worktree(st, args.cwd or os.getcwd(), gitdir)
        _save_state(entry["path"], st, loaded_seq)
        _log_event(gitdir, _event("arm", st["scope_key"], "cli:arm", reason, breaker, st["seq"]))
    print("ARMED %s required_action=%s level=%s" % (st["scope_key"], breaker["required_action"], breaker["level"]))
    return 0


def _waive_review(gitdir: str, args, reason: str) -> int:
    """Lift what one reviewer holds against this work, in every scope. That approves nothing: a receipt has to."""
    sid = _need_text(args.review, "--review")
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        key = _scope_entry(gitdir, args.scope)["scope_key"]
        hits = []
        for entry in _load_scopes(gitdir):
            st = entry["state"]
            if st is None:
                continue
            rows = [row for row in st["review_log"] if row["session_id"] == sid and _is_veto(row)]
            findings = [e for e in st["findings_ledger"].values() if e["sid"] == sid and e["status"] == "open"]
            if rows or findings:
                hits.append((entry["path"], st, rows, findings))
        if not hits:
            _warn("ERROR: nothing to override: session %s has neither a veto nor an open finding" % sanitize_message_token(sid))
            return EX_ERROR
        info = {"rule": "review_veto", "required_action": None, "round": 0}
        seq = next((st["seq"] for _, st, _, _ in hits if st["scope_key"] == key), hits[0][1]["seq"]) + 1
        _log_event(gitdir, _event("override", key, "cli:override", reason, info, seq), must=True)
        for path, st, rows, findings in hits:
            for row in rows:
                row["waived"] = True
            for e in findings:
                e.update(status="waived", reason=reason[:500], closed_by="cli:override", held=None)
            _save_state(path, st, st["seq"])
    counts = (sum(len(rows) for _, _, rows, _ in hits), sum(len(findings) for _, _, _, findings in hits))
    names = (sanitize_message_token(key), sanitize_message_token(sid))
    print("OVERRIDDEN %s: review veto of %s waived (%d review(s), %d finding(s))" % (names + counts))
    return 0


def _waive_for_subject(gitdir: str, args, reason: str) -> int:
    """Do without a fresh review, without a critic, or against what one critic says: for the code that HEAD is now, and
    for no other. The next commit takes another decision."""
    cwd, record_id = args.cwd or os.getcwd(), None
    if args.fresh:
        kind, rule = "fresh", "fresh_review_required"
    else:
        named = _need_text(args.critic, "--critic")
        kind, rule = ("critic_missing", "critic_missing") if named == "missing" else ("critic_record", "critic_disagreement")
        record_id = None if named == "missing" else named
    if record_id is not None:
        is_name = re.match(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\Z", record_id)
        is_known = bool(is_name) and os.path.lexists(os.path.join(_critics_dir(gitdir), record_id + ".json"))
        if is_name and not is_known:  # one that was deleted holds as well, by what the state of its branch says of it
            states = [e["state"] for e in _load_scopes(gitdir) if e["state"]]
            is_known = any(note["id"] == record_id for st in states for note in st.get("adverse_critics") or [])
        if not is_known:
            _warn("ERROR: nothing to override: there is no critic record %s" % sanitize_message_token(record_id, 120))
            return EX_ERROR
    scope, _, value = args.scope.strip().partition(":")
    bound = binding(cwd, args.base, value if scope == "branch" else "")
    if not _is_real(bound["tree"]) and not _is_real(bound["patch_id"]):
        _warn("ERROR: nothing to override: HEAD has neither a tree nor a patch that a waiver could be bound to")
        return EX_ERROR
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        entry = _scope_entry(gitdir, args.scope)
        key = entry["scope_key"]
        if key == "repo":
            raise UsageError("--fresh and --critic are about the work of one branch: pass --scope branch:<name>")
        if entry["corrupt"] is not None:
            raise StateUnavailable("breaker state of %s is corrupt: %s" % (sanitize_message_token(key), entry["path"]))
        st = entry["state"] or _new_scope_state(key)
        loaded_seq = st["seq"]
        info = {"rule": rule, "required_action": None, "round": len(st["rounds"])}
        _log_event(gitdir, _event("override", key, "cli:override", reason, info, loaded_seq + 1), must=True)
        st["waivers"].append({
            "kind": kind, "record_id": record_id, "tree": bound["tree"], "patch_id": bound["patch_id"],
            "base_sha": bound["base_sha"], "reason": reason[:500], "ts": _now(), "by": "cli:override",
        })
        _save_state(entry["path"], st, loaded_seq)
    about = " of %s" % record_id if record_id else ""
    print("OVERRIDDEN %s: %s%s waived for tree=%s" % (sanitize_message_token(key), rule, about, bound["tree"]))
    return 0


def _inherited_to_waive(
    gitdir: str, path: str, st: dict, live: list[dict], slice_id: str, branches: set, scope_branch: str, cwd: str
) -> dict | None:
    """The contract that an override means and that only the commits of this branch bring along: the one that it names,
    else the first one."""
    ctx = resolve_git_context(cwd)
    here = ctx["branch"] if ctx and ctx["git_common_dir"] == os.path.realpath(gitdir) else ""
    own = st["scope_key"][len("branch:") :] if st["scope_key"].startswith("branch:") else ""
    name = here if here and here in branches else scope_branch or own
    if not name:
        return None
    contracts = _inherited(_run_on(gitdir, name, cwd), _load_scopes(gitdir), path)[1]
    present = {s["slice_id"] for s in live if _in_force(st, s, branches)}
    absent = _absent_contracts(st, contracts, present)
    return next((c for c in absent if not slice_id or c["slice_id"] == slice_id), None)


def cmd_override(args) -> int:
    """Waive one thing: the open breaker, else the corrupt file, else what an active T3/T4 slice waits for, else the
    contract of one that is gone, or that only the commits of this branch still name.

    With --review it is the veto of that reviewer instead, and with --fresh or --critic what `approval` asks for or has
    been told about HEAD. A T4 slice waits for two runs, and so takes two calls.
    The event comes first: what cannot be put on record is not waived.
    """
    reason = _need_text(args.reason, "--reason")
    gitdir = _need_gitdir(args)
    if sum([args.review is not None, bool(args.slice), args.fresh, args.critic is not None]) > 1:
        raise UsageError("--review, --slice, --fresh and --critic are different decisions; pass one of them")
    if args.fresh or args.critic is not None:
        return _waive_for_subject(gitdir, args, reason)
    if args.base:
        raise UsageError("--base goes with --fresh and --critic")
    if args.review is not None:
        return _waive_review(gitdir, args, reason)
    kind, _, value = args.scope.strip().partition(":")
    slice_id = args.slice or (value.strip() if kind == "slice" else "")
    scope_branch, cwd = norm_branch(value) if kind == "branch" else "", args.cwd or os.getcwd()

    def record(scope_key: str, info: dict, seq: int) -> None:
        _log_event(gitdir, _event("override", scope_key, "cli:override", reason, info, seq), must=True)

    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        entry = _scope_entry(gitdir, args.scope)
        info, st, key = _entry_info(entry), entry["state"], entry["scope_key"]
        if info is not None and info["corrupt"]:
            record(key, info, 0)
            aside = "%s.corrupt.%s" % (entry["path"], time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))
            if os.path.lexists(aside):
                aside += "-%d" % time.time_ns()
            try:
                os.replace(entry["path"], aside)
            except OSError as exc:
                raise StateUnavailable("cannot move the corrupt state aside: %s" % exc)
            print("OVERRIDDEN %s: corrupt state moved to %s" % (sanitize_message_token(key), aside))
            return 0
        if info is not None:
            record(key, info, st["seq"] + 1)
            loaded_seq = st["seq"]
            _close_breaker(st)  # the counters stay: the next blocked review trips again
            _save_state(entry["path"], st, loaded_seq)
            print("OVERRIDDEN %s: %s cleared" % (sanitize_message_token(key), info["rule"]))
            return 0
        if key != "repo":
            if kind == "slice":
                entry = _scope_of_slice(gitdir, slice_id, entry, cwd)
                st, key = entry["state"], entry["scope_key"]
                if entry["corrupt"] is not None:
                    raise StateUnavailable("breaker state of %s is corrupt: %s" % (sanitize_message_token(key), entry["path"]))
            st = st or _new_scope_state(key)
            loaded_seq, untouched = st["seq"], _clone(st)
            branches = _branches_of(st)
            live = load_slices(gitdir)[0]
            contract_branches = _override_branches(gitdir, untouched, scope_branch, cwd)
            if slice_id:  # this one and no other, even while another slice holds the scope and goes on holding it
                found = _live_slice(live, branches, slice_id) or _stored_slice(st, slice_id)
            else:
                # As `gate` sees this branch: what waits for a run on an older name of the scope is not meant.
                found = _pick_slice(st, live, gitdir, contract_branches if key.startswith("branch:") else branches)[0]
            holder = _holding_slice(st, live, contract_branches)
            held = bool(found and holder and holder["slice_id"] != found["slice_id"])
            active = _touch_slice(st, found, gitdir, branches, set_current=not held) if found else None
            if slice_id and active is not None and not routing_required(active):
                # Its contract asks for nothing more, but the change in this checkout may.
                ctx = resolve_git_context(cwd)
                if ctx is not None and ctx["branch"] and ctx["branch"] in branches | contract_branches:
                    active["stage"] = _live_routing(gitdir, _run_on(gitdir, ctx["branch"], cwd), st, active, {})[0]
            if routing_required(active):
                rule = active["stage"]
                action = STAGE_ACTION[rule]
                record(key, {"rule": rule, "required_action": action, "round": len(st["rounds"])}, st["seq"] + 1)
                field = "arch_routed" if rule == "architect_routing" else "routed"
                st["slices"][active["slice_id"]][field] = "waived"
                if rule == "tier_routing":
                    st["implemented"] = None  # or the change would have outgrown that run again at once
                _save_state(entry["path"], st, loaded_seq)
                names = (sanitize_message_token(key), sanitize_message_token(active["slice_id"]), action)
                print("OVERRIDDEN %s: slice %s may go without %s" % names)
                return 0
            target_sid = _contract_to_waive(gitdir, untouched, live, slice_id, cwd, contract_branches)
            inherited = None
            if not target_sid:
                inherited = _inherited_to_waive(
                    gitdir, entry["path"], untouched, live, slice_id, contract_branches, scope_branch, cwd
                )
                target_sid = inherited["slice_id"] if inherited else ""
            if target_sid and held:
                # In the order of `gate`: what is unrouted holds the branch before a contract that is gone does.
                names = (sanitize_message_token(holder["slice_id"]), sanitize_message_token(target_sid))
                _warn("ERROR: nothing to override yet: slice %s is unrouted and comes before the missing contract of %s" % names)
                return EX_ERROR
            if target_sid:
                st = untouched  # to retire one slice is no work on another
                info = {"rule": "missing_contract", "required_action": "restore_slice", "round": len(st["rounds"])}
                record(key, info, st["seq"] + 1)
                if inherited:
                    # Only for this branch: where it comes from, the contract holds as before.
                    theirs = inherited["entry"]
                    fresh = {"tier": theirs.get("tier"), "routed": theirs.get("routed"), "closed": False}
                    st["slices"].setdefault(target_sid, fresh)["inherited_from"] = inherited["scope_key"]
                st["slices"][target_sid]["contract_waived"] = True
                if st["current_slice"] == target_sid:
                    st["current_slice"] = None  # it stands for no further work on this branch
                _save_state(entry["path"], st, loaded_seq)
                names = (sanitize_message_token(key), sanitize_message_token(target_sid))
                print("OVERRIDDEN %s: missing contract for slice %s waived" % names)
                return 0
    _warn("ERROR: nothing to override in scope %s: no open breaker and no unrouted slice" % sanitize_message_token(key))
    return EX_ERROR


def cmd_main_broken(args) -> int:
    gitdir = _need_gitdir(args)
    path = _collab(gitdir, "main-broken.json")
    try:
        old = json.loads(_read_text(path) or "null")
    except ValueError:
        old = None
    old = old if isinstance(old, dict) else {}
    info = {"rule": "main_broken"}
    if args.main_broken_command == "arm":
        row = {
            "base": norm_branch(_need_text(args.base, "--base")),
            "sha": _need_text(args.sha, "--sha"),
            "symptom": _need_text(args.symptom, "--symptom"),
            "owner": _need_text(args.owner, "--owner"),
            "armed_at": _now(),
        }
        with _Lock(gitdir, CLI_LOCK_TIMEOUT):
            try:
                atomic_write_json(path, row)
            except OSError as exc:
                raise StateUnavailable("cannot write %s: %s" % (path, exc))
            _log_event(gitdir, _event("arm", "base:" + row["base"], "cli:main-broken", row["symptom"], info))
        print("ARMED main-broken base=%s sha=%s owner=%s" % (row["base"], row["sha"], row["owner"]))
        if old:
            print("REPLACED sha=%s owner=%s" % (sanitize_message_token(old.get("sha")), sanitize_message_token(old.get("owner"))))
        return 0
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        try:
            os.unlink(path)
        except FileNotFoundError:
            print("NOT_ARMED main-broken")
            return 0
        except OSError as exc:
            raise StateUnavailable("cannot remove %s: %s" % (path, exc))
        base = "base:" + norm_branch(old.get("base"))
        _log_event(gitdir, _event("clear", base, "cli:main-broken", args.reason, info))
    print("CLEARED main-broken")
    return 0


# --------------------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------------------


def _parser():
    import argparse

    class Parser(argparse.ArgumentParser):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, allow_abbrev=False, **kwargs)

        def error(self, message: str) -> None:
            self.print_usage(sys.stderr)
            self.exit(EX_USAGE, "ERROR: %s\n" % message)

    parser = Parser(
        prog="circuit-breaker.py",
        description="Circuit breaker and T2 to T4 routing guard of claude-run.sh.",
        epilog="Exit codes: 0 allowed, 64 usage or ambiguous scope, 75 HOLD (gate, approval, active-slice), "
        "76 refused or tripped, 1 internal error, rejected receipt, missing evidence or nothing to do.",
    )
    commands = parser.add_subparsers(dest="command_name", metavar="COMMAND", required=True)

    def add(name: str, handler, text: str, scope: bool = False):
        p = commands.add_parser(name, help=text, description=text)
        p.set_defaults(handler=handler)
        p.add_argument("--gitdir", default="", help="common git directory (default: that of --cwd)")
        p.add_argument("--cwd", default="", help="worktree to work on (default: current directory)")
        if scope:
            p.add_argument("--branch", default="", help="branch of the scope (default: the one checked out)")
            p.add_argument("--slice", default="", help="slice id")
        return p

    p = add("preflight", cmd_preflight, "Decide before a run whether the role may start.", scope=True)
    p.add_argument("--role", required=True, choices=ROLES)
    for flag, text in (
        ("--slice-file", "slice.json that the run claims"),
        ("--tier", "tier label for the receipt"),
        ("--base", "base to diff against"),
        ("--resume", "session that is resumed"),
        ("--session-id", "session that is started"),
        ("--model", "model label for the receipt"),
        ("--effort", "effort label for the receipt"),
    ):
        p.add_argument(flag, default="", help=text)
    p.add_argument("--ticket", required=True, help="written when the run may start; `record` needs it")
    p.add_argument("--receipt", required=True, help="receipt.json, written when the run is refused")
    p.add_argument("--lease-pid", type=int, default=0, metavar="PID", help="process that an implement run lives as long as")

    p = commands.add_parser("record", help="Feed the outcome of a run back.", description="Feed the outcome of a run back.")
    p.set_defaults(handler=cmd_record)
    p.add_argument("--ticket", required=True, help="what preflight wrote")
    p.add_argument("--subject", required=True, help="reviewed tree, with a fingerprint when it was dirty")
    p.add_argument("--receipt", required=True, help="receipt.json, which gets the field circuit_breaker")
    p.add_argument("--raw", default="", help="raw.json with the structured output")

    p = add("gate", cmd_gate, "Exit 75 while a breaker or the routing guard applies to the branch.", scope=True)
    p.add_argument("--base", default="", help="base to diff against")
    p.add_argument("--slice-file", default="", help="slice.json that the branch ships under")

    p = add("binding", cmd_binding, "Print what HEAD is as JSON: head_sha, tree, base_sha and patch_id.")
    p.add_argument("--base", default="", help="base to diff against (default: collab-base, else a trunk)")
    p.add_argument("--branch", default="", help="branch that is reviewed or shipped (default: the one checked out)")
    p = add("session-origin", cmd_session_origin, "Print the role that a session began with, or unknown.")
    p.add_argument("--session", required=True, help="session id")
    p.add_argument("--role", default="", choices=("",) + ROLES, help="role that the session is to go on in")
    p.add_argument(
        "--ledger", action="append", default=[],
        help="runs.jsonl to ask outside of a repository, or for any --role but rereview; repeatable",
    )
    p = add("approval", cmd_approval, "Decide whether a receipt approves a tree: 0 approved, 1 rejected, 75 HOLD.", scope=True)
    for flag, text in (
        ("--tree", "tree that is to be shipped"),
        ("--patch-id", "its patch id, as `binding` prints it"),
        ("--base", "base branch that it is to be merged into"),
        ("--receipt", "receipt.json of the review"),
    ):
        p.add_argument(flag, required=True, help=text)
    p.add_argument("--slice-file", default="", help="slice.json that the branch ships under, wherever it is")

    p = add("record-critic", cmd_record_critic, "Store what a second model says of HEAD, which has to be clean.", scope=True)
    p.add_argument("--model", required=True, help="model that has judged; none of the family that reviews already")
    p.add_argument("--verdict", required=True, help=", ".join(CRITIC_VERDICTS))
    p.add_argument("--open-blocking", required=True, metavar="N", help="number of its open blocking findings")
    p.add_argument("--report", required=True, metavar="FILE", help="what it has written; a copy is kept")
    p.add_argument("--base", default="", help="base branch of the change (default: collab-base, else a trunk)")

    text = "Print slice_id, tier and file of the slice that a branch ships under, and all its slices, or {}. Exit 1 when a "
    text += "slice file cannot be read, 75 when the contract of a T3/T4 slice is gone."
    p = add("active-slice", cmd_active_slice, text, scope=True)
    p.add_argument("--base", default="", help="base branch; a closed slice that is merged into it is left out (default: a trunk)")
    p = add("evidence", cmd_evidence, "Exit 1 unless every acceptance gate has passed on this tree or on what its merge gives.")
    p.add_argument("--base", required=True, help="base branch that HEAD is to be merged into")
    p.add_argument("--slice-file", nargs="+", action="append", required=True, help="slice.json with the gates; repeatable")
    p.add_argument(
        "--report-status", action="store_true",
        help="print GATES_STATUS as well: none_declared, passed_head, or passed_merged when one was proven on the merge",
    )
    p = add("slice-init", cmd_slice_init, "Write the contract of a slice.")
    p.add_argument("--id", required=True, help="slice id")
    p.add_argument("--tier", required=True, help=", ".join(TIERS))
    p.add_argument("--allowed", nargs="+", action="append", required=True, help="patterns that it may change; repeatable")
    p.add_argument("--forbidden", nargs="+", action="append", default=[], help="patterns that it must not change; repeatable")
    p.add_argument("--test-path", nargs="+", action="append", default=[], help="patterns that hold tests; repeatable")
    p.add_argument("--branch", default="", help="branch of the slice (default: the one checked out)")
    p.add_argument("--base-sha", default="", help="commit that the slice starts from")
    p.add_argument("--requires-architect", action="store_true", help="begin with an architect run, whatever the tier is")
    p.add_argument("--gate", action="append", default=[], metavar="ID=CMD", help="acceptance gate without a shell; repeatable")
    p.add_argument("--gate-json", action="append", default=[], metavar="JSON", help='acceptance gate as {"id", "argv"}; repeatable')
    p.add_argument("--force", action="store_true", help="replace a slice that exists")

    p = add("repo-ticket", cmd_repo_ticket, "Print the trip_seq of the open repository breaker, or 0.")
    p.add_argument("--json", action="store_true")
    p = add("doctor-passed", cmd_doctor_passed, "Clear the repository breaker if it has not tripped again since.")
    p.add_argument("--trip-seq", type=int, required=True, help="what repo-ticket printed before the doctor ran")
    p = add("status", cmd_status, "List breakers, corrupt files and what resolves them.")
    p.add_argument("--open", action="store_true", help="only what is open or corrupt")
    p.add_argument("--json", action="store_true")
    p = add("test", cmd_test, "Run a gate command, record pass or red, and exit with its code.", scope=True)
    p.add_argument("--gate", default="", help="acceptance gate of the slice to run, which leaves evidence")
    p.add_argument("--merged", action="store_true", help="run it on what a merge into --base gives")
    p.add_argument("--base", default="", help="base branch that HEAD is to be merged into")
    p.add_argument("--slice-file", default="", help="slice.json with the gate, wherever it is")
    p.add_argument("--timeout", type=float, default=0.0, help="seconds before killing the gate (0 = unlimited)")
    options = "[--gitdir GITDIR] [--cwd CWD] [--branch BRANCH] [--slice SLICE] [--slice-file SLICE_JSON]"
    gate_options = "--gate ID [--merged --base BASE] [--timeout SECONDS]"
    p.usage = "circuit-breaker.py test %s -- CMD...\n       circuit-breaker.py test %s %s" % (options, options, gate_options)
    p = add("arm", cmd_arm, "Open a breaker by hand.")
    p.add_argument("--scope", required=True, help="branch:<name>, slice:<id>, session:<id> or file:<name>.json")
    p.add_argument("--action", required=True, choices=("implement", "architect"))
    p.add_argument("--level", default="block", choices=("block", "directive"))
    p.add_argument("--reason", required=True)
    p = add("override", cmd_override, "Waive a breaker, a corrupt file or the routing of a slice; a decision of the user.")
    p.add_argument("--scope", required=True, help="repo, branch:<name>, slice:<id>, session:<id> or file:<name>.json")
    p.add_argument("--reason", required=True)
    p.add_argument("--slice", default="", help="slice to waive, when no breaker is open")
    # None, and not "": an empty variable must not turn this into a waiver of the breaker.
    p.add_argument("--review", default=None, metavar="SESSION", help="waive the veto and the open findings of this reviewer")
    p.add_argument("--fresh", action="store_true", help="ship what HEAD is now without another fresh review")
    p.add_argument(
        "--critic", default=None, metavar="RECORD|missing",
        help="ship what HEAD is now against this critic record, or without any critic",
    )
    p.add_argument("--base", default="", help="base branch of HEAD, with --fresh and --critic (default: a trunk)")

    p = commands.add_parser("main-broken", help="Mark a base branch as broken, or as mended.")
    nested = p.add_subparsers(dest="main_broken_command", metavar="arm|clear", required=True)
    for name in ("arm", "clear"):
        q = nested.add_parser(name)
        q.set_defaults(handler=cmd_main_broken)
        q.add_argument("--gitdir", default="")
        q.add_argument("--cwd", default="")
        if name == "arm":
            for flag in ("--base", "--sha", "--symptom", "--owner"):
                q.add_argument(flag, required=True)
        else:
            q.add_argument("--reason", default="")

    # Only named here, for --help: main() passes them on before anything is parsed.
    for name, text in PUSH_GATE_COMMANDS.items():
        p = commands.add_parser(name, help=text, description=text, add_help=False)
        p.add_argument("arguments", nargs=argparse.REMAINDER)
    return parser


def _push_gate(argv: list[str]) -> int:
    """Let push-gate.py answer. It gets this module as a namespace, so that it needs no way of its own to load it."""
    import importlib.util
    import types

    path = os.path.join(SCRIPT_DIR, "push-gate.py")
    if not os.path.isfile(path):
        _warn("ERROR: %s is not available: %s does not exist" % (argv[0], path))
        return EX_ERROR
    try:
        spec = importlib.util.spec_from_file_location("push_gate", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception as exc:  # whatever it is, a gate that cannot be loaded lets nothing through
        _warn("ERROR: %s is not available: %s cannot be loaded: %s" % (argv[0], path, exc))
        return EX_ERROR
    code = module.main(types.SimpleNamespace(**globals()), argv)
    return code if _is_int(code) else EX_ERROR


def main(argv: list[str]) -> int:
    command: list[str] = []
    is_push_gate = argv[:1] != [] and argv[0] in PUSH_GATE_COMMANDS
    if argv[:1] == ["test"] and "--" in argv:
        split = argv.index("--")
        argv, command = argv[:split], argv[split + 1 :]
    args = None if is_push_gate else _parser().parse_args(argv)
    try:
        if args is None:
            return _push_gate(argv)
        args.command = command
        return args.handler(args)
    except UsageError as exc:
        _warn("ERROR: %s" % exc)
        return EX_USAGE
    except (StateUnavailable, OSError) as exc:
        _warn("ERROR: circuit breaker unavailable: %s" % exc)
        return EX_ERROR


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
