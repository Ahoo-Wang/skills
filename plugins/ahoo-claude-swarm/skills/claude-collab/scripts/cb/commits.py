"""Which commit, tree and patch a change is, and the `heads` that a scope has been seen on."""

from __future__ import annotations

import os
import re
import time

from cb.core import UsageError, _is_full_sha, _is_int, _is_real, _read_text
from cb.gitctx import _author_dir, _git, _git_line, _is_base_branch, _is_reftable, _is_request_ref, _resolve_ref, norm_branch
from cb.gitctx import resolve_git_context

MAX_HEADS = 50
MAX_PATCHES = 500  # commits of one change that are looked at for a patch that was rebased


def _symbolic_target(git_common_dir: str, ref: str) -> str:
    """The full name of the ref that a symbolic one, like origin/HEAD, leads to; "" when it is none."""
    if _is_reftable(git_common_dir):
        return _git_line(git_common_dir, "symbolic-ref", "--quiet", ref)
    text = _read_text(os.path.join(git_common_dir, ref)).strip()
    return text[len("ref:") :].strip() if text.startswith("ref:") else ""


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


def _add_head(
    st: dict, sha, tree: str = "", patch_id: str = "", cwd: str = "", own_branches: set[str] | frozenset[str] = frozenset(),
) -> None:
    """Remember a commit that this work was seen on. `cwd` is where git knows it.

    A commit that a base branch of origin has already is only where this work begins, and is noted nowhere. But any other
    ref there, like that of a pull request, may have it because of this work. `own_branches` is what else this branch is
    called.
    """
    if not _is_full_sha(sha):
        return
    known = next((head for head in st["heads"] if _head_sha(head) == sha), None)
    if cwd and known is None:
        default, own = {_origin_default_branch(cwd)} - {""}, _branches_of(st) | own_branches
        if any(_is_base_branch(name, default) for name in _origin_branches_with(cwd, sha) - own):
            return
    entry = _described(st["heads"], sha, cwd, tree, patch_id)
    first_seen = time.time_ns() if known is None else _first_seen(known)
    if first_seen is not None:
        entry["first_seen_ns"] = first_seen
    st["heads"] = ([head for head in st["heads"] if _head_sha(head) != sha] + [entry])[-MAX_HEADS:]


def _origin_default_branch(gitdir: str) -> str:
    """The short name of the branch that origin/HEAD leads to; "" without one, or when it is no branch to start from."""
    remote = "refs/remotes/origin/"
    full = _symbolic_target(gitdir, remote + "HEAD")
    name = full[len(remote) :] if full.startswith(remote) else ""
    return "" if _is_request_ref(name) else name


def _origin_branches_with(where: str, sha: str) -> set[str]:
    """The names of all branches of origin that have a commit already, as far as they were fetched."""
    listing = _git_line(where, "for-each-ref", "--contains", sha, "--format=%(refname)", "refs/remotes/origin")
    names = {line.strip()[len("refs/remotes/origin/") :] for line in listing.splitlines()}
    return names - {"HEAD", ""}


def _commit_patch_ids(where: str, *revisions: str) -> dict[str, str]:
    """{verbatim patch id: the newest commit that has it} of the commits that `git log` lists for these arguments."""
    clean_env = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    log = ("-c", "diff.suppressBlankEmpty=false", "-c", "log.showRoot=true", "log", "--no-show-signature", "--no-merges")
    log += ("-n", str(MAX_PATCHES), "--format=commit %H", "-p", *DIFF_FLAGS)
    diff = _git(where, *log, *revisions, "--", extra_env=clean_env)
    out = _git(where, "patch-id", "--verbatim", data=diff, extra_env=clean_env) if diff else None
    found: dict[str, str] = {}
    for line in (out or b"").decode("ascii", "replace").splitlines():
        patch_id, _, sha = line.strip().partition(" ")
        if _is_full_sha(patch_id) and _is_full_sha(sha):
            found.setdefault(patch_id, sha)
    return found


def _history_dir(ctx: dict) -> str:
    """Where the branches are that a change can start from: an isolated review tree has hardly any of its own."""
    return _author_dir(ctx["git_dir"]) or ctx["worktree_root"]


def _trunks(branch: str) -> list[str]:
    """What a branch starts from by default. A local trunk is no base of itself."""
    trunks = ["refs/remotes/origin/HEAD", "refs/remotes/origin/main", "refs/remotes/origin/master"]
    return trunks + (["refs/heads/main", "refs/heads/master"] if branch not in ("main", "master") else [])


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
        "head_sha": head, "tree": _git_line(root, "rev-parse", "--verify", "--quiet", "HEAD^{tree}"),
        "base_sha": base or None, "patch_id": _patch_id(base_place, base, head) if base else "unbound",
    }


def _is_whole_change(cwd: str, base_ref: str, reviewed_from) -> bool:
    """Whether the reviewed range reaches back to where the change leaves `base_ref`, or further."""
    now = _git_line(cwd, "merge-base", _remote_name(base_ref), "HEAD") if not base_ref.startswith("-") else ""
    if not now or not isinstance(reviewed_from, str) or not re.match(r"\A[0-9a-f]{40,64}\Z", reviewed_from):
        return False
    return _git(cwd, "merge-base", "--is-ancestor", reviewed_from, now) is not None


def _branches_of(st: dict) -> set[str]:
    return {a[len("branch:") :] for a in st["aliases"] if a.startswith("branch:")}
