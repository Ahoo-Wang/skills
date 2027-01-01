from __future__ import annotations
# Runs a gate that the target branch declares or its files speak for, on exactly the tree of HEAD or on the merge with the
# target, and writes down what came of it. The change decides neither what is run nor what the output says.

import contextlib
import fcntl
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from dataclasses import dataclass

from cofleet import base, gitio, proc, runs
from cofleet.base import SwarmError, say
from cofleet.policy import Situation, advisory_gates, base_warning, declared_argv, gate_authority, gates_for_repair, is_judged_on_merge, missing_gates
from cofleet.receipts import Store
from cofleet.work_ops import resolve_program

NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
MAX_LOG = 32 * 1024 * 1024
NOBODY = {
    "GIT_AUTHOR_NAME": "cofleet", "GIT_AUTHOR_EMAIL": "cofleet@example.invalid",
    "GIT_COMMITTER_NAME": "cofleet", "GIT_COMMITTER_EMAIL": "cofleet@example.invalid",
}
# Where the worktree lies that a merge was made of, with the dependencies and caches that git ignores. Only a gate on the merge has it.
SOURCE_ROOT, SLOT_ENV, WT_ENV = "COFLEET_SOURCE_ROOT", "COFLEET_GATE_SLOT", "COFLEET_GATE_WT"
# By these a program finds where to put its temporary files.
TEMPORARY = ("TMPDIR", "TEMP", "TMP")
# Set by git for its hooks, and by a gate around this one: with these the commands of a gate would work on another repository.
PLACES = frozenset((
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX", "GIT_NAMESPACE", SOURCE_ROOT, WT_ENV,
))
# How a gate that did not pass ends: code of the error, and what to say.
ENDS = {
    "failed": ("gate_failed", "the gate failed"),
    "conflict": ("merge_conflict", "the change does not merge with the target"),
    "spawn_failed": ("gate_spawn_failed", "the command of the gate cannot be started"),
    "timeout": ("timeout", "the gate did not end in time"),
    "interrupted": ("interrupted", "the gate was interrupted"),
    "mutated": ("gate_mutated_tree", "the gate changed what it was testing"),
}
# After these the other gates can still say something. After anything else they would run into the same, or on another tree.
GOES_ON = frozenset(("gate_failed", "timeout"))
SLOT_POLL, SLOT_NOTICE = 0.25, 60.0


@dataclass
class Order:
    """What was asked for."""

    gate_id: str
    command: list | None
    merged: bool
    timeout: int | None


@dataclass
class Tested:
    """What came of it, as far as it got."""

    outcome: str
    tree: str | None
    exit: int | None = None
    duration_ms: int = 0
    cleanup: str = "not_applicable"
    log: str | None = None
    log_sha256: str | None = None


class Log(proc.Log):
    """The output of a gate, for a file and for whoever reads along. A sign before each line keeps the output from saying
    anything in our name."""

    def __init__(self, path: str):
        super().__init__(path, MAX_LOG)
        self.lines = proc.Lines(self._show, carriage=True)

    def _show(self, line: bytes) -> None:
        sys.stderr.write("| " + base.printable(line.decode("utf-8", "replace")) + "\n")

    def _add(self, chunk: bytes) -> None:
        super()._add(chunk)
        self.lines.feed(chunk)

    def _end(self) -> None:
        self.lines.close()
        sys.stderr.flush()


def _choose(order: Order, situation: Situation) -> tuple:
    """(argv, authority, seconds): what the target declares or its files speak for, or a command that proves nothing about a gate."""
    if not NAME.match(order.gate_id):
        raise SwarmError("usage", "a gate is named with small letters, digits, dots and dashes")
    declared = situation.gates.get(order.gate_id)
    if order.command is None and declared is None:
        raise SwarmError("usage", "%s declares no gate %s; known: %s" % (
            situation.subject["target_ref"], order.gate_id, ", ".join(sorted(situation.gates)) or "none"))
    own = declared_argv(declared, "merged" if order.merged else "head") if declared else None
    argv = order.command or own
    if argv == own:
        return argv, gate_authority(situation, order.gate_id), order.timeout or declared["timeout_sec"]
    say("cofleet: note: this command is not the one that is declared for this tree, so it satisfies no gate")
    return argv, "ad_hoc", order.timeout or 1800


