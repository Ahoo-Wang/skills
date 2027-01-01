from __future__ import annotations
# What git says about a change. Whatever the environment, the settings or the attributes are, the same commits give the
# same answer.

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from typing import NamedTuple
from urllib.parse import urlsplit

from cofleet import proc
from cofleet.base import SwarmError, sha256
from cofleet.risk import Change, is_picture

MIN_GIT = (2, 39)  # for `patch-id --verbatim`
MAX_COMMITS, MAX_PATHS = 500, 100  # of one change that are looked at one by one
SUBMODULE = "160000"  # the mode of one: its id is that of a commit elsewhere, and no object here
LITERAL = {"GIT_LITERAL_PATHSPECS": "1"}  # a path is a name, whatever signs it has
CONFIG_KEYS = ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM")
AUTH_KEYS = ("GIT_SSH", "GIT_SSH_COMMAND", "GIT_ASKPASS")
# Every option that a user, a repository or a version of git may have set otherwise.
DIFF_FLAGS = (
    "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "--full-index", "--src-prefix=a/", "--dst-prefix=b/",
    "-U3", "--inter-hunk-context=0", "--diff-algorithm=myers", "--indent-heuristic", "--submodule=short", "-O/dev/null",
    "--ignore-submodules=none", "--no-relative",
)
STEADY = ("-c", "core.fsmonitor=false", "-c", "diff.suppressBlankEmpty=false", "-c", "core.quotePath=true")
_safe: dict = {}


class Repo(NamedTuple):
    root: str
    git_dir: str
    common_dir: str


class RawChange(NamedTuple):
    path: str
    status: str
    old_mode: str
    new_mode: str
    old_oid: str | None
    new_oid: str | None


class TreeEntry(NamedTuple):
    mode: str
    kind: str
    oid: str
    size: int | None
    path: str


class Worktree(NamedTuple):
    path: str
    head: str
    branch: str | None
    bare: bool
    detached: bool
    missing: bool


@dataclass(frozen=True)
class Subject:
    """What a receipt is about, as receipt.schema.json has it. `raw` stays here: it holds the modes too."""

    data: dict
    raw: tuple

    @property
    def base(self) -> str:
        return self.data["merge_base"]

    @property
    def head(self) -> str:
        return self.data["head_sha"]


def binary() -> str:
    found = proc.find_binary("git")
    if not found:
        raise SwarmError("backend_missing", "there is no git in an absolute entry of PATH")
    return found


