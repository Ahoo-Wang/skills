import sys; sys.dont_write_bytecode = True
import fcntl
import os
import unittest
from unittest import mock

import _support as sup
from cofleet import align, backends, base, receipts, runs, work, work_ops

SEC = 10**9
NOW = 1_800_000_000 * SEC
TREE = "1" * 16
IMPLEMENT = {
    "backend": "claude", "destination": "anthropic:signed-in", "requested_model": None, "requested_effort": None, "observed_model": "claude-opus-5-6",
    "observed_effort": "high", "timeout_sec": 3600, "outcome": "ok", "reasons": [], "session_id": "s1", "continued_from": None, "continuation_index": 0,
    "contract_sha256": "b" * 64, "worktree_id": TREE, "scope_violated": False, "violating_paths": [], "changed_paths": ["src/a.py"],
    "applied_operations": [], "cost_usd": 1.0, "usage": None, "duration_ms": 1, "cleanup": "confirmed", "log_path": None,
}


def name_of(kind, digit="1"):
    return "%s-%s" % (kind, digit * 16)


class Notes(sup.TempCase):
    """What a run says of itself in its own lock file."""

    def setUp(self):
        super().setUp()
        self.store = receipts.Store("a/b")

    def begin(self, run_id):
        with self.store.locked():
            run = self.store.begin(run_id)
        self.addCleanup(run.release)
        return run

    def said(self, run_id):
        return runs.look(self.store, [])["locks"][run_id + ".lock"]["said"]

    def test_it_is_there_for_as_long_as_the_run_is(self):
        name = name_of("g")
        run = self.begin(name)
        self.assertEqual(self.said(name), {}, "one from before there were notes says nothing")
        with mock.patch.object(base, "now_ns", return_value=5 * SEC):
            runs.note(run, root=self.tmp, kind="gate", gate_id="unit", scope="head", branch="feat/x\udcff")
        looked = runs.look(self.store, [])
        self.assertEqual(looked["locks"], {name + ".lock": {"is_held": True, "said": {
            "kind": "gate", "gate_id": "unit", "scope": "head", "branch": "feat/x\udcff", "worktree_id": runs.worktree_id(self.tmp), "started_ns": 5 * SEC}}})
        self.assertEqual(os.listdir(self.store.runs), [name + ".lock"], "it has no file of its own")
        run.release()
        self.assertEqual((os.listdir(self.store.runs), runs.look(self.store, [])["locks"]), ([], {}))

    def test_what_is_not_known_is_left_out(self):
        run = self.begin(name_of("a"))
        runs.note(run, kind="architect", branch=None)
        self.assertEqual(sorted(self.said(name_of("a"))), ["kind", "started_ns"])

    def test_a_run_goes_on_when_it_cannot_be_written(self):
        run = self.begin(name_of("g"))
        runs.note(run, kind=object())
        runs.note(run, kind="gate", more=float("nan"))
        runs.note(receipts.Run("", None), kind="gate")
        runs.note(receipts.Run("", 10**6), kind="gate")
        self.assertEqual(self.said(name_of("g")), {})

    def test_what_is_no_note_is_passed_over(self):
        self.store._make()
        path = os.path.join(self.store.runs, name_of("g") + ".lock")
        for text, expected in (
            (b"", {}), (b"{", {}), (b"[1]", {}), (b"\xff", {}), (b'{"kind":"gate","kind":"gate"}', {}),
            (b'{"kind":"other","scope":1,"worktree_id":"../x","gate_id":"Not One","started_ns":"1","branch":"","more":"x"}', {}),
            (b'{"kind":"gate","started_ns":true,"branch":"feat/x"}', {"kind": "gate", "branch": "feat/x"}),
        ):
            self.put(path, text)
            self.assertEqual(runs.look(self.store, [])["locks"], {name_of("g") + ".lock": {"is_held": False, "said": expected}}, text)

    def test_an_id_of_a_worktree_is_the_same_wherever_it_is_made(self):
        link = os.path.join(self.tmp, "link")
        os.symlink(self.home, link)
        self.assertEqual(runs.worktree_id(link), work._worktree_id(self.home))
        self.assertRegex(runs.worktree_id(link), r"\A[0-9a-f]{16}\Z")

    def test_every_command_says_what_it_is(self):
        for name, kind in ((name_of("i"), "implement"), (name_of("a"), "architect")):
            with work._running(self.store, name):
                self.assertEqual(self.said(name)["kind"], kind)

        name, seen = name_of("a", "2"), []
        request = backends.RunRequest("Why?", self.tmp, {}, None, None, None)
        with mock.patch.object(align.proc, "stream", lambda *_, **__: seen.append(self.said(name))):
            align._talk(self.store, name, ["claude"], {}, request, (60, 60))
        self.assertEqual([(one["kind"], one["worktree_id"]) for one in seen], [("align", runs.worktree_id(self.tmp))])


