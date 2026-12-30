from __future__ import annotations
# The snapshot that a reviewer gets: the bytes of the commits, without a repository, a link or anything that runs.

import fcntl
import json
import os
import re
import secrets
import shutil
import tempfile
import time
import unicodedata
from typing import NamedTuple

from ahoo_swarm import base, gitio
from ahoo_swarm.backends import ViewChange, ViewIndex
from ahoo_swarm.base import SwarmError, parse_json, private_dir

MARKER = ".ahoo-swarm-view"
MAX_CHANGED = 2000
MAX_FILE, MAX_PATCH, MAX_LINE = 5 * 1024 * 1024, 2 * 1024 * 1024, 2000
MAX_NAME, MAX_PATH = 255, 900  # bytes; a Mac takes no more than 1024 for a whole path
SPARE = 256 * 1024 * 1024
STALE_SECONDS = 3600
LISTED = 200  # unchanged files that index.json names as not checkable
LFS = b"version https://git-lfs.github.com/spec/"
LINK, MODULE = "120000", "160000"
# What Git takes out of a name before it compares it with .git, because HFS+ does.
IGNORABLE = frozenset(map(chr, (*range(0x200C, 0x2010), *range(0x202A, 0x202F), *range(0x206A, 0x2070), 0xFEFF)))
FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


class Side(NamedTuple):
    """One file as it is before or after the change."""

    data: bytes | None  # None when it is not in the snapshot
    reason: str | None  # why nobody can check it
    target: str | None = None  # where a link leads


ABSENT = Side(None, None)


def _refuse_unsafe(path: str) -> None:
    """Stop at a path that git itself would not check out: it was made to land somewhere else."""
    parts = path.split("/")
    for part in parts:
        plain = "".join(char for char in part if char not in IGNORABLE).rstrip(". ").casefold()
        if part in ("", ".", "..") or plain in (".git", "git~1") or "\0" in part:
            raise SwarmError("unsafe_tree", "the tree holds a path that could leave the snapshot: %s" % path)


def _key(path: str) -> str:
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", path).casefold())


def _prefixes(path: str) -> list:
    parts = path.split("/")
    return ["/".join(parts[:count]) for count in range(1, len(parts) + 1)]


def colliding(paths) -> set:
    """The paths that some computer takes for one another, also by a directory above them. The same on every computer."""
    seen: dict = {}
    for path in paths:
        for prefix in _prefixes(path):
            seen.setdefault(_key(prefix), set()).add(prefix)
    return {path for path in paths if any(len(seen[_key(prefix)]) > 1 for prefix in _prefixes(path))}


def _path_reason(path: str, collisions: set, root: str) -> str | None:
    if path in collisions:
        return "collision"
    try:
        raw = path.encode("utf-8")
    except UnicodeEncodeError:
        return "unrepresentable_path"
    if any(len(part) > MAX_NAME for part in raw.split(b"/")) or len(raw) + len(os.fsencode(root)) > MAX_PATH:
        return "unrepresentable_path"
    return None


def _content(mode: str, oid: str, size: int | None, blobs: gitio.Blobs) -> Side:
    if mode == MODULE:
        return Side(None, "submodule")
    if mode == LINK:
        return Side(None, "symlink", gitio.text(blobs.read(oid)))
    if size is not None and size > MAX_FILE:
        return Side(None, "too_large")
    data = blobs.read(oid)
    if len(data) > MAX_FILE:
        return Side(None, "too_large")
    if b"\0" in data[:8000]:
        return Side(None, "binary")
    return Side(data, "lfs" if data.startswith(LFS) else None)


def _write(root: str, relative: str, data: bytes) -> None:
    path = os.path.join(root, relative)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with os.fdopen(os.open(path, FLAGS, 0o600), "wb") as handle:
        handle.write(data)


def _count(data: bytes | None) -> int | None:
    return None if data is None else data.count(b"\n") + (not data.endswith(b"\n") and data != b"")


def _put(root: str, folder: str, path: str, side: Side, collisions: set) -> Side:
    """Write one side, unless its path or its content stand against it."""
    reason = _path_reason(path, collisions, os.path.join(root, folder))
    if reason:
        return Side(None, reason, side.target)
    if side.data is not None:
        try:
            _write(root, os.path.join(folder, path), side.data)
        except (FileExistsError, NotADirectoryError, IsADirectoryError):
            return Side(None, "collision")
    return side


def _index_line(section: bytes) -> tuple:
    """(old, new) of the `index` line in the head of a section, or (None, None) when only the mode changed."""
    for line in section.split(b"\n@@", 1)[0].split(b"\n")[1:]:
        if line.startswith(b"index "):
            old, _, new = line[len(b"index "):].split(b" ")[0].decode("ascii", "replace").partition("..")
            return old, new
    return None, None