def environment(user_config: bool = False) -> dict:
    """Without anything that points git elsewhere. The user's settings count only where a command needs them."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", LC_ALL="C",
    )
    if user_config:
        env.update((key, os.environ[key]) for key in (*CONFIG_KEYS, *AUTH_KEYS) if key in os.environ)
    else:
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return env


def _trusted() -> tuple:
    """The directories of other owners that the user lets git work in, as options. Nothing else of their settings is taken
    over, and what a repository says about itself does not count."""
    env = environment(user_config=True)
    known = tuple(env.get(key) for key in (*CONFIG_KEYS, "HOME", "XDG_CONFIG_HOME"))
    if known not in _safe:
        parts = proc.capture([binary(), "config", "-z", "--show-scope", "--get-all", "safe.directory"], "/", env)[1].split(b"\0")
        named = [text(value) for scope, value in zip(parts[::2], parts[1::2]) if scope in (b"system", b"global")]
        _safe[known] = tuple(option for value in named for option in ("-c", "safe.directory=" + value))
    return _safe[known]


def _command(root: str, *args: str) -> list:
    return [binary(), "-C", root, *STEADY, *_trusted(), *args]


def attempt(root: str, *args: str, data: bytes | None = None, user_config: bool = False, extra: dict | None = None) -> tuple:
    """(exit code, stdout, stderr) of git in a directory."""
    return proc.capture(_command(root, *args), root, dict(environment(user_config), **(extra or {})), data)


def git(root: str, *args: str, **options) -> bytes:
    code, out, err = attempt(root, *args, **options)
    if code != 0:
        # A partial clone lacks objects, and none is fetched here.
        missing = re.search(rb"bad object|unable to read|missing (?:blob|object)|promisor|could not (?:fetch|read)", err)
        raise SwarmError("object_missing" if missing else "internal", "git %s failed with %s" % (args[0], code))
    return out


def line(root: str, *args: str, **options) -> str:
    """One line of git, or "" when it fails."""
    code, out, _ = attempt(root, *args, **options)
    return out.decode("utf-8", "surrogateescape").strip("\n") if code == 0 else ""


def text(path: bytes) -> str:
    return path.decode("utf-8", "surrogateescape")


def version() -> tuple:
    found = re.search(rb"(\d+)\.(\d+)", proc.capture([binary(), "version"], "/", environment())[1])
    return tuple(int(part) for part in found.groups()) if found else (0, 0)


def open_repo(cwd: str) -> Repo:
    """The repository of a directory, unless something in it can make git show another history than there is."""
    if version() < MIN_GIT:
        raise SwarmError("usage", "git %d.%d or newer is needed" % MIN_GIT)
    code, out, err = attempt(cwd, "rev-parse", "--show-toplevel", "--absolute-git-dir", "--git-common-dir", "--is-shallow-repository")
    if b"dubious ownership" in err:
        raise SwarmError("usage", "git does not work in %s, because it belongs to another user. Who trusts it can say so with "
                         "git config --global --add safe.directory and the root of the repository" % cwd)
    parts = text(out).strip("\n").split("\n")
    if code != 0 or len(parts) != 4:
        raise SwarmError("usage", "%s is in no worktree of a git repository" % cwd)
    repo = Repo(os.path.realpath(parts[0]), os.path.realpath(parts[1]), os.path.realpath(os.path.join(cwd, parts[2])))
    if parts[3] == "true":
        raise SwarmError("repo_shallow", "this clone is shallow; run git fetch --unshallow first")
    grafts = os.path.join(repo.common_dir, "info", "grafts")
    if line(repo.root, "for-each-ref", "--count=1", "refs/replace/") or (os.path.isfile(grafts) and os.path.getsize(grafts)):
        raise SwarmError("repo_replaced", "replace refs or grafts change what git shows here; remove them first")
    return repo


def resolve_target(repo: Repo, name: str | None) -> tuple:
    """(full name, commit) of the branch that a change goes to, as it was fetched last."""
    remote = "refs/remotes/origin/"
    if name:
        names = [name] if name.startswith("refs/") else [remote + name, "refs/heads/" + name, "refs/remotes/" + name]
    else:
        names = [line(repo.root, "symbolic-ref", "--quiet", remote + "HEAD"), remote + "main", remote + "master"]
    for ref in filter(None, names):
        tip = line(repo.root, "rev-parse", "--verify", "--quiet", "--end-of-options", ref + "^{commit}")
        if tip:
            return ref, tip
    raise SwarmError("usage", "there is no branch %s" % name if name else "nothing says where this goes; use --base")


def _raw(root: str, base: str, head: str) -> bytes:
    return git(root, "diff-tree", "-r", "-z", "--raw", "--full-index", "--no-renames", base, head)


def _parse_raw(raw: bytes) -> tuple:
    fields = raw.split(b"\0")[:-1]
    found = []
    for head, path in zip(fields[::2], fields[1::2]):
        old_mode, new_mode, old, new, status = head[1:].decode("ascii").split(" ")
        found.append(RawChange(text(path), status[0], old_mode, new_mode, *(o if o.strip("0") else None for o in (old, new))))
    return tuple(found)


def _patch_ids(root: str, diff: bytes) -> list:
    """[(patch id, commit)] of a diff. git patch-id reads a line no further than to its first NUL, so then there is none."""
    if not diff or b"\0" in diff:
        return []
    out = git(root, "patch-id", "--verbatim", data=diff).decode("ascii", "replace")
    return [tuple(row.split()) for row in out.splitlines() if len(row.split()) == 2]


def patch_id(root: str, base: str, head: str) -> str:
    """The id of a change that is the same after a rebase, or "unbound" when none can stand for it."""
    code, diff, _ = attempt(root, "diff", *DIFF_FLAGS, base, head)
    ids = _patch_ids(root, diff) if code == 0 else []
    return ids[0][0] if len(ids) == 1 else "unbound"


def _commits(root: str, base: str, head: str, *without: str) -> list:
    """The commits of a change that none of `without` has. The key of one survives an amend and a rebase, because its author and date do."""
    log, span = ("log", "--no-show-signature", "-n", str(MAX_COMMITS)), (base + ".." + head, *("^" + tip for tip in without), "--")
    listed = git(root, *log, "--date=raw", "--format=%H%x00%an%x00%ae%x00%ad", *span)
    patches = git(root, "-c", "log.showRoot=true", *log, "--no-merges", "--format=commit %H", "-p", *DIFF_FLAGS, *span)
    ids = {commit: patch for patch, commit in _patch_ids(root, patches)}
    found = []
    for row in listed.splitlines():
        sha, _, identity = row.partition(b"\0")
        found.append({"sha": sha.decode("ascii"), "patch_id": ids.get(sha.decode("ascii")), "key": sha256(identity)[:16]})
    return found


def ref_oid(root: str, ref: str) -> str:
    """What a ref with just this full name points to, or "" when there is none."""
    return line(root, "show-ref", "--verify", "--hash", "--", ref)


def load_subject(repo: Repo, base: str | None, *, head_ref: str | None = None, branch_name: str | None = None, pinned: tuple | None = None) -> Subject:
    """The whole change of HEAD against the branch it goes to. `head_ref` stands for another commit than HEAD, whose branch is `branch_name` or none,
    and `pinned` for a target that was resolved before."""
    target_ref, target_tip = pinned or resolve_target(repo, base)
    head = line(repo.root, "rev-parse", "--verify", "--quiet", (head_ref or "HEAD") + "^{commit}")
    if not head:
        raise SwarmError("empty_change", "there is no commit yet")
    bases = line(repo.root, "merge-base", "--all", target_tip, head).split()
    if len(bases) != 1:
        raise SwarmError("ambiguous_merge_base", "%s and HEAD have %d merge bases; rebase or merge first" % (target_ref, len(bases)))
    raw = _raw(repo.root, bases[0], head)
    if not raw:
        raise SwarmError("empty_change", "HEAD changes nothing against %s" % target_ref)
    changes = _parse_raw(raw)
    return Subject({
        "head_sha": head, "head_tree": line(repo.root, "rev-parse", "--verify", head + "^{tree}"),  # HEAD may have moved
        "branch": branch_name if head_ref or branch_name else line(repo.root, "symbolic-ref", "--short", "--quiet", "HEAD") or None,
        "target_ref": target_ref, "target_tip": target_tip, "merge_base": bases[0],
        "diff_digest": sha256(raw), "patch_id": patch_id(repo.root, bases[0], head),
        "commits": _commits(repo.root, bases[0], head),
        "changed": [
            {"path": c.path, "status": c.status, "old_oid": c.old_oid, "new_oid": c.new_oid, "old_mode": c.old_mode, "new_mode": c.new_mode}
            for c in changes
        ],
    }, changes)


def _is_taken(root: str, then: dict, tip: str) -> bool:
    """Whether the target has some work in its history: as it was, or after a rebase or a squash with the same patches."""
    if attempt(root, "merge-base", "--is-ancestor", then["head_sha"], tip)[0] == 0:
        return True
    paths = [change["path"] for change in then["changed"]][:MAX_PATHS]
    span = ("rev-list", "--reverse", "--no-merges", then["merge_base"] + ".." + tip, "--", *paths)
    later = attempt(root, *span, extra=LITERAL)[1].split()[:MAX_COMMITS]  # nothing when the commits are not here any more
    patches = git(root, "diff-tree", "--stdin", "-r", "-p", *DIFF_FLAGS, data=b"\n".join([*later, b""])) if later else b""
    own, there = {commit["patch_id"] for commit in then["commits"]}, {patch for patch, _ in _patch_ids(root, patches)}
    return then["patch_id"] in there or (bool(own) and own <= there)


def delivered(root: str, now: dict, receipts: list) -> frozenset:
    """The ids of the receipts whose work the target has already, wherever this change began. What comes after it on the same
    branch is another change. Nothing can have landed since for a state that began at the tip."""
    about = [(r["id"], r["subject"]) for r in receipts if r["subject"] and r["subject"]["merge_base"] != now["target_tip"]]
    works = {(then["head_sha"], then["merge_base"]): then for _, then in about}
    taken = {key for key, then in works.items() if _is_taken(root, then, now["target_tip"])}
    return frozenset(name for name, then in about if (then["head_sha"], then["merge_base"]) in taken)


def _has_nul(blobs: Blobs, change: RawChange) -> bool:
    """Whether a side of a change is binary by what is in it, as view.py takes it: an attribute can have git count the lines of a picture."""
    chunks = [blobs.read(oid, 8000) for mode, oid in ((change.old_mode, change.old_oid), (change.new_mode, change.new_oid)) if oid and mode != SUBMODULE]
    return any(b"\0" in data or is_picture(change.path, data) for data in chunks)


def _counted(root: str, raw: tuple, base: str, head: str) -> list:
    """These changes between two states as risk.py looks at them, with the lines of each. What is binary has none."""
    counts = {}
    for row in git(root, "diff-tree", "-r", "-z", "--numstat", "--no-renames", base, head).split(b"\0")[:-1]:
        added, deleted, path = row.split(b"\t", 2)
        counts[text(path)] = (added, deleted)
    found = []
    with Blobs(root) as blobs:
        for change in raw:
            added, deleted = counts.get(change.path, (b"0", b"0"))
            is_binary = added == b"-" or _has_nul(blobs, change)
            lines = (0, 0) if is_binary else (int(added), int(deleted))
            found.append(Change(change.path, change.status, change.old_mode, change.new_mode, *lines, is_binary))
    return found


def risk_changes(repo: Repo, subject: Subject) -> list:
    """The change as risk.py looks at it."""
    return _counted(repo.root, subject.raw, subject.base, subject.head)


def changes_between(root: str, base: str, head: str) -> list | None:
    """What differs between two commits or trees, as risk.py looks at it, or None when git cannot tell, as without their objects."""
    try:
        return _counted(root, _parse_raw(_raw(root, base, head)), base, head)
    except SwarmError:
        return None


def differing(root: str, one: str, other: str, extra: dict | None = None) -> frozenset | None:
    """The paths in which two commits or trees differ, both names of what is renamed, or None when git cannot tell. No file is read for it."""
    flags = ("-r", "-z", "--name-only", "--no-renames", "--ignore-submodules=none")
    code, out, _ = attempt(root, "diff-tree", *flags, one, other, extra=extra)
    return frozenset(map(text, out.split(b"\0")[:-1])) if code == 0 else None


def advanced(root: str, old: str, new: str) -> frozenset | None:
    """The paths that a branch has changed on its way between two commits, or None when it did not go on from the old one or git cannot tell."""
    went_on = attempt(root, "merge-base", "--is-ancestor", old, new)[0] == 0
    return differing(root, old, new) if went_on else None


def merge_diffs(repo: Repo, tip: str, head: str, states, made, verified: set | None = None) -> dict:
    """{state: the paths in which the merge of these two commits differs from it}, for these commits or trees. `made` are (tip of then, HEAD of then,
    tree that was tested) of earlier merges: each is made again, and if that comes to the same tree, it is a state too, and `verified` gets the three.
    What git cannot tell is left out, so a conflict leaves nothing. It is done in an empty repository that borrows the objects, as the clone of a
    gate does: neither the settings nor the attributes of this one have a say, and nothing is left behind."""
    def merged(target: str, commit: str) -> str | None:
        code, out, _ = attempt(repo.root, "merge-tree", "--write-tree", target, commit, extra=apart)
        return text(out).partition("\n")[0] if code == 0 else None

    with tempfile.TemporaryDirectory(prefix="cofleet-merge-") as folder:
        apart = {"GIT_DIR": folder}
        attempt(repo.root, "init", "--quiet", "--bare", "--template=", "--object-format=" + ("sha1" if len(head) == 40 else "sha256"), folder)
        with open(os.path.join(folder, "objects", "info", "alternates"), "w", encoding="utf-8") as handle:
            handle.write(os.path.join(repo.common_dir, "objects") + "\n")
        now = merged(tip, head)
        again = {(target, commit, tree) for target, commit, tree in made if now and merged(target, commit) == tree}
        found = {state: differing(repo.root, state, now, apart) for state in {*states, *(tree for _, _, tree in again)}} if now else {}
    if verified is not None:
        verified.update(again)
    return {state: paths for state, paths in found.items() if paths is not None}


def merged_in(root: str, base: str, head: str) -> frozenset:
    """The commits of a change that came in by a merge, as those of a lane do on the branch that puts the lanes together."""
    span = base + ".." + head
    every, own = (line(root, "rev-list", *how, "--end-of-options", span).split() for how in ((), ("--first-parent",)))
    return frozenset(every) - frozenset(own)


def _host_and_path(url: str) -> tuple | None:
    """(host, path) of a URL of a remote, or None when it is a place on this computer."""
    if "://" in url:
        try:
            parts = urlsplit(url)
            scheme, host, port = parts.scheme.lower(), parts.hostname, parts.port
        except ValueError:
            return None
        if scheme not in ("ssh", "git+ssh", "https", "http", "git") or not host:
            return None
        usual = {"https": 443, "http": 80, "git": 9418}.get(scheme, port)
        return host + ("" if port in (None, usual) else ":%d" % port), parts.path
    scp = re.match(r"(?:[^@/]+@)?(\[[^\]]+\]|[^:/]+):(.+)\Z", url, re.DOTALL)
    return (scp.group(1).strip("[]"), scp.group(2)) if scp else None


def repo_id(repo: Repo, aliases: dict) -> tuple:
    """(id, warning): the same for every way to reach one repository. A URL is never shown, it may hold a password."""
    url = line(repo.root, "remote", "get-url", "origin", user_config=True)
    if not url:
        roots = sorted(line(repo.root, "rev-list", "--max-parents=0", "HEAD").split())
        if not roots:
            raise SwarmError("empty_change", "this repository has no remote origin and no commit yet")
        return "originless/" + sha256("\n".join(roots).encode())[:16], "there is no remote origin; receipts go by the first commit"
    found = _host_and_path(url)
    if not found:
        place = url[len("file://"):] if url.startswith("file://") else url
        return "local/" + sha256(os.fsencode(os.path.realpath(os.path.join(repo.root, place))))[:16], ""
    host, path = found[0].lower(), found[1].strip("/")
    host = "github.com" if host == "ssh.github.com" else host
    host = {key.lower(): value.lower() for key, value in aliases.items()}.get(host, host)
    return (host + "/" + (path[:-4] if path.endswith(".git") else path)).lower(), ""


def dirt(root: str) -> str:
    """Why a worktree is not what its HEAD says, or "" when it is. Here the user's own ignore list counts."""
    status = git(root, "status", "--porcelain=v2", "-z", "--untracked-files=all", "--ignore-submodules=none", user_config=True)
    if status:
        return "%d paths are changed or untracked" % len(status.split(b"\0")[:-1])
    for row in git(root, "ls-files", "-v", "-z").split(b"\0")[:-1]:
        if row[:1].islower() or row[:1] == b"S":
            return "the index hides changes of %s (assume-unchanged or skip-worktree)" % text(row[2:])
    return ""