def _state(root: str) -> tuple:
    """(commit, tree, why it is not clean) of a worktree."""
    commit = gitio.line(root, "rev-parse", "--verify", "--quiet", "HEAD")
    return commit, gitio.line(root, "rev-parse", "--verify", "--quiet", commit + "^{tree}"), gitio.dirt(root)


def _refuse_other_state(root: str, commit: str, tree: str) -> None:
    """Right before a gate starts: what was checked earlier may have changed since, and a pass would then prove nothing."""
    now = _state(root)
    if now[2]:
        raise SwarmError("worktree_dirty", "%s; a gate counts only for what is committed" % now[2])
    if now[:2] != (commit, tree):
        raise SwarmError("gate_mutated_tree", "HEAD moved before the gate began; run it again")


def _run(argv: list, root: str, commit: str, tree: str, seconds: int, log_path: str, extra: dict | None = None) -> Tested:
    """Run a command on exactly this commit, with nothing beside it before and after. `extra` are variables that it gets besides."""
    _refuse_other_state(root, commit, tree)
    log = Log(log_path)
    env = {key: value for key, value in proc.scrub(os.environ).items() if key not in PLACES}
    env.update(extra or {})
    try:
        done = proc.stream(resolve_program(argv, root), root, env, log, seconds, merged=True)
    except SwarmError as error:
        log.close()
        say("cofleet: %s" % error)
        return Tested("spawn_failed", tree, log=log_path, log_sha256=log.digest.hexdigest())
    outcome = done.ended if done.ended != "exit" else "passed" if done.exit == 0 else "failed"
    after = _state(root)
    if after != (commit, tree, ""):
        say("cofleet: %s" % (after[2] or "HEAD is another commit than before"))
        outcome = "mutated"
    return Tested(outcome, tree, done.exit, done.duration_ms, done.cleanup, log_path, log.digest.hexdigest())


def _merge(clone: str, subject: dict) -> tuple | None:
    """Check out the merge of the target and HEAD in a clone; (commit, tree), or None for a conflict."""
    code, out, _ = gitio.attempt(clone, "merge-tree", "--write-tree", subject["target_tip"], subject["head_sha"])
    if code == 1:
        say("cofleet: " + out.decode("utf-8", "replace"))
        return None
    if code != 0:
        raise SwarmError("internal", "git merge-tree failed with %s" % code)
    tree = out.split(b"\n")[0].decode("ascii")
    parents = ("-p", subject["target_tip"], "-p", subject["head_sha"])
    commit = gitio.git(clone, "commit-tree", tree, *parents, "-m", "merge under test", extra=NOBODY).decode("ascii").strip()
    gitio.git(clone, "-c", "core.hooksPath=/dev/null", "checkout", "--quiet", "--detach", commit)
    return commit, tree


def _unlock(place: str) -> bool:
    """Give the user all rights over a directory of theirs, and say whether they lacked any. A link is not followed, and a file stays as it
    is: its own rights keep nobody from deleting it, and under another name it may lie elsewhere as well."""
    info = os.lstat(place)
    is_shut = stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and (info.st_mode & 0o700) != 0o700
    if is_shut:
        os.chmod(place, 0o700)
    return is_shut


def _wipe(folder: str) -> None:
    """Delete a directory that was made here, also where a gate has left parts of it read-only. What stays all the same is told and
    raises nothing, so that neither the result of the gate nor the next directory is lost over it."""
    def again(func, path, _) -> None:
        """Once more, when a directory was in the way: this one, or the one that it lies in."""
        with contextlib.suppress(OSError):
            places = [path] if path == folder else [os.path.dirname(path), path]
            if any([_unlock(place) for place in places]):  # a list, so that both are looked at
                # What could not even be opened still has all that lies in it. That ends: each round has unlocked another directory.
                func(path) if func in (os.unlink, os.rmdir) else shutil.rmtree(path, onerror=again)

    with contextlib.suppress(OSError, RecursionError):
        shutil.rmtree(folder, onerror=again)
    if os.path.lexists(folder):
        say("cofleet: warning: could not remove temporary directory %s" % folder)


