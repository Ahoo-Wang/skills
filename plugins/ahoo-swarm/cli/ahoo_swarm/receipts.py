from __future__ import annotations
# The receipts of a repository: files that are written once and never again, in the order in which they were written. They
# keep mistakes away, and no one who works as the same user.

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
PREFIXES = {"started": "s", "review": "r", "gate": "g", "waiver": "w", "consent": "c", "main_broken": "m"}
LOCK_SECONDS = 30.0
CLI_SLACK_NS = 120 * 10**9
FILE_NAME = re.compile(r"(\d{20})-([a-z_]+)-([a-z]-[0-9a-f]{16})\.json\Z")


@dataclass
class Ledger:
    receipts: list = field(default_factory=list)  # in the order of their writing
    corrupt: list = field(default_factory=list)  # what is wrong, by file name
    states: dict = field(default_factory=dict)  # run id: "finished", "running" or "abandoned"

    def of(self, kind: str) -> list:
        return [receipt for receipt in self.receipts if receipt["kind"] == kind]


@dataclass
class Run:
    """A run that was let in. It is alive for as long as this holds the lock."""

    receipt: str
    descriptor: int | None

    def release(self) -> None:
        if self.descriptor is not None:
            os.close(self.descriptor)
            self.descriptor = None


def _marks(subject: dict) -> set:
    """What two states have in common when the very same code is in both."""
    own = {commit[key] for commit in subject["commits"] for key in ("sha", "patch_id")}
    return (own | {subject["head_tree"], subject["patch_id"]}) - {None, "unbound"}


def with_earlier_states(receipts: list, landed: frozenset, now: dict) -> frozenset:
    """The ids in `landed`, and those of the receipts about the states before. A squash shows only the last state of a work; that
    the others went into it is told by their commits, whose authors and dates stay, and by the order of the receipts. When this
    change holds the landed code once more, what was found on the way there still counts."""
    found, into = set(landed), set()
    for receipt in reversed(receipts):
        about = receipt["subject"]
        keys = {commit["key"] for commit in about["commits"]}
        if receipt["id"] in landed:
            into |= set() if _marks(about) & _marks(now) else keys
        elif keys and keys <= into:
            found.add(receipt["id"])
    return frozenset(found)


def digest_of(receipt: dict) -> str:
    return sha256(canonical({key: value for key, value in receipt.items() if key != "digest"}))


def _file_name(receipt: dict) -> str:
    return "%020d-%s-%s.json" % (receipt["created_ns"], receipt["kind"], receipt["id"])


def _open_lock(path: str) -> int:
    return os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)


class Store:
    """What is known about one repository. Nothing is made on disk before something is written."""

    def __init__(self, repo_id: str, root: str | None = None):
        slug = re.sub(r"[^a-z0-9._-]+", "-", repo_id)[-48:].strip("-.") or "repo"
        self.repo_id = repo_id
        self.root = root or base.state_root()
        self.folder = os.path.join(self.root, "repos", "%s-%s" % (slug, sha256(repo_id.encode("utf-8", "surrogateescape"))[:12]))
        self.receipts, self.runs, self.logs = (os.path.join(self.folder, name) for name in ("receipts", "runs", "logs"))
        self.lock = os.path.join(self.folder, "lock")

    def _make(self) -> None:
        private_dir(self.root, readable=True)
        for folder in (os.path.dirname(self.folder), self.folder, self.receipts, self.runs, self.logs):
            private_dir(folder)

    def log_path(self, receipt_id: str) -> str:
        self._make()
        return os.path.join(self.logs, receipt_id + ".log")

    @contextlib.contextmanager
    def locked(self, how: int = fcntl.LOCK_EX):
        """One writer at a time, so that what was counted still holds when the receipt is written; readers side by side."""
        if how == fcntl.LOCK_EX:
            self._make()
        try:
            descriptor = _open_lock(self.lock) if how == fcntl.LOCK_EX else os.open(self.lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError as error:
            raise SwarmError("state_unwritable", "cannot open the lock (%s)" % error.strerror)
        try:
            end = time.monotonic() + LOCK_SECONDS
            while True:
                try:
                    fcntl.flock(descriptor, how | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= end:
                        raise SwarmError("state_locked", "another command has held the receipts for %d seconds" % LOCK_SECONDS)
                    time.sleep(0.05)
            yield
        finally:
            os.close(descriptor)

    def _names(self) -> list:
        try:
            return sorted(name for name in os.listdir(self.receipts) if name.endswith(".json") and not name.startswith("."))
        except FileNotFoundError:
            return []
        except OSError as error:
            raise SwarmError("state_unwritable", "cannot read %s (%s)" % (self.receipts, error.strerror))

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
        """All receipts as they were at one moment. Without the lock a run could end between the look at the files and the look
        at who is alive: neither its result nor the run itself would be seen, and its findings would hold nothing."""
        if not os.path.lexists(self.lock):
            return self._load_unlocked()  # nobody has written here yet
        with self.locked(fcntl.LOCK_SH):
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
        alive = now < run["body"]["deadline_ns"] if run["body"]["source"] == "host" else self._is_held(run["id"])
        return "running" if alive else "abandoned"

    def _is_held(self, run_id: str) -> bool:
        """The kernel lets go of a lock when its owner dies, however that was. An id of a process may be another's by then."""
        try:
            descriptor = os.open(os.path.join(self.runs, run_id + ".lock"), os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return False
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(descriptor)

    def _write(self, kind: str, subject: dict | None, body: dict, receipt_id: str | None) -> str:
        """Only below the lock. The time goes up even when the clock was set back."""
        times = [int(match.group(1)) for match in map(FILE_NAME.match, self._names()) if match]
        receipt = {
            "schema_version": VERSION, "kind": kind, "id": receipt_id or base.new_id(PREFIXES[kind]),
            "created_ns": max([base.now_ns()] + [last + 1 for last in times[-1:]]),
            "repo_id": self.repo_id, "cli_version": base.cli_version(),
            "state_overridden": bool(os.environ.get("AHOO_SWARM_STATE_DIR")), "subject": subject, "body": body,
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

    def admit(self, run_id: str, subject: dict, body: dict, check: Callable) -> Run:
        """Let a run in: whatever happens from here on, it was started and counts."""
        with self.locked():
            check(self._load_unlocked())
            descriptor = None
            if body["source"] == "cli":
                descriptor = _open_lock(os.path.join(self.runs, run_id + ".lock"))
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                return Run(self._write("started", subject, body, run_id), descriptor)
            except BaseException:
                if descriptor is not None:
                    os.close(descriptor)
                raise