def dirty_paths(root: str) -> list:
    """The paths that `dirt` counts as changed or untracked. A rename gives both of its names, as two paths of their own."""
    status = git(root, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--ignore-submodules=none", user_config=True)
    return sorted({text(row[3:]) for row in status.split(b"\0")[:-1]})


def list_tree(root: str, commit: str) -> list:
    found = []
    for row in git(root, "ls-tree", "-rlz", "--full-tree", commit).split(b"\0")[:-1]:
        about, _, path = row.partition(b"\t")
        mode, kind, oid, size = about.decode("ascii").split()
        found.append(TreeEntry(mode, kind, oid, None if size == "-" else int(size), text(path)))
    return found


class Blobs:
    """Objects one after the other: one id goes in, one object comes out, so that neither pipe can fill up."""

    def __init__(self, root: str):
        self.child = proc.spawn(
            _command(root, "cat-file", "--batch"), root, environment(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.child.stdin.close()
        self.child.stdout.close()
        self.child.wait()

    def read(self, oid: str, limit: int | None = None) -> bytes:
        self.child.stdin.write(oid.encode("ascii") + b"\n")
        self.child.stdin.flush()
        head = self.child.stdout.readline().split()
        if len(head) != 3:
            raise SwarmError("object_missing", "object %s is not here; this may be a partial clone" % oid)
        total = int(head[2])
        take = total if limit is None else min(total, limit)
        data = self.child.stdout.read(take)
        left = total - take + 1
        while left > 0:
            chunk = self.child.stdout.read(min(left, 65536))
            if not chunk:
                break
            left -= len(chunk)
        return data


def default_target_ref(root: str) -> str | None:
    """The remote HEAD symbolic ref of origin, or None when unset."""
    return line(root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD") or None


def list_worktrees(root: str) -> list:
    """All worktrees of a repository from `git worktree list --porcelain`."""
    raw = git(root, "worktree", "list", "--porcelain")
    found, cur = [], {}
    for row in text(raw).splitlines() + [""]:
        if not row:
            if "path" in cur:
                path = cur["path"]
                real = os.path.realpath(path) if os.path.exists(path) else path
                found.append(Worktree(real, cur.get("head", ""), cur.get("branch"), cur.get("bare", False),
                                      cur.get("detached", False), cur.get("missing", False) or not os.path.isdir(path)))
                cur = {}
            continue
        key, _, val = row.partition(" ")
        if key == "worktree":
            cur["path"] = val
        elif key == "HEAD":
            cur["head"] = val
        elif key == "branch":
            cur["branch"] = val[len("refs/heads/"):] if val.startswith("refs/heads/") else val
        elif key in ("bare", "detached", "prunable"):
            cur["missing" if key == "prunable" else key] = True
    return found


def base_file(root: str, commit: str, path: str) -> tuple | None:
    """(object id, bytes) of a file in a commit, or None. Anything but a file there is refused."""
    row = git(root, "ls-tree", "-z", "--full-tree", commit, "--", path)
    if not row:
        return None
    mode, _, oid = row.split(b"\t")[0].decode("ascii").split()
    if mode not in ("100644", "100755"):
        raise SwarmError("repo_config_invalid", "%s is no plain file" % path)
    with Blobs(root) as blobs:
        return oid, blobs.read(oid)