def _fits(change: gitio.RawChange, sections: list) -> bool:
    """Whether these parts of a patch are about this change, by the objects that they name."""
    if not sections:
        return False
    old, new = _index_line(sections[0])[0], _index_line(sections[-1])[1]
    if old is None or new is None:  # nothing but the mode
        return change.old_oid == change.new_oid
    return (old, new) == (change.old_oid or "0" * len(old), change.new_oid or "0" * len(new))


def split_patch(patch: bytes, raw: tuple) -> list:
    """The part of a patch for each changed file. A line of a file has a sign before it, so none looks like a header."""
    cuts = [match.start() for match in re.finditer(rb"^diff --git ", patch, re.MULTILINE)]
    sections = [patch[start:end] for start, end in zip(cuts, cuts[1:] + [len(patch)])]
    found, position = [], 0
    for change in raw:
        count = 2 if change.status == "T" else 1  # a file that becomes a link is deleted and made
        own, position = sections[position:position + count], position + count
        if not _fits(change, own):
            raise SwarmError("internal", "the diff does not fit the list of changes at %s" % change.path)
        found.append(b"".join(own))
    if position != len(sections):
        raise SwarmError("internal", "the diff has more parts than there are changes")
    return found


def _reason_of(new: Side, old: Side, patch: bytes) -> str | None:
    if new.reason or old.reason:
        return new.reason or old.reason
    if len(patch) > MAX_PATCH:
        return "too_large"
    return "overlong_line" if any(len(line) > MAX_LINE for line in patch.split(b"\n")) else None