class Look(sup.TempCase):
    def setUp(self):
        super().setUp()
        self.store = receipts.Store("a/b")

    def test_nothing_is_made_for_a_look(self):
        self.assertEqual(runs.look(self.store, []), {"locks": {}, "logs": {}})
        self.assertEqual(os.listdir(self.state), [])

    def test_held_left_and_written(self):
        self.store._make()
        held, left, tree = name_of("s"), name_of("g", "2"), "wt-" + TREE
        for name in (held, left, tree):
            self.put(os.path.join(self.store.runs, name + ".lock"), "")
        self.put(os.path.join(self.store.runs, "other.txt"), "")
        handle = open(os.path.join(self.store.runs, held + ".lock"), "rb")
        self.addCleanup(handle.close)
        fcntl.flock(handle, fcntl.LOCK_EX)
        for name in (held, name_of("i")):
            os.utime(self.put(os.path.join(self.store.logs, name + ".log"), "x"), ns=(7 * SEC, 7 * SEC))
        before = sup.tree_hash(self.state)
        looked = runs.look(self.store, [{"run_id": name_of("i")}, {"run_id": name_of("i", "3")}])
        self.assertEqual({name: one["is_held"] for name, one in looked["locks"].items()}, {held + ".lock": True, left + ".lock": False, tree + ".lock": False})
        self.assertEqual(looked["logs"], {held: 7 * SEC, name_of("i"): 7 * SEC}, "also that of a run whose own lock is gone")
        self.assertEqual(sup.tree_hash(self.state), before)

    def test_a_lock_that_goes_while_it_is_looked_at_tells_of_no_crash(self):
        """A run deletes it while it holds it. Whoever had listed it before finds neither the file nor a holder."""
        self.store._make()
        with mock.patch.object(receipts, "_listed", return_value=[name_of("s") + ".lock"]):
            self.assertEqual(runs.look(self.store, [])["locks"], {})


