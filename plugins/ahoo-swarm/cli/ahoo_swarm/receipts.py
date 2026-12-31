from __future__ import annotations
# The receipts of a repository: files written once, in order, and how they hang together. They stop mistakes, and no one who is the same user.

import contextlib
import fcntl
import os
import re
import time
from dataclasses import dataclass, field
from typing import Callable

from ahoo_swarm import base, schema
from ahoo_swarm.base import SwarmError, canonical, parse_json, private_dir, sha256

VERSION = 1
PREFIXES = {"started": "s", "review": "r", "gate": "g", "waiver": "w", "consent": "c", "main_broken": "m", "architect": "a", "implement": "i"}
LOCK_SECONDS, BUSY_SECONDS = 30.0, 0.5
CLI_SLACK_NS = 120 * 10**9
FAILED = frozenset(("invalid", "backend_failed", "timeout", "interrupted"))
WORD_RANK = {"open": 0, "withdrawn": 1, "fixed": 2}  # which word of several families on one tree wins; an unknown one is taken for "open"
CLOSING, SERIOUS = ("fixed", "withdrawn"), ("critical", "high")
CLOSING_RULES = "policy/closing-v2"  # in input_sha256 of a delta run since not every family may close every finding. One without it counts as before
FILE_NAME = re.compile(r"(\d{20})-([a-z_]+)-([a-z]-[0-9a-f]{16})\.json\Z")
SINGLE_USE = re.compile(r"[sagi]-[0-9a-f]{16}\.lock\Z")  # the lock of a run. That of a worktree is used again, and never deleted


@dataclass
class Ledger:
    receipts: list = field(default_factory=list)  # in the order of their writing
    corrupt: list = field(default_factory=list)  # what is wrong, by file name
    states: dict = field(default_factory=dict)  # run id: "finished", "running" or "abandoned"

    def of(self, kind: str) -> list:
        return [receipt for receipt in self.receipts if receipt["kind"] == kind]


@dataclass
class Run:
    """A run that was let in. It is alive for as long as this holds the lock, whose file goes with it."""

    receipt: str
    descriptor: int | None
    lock: str = ""

    def release(self) -> None:
        if self.descriptor is not None:
            with contextlib.suppress(OSError):
                os.unlink(self.lock)  # while it is held, so that nobody else can have it. What stays is swept by a later run
            os.close(self.descriptor)
            self.descriptor = None


def _of(rows: list, key: str) -> set:
    return {row[key] for row in rows} - {None}


def relates(then: dict, now: dict, delivered: bool = False) -> bool:
    """Whether a receipt is about an earlier or another state of the same work. What was `delivered` is so only when this change
    holds the very same code once more: a branch that lives on takes neither the findings nor the runs of its last change along."""
    def share(rows: str, key: str) -> bool:
        return bool(_of(then[rows], key) & _of(now[rows], key))

    is_same_code = (then["head_tree"] == now["head_tree"] or then["head_sha"] in _of(now["commits"], "sha")
                    or then["patch_id"] == now["patch_id"] != "unbound" or share("commits", "patch_id"))
    if is_same_code or delivered:
        return is_same_code
    # An amend with a rebase leaves none of these, and a branch may get a new name. The author and date of a commit stay.
    same_line = (then["branch"] is not None and then["branch"] == now["branch"]) or share("commits", "key")
    return same_line and then["target_ref"] == now["target_ref"] and share("changed", "path")


def changed(a: dict, b: dict) -> bool:
    """Whether the work itself differs, and not only what it stands on."""
    by = "diff_digest" if "unbound" in (a["patch_id"], b["patch_id"]) else "patch_id"
    return a["head_tree"] != b["head_tree"] and a[by] != b[by]


def _differ(a: dict, b: dict, key: str = "new_oid", gone: str | None = "deleted") -> set:
    """The paths of which two states of a change differ in blob content, or in another `key` when both subjects record that."""
    if not all(key in c for subject in (a, b) for c in subject["changed"]):
        return set()
    one, other = ({c["path"]: c[key] or gone for c in subject["changed"]} for subject in (a, b))
    return {path for path in {*one, *other} if one.get(path) != other.get(path)}