def _run_merged(repo: gitio.Repo, subject: dict, argv: list, seconds: int, log_path: str, slot_tag: str) -> Tested:
    """In a clone that borrows the objects of the repository, so that nothing is written there. Temporary files of the gate get a
    directory of their own beside it: in the clone they would count as a change, and in that of the user other runs would meet them."""
    folders: list = []
    try:
        for prefix in ("cofleet-gate-", "cofleet-tmp-"):
            folders.append(os.path.realpath(tempfile.mkdtemp(prefix=prefix)))
        clone, scratch = os.path.join(folders[0], "merged"), folders[1]
        gitio.git(repo.root, "clone", "--quiet", "--shared", "--no-checkout", "--no-tags", repo.root, clone)
        merged = _merge(clone, subject)
        extra = {SOURCE_ROOT: repo.root, SLOT_ENV: slot_tag, **dict.fromkeys(TEMPORARY, scratch)}
        return _run(argv, clone, *merged, seconds, log_path, extra) if merged else Tested("conflict", None)
    finally:
        for folder in folders:
            _wipe(folder)


def _warn_of_base(situation: Situation) -> None:
    warning = base_warning(situation)
    if warning:
        say("cofleet: warning: " + warning)


def _open_slots(folder: str, count: int) -> list:
    fds: list = []
    try:
        for index in range(count):
            fds.append(os.open(os.path.join(folder, "slot-%d.lock" % index), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600))
        return fds
    except OSError as error:
        for fd in fds:
            with contextlib.suppress(OSError):
                os.close(fd)
        raise SwarmError("state_unwritable", "cannot open gate slot in %s (%s)" % (folder, error.strerror or error))


def _slot_token(fd: int, token: bytes) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    if token:
        os.write(fd, token)


def _live_parent_slot(folder: str, tag: str) -> str | None:
    """Return inherited slot marker only when the exact slot is still locked and carries that live owner's token."""
    raw = os.environ.get(SLOT_ENV, "")
    parts = raw.rsplit("|", 2)
    if len(parts) != 3 or parts[0] != tag or not parts[1].isdigit() or not parts[2] or not parts[2].isascii():
        return None
    path = os.path.join(folder, "slot-%s.lock" % parts[1])
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return None  # slot is unlocked, so the previous owner is gone
        except BlockingIOError:
            pass
        return raw if os.read(fd, 128) == parts[2].encode("ascii", "ignore") else None
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _try_slot(fds: list) -> tuple | None:
    for index, fd in enumerate(fds):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return index, fd
        except BlockingIOError:
            continue
    return None


