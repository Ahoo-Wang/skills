from __future__ import annotations
# What goes on right now, for whoever only looks. A run says in its own lock file what it is, and remembers the repository root in
# root.txt for the dashboard. Reading (`look`, `live`, `root_hint`) makes no file, waits for anybody or decides anything.

import contextlib
import os
import re

from cofleet import base, config, receipts
from cofleet.base import canonical, parse_json, sha256

QUIET_SEC = 180  # without a word, after which somebody may want to look
STALLED_SEC = config.IDLE_SECONDS  # after that a run of a model is cut off, so one that is still there hangs
MAX_NOTE = 4096
KINDS = {"s": "review", "g": "gate", "a": "architect", "i": "implement"}  # by how the id of a run begins. That of a turn of `align` begins as a design
# What a run may say of itself, and how. Anybody with the same user can write there, so nothing else of it is taken over.
SAID = {
    "kind": re.compile(r"align|architect|gate|implement"), "scope": re.compile(r"head|merged"), "worktree_id": re.compile(r"[0-9a-f]{16}"),
    "gate_id": re.compile(r"[a-z0-9][a-z0-9._-]{0,63}"), "branch": re.compile(r"[^\0]{1,1024}"),
}
ABOUT = ("source", "backend", "mode", "gate_id", "scope", "branch", "head_sha", "worktree_id", "started_ns")


def worktree_id(root: str) -> str:
    return sha256(os.path.realpath(root).encode("utf-8", "surrogateescape"))[:16]


def _remember_root(lock: str, root: str) -> None:
    """Remember this repository's root path under its state folder so the MCP dashboard can find it when started elsewhere."""
    folder, real = os.path.dirname(os.path.dirname(lock)), os.path.realpath(root)
    target = os.path.join(folder, "root.txt")
    raw = (real + "\n").encode("utf-8", "surrogateescape")
    with contextlib.suppress(OSError):
        with open(target, "rb") as handle:
            if handle.read(4097) == raw:
                return
    base.durable_write(folder, "root.txt", raw, replace=True)


def _mtime(path: str) -> int:
    with contextlib.suppress(OSError):
        return os.stat(path).st_mtime_ns
    return 0


def root_hint(folder: str) -> str | None:
    """The repository root last seen for a state folder, from root.txt or the newest align log. Strictly read-only."""
    with contextlib.suppress(OSError):
        fd = os.open(os.path.join(folder, "root.txt"), os.O_RDONLY | os.O_NOFOLLOW)
        try:
            text = os.read(fd, 4096).decode("utf-8", "surrogateescape").rstrip("\r\n")
        finally:
            os.close(fd)
        if text and os.path.isdir(text):
            return os.path.realpath(text)
    align_dir = os.path.join(folder, "align")
    with contextlib.suppress(OSError, base.SwarmError):
        names = [os.path.join(align_dir, name) for name in receipts._listed(align_dir) if name.endswith(".jsonl")]
        for path in sorted(names, key=_mtime, reverse=True):
            with contextlib.suppress(OSError, ValueError):
                with open(path, encoding="utf-8") as handle:
                    first = handle.readline()
                row = parse_json(first) if first else None
                cwd = row.get("cwd") if isinstance(row, dict) else None
                if isinstance(cwd, str) and os.path.isdir(cwd):
                    return os.path.realpath(cwd)
    return None


def note(run: receipts.Run, *, root: str | None = None, **about) -> None:
    """Write into the lock file of a run what that is, right after it was taken and still below the lock of the receipts, so that nobody sees half
    of it. This is only for whoever looks on: when it cannot be written, the run goes on without."""
    with contextlib.suppress(OSError, ValueError, TypeError):
        said = dict(about, started_ns=base.now_ns(), worktree_id=worktree_id(root) if root else None)
        if run.descriptor is not None:
            os.pwrite(run.descriptor, canonical({key: value for key, value in said.items() if value is not None}) + b"\n", 0)
        if root and run.lock:
            _remember_root(run.lock, root)


def _said(path: str) -> dict:
    """What a run has written into its lock file, and nothing when there is none of it, as from before there were notes."""
    said = None
    with contextlib.suppress(OSError, ValueError):
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            said = parse_json(os.read(descriptor, MAX_NOTE))
        finally:
            os.close(descriptor)
    if not isinstance(said, dict):
        return {}
    found = {key: said[key] for key, form in SAID.items() if isinstance(said.get(key), str) and form.fullmatch(said[key])}
    return dict(found, started_ns=said["started_ns"]) if type(said.get("started_ns")) is int else found


def _written_ns(store: receipts.Store, run_id: str) -> int | None:
    """When something was added to the log of a run last: each event of its child is written there at once."""
    try:
        return os.stat(os.path.join(store.logs, run_id + ".log")).st_mtime_ns
    except OSError:
        return None