def _marks(subject: dict) -> set:
    """What two states have in common when the very same code is in both."""
    own = {commit[key] for commit in subject["commits"] for key in ("sha", "patch_id")}
    return (own | {subject["head_tree"], subject["patch_id"]}) - {None, "unbound"}


def blocking(receipt: dict) -> list:
    """[(uid, finding)] of what blocks in a review; nothing for any other receipt."""
    if receipt["kind"] != "review":
        return []
    named = {finding["id"]: finding for finding in (receipt["body"]["report"] or {}).get("findings", ())}
    return [(entry["uid"], named.get(entry["id"], {"file": "", "title": entry["id"], "line": 0, "severity": "high"}))
            for entry in receipt["body"]["finding_index"] if entry["blocking"]]


def is_unsound(body: dict, *files: str) -> bool:
    """REVIEW_UNSOUND: a review says that it left out what matters, or could not read one of these files. It closes nothing serious there."""
    missed = (body["report"] or {}).get("not_checked", ())
    return any(gap["material"] for gap in missed) or any(gap["path"] in files for gap in body["coverage"]["not_checkable"])


def _word_on(uid: str, finding: dict, raised: dict, receipt: dict, is_strict: bool) -> str | None:
    """What a receipt says about a finding, when it has a say: a delta run that did not fail. Only since CLOSING_RULES has the host one over
    the CLI, and does an unsound run close nothing serious. A word that nobody knows is taken for "open"."""
    body = receipt["body"]
    counts = receipt["kind"] == "review" and body["mode"] == "delta" and body["outcome"] not in FAILED and body["report"]
    if not counts or (not is_strict and (raised["body"]["source"], body["source"]) == ("cli", "host")):
        return None
    said = next((entry["status"] for entry in body["report"]["prior_dispositions"] if entry["uid"] == uid), None)
    if is_strict and said in CLOSING and finding["severity"] in SERIOUS and is_unsound(body, finding["file"]):
        return None
    return said if said is None or said in WORD_RANK else "open"


def _may_close(finding: dict, raised: dict, words: list, now: dict, authors) -> bool:
    """Whether they who closed a finding may: its own family, or one that did not write the change; for a serious one two others that call it
    fixed. What each of them said has to close it for the state `now`. What was said before an older state was found wanting is over. A run from
    before CLOSING_RULES is worth as much as its own family, and one of "other" since then closes nothing: nobody knows whether two are one."""
    own, closers, is_serious = raised["body"]["family"], {}, finding["severity"] in SERIOUS
    for _, said, receipt, is_strict in words:
        if said == "open" and receipt["subject"]["head_tree"] != words[0][2]["subject"]["head_tree"]:
            break
        family = receipt["body"]["family"] if is_strict else own
        if not (is_strict and family == "other") and closes(said, finding["file"], raised["subject"], receipt["subject"], now):
            closers.setdefault(family, said)
    others = {family for family, said in closers.items() if said == "fixed" or not is_serious}
    return own in closers or (len(others) > 1 if is_serious else bool(others - set(authors)))


def _on_tree(words: list, tree: str) -> list:
    """[(status, receipt)]: the last word of each family on a tree. Of "other" nobody knows whether two are one, so each model there has its own."""
    found: dict = {}
    for _, said, receipt, _ in reversed(words):
        family, model = (receipt["body"].get(name) or receipt["id"] for name in ("family", "observed_model"))
        if receipt["subject"]["head_tree"] == tree:
            found[(family, model) if family == "other" else family] = said, receipt
    return list(found.values())