@contextlib.contextmanager
def _head_lock(folder: str, wt_id: str | None, tag: str):
    """Serialize overlapping HEAD gates in one worktree while allowing same-worktree nesting."""
    if not wt_id or os.environ.get(WT_ENV) == "%s|%s" % (tag, wt_id):
        yield
        return
    try:
        fd = os.open(os.path.join(folder, "wt-%s.lock" % wt_id), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as error:
        raise SwarmError("state_unwritable", "cannot open gate worktree lock in %s: %s" % (folder, error))
    announced = None
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                now = time.monotonic()
                if announced is None or now - announced >= SLOT_NOTICE:
                    say("cofleet: waiting for a gate slot (worktree HEAD lock)")
                    announced = now
                time.sleep(SLOT_POLL)
        yield
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


@contextlib.contextmanager
def _gate_slot(state_root: str, limit: int, wt_id: str | None = None):
    """Hold one host-wide OS flock slot so heavy gates serialize cleanly and kernel-release on SIGKILL. Never unlinks lock files."""
    base.private_dir(state_root, readable=True)
    count, folder = max(1, limit), base.private_dir(os.path.join(state_root, "gate-slots"))
    tag = os.path.realpath(folder)
    with _head_lock(folder, wt_id, tag):
        inherited = _live_parent_slot(folder, tag)
        if inherited is not None:
            yield inherited
            return
        fds, held, announced = _open_slots(folder, count), None, None
        try:
            while (found := _try_slot(fds)) is None:
                now = time.monotonic()
                if announced is None or now - announced >= SLOT_NOTICE:
                    say("cofleet: waiting for a gate slot (0/%d free)" % count)
                    announced = now
                time.sleep(SLOT_POLL)
            index, held = found
            for fd in fds:
                if fd != held:
                    os.close(fd)
            fds = []
            token = base.new_id("gs")
            _slot_token(held, token.encode("ascii"))
            yield "%s|%d|%s" % (tag, index, token)
        finally:
            if held is not None:
                with contextlib.suppress(OSError):
                    _slot_token(held, b"")
            for fd in fds + ([held] if held is not None else []):
                with contextlib.suppress(OSError):
                    os.close(fd)


def run(repo: gitio.Repo, store: Store, situation: Situation, order: Order, max_concurrent: int = 3) -> tuple:
    """Run a gate and write its receipt. (outcome, path of the receipt), or SwarmError when it did not pass."""
    subject = situation.subject
    argv, authority, seconds = _choose(order, situation)
    _warn_of_base(situation)
    dirt = gitio.dirt(repo.root)
    if dirt:
        raise SwarmError("worktree_dirty", "%s; a gate counts only for what is committed" % dirt)
    wt_id = None if order.merged else runs.worktree_id(repo.root)
    with _gate_slot(store.root, max_concurrent, wt_id) as slot_tag:
        _refuse_other_state(repo.root, subject["head_sha"], subject["head_tree"])
        receipt_id = base.new_id("g")
        with store.locked():
            admitted = store.begin(receipt_id)
            runs.note(admitted, root=repo.root, kind="gate", gate_id=order.gate_id, scope="merged" if order.merged else "head", branch=subject["branch"])
        try:
            log_path = store.log_path(receipt_id)
            tag = slot_tag.split("|", 1)[0]
            done = (_run_merged(repo, subject, argv, seconds, log_path, slot_tag) if order.merged else
                    _run(argv, repo.root, subject["head_sha"], subject["head_tree"], seconds, log_path,
                         {SLOT_ENV: slot_tag, WT_ENV: "%s|%s" % (tag, wt_id)}))
            path = store.append("gate", subject, {
                "gate_id": order.gate_id, "scope": "merged" if order.merged else "head", "authority": authority,
                "config_oid": situation.config_oid, "argv": argv, "tested_tree": done.tree, "outcome": done.outcome,
                "child_exit": done.exit, "timeout_sec": seconds, "duration_ms": done.duration_ms, "cleanup": done.cleanup,
                "log_path": done.log, "log_sha256": done.log_sha256,
            }, receipt_id=receipt_id)
        finally:
            admitted.release()
    if done.outcome != "passed":
        code, text = ENDS[done.outcome]
        raise SwarmError(code, "%s (gate %s, log %s)" % (text, order.gate_id, done.log or "none"), receipt=path)
    return "passed", path


def run_missing(repo: gitio.Repo, store: Store, situation: Situation, timeout: int | None = None, merged: bool = False,
                max_concurrent: int = 3) -> tuple:
    """Run each declared gate that still holds the change, on the merge once the target has moved or the gate ran there before: what is
    run is what `verify` goes by. ("passed", receipt of the last one), or ("ok", None) when none was missing. One that fails keeps no
    other from running, and the first of these is raised at the end. While the target is marked as broken only the merge tells whether this
    change mends it, so with `merged` the gates run there also when they have passed on HEAD."""
    missing, subject = missing_gates(situation) or advisory_gates(situation), situation.subject
    if merged and "*" not in missing:
        missing = tuple(dict.fromkeys([*missing, *gates_for_repair(situation)]))
    if "*" in missing:
        raise SwarmError("gates_missing", "no gate is declared for this change of high risk, so there is nothing that could be run and it "
                         "stays untested; verify says what the user can do")
    merged = merged or subject["target_tip"] != subject["merge_base"]
    outcome, path, first = "ok", None, None
    for name in missing:
        on_merge = merged or is_judged_on_merge(situation, name)
        say("cofleet: gate %s runs on %s" % (name, "the merge with the target" if on_merge else "HEAD"))
        try:
            outcome, path = run(repo, store, situation, Order(name, None, on_merge, timeout), max_concurrent=max_concurrent)
        except SwarmError as error:
            if error.code not in GOES_ON:
                raise
            say("cofleet: %s" % error)
            first = first or error
    if first:
        raise first
    return outcome, path
