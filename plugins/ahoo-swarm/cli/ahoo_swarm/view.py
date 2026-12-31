from __future__ import annotations
# The snapshot that a reviewer gets: the bytes of the commits, without a repository, a link or anything that runs.

import contextlib
import fcntl
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
import unicodedata
from typing import NamedTuple

from ahoo_swarm import base, gitio, leak, risk
from ahoo_swarm.backends import ViewChange, ViewIndex
from ahoo_swarm.base import SwarmError, parse_json, private_dir, say

MARKER = ".ahoo-swarm-view"
MAX_CHANGED = 2000
MAX_FILE, MAX_PATCH, MAX_LINE = 5 * 1024 * 1024, 2 * 1024 * 1024, 2000
MAX_NAME, MAX_PATH = 255, 900  # bytes; a Mac takes no more than 1024 for a whole path
MAX_TARGET = 4096  # bytes; no system follows a longer link
MAX_NAMED = 200_000  # bytes of paths in one call of git
SPARE = 256 * 1024 * 1024
STALE_SECONDS = 3600
LISTED = 200  # unchanged files that index.json names as not checkable
SHOWN_HITS = 50
LFS = b"version https://git-lfs.github.com/spec/"
REGULAR, EXECUTABLE, LINK, MODULE = "100644", "100755", "120000", "160000"
# What Git takes out of a name before it compares it with .git, because HFS+ does.
IGNORABLE = frozenset(map(chr, (*range(0x200C, 0x2010), *range(0x202A, 0x202F), *range(0x206A, 0x2070), 0xFEFF)))
FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


class Side(NamedTuple):
    """One file as it is before or after the change."""

    data: bytes | None  # None when it is not in the snapshot
    reason: str | None  # why nobody can check it
    target: str | int | None = None  # where a link leads, or how many bytes that takes when it is too long to be shown
    is_picture: bool = False  # an image or a font that nobody has to read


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


def _content(entry: gitio.TreeEntry, blobs: gitio.Blobs, check_picture: bool = True) -> Side:
    mode, oid, size = entry.mode, entry.oid, entry.size
    if mode == MODULE:
        return Side(None, "submodule")
    if mode == LINK:
        # The first part of a longer one could end within a secret, and no rule finds a half.
        return Side(None, "symlink", size if size is None or size > MAX_TARGET else gitio.text(blobs.read(oid)))
    if size is None or size > MAX_FILE:
        is_pic = check_picture and size is not None and mode == REGULAR and risk.is_picture_path(entry.path) and risk.is_picture(entry.path, blobs.read(oid, 16))
        return Side(None, "too_large", None, is_pic)
    data = blobs.read(oid)
    if mode == REGULAR and risk.is_picture(entry.path, data[:16]):
        return Side(None, "binary", None, True)
    if b"\0" in data[:8000]:
        return Side(None, "binary")
    return Side(data, "lfs" if data.startswith(LFS) else None)


def _weight(entries) -> int:
    """How many bytes files may take in a snapshot. One that is too large stays out, and so does what is no file."""
    return sum(e.size for e in entries if e.mode not in (LINK, MODULE) and e.size is not None and e.size <= MAX_FILE)


def _count(data: bytes | None) -> int | None:
    return None if data is None else data.count(b"\n") + (not data.endswith(b"\n") and data != b"")


def _in_parts(paths: list):
    """The paths in their order, in lists that each fit into a command line."""
    part, size = [], 0
    for path in paths:
        part.append(path)
        size += len(path.encode("utf-8")) + 1
        if size > MAX_NAMED:
            yield part
            part, size = [], 0
    if part:
        yield part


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


def split_patch(patch: bytes, raw) -> list:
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


def _has_mode_to_see(change: gitio.RawChange) -> bool:
    """Whether the patch alone shows a mode that matters: nothing in files/ and base/ is executable, whatever it was."""
    if change.status == "M":
        return change.old_mode != change.new_mode
    return EXECUTABLE == {"A": change.new_mode, "D": change.old_mode}.get(change.status)


def _reason_of(new: Side, old: Side, patch: bytes) -> str | None:
    if new.reason or old.reason:
        return new.reason or old.reason
    if len(patch) > MAX_PATCH:
        return "too_large"
    return "overlong_line" if _adds_long_line(patch) else None