def last_word(uid: str, raised: dict, receipts: list, authors=frozenset(), now: dict | None = None) -> tuple:
    """(status, the delta run that gave it) of a finding, or (None, None), also of a state that has landed: `closes` tells its worth for others.
    On the latest tree that has a word on it, each family's last one counts, and the strictest of these wins. Which is the latest goes by when
    the runs began, in whatever order they ended, and for one from before CLOSING_RULES by when it was written, as it always did. One that
    closes is "open" all the same as long as they who said so may not close it, for the state `now` or else for that tree. And what is still
    "open" on the very tree of `now` is so whatever was said of another one since."""
    finding, later = dict(blocking(raised))[uid], [r for r in receipts if r["created_ns"] > raised["created_ns"]]
    runs, words = {r["id"]: r for r in later if r["kind"] == "started"}, []
    for receipt in reversed(later):
        run = runs.get(receipt["body"].get("run_id"), receipt)
        is_strict = CLOSING_RULES in run["body"].get("input_sha256", ())
        words.append(((run if is_strict else receipt)["created_ns"], _word_on(uid, finding, raised, receipt, is_strict), receipt, is_strict))
    words = sorted((word for word in words if word[1]), key=lambda word: word[0], reverse=True)
    here = _on_tree(words, words[0][2]["subject"]["head_tree"]) if words else []
    held = [word for word in _on_tree(words, now["head_tree"]) if word[0] == "open"] if now else []
    said, by = min(held or here, key=lambda word: (WORD_RANK[word[0]], -word[1]["created_ns"]), default=(None, None))
    is_refused = said in CLOSING and not _may_close(finding, raised, words, now or by["subject"], authors)
    return "open" if is_refused else said, by


def closes(said: str | None, file: str, then: dict, by: dict, now: dict) -> bool:
    """Whether what was `said` about the state `by` closes for the state `now` a finding in a file of the state `then`."""
    if said not in CLOSING or not changed(then, by) or not changed(then, now):
        return False
    # Whatever else is different by now: code or mode that went back to what it was brings back what was found in it.
    mended, modes = _differ(then, by), _differ(then, by, "new_mode", None)
    kept, kept_modes = mended & _differ(then, now), modes & _differ(then, now, "new_mode", None)
    if file in mended or file in modes:
        return file in (kept if file in mended else kept_modes)
    # It was settled elsewhere, or by a legacy mode-only change. A change of mind about the same code is for the user.
    is_as_mended = (kept, kept_modes) == (mended, modes) if mended or modes else not changed(by, now)
    return said == "fixed" and is_as_mended


def _is_settled(raised: dict, receipts: list, gone: set) -> bool:
    """Whether something blocked in a review, and runs that are `gone` with their work have the last word on all of it and closed it."""
    words = [(finding["file"], *last_word(uid, raised, receipts)) for uid, finding in blocking(raised)]
    return bool(words) and all(by is not None and by["id"] in gone and closes(said, file, raised["subject"], by["subject"], by["subject"])
                               for file, said, by in words)


def with_earlier_states(receipts: list, landed: frozenset, now: dict) -> frozenset:
    """The ids in `landed`, and those of the receipts about the states before. A squash shows only the last state of a work; the others are
    told by their commits, whose authors and dates stay, and by the order of the receipts. A squash on the branch itself leaves no such commit:
    there a landed run's closed findings tell it. When this change holds the landed code once more, what was found on the way still counts."""
    found, into, gone, marks = set(landed), set(), set(), _marks(now)
    for receipt in reversed(receipts):
        name, keys = receipt["id"], {commit["key"] for commit in receipt["subject"]["commits"]}
        is_back = bool(_marks(receipt["subject"]) & marks)
        if name in landed:
            into |= set() if is_back else keys
        elif (keys and keys <= into) or _is_settled(receipt, receipts, gone):
            found.update((name, receipt["body"].get("run_id", name)))  # and the start of that run
        if name in found and not is_back:
            gone.add(name)
    return frozenset(found)


def digest_of(receipt: dict) -> str:
    return sha256(canonical({key: value for key, value in receipt.items() if key != "digest"}))


def _file_name(receipt: dict) -> str:
    return "%020d-%s-%s.json" % (receipt["created_ns"], receipt["kind"], receipt["id"])