class Live(sup.TempCase):
    """Which runs go on, by what was read at one moment."""

    def setUp(self):
        super().setUp()
        self.store, self.history = receipts.Store("a/b"), sup.History()

    def live(self, *locks, logs=None, records=(), links=(), now=NOW):
        """`locks` are (name, whether it is held, what was said there)."""
        looked = {"locks": {name + ".lock": {"is_held": is_held, "said": said} for name, is_held, said in locks}, "logs": logs or {}}
        ledger = receipts.Ledger(self.history.receipts, [], self.history.states)
        return runs.live(self.store, ledger, list(records), list(links), looked, now)

    def states(self, *locks, **more):
        return [(row["run_id"], row["state"]) for row in self.live(*locks, **more)]

    def test_a_review_until_its_receipt_is_there(self):
        run = self.history.start(sup.subject(1), mode="delta", backend="codex")
        [row] = self.live((run["id"], True, {}), now=10 * SEC + 1)
        self.assertEqual(row, {
            "run_id": run["id"], "kind": "review", "state": "running", "source": "cli", "backend": "codex", "mode": "delta", "gate_id": None, "scope": None,
            "branch": "feat/x", "head_sha": sup.oid(1001), "worktree_id": None, "started_ns": 1, "last_output_ns": None, "elapsed_sec": 10, "quiet_sec": 10,
            "log_path": None})
        self.assertEqual(self.states((run["id"], False, {})), [(run["id"], "crashed")])
        self.assertEqual(self.states(), [], "without its lock nothing says that it was ever here")
        self.history.review(sup.subject(1), run_id=run["id"])
        for is_held in (True, False):
            self.assertEqual(self.states((run["id"], is_held, {})), [], "it is over, although its lock is there for a moment more")

    def test_a_report_of_the_host_is_waited_for(self):
        run = self.history.start(sup.subject(1), source="host")
        [row] = self.live()
        self.assertEqual((row["run_id"], row["state"], row["backend"], row["quiet_sec"]), (run["id"], "waiting", "host", None))
        self.history.states[run["id"]] = "abandoned"
        self.assertEqual(self.live(), [], "its time is over")

    def test_how_long_a_run_may_be_silent(self):
        self.assertLess(runs.QUIET_SEC, runs.STALLED_SEC)
        for silent, state, of_gate in (
            (0, "running", "running"), (runs.QUIET_SEC - 1, "running", "running"), (runs.QUIET_SEC, "quiet", "quiet"),
            (runs.STALLED_SEC - 1, "quiet", "quiet"), (runs.STALLED_SEC, "stalled", "quiet"),
        ):
            for kind, expected in (("architect", state), ("align", state), ("gate", of_gate)):
                name = name_of(kind[0])
                [row] = self.live((name, True, {"kind": kind, "started_ns": NOW - silent * SEC}))
                self.assertEqual((row["kind"], row["state"], row["quiet_sec"]), (kind, expected, silent), (kind, silent))
                [row] = self.live((name, True, {"kind": kind, "started_ns": NOW - 5000 * SEC}), logs={name: NOW - silent * SEC})
                self.assertEqual((row["state"], row["quiet_sec"], row["elapsed_sec"]), (expected, silent, 5000), "its log counts, and not when it began")
                self.assertEqual(row["log_path"], os.path.join(self.store.logs, name + ".log"))

    def test_what_nobody_knows_is_not_made_up(self):
        """A lock of a version that wrote no note, and a clock that was set back."""
        [row] = self.live((name_of("a"), True, {}))
        self.assertEqual((row["kind"], row["state"], row["started_ns"], row["elapsed_sec"], row["quiet_sec"]), ("architect", "running", None, None, None))
        [row] = self.live((name_of("g"), True, {"kind": "gate", "started_ns": NOW + 9 * SEC}))
        self.assertEqual((row["state"], row["elapsed_sec"], row["quiet_sec"]), ("running", 0, 0))
        self.assertEqual(self.live(("wt-" + TREE, True, {}), ("s-1", True, {})), [], "neither is the lock of a run")

    def record(self, digit="a", ago=60, **more):
        return dict({"run_id": name_of("i", digit), "worktree_id": TREE, "started_ns": NOW - ago * SEC}, **more)

    def test_an_implement_run_goes_on_then_finishes_and_is_over(self):
        tree, begun = ("wt-" + TREE, True, {}), self.record()
        name, done = begun["run_id"], dict(begun, cleanup="confirmed")
        link = {"run_id": name, "branch": "feat/x", "worktree_id": TREE, "created_ns": NOW - 61 * SEC}
        [row] = self.live(tree, (name, True, {"kind": "implement"}), records=[begun], links=[link])
        self.assertEqual((row["run_id"], row["kind"], row["state"], row["branch"], row["worktree_id"], row["elapsed_sec"]),
                         (name, "implement", "running", "feat/x", TREE, 60))
        self.assertEqual(self.states(tree, records=[done], links=[link]), [(name, "finishing")], "Claude has ended, and its receipt is still to come")
        self.assertEqual(self.states(("wt-" + TREE, False, {}), records=[done]), [(name, "crashed")], "nobody is there any more to write one")
        self.assertEqual(self.states(tree, (name, False, {}), records=[begun]), [(name, "crashed")], "it was killed, and somebody else is there by now")

    def test_one_with_a_receipt_does_not_come_back_by_its_record(self):
        """The record is deleted only after the receipt was written, and the worktree is held until then. It stays when something may still run."""
        for cleanup in ("confirmed", "unconfirmed"):
            self.history = sup.History()
            done = self.record(cleanup=cleanup)
            self.assertEqual(self.states(("wt-" + TREE, True, {}), records=[done]), [(done["run_id"], "finishing")])
            self.history.implement("src/a.py", worktree_id=TREE, run_id=done["run_id"])
            for is_held in (True, False):
                self.assertEqual(self.states(("wt-" + TREE, is_held, {}), records=[done]), [], (cleanup, is_held))
            self.assertEqual(self.states(("wt-" + TREE, True, {}), (done["run_id"], True, {}), records=[done]), [])

    def test_a_record_that_a_crash_has_left_is_not_taken_for_the_run_that_follows(self):
        """A new run holds the worktree while it makes itself ready, and deletes the old record only when it begins."""
        tree, old = ("wt-" + TREE, True, {}), self.record("a", 900)
        self.assertEqual(self.states(tree, records=[old]), [(old["run_id"], "crashed")], "it does not say how Claude has ended")
        old, new = dict(old, cleanup="confirmed"), self.record("b", 60, cleanup="confirmed")
        self.assertEqual(self.states(tree, records=[new, old]), [(old["run_id"], "crashed"), (new["run_id"], "finishing")], "the oldest first")
        self.history.implement("src/a.py", worktree_id=TREE, run_id=new["run_id"])
        self.assertEqual(self.states(tree, records=[new, old]), [(old["run_id"], "crashed")], "that the last one is over makes no other the last")
        elsewhere = self.record("c", 30, worktree_id="2" * 16, cleanup="confirmed")
        self.assertEqual(self.states(tree, records=[elsewhere]), [(elsewhere["run_id"], "crashed")], "another worktree is held")

    def test_the_same_with_the_files_that_implement_writes(self):
        name, lock = name_of("i"), os.path.join(self.store.runs, "wt-%s.lock" % TREE)

        def states():
            corrupt, records = [], work_ops.load_work_runs(self.store, [])
            found = runs.live(self.store, self.store.load(), records, work_ops.load_impl_links(self.store, corrupt), runs.look(self.store, records), base.now_ns())
            return [(row["run_id"], row["state"], row["branch"]) for row in found]

        record = {"schema_version": 1, "run_id": name, "worktree_id": TREE, "worktree_path": self.tmp, "contract_sha256": "b" * 64, "pre_state": {},
                  "session_id": None, "started_ns": base.now_ns()}
        with self.store.locked(path=lock, busy="somebody is there"):
            with work._running(self.store, name):
                work_ops.save_impl_link(self.store, name, "feat/x", TREE, base.now_ns())
                work_ops.save_work_run(self.store, name, record)
                self.assertEqual(states(), [(name, "running", "feat/x")])
                work_ops.save_work_run(self.store, name, dict(record, cleanup="confirmed"))
            self.assertEqual(states(), [(name, "finishing", "feat/x")])
            self.store.append("implement", None, IMPLEMENT, receipt_id=name)
            self.assertTrue(os.path.isfile(work_ops.work_run_path(self.store, name)), "its record is still there")
            self.assertEqual(states(), [])
            work_ops.delete_work_run(self.store, name)
            self.assertEqual(states(), [])
        self.assertEqual(states(), [])


class Gate(sup.RepoCase):
    def test_a_gate_says_which_it_is_while_it_runs(self):
        said = os.path.join(self.tmp, "said")
        self.ok("gate", "--id", "look", "--", "sh", "-c", "cat '%s'/repos/*/runs/g-*.lock > '%s'" % (self.state, said))
        with open(said, "rb") as handle:
            found = base.parse_json(handle.read())
        self.assertGreater(found.pop("started_ns"), 0)
        self.assertEqual(found, {"kind": "gate", "gate_id": "look", "scope": "head", "branch": "feat/x", "worktree_id": runs.worktree_id(self.repo)})


if __name__ == "__main__":
    unittest.main()