def _adds_long_line(patch: bytes) -> bool:
    """Whether the change adds a line of more characters than a reader gets to see. One that only stands around it, or that the change
    takes away, was there before, and a header is no line of the file."""
    is_in_hunk = False
    for line in patch.split(b"\n"):
        if line.startswith((b"@@", b"diff --git ")):  # a line of the file has a sign before it
            is_in_hunk = line.startswith(b"@@")
        elif is_in_hunk and line.startswith(b"+") and len(line) > MAX_LINE:  # no more characters than bytes
            if len(line[1:].rstrip(b"\r").decode("utf-8", "replace")) > MAX_LINE:
                return True
    return False


def _is_material(change: gitio.RawChange, reason: str | None, new: Side, old: Side) -> bool:
    """Whether an approval says nothing about a change for this reason. It does all the same about a file that is gone, a long line of
    prose, and an image or a font that is one on each side that there is."""
    if reason and (change.status == "D" or (reason == "overlong_line" and risk.is_prose(change.path))):
        return False
    return reason not in ("binary", "too_large") or not all(side.is_picture for side in (new, old) if side is not ABSENT)


def _index_text(head: dict, changed: list, gaps: list) -> bytes:
    """index.json with a line for every file, so that it can be read in parts."""
    def lines(rows):
        return "[" + ",".join("\n  " + json.dumps(row, ensure_ascii=True) for row in rows) + "]"

    return (json.dumps(head)[:-1] + ',\n "changed": %s,\n "not_checkable": %s}\n' % (lines(changed), lines(gaps))).encode("ascii")