def _open_lock(path: str, flags: int = os.O_RDWR | os.O_CREAT) -> int:
    try:
        return os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as error:
        raise SwarmError("state_unwritable", "cannot open the lock (%s)" % error.strerror)


def _is_held(path: str) -> bool:
    """The kernel lets go of a lock when its owner dies, however that was. An id of a process may be another's by then."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)


def _listed(folder: str) -> list:
    """The names in a directory, and none when it is not there."""
    try:
        return sorted(os.listdir(folder))
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as error:
        raise SwarmError("state_unwritable", "cannot read %s (%s)" % (folder, error.strerror))


def active_runs(root: str) -> int:
    """How many runs of the CLI go on in all repositories below a state directory. Writes nothing, and waits for nobody."""
    folders = [os.path.join(root, "repos", name, "runs") for name in _listed(os.path.join(root, "repos"))]
    return sum(_is_held(os.path.join(folder, name)) for folder in folders for name in _listed(folder)
               if name.endswith(".lock") and not name.startswith("wt-"))


class Store:
    """What is known about one repository. Nothing is made on disk before something is written."""

    def __init__(self, repo_id: str, root: str | None = None):
        slug = re.sub(r"[^a-z0-9._-]+", "-", repo_id)[-48:].strip("-.") or "repo"
        self.repo_id = repo_id
        self.root = root or base.state_root()
        self.folder = os.path.join(self.root, "repos", "%s-%s" % (slug, sha256(repo_id.encode("utf-8", "surrogateescape"))[:12]))
        self.receipts, self.runs, self.logs, self.lock = (os.path.join(self.folder, name) for name in ("receipts", "runs", "logs", "lock"))

    def _make(self) -> None:
        private_dir(self.root, readable=True)
        for folder in (os.path.dirname(self.folder), self.folder, self.receipts, self.runs, self.logs):
            private_dir(folder)

    def log_path(self, receipt_id: str) -> str:
        self._make()
        return os.path.join(self.logs, receipt_id + ".log")

    @contextlib.contextmanager
    def locked(self, how: int = fcntl.LOCK_EX, path: str | None = None, busy: str | None = None):
        """One writer at a time, so that what was counted still holds when the receipt is written; readers side by side. Another lock goes
        by its `path`. With `busy`, which is said then, it is given up soon, but not at once: who only looks has it for a moment too."""
        if how == fcntl.LOCK_EX:
            self._make()
        descriptor = _open_lock(path or self.lock, os.O_RDWR | os.O_CREAT if how == fcntl.LOCK_EX else os.O_RDONLY)
        try:
            end = time.monotonic() + (BUSY_SECONDS if busy else LOCK_SECONDS)
            while True:
                try:
                    fcntl.flock(descriptor, how | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= end:
                        raise SwarmError("state_locked", busy or "another command has held the receipts for %d seconds" % LOCK_SECONDS)
                    time.sleep(0.05)
            yield
        finally:
            os.close(descriptor)

    def _names(self) -> list:
        return [name for name in _listed(self.receipts) if name.endswith(".json") and not name.startswith(".")]

    def _read(self, name: str) -> dict:
        """A receipt; ValueError says what is wrong with it."""
        with open(os.path.join(self.receipts, name), "rb") as handle:
            receipt = parse_json(handle.read())
        if isinstance(receipt, dict) and isinstance(receipt.get("schema_version"), int) and receipt["schema_version"] > VERSION:
            raise ValueError("it was written by a newer version; update the plugin")
        wrong = schema.check(receipt, "receipt.schema.json")
        if wrong:
            raise ValueError(wrong[0])
        if receipt["digest"] != digest_of(receipt):
            raise ValueError("its digest does not fit")
        if _file_name(receipt) != name or not receipt["id"].startswith(PREFIXES[receipt["kind"]] + "-"):
            raise ValueError("it has the name of another receipt")
        if receipt["repo_id"] != self.repo_id:
            raise ValueError("it is about another repository")
        return receipt

    def load(self) -> Ledger:
        """All receipts as of one moment. Without the lock a run that ends between the look at the files and at who is alive would be lost."""
        with self.locked(fcntl.LOCK_SH) if os.path.lexists(self.lock) else contextlib.nullcontext():  # without one nobody has written here yet
            return self._load_unlocked()

    def _load_unlocked(self) -> Ledger:
        """Only below the lock. A receipt that cannot be read is told apart, because nobody knows what it held."""
        ledger = Ledger()
        if os.path.lexists(self.receipts):
            private_dir(self.receipts)
        for name in self._names():
            try:
                ledger.receipts.append(self._read(name))
            except (OSError, ValueError) as error:
                ledger.corrupt.append("%s: %s" % (os.path.join(self.receipts, name), error))
        finished = {review["body"]["run_id"] for review in ledger.of("review")}
        now = base.now_ns()
        ledger.states = {run["id"]: self._state(run, finished, now) for run in ledger.of("started")}
        return ledger

    def _state(self, run: dict, finished: set, now: int) -> str:
        if run["id"] in finished:
            return "finished"
        # A process that is there is there, whatever the clock says: a computer may have slept. The host has none to look at.
        alive = now < run["body"]["deadline_ns"] if run["body"]["source"] == "host" else _is_held(os.path.join(self.runs, run["id"] + ".lock"))
        return "running" if alive else "abandoned"

    def _write(self, kind: str, subject: dict | None, body: dict, receipt_id: str | None) -> str:
        """Only below the lock. The time goes up even when the clock was set back."""
        times = [int(match.group(1)) for match in map(FILE_NAME.match, self._names()) if match]
        receipt = {
            "schema_version": VERSION, "kind": kind, "id": receipt_id or base.new_id(PREFIXES[kind]),
            "created_ns": max([base.now_ns()] + [last + 1 for last in times[-1:]]),
            "repo_id": self.repo_id, "cli_version": base.cli_version(),
            "state_overridden": "AHOO_SWARM_STATE_DIR" in os.environ, "subject": subject, "body": body,
        }
        receipt["digest"] = digest_of(receipt)
        wrong = schema.check(receipt, "receipt.schema.json")
        if wrong:
            raise SwarmError("internal", "the receipt would not be valid: %s" % "; ".join(wrong[:3]))
        try:
            return base.durable_write(self.receipts, _file_name(receipt), canonical(receipt) + b"\n")
        except OSError as error:
            raise SwarmError("state_unwritable", "cannot write the receipt (%s)" % error.strerror)

    def append(self, kind: str, subject: dict | None, body: dict, check: Callable | None = None, receipt_id: str | None = None) -> str:
        """Write a receipt and give its path. `check` looks at the ledger below the same lock, and raises to refuse."""
        with self.locked():
            if check:
                check(self._load_unlocked())
            return self._write(kind, subject, body, receipt_id)

    def begin(self, run_id: str) -> Run:
        """Only below the lock, so no file is made and not held yet. No run's name is used twice: one that nobody holds is of a dead run, and goes."""
        lock, names = os.path.join(self.runs, run_id + ".lock"), _listed(self.runs)
        run = Run("", _open_lock(lock), lock)
        fcntl.flock(run.descriptor, fcntl.LOCK_EX)  # waits at most for the moment in which `_is_held` tries it
        for path in [os.path.join(self.runs, name) for name in names if SINGLE_USE.match(name)]:
            with contextlib.suppress(OSError), open(path, "rb") as handle:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)  # shared, or whoever counts the runs would take this for one
                os.unlink(path)
        return run

    def admit(self, run_id: str, subject: dict, body: dict, check: Callable) -> Run:
        """Let a run in: whatever happens from here on, it was started and counts."""
        with self.locked():
            check(self._load_unlocked())
            run = self.begin(run_id) if body["source"] == "cli" else Run("", None)
            try:
                run.receipt = self._write("started", subject, body, run_id)
            except BaseException:
                run.release()
                raise
            return run