def look(store: receipts.Store, work_runs: list) -> dict:
    """{"locks": {name: whether it is held, and what was said there}, "logs": {run: when it was written to last}}. It is asked below the shared lock of
    the receipts. Nobody begins a run then, but one may end: it deletes its lock while it holds that, so one that is gone by now tells of no crash."""
    locks = {}
    for name in (name for name in receipts._listed(store.runs) if name.endswith(".lock")):
        path = os.path.join(store.runs, name)
        is_held = receipts._is_held(path)
        if is_held or os.path.lexists(path):
            locks[name] = {"is_held": is_held, "said": {} if name.startswith("wt-") else _said(path)}
    names = {*(name[:-len(".lock")] for name in locks), *(run["run_id"] for run in work_runs)}
    written = {name: _written_ns(store, name) for name in names}
    return {"locks": locks, "logs": {name: at for name, at in written.items() if at is not None}}


def _ended(ledger: receipts.Ledger) -> set:
    """The runs that have a receipt of their end. They are over, whatever of them is still held or lies about for a moment."""
    return {r["body"]["run_id"] if r["kind"] == "review" else r["id"] for r in ledger.receipts if r["kind"] in KINDS.values()}


def _in_trees(work_runs: list, locks: dict, ended: set) -> dict:
    """{`implement` run with a record and no lock of its own: "finishing" or "crashed"}. That lock goes as soon as Claude has ended, and the one of the
    worktree is held until all is written down. So the last record of a worktree that is held is of the run that finishes there, when it says how
    Claude has ended: else a crash has left it, and a new run is about to take over. One that has `ended` is neither. Its record is there for
    a moment after its receipt, or for longer when something of the run may still go on."""
    last = {run["worktree_id"]: run["run_id"] for run in sorted(work_runs, key=lambda run: run.get("started_ns", 0))}
    found = {}
    for run in work_runs:
        if run["run_id"] in ended or run["run_id"] + ".lock" in locks:
            continue
        is_held = locks.get("wt-%s.lock" % run["worktree_id"], {}).get("is_held", False)
        found[run["run_id"]] = "finishing" if is_held and "cleanup" in run and last[run["worktree_id"]] == run["run_id"] else "crashed"
    return found


def _known(ledger: receipts.Ledger, work_runs: list, impl_links: list) -> dict:
    """{run: what its receipt of admission, its link and its record say of it}"""
    found = {}
    for run in ledger.of("started"):
        about = {key: run["body"][key] for key in ("source", "backend", "mode")}
        found[run["id"]] = dict(about, branch=run["subject"]["branch"], head_sha=run["subject"]["head_sha"], started_ns=run["created_ns"])
    for link in impl_links:
        found[link["run_id"]] = {"branch": link["branch"], "worktree_id": link["worktree_id"], "started_ns": link["created_ns"]}
    for run in work_runs:
        found.setdefault(run["run_id"], {}).update({key: run[key] for key in ("worktree_id", "started_ns") if key in run}, kind="implement")
    return found


def _pace(kind: str, state: str, quiet: int | None) -> str:
    """How a run goes on by its silence. A gate may say nothing for as long as it takes: only its own limit ends that."""
    if state != "running" or quiet is None or quiet < QUIET_SEC:
        return state
    return "stalled" if quiet >= STALLED_SEC and kind != "gate" else "quiet"


def _row(run_id: str, state: str, about: dict, heard: int | None, now_ns: int) -> dict:
    began, kind = about.get("started_ns"), about.get("kind") or KINDS[run_id[0]]
    last = max((at for at in (began, heard) if at is not None), default=None)
    elapsed, quiet = (None if at is None else max(0, now_ns - at) // 10**9 for at in (began, last))  # a clock may have been set back
    quiet = None if state == "waiting" else quiet
    return dict({key: about.get(key) for key in ABOUT}, run_id=run_id, kind=kind, state=_pace(kind, state, quiet), last_output_ns=heard,
                elapsed_sec=elapsed, quiet_sec=quiet)


def live(store: receipts.Store, ledger: receipts.Ledger, work_runs: list, impl_links: list, looked: dict, now_ns: int) -> list:
    """Every run that is not over, the oldest first, by what was read at one moment. Its `state` is "running", "quiet" or "stalled" while its process is
    there, "finishing" when Claude has ended and its receipt is still to come, "waiting" for a report of the host, and "crashed" when it
    left something behind and no receipt."""
    locks, ended, known = looked["locks"], _ended(ledger), _known(ledger, work_runs, impl_links)
    states = {name[:-len(".lock")]: "running" if one["is_held"] else "crashed" for name, one in locks.items() if receipts.SINGLE_USE.match(name)}
    states.update(_in_trees(work_runs, locks, ended))
    states.update((run["id"], "waiting") for run in ledger.of("started") if run["body"]["source"] == "host" and ledger.states[run["id"]] == "running")
    rows = []
    for run_id in states.keys() - ended:
        about, heard = {**locks.get(run_id + ".lock", {}).get("said", {}), **known.get(run_id, {})}, looked["logs"].get(run_id)
        log_path = None if heard is None else os.path.join(store.logs, run_id + ".log")
        rows.append(dict(_row(run_id, states[run_id], about, heard, now_ns), log_path=log_path))
    return sorted(rows, key=lambda row: (row["started_ns"] or 0, row["run_id"]))