class Exporter:
    """Writes one snapshot into a new directory."""

    def __init__(self, repo: gitio.Repo, subject: gitio.Subject, root: str):
        self.repo, self.subject, self.root = repo, subject, root
        self.entries = gitio.list_tree(repo.root, subject.head)
        self.changed = {change.path for change in subject.raw}
        self.former = [entry for entry in gitio.list_tree(repo.root, subject.base) if entry.path in self.changed]
        self.unchanged: list = []  # what cannot be checked, but did not change
        self.left = 0  # bytes that may still be written

    def _check_limits(self, limits: dict, more: int) -> None:
        """Before anything is written: the `more` bytes that go along have to fit. Which files are text, and how long the patches
        are, shows later, and counts when it is written. Here all of it needs its place on the disk, at most as much as may be
        written: files/, base/, and in a patch each side with a sign before each line."""
        parent, self.left = os.path.dirname(self.root), limits["view_max_total_mb"] * 1024 * 1024
        if len(self.entries) > limits["view_max_files"] or more > self.left or len(self.changed) > MAX_CHANGED:
            raise SwarmError("snapshot_too_large", "%d files, %d changes and %d MB that go along are more than a snapshot may have"
                             % (len(self.entries), len(self.changed), more // (1024 * 1024)))
        size = _weight(self.entries) + _weight(self.former) + more
        patches = 2 * _weight([*self.former, *(entry for entry in self.entries if entry.path in self.changed)])
        if shutil.disk_usage(parent).free < min(2 * size + patches, 2 * self.left) + SPARE:
            raise SwarmError("snapshot_too_large", "there is not enough free space below %s" % parent)

    def _write(self, relative: str, data: bytes) -> None:
        if len(data) > self.left:
            raise SwarmError("snapshot_too_large", "with its patches the snapshot is larger than review.view_max_total_mb allows")
        path = os.path.join(self.root, relative)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with os.fdopen(os.open(path, FLAGS, 0o600), "wb") as handle:
            handle.write(data)
        self.left -= len(data)

    def _put(self, folder: str, entry: gitio.TreeEntry, blobs, collisions: set) -> Side:
        """Write one side of a file, unless its path or its content stand against it."""
        side = _content(entry, blobs, check_picture=entry.path in self.changed)
        reason = _path_reason(entry.path, collisions, os.path.join(self.root, folder))
        if reason:
            return Side(None, reason, side.target)
        if side.data is not None:
            try:
                self._write(os.path.join(folder, entry.path), side.data)
            except (FileExistsError, NotADirectoryError, IsADirectoryError):
                return Side(None, "collision")
        return side

    def _head(self, blobs) -> dict:
        """Write files/ and give the side of each changed file."""
        collisions, sides = colliding([entry.path for entry in self.entries]), {}
        for entry in self.entries:
            side = self._put("files", entry, blobs, collisions)
            if entry.path in self.changed:
                sides[entry.path] = side
            elif side.reason:
                self.unchanged.append((entry.path, side))
        return sides

    def _base(self, blobs) -> dict:
        collisions = colliding([entry.path for entry in self.former])
        return {entry.path: self._put("base", entry, blobs, collisions) for entry in self.former}

    def _patches(self, wanted: list) -> dict:
        """{path: patch} of these files alone: of the others git would write out every byte as text, for nobody."""
        # --text: no attribute in the change hides its own diff. And a Mac must not spell the names in its own way.
        call = ("-c", "core.precomposeunicode=false", "diff", *gitio.DIFF_FLAGS, "-U10", "--text")
        # The name of a file that a directory replaced, or that replaced one, stands for all that is in there as well. That has
        # always the other status: what is below a deleted file was added, and the other way round.
        folders = {prefix for change in self.subject.raw for prefix in _prefixes(change.path)[:-1]}
        changes, groups, found = {change.path: change for change in self.subject.raw}, {}, {}
        for path in wanted:
            groups.setdefault(("--diff-filter=" + changes[path].status,) if path in folders else (), []).append(path)
        for only, paths in groups.items():
            for part in _in_parts(paths):
                patch = gitio.git(self.repo.root, *call, *only, self.subject.base, self.subject.head, "--", *part, extra=gitio.LITERAL)
                found.update(zip(part, split_patch(patch, [changes[path] for path in part])))
        return found

    def _changes(self, heads: dict, bases: dict) -> list:
        """(ViewChange, target of a link) of every change, whose patch is written when somebody can read it."""
        sides = {path: (heads.get(path, ABSENT), bases.get(path, ABSENT)) for path in self.changed}
        patches = self._patches([c.path for c in self.subject.raw if {side.reason for side in sides[c.path]} <= {None, "lfs"}])
        found = []
        for number, change in enumerate(self.subject.raw, 1):
            (new, old), patch = sides[change.path], patches.get(change.path, b"")
            reason, name = _reason_of(new, old, patch), "diffs/%04d.patch" % number
            has_patch = reason in (None, "lfs", "overlong_line")
            if has_patch:
                self._write(name, patch)
            found.append((ViewChange(
                change.path, change.status, name if has_patch else None, _count(patch) if has_patch else 0,
                _count(new.data), _count(old.data), reason, _has_mode_to_see(change), _is_material(change, reason, new, old),
            ), new.target or old.target))
        return found

    def _index(self, token: str, changes: list, inputs: list) -> bytes:
        def gap(path, reason, material, target):
            shown = {"target_bytes" if isinstance(target, int) else "target": target} if target else {}
            return dict({"path": path, "reason": reason, "material": material}, **shown)

        keys = ("path", "status", "mode_changed", "patch", "patch_lines", "head_lines", "base_lines")
        rows = [{key: getattr(change, key) for key in keys} for change, _ in changes]
        blocked = [gap(change.path, change.reason, change.material, target) for change, target in changes if change.reason]
        blocked += [gap(path, side.reason, False, side.target) for path, side in self.unchanged[:LISTED]]
        head = {"view_token": token, "base": self.subject.base, "head": self.subject.head, "inputs": inputs,
                "not_checkable_not_listed": max(0, len(self.unchanged) - LISTED)}
        return _index_text(head, rows, blocked)

    def export(self, run_id: str, limits: dict, inputs: dict, prior: list) -> ViewIndex:
        """`inputs` are {name: bytes} for inputs/, `prior` the findings that a delta run has to settle."""
        given = {"inputs/" + name: data for name, data in inputs.items()}
        if prior:
            given["prior.json"] = json.dumps(prior, indent=1, ensure_ascii=True).encode("ascii")
        self._check_limits(limits, sum(map(len, given.values())))
        for path in [entry.path for entry in self.entries] + sorted(self.changed):
            _refuse_unsafe(path)
        self._write(MARKER, base.canonical({"run": run_id}))
        with gitio.Blobs(self.repo.root) as blobs:
            changes = self._changes(self._head(blobs), self._base(blobs))
        token = secrets.token_hex(16)
        self._write("index.json", self._index(token, changes, sorted("inputs/" + name for name in inputs)))
        for name, data in given.items():
            self._write(name, data)
        return ViewIndex(self.root, token, tuple(change for change, _ in changes), tuple(inputs), tuple(f["uid"] for f in prior))


def export_tree(repo: gitio.Repo, head: str, root: str, run_id: str, limits: dict, inputs: dict) -> tuple:
    """Write a read-only .git-free snapshot of a single commit tree (no diff), returning (ViewIndex, entry_paths)."""
    empty = gitio.Subject({"head_sha": head, "merge_base": head}, ())
    exporter = Exporter(repo, empty, root)
    index = exporter.export(run_id, limits, inputs, [])
    return index, [entry.path for entry in exporter.entries]


def load_index(root: str) -> ViewIndex:
    """What index.json of an exported view says; SwarmError when it is not there any more, or not as it was written."""
    try:
        with open(os.path.join(root, "index.json"), "rb") as handle:
            index = parse_json(handle.read())
        # What is not material keeps its reason too: else a picture that nobody can read would count as a file that was not read.
        gaps = {gap["path"]: (gap["reason"], gap["material"]) for gap in index["not_checkable"]}
        found = [(row, *gaps.get(row["path"], (None, True))) for row in index["changed"]]
        return ViewIndex(root, index["view_token"], tuple(ViewChange(reason=reason, material=material, **row) for row, reason, material in found))
    except (OSError, ValueError, KeyError, TypeError):
        raise SwarmError("usage", "the snapshot in %s is gone or was changed; export it again" % root)


def scannable(root: str):
    """(path, bytes) of all that a reader finds besides the patches, whose lines stand in files/ and base/ already. Where a link
    leads stands in index.json alone."""
    with open(os.path.join(root, "index.json"), "rb") as handle:
        for gap in parse_json(handle.read())["not_checkable"]:
            if "target" in gap:
                yield gap["path"], gap["target"].encode("utf-8", "surrogateescape")
    for folder, _, names in os.walk(root):
        for name in names:
            path = os.path.join(folder, name)
            top, _, rest = os.path.relpath(path, root).partition("/")
            if top != "diffs" and (top, rest) not in ((MARKER, ""), ("index.json", "")):
                with open(path, "rb") as handle:
                    yield rest if top in ("files", "base") else os.path.join(top, rest).rstrip("/"), handle.read()


def _withhold(root: str, paths: list) -> None:
    """Take unchanged files out of a snapshot again. All that index.json still says of one is that it was there: not where a link leads."""
    for path in paths:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(os.path.join(root, "files", path))
    name = os.path.join(root, "index.json")
    with open(name, "rb") as handle:
        index = parse_json(handle.read())
    gaps = [gap for gap in index.pop("not_checkable") if gap["path"] not in set(paths)]
    text = _index_text(index, index.pop("changed"), gaps + [{"path": path, "reason": "withheld", "material": False} for path in paths])
    with open(name, "wb") as handle:
        handle.write(text)


def _report_leaks(left: list, extra_paths: list, values: set) -> None:
    for hit in left[:SHOWN_HITS]:
        say("ahoo-swarm: secret: " + hit.shown(values))
    for path in extra_paths[:max(0, SHOWN_HITS - len(left))]:
        shown = "<redacted>" if any(v in path for v in values) else path
        say("ahoo-swarm: secret: recognized_secret %s:0 (matches a secret detected elsewhere in the snapshot)" % shown)
    total = len(left) + len(extra_paths)
    raise SwarmError("pre_disclosure_secret", "%d secrets are in the snapshot, so nothing was sent. Take them out, or put the "
                     "fingerprint of a false alarm into %s" % (total, os.path.join(base.config_dir(), "leak-allowlist.txt")))


SPECIFIC_RULES = frozenset((
    "aws_access_key_id", "aws_secret_key", "github_token", "gitlab_token", "gitea_token",
    "anthropic_key", "openai_key", "stripe_key", "slack_token", "jwt", "pem_private_key", "gcp_service_account",
))
CHAR_CLASSES = (re.compile(r"[a-z]"), re.compile(r"[A-Z]"), re.compile(r"[0-9]"), re.compile(r"[^A-Za-z0-9]"))


def _is_specific_secret(hit, least: int = 12) -> bool:
    """Whether a recognized secret value, of `least` characters, is specific enough to cross-check across unrelated files and paths."""
    if hit.rule == "sensitive_filename":
        return False
    return hit.rule in SPECIFIC_RULES or (len(hit.value) >= least and sum(bool(p.search(hit.value)) for p in CHAR_CLASSES) >= 2)


def _marks_of(root: str, hit) -> set:
    """By what a shorter value is known again: itself when it is no mere word, and its line of a .properties, which no rule finds elsewhere."""
    marks = {hit.value} if _is_specific_secret(hit, 8) else set()
    if hit.rule == "gradle_credential" and hit.line:
        with contextlib.suppress(OSError), open(os.path.join(root, "files", hit.path), "rb") as handle:
            marks.update(re.findall(r"\A\s*([^=:]*[=:]\s*\S+)", gitio.text(handle.read().split(b"\n")[hit.line - 1])))
    return marks


def _copied(root: str, hits: list, loose: set, changed: set) -> tuple:
    """(hits in `loose` files whose value is not specific and leaves all the same, the inputs and changed files that have a mark of one in
    their text or name). Elsewhere nobody looks for these, and a mere word such as postgres is no mark."""
    marks = [(hit, mark, mark.encode("utf-8", "surrogateescape")) for hit in hits
             if hit.path in loose and not _is_specific_secret(hit) for mark in _marks_of(root, hit)]
    found = {(hit, path) for path in changed for hit, mark, _ in marks if mark in path}
    for path, data in scannable(root) if marks else ():
        found.update((hit, path) for hit, mark, raw in marks if path not in loose and (mark in path or raw in data))
    return {hit for hit, _ in found}, {path for _, path in found}


def _extra_secret_paths(root: str, names: list, values: set) -> tuple:
    """(all exported/repo paths carrying a specific secret, scannable paths whose bytes carry a specific secret)."""
    raw_values = [v.encode("utf-8", "surrogateescape") for v in values if v]
    if not raw_values:
        return set(), set()
    leaked_names = {p for p in names if any(v in p for v in values)}
    extra = set()
    for p, data in scannable(root):
        if any(v in p for v in values):
            leaked_names.add(p)
        if any(rv in data for rv in raw_values):
            extra.add(p)
    return leaked_names, extra


def _telling_paths(hits: list, values: set, leaked_names: set) -> set:
    return {hit.path for hit in hits if (not hit.line and hit.rule != "sensitive_filename") or any(v in hit.path for v in values)} | leaked_names


def screen(root: str, names: list, changed: set) -> None:
    """Refuse a snapshot with which a secret would leave, by its files, by the names of the tree, and by all that goes along. A file that
    did not change is only left out: a review does not have to wait until a repository is clean. Any specific recognized secret value that
    still appears in a filename (including attachments), changed file, or input stops the run and prints the originating fingerprint. So does
    a shorter one that was copied into an input or a changed file."""
    hits = leak.scan(scannable(root), names)
    values = {hit.value for hit in hits if hit.rule != "sensitive_filename"}
    specific = {hit.value for hit in hits if _is_specific_secret(hit)}
    loose = set(names) - changed - {name for name in names if os.path.lexists(os.path.join(root, name))}  # what can be left out
    leaked_names, extra = _extra_secret_paths(root, names, specific)
    copied, places = _copied(root, hits, loose, changed)
    telling = _telling_paths(hits, values, leaked_names)
    held = sorted((({hit.path for hit in hits} | extra) & loose) - telling)
    if held:
        _withhold(root, held)
        say("ahoo-swarm: note: %d file(s) that did not change look like a secret and stay out of the snapshot: %s%s" % (
            len(held), ", ".join(held[:5]), ", ..." if len(held) > 5 else ""))
    held_set = set(held)
    left = [hit for hit in hits if hit.path not in held_set or hit in copied]
    extra_paths = sorted(((extra - held_set) | leaked_names | places) - {hit.path for hit in left})
    if extra_paths:
        seen = set(left)
        left += [hit for hit in hits if hit not in seen and hit.value in specific]
    if left or extra_paths:
        _report_leaks(left, extra_paths, values)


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
        """However this goes, the lock is let go, and an error on the way here stays the one that is told."""
        try:
            shutil.rmtree(self.path, ignore_errors=True)
            with contextlib.suppress(OSError):
                os.unlink(self.path + ".lock")
        finally:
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
            if time.time() - os.fstat(descriptor).st_mtime > STALE_SECONDS:  # of the file that is locked, whatever has its name now
                shutil.rmtree(path, ignore_errors=True)
                os.unlink(path + ".lock")
        except OSError:
            pass
        finally:
            os.close(descriptor)


def discard(root: str, run_id: str) -> bool:
    """Delete an exported view, when it is a directory of ours, the one of this run, and nothing else."""
    try:
        info = os.lstat(root)
        with open(os.path.join(root, MARKER), "rb") as handle:
            is_own = parse_json(handle.read()) == {"run": run_id} and stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
    except (OSError, ValueError):
        return False
    if is_own:
        shutil.rmtree(root, ignore_errors=True)
    return is_own