def _check_limits(entries: list, changed: int, parent: str, limits: dict) -> None:
    size = sum(entry.size or 0 for entry in entries)
    if len(entries) > limits["view_max_files"] or size > limits["view_max_total_mb"] * 1024 * 1024 or changed > MAX_CHANGED:
        raise SwarmError("snapshot_too_large", "%d files, %d MB and %d changes are more than a snapshot may have"
                         % (len(entries), size // (1024 * 1024), changed))
    if shutil.disk_usage(parent).free < 2 * size + SPARE:
        raise SwarmError("snapshot_too_large", "there is not enough free space below %s" % parent)


class Exporter:
    """Writes one snapshot into a new directory."""

    def __init__(self, repo: gitio.Repo, subject: gitio.Subject, root: str):
        self.repo, self.subject, self.root = repo, subject, root
        self.entries = gitio.list_tree(repo.root, subject.head)
        self.changed = {change.path for change in subject.raw}
        self.unchanged: list = []  # what cannot be checked, but did not change

    def _head(self, blobs) -> dict:
        """Write files/ and give the side of each changed file."""
        collisions, sides = colliding([entry.path for entry in self.entries]), {}
        for entry in self.entries:
            side = _put(self.root, "files", entry.path, _content(entry.mode, entry.oid, entry.size, blobs), collisions)
            if entry.path in self.changed:
                sides[entry.path] = side
            elif side.reason:
                self.unchanged.append((entry.path, side))
        return sides

    def _base(self, blobs) -> dict:
        former = [change for change in self.subject.raw if change.old_oid]
        collisions = colliding([change.path for change in former])
        return {
            c.path: _put(self.root, "base", c.path, _content(c.old_mode, c.old_oid, None, blobs), collisions) for c in former
        }

    def _changes(self, heads: dict, bases: dict) -> list:
        """(ViewChange, target of a link) of every change, whose patch is written when somebody can read it."""
        flags = (*gitio.DIFF_FLAGS, "-U10", "--text")  # --text: no attribute in the change hides its own diff
        patches = split_patch(gitio.git(self.repo.root, "diff", *flags, self.subject.base, self.subject.head), self.subject.raw)
        found = []
        for number, (change, patch) in enumerate(zip(self.subject.raw, patches), 1):
            new, old = heads.get(change.path, ABSENT), bases.get(change.path, ABSENT)
            reason, name = _reason_of(new, old, patch), "diffs/%04d.patch" % number
            has_patch = reason in (None, "lfs", "overlong_line")
            if has_patch:
                _write(self.root, name, patch)
            found.append((ViewChange(
                change.path, change.status, name if has_patch else None, _count(patch) if has_patch else 0,
                _count(new.data), _count(old.data), reason,
            ), new.target or old.target))
        return found

    def _index(self, token: str, changes: list) -> bytes:
        """index.json with a line for every file, so that it can be read in parts."""
        def lines(rows):
            return "[" + ",".join("\n  " + json.dumps(row, ensure_ascii=True) for row in rows) + "]"

        rows, blocked = [], []
        for change, target in changes:
            rows.append({key: getattr(change, key) for key in ("path", "status", "patch", "patch_lines", "head_lines", "base_lines")})
            if change.reason:
                blocked.append(dict({"path": change.path, "reason": change.reason, "material": True}, **({"target": target} if target else {})))
        for path, side in self.unchanged[:LISTED]:
            blocked.append(dict({"path": path, "reason": side.reason, "material": False}, **({"target": side.target} if side.target else {})))
        head = {"view_token": token, "base": self.subject.base, "head": self.subject.head,
                "not_checkable_not_listed": max(0, len(self.unchanged) - LISTED)}
        text = json.dumps(head)[:-1] + ',\n "changed": %s,\n "not_checkable": %s}\n' % (lines(rows), lines(blocked))
        return text.encode("ascii")

    def export(self, run_id: str, limits: dict, inputs: dict, prior: list) -> ViewIndex:
        """`inputs` are {name: bytes} for inputs/, `prior` the findings that a delta run has to settle."""
        _check_limits(self.entries, len(self.subject.raw), os.path.dirname(self.root), limits)
        for path in [entry.path for entry in self.entries] + sorted(self.changed):
            _refuse_unsafe(path)
        _write(self.root, MARKER, base.canonical({"run": run_id}))
        with gitio.Blobs(self.repo.root) as blobs:
            changes = self._changes(self._head(blobs), self._base(blobs))
        token = secrets.token_hex(16)
        _write(self.root, "index.json", self._index(token, changes))
        for name, data in inputs.items():
            _write(self.root, "inputs/" + name, data)
        if prior:
            _write(self.root, "prior.json", json.dumps(prior, indent=1, ensure_ascii=True).encode("ascii"))
        return ViewIndex(self.root, token, tuple(change for change, _ in changes), tuple(inputs), tuple(f["uid"] for f in prior))


def load_index(root: str) -> ViewIndex:
    """What index.json of an exported view says; SwarmError when it is not there any more, or not as it was written."""
    try:
        with open(os.path.join(root, "index.json"), "rb") as handle:
            index = parse_json(handle.read())
        reasons = {gap["path"]: gap["reason"] for gap in index["not_checkable"] if gap["material"]}
        changed = tuple(ViewChange(reason=reasons.get(row["path"]), **row) for row in index["changed"])
        return ViewIndex(root, index["view_token"], changed)
    except (OSError, ValueError, KeyError, TypeError):
        raise SwarmError("usage", "the snapshot in %s is gone or was changed; export it again" % root)


def scannable(root: str):
    """(path, bytes) of all that a reader finds besides the patches, whose lines stand in files/ and base/ already."""
    for folder, _, names in os.walk(root):
        for name in names:
            path = os.path.join(folder, name)
            top, _, rest = os.path.relpath(path, root).partition("/")
            if top != "diffs" and (top, rest) not in ((MARKER, ""), ("index.json", "")):
                with open(path, "rb") as handle:
                    yield rest if top in ("files", "base") else os.path.join(top, rest).rstrip("/"), handle.read()


def views_dir() -> str:
    top = private_dir(os.path.join(os.path.realpath(tempfile.gettempdir()), "ahoo-swarm-%d" % os.getuid()))
    return private_dir(os.path.join(top, "views"))


class Lease:
    """A directory for one view, and the lock that says that somebody needs it."""

    def __init__(self, run_id: str):
        self.path = os.path.join(views_dir(), run_id)
        self.descriptor = os.open(self.path + ".lock", os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        fcntl.flock(self.descriptor, fcntl.LOCK_EX)
        os.mkdir(self.path, 0o700)

    def release(self) -> None:
        shutil.rmtree(self.path, ignore_errors=True)
        os.unlink(self.path + ".lock")
        os.close(self.descriptor)


def sweep() -> None:
    """Remove the views that a crash has left: older than an hour, and with a lock that nobody holds."""
    folder = views_dir()
    for name in [name[:-len(".lock")] for name in os.listdir(folder) if name.endswith(".lock")]:
        path = os.path.join(folder, name)
        try:
            descriptor = os.open(path + ".lock", os.O_RDWR | os.O_NOFOLLOW)
        except OSError:
            continue
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if time.time() - os.stat(path + ".lock").st_mtime > STALE_SECONDS:
                shutil.rmtree(path, ignore_errors=True)
                os.unlink(path + ".lock")
        except OSError:
            pass
        finally:
            os.close(descriptor)


def discard(root: str, run_id: str) -> bool:
    """Delete an exported view, when it is the one of this run and nothing else."""
    try:
        with open(os.path.join(root, MARKER), "rb") as handle:
            is_own = parse_json(handle.read()) == {"run": run_id}
    except (OSError, ValueError):
        return False
    if is_own and not os.path.islink(root):
        shutil.rmtree(root, ignore_errors=True)
    return is_own
