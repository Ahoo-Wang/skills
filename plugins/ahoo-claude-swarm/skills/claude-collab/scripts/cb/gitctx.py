"""Git: the context of a checkout, mostly without a git process (hooks run this on every tool call), and its refs."""

from __future__ import annotations

import os
import re

from cb.core import _is_full_sha, _read_text


def norm_branch(name) -> str:
    """Short branch name: without refs/heads/, refs/remotes/origin/ or origin/."""
    b = name.strip() if isinstance(name, str) else ""
    for prefix in ("refs/heads/", "refs/remotes/origin/", "origin/"):
        if b.startswith(prefix):
            return b[len(prefix) :]
    return b


# They point git elsewhere, make it read other commits than those that it stores, or change what `git diff` prints
# whatever its flags are.
_GIT_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_DIFF_OPTS", "GIT_EXTERNAL_DIFF", "GIT_REPLACE_REF_BASE",
    "GIT_GRAFT_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_SHALLOW_FILE",
)


def _git_env(extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env.update(extra or {})
    return env


def _git(cwd: str, *args: str, data: bytes | None = None, timeout: int = 60, extra_env: dict | None = None) -> bytes | None:
    """Output of a git command that reads `data`, or None when it failed."""
    import subprocess
    env = _git_env(extra_env)
    source = {"stdin": subprocess.DEVNULL} if data is None else {"input": data}
    try:
        proc = subprocess.run(
            ["git", "-C", cwd or ".", "-c", "core.quotePath=false", *args], stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=env, timeout=timeout, **source,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _git_line(cwd: str, *args: str) -> str:
    out = _git(cwd, *args)
    return out.decode("utf-8", "surrogateescape").strip() if out else ""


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
    return {"worktree_root": worktree_root, "git_dir": git_dir, "git_common_dir": _common_dir(git_dir), "branch": branch}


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
