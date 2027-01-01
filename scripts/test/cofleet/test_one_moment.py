import sys; sys.dont_write_bytecode = True
import contextlib
import fcntl
import os
import threading
import time
import unittest
from unittest import mock

import _support as sup
from cofleet import base, config, dashboard, gitio, outcome, receipts, runs, work, work_ops

BROKEN = {"action": "armed", "target_ref": "refs/heads/main", "reason": sup.REASON}
# Every function that reads something of a repository from the disk.
READERS = ((receipts.Store, "_load_unlocked"), (outcome, "_load_unlocked"), (runs, "look"), (work_ops, "load_work_runs"), (work_ops, "load_impl_links"),
           (work_ops, "load_design_links"))


class OneMoment(sup.RepoCase):
    """The receipts, the locks and the links are of one moment, or a run that ends meanwhile would be there twice, or not at all."""

    def setUp(self):
        super().setUp()
        self.store = receipts.Store(sup.REPO_ID)
        self.run_id, self.tree = "i-" + "1" * 16, runs.worktree_id(self.repo)

    def is_free(self):
        """Whether somebody could write a receipt now."""
        with open(self.store.lock, "rb") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                return False

    @contextlib.contextmanager
    def watched(self, seen):
        """Each call of one of the READERS says in `seen` whether the receipts were free then."""
        def watch(owner, name):
            own = getattr(owner, name)

            def read(*given, **more):
                seen.append(("%s.%s" % (owner.__name__.split(".")[-1], name), self.is_free()))
                return own(*given, **more)

            return mock.patch.object(owner, name, read)

        with contextlib.ExitStack() as stack:
            for owner, name in READERS:
                stack.enter_context(watch(owner, name))
            yield

    def examine(self):
        return dashboard.examine(gitio.open_repo(self.repo), self.store, config.load_user_config())

    def finishing(self):
        """An `implement` run of which Claude has ended, and whose receipt is still to come."""
        work_ops.save_work_run(self.store, self.run_id, {
            "schema_version": 1, "run_id": self.run_id, "worktree_id": self.tree, "worktree_path": self.repo, "contract_sha256": "b" * 64, "pre_state": {},
            "session_id": None, "started_ns": base.now_ns(), "cleanup": "confirmed"})
        handle = open(self.put(os.path.join(self.store.runs, "wt-%s.lock" % self.tree), ""), "rb")
        self.addCleanup(handle.close)
        fcntl.flock(handle, fcntl.LOCK_EX)

    def end(self):
        """It writes its receipt. Its record is deleted only after that."""
        self.store.append("implement", None, {
            "backend": "claude", "destination": "anthropic:signed-in", "requested_model": None, "requested_effort": None, "observed_model": None,
            "observed_effort": None, "timeout_sec": 60, "outcome": "ok", "reasons": [], "session_id": None, "continued_from": None, "continuation_index": 0,
            "contract_sha256": "b" * 64, "worktree_id": self.tree, "scope_violated": False, "violating_paths": [], "changed_paths": ["src/app.py"],
            "applied_operations": [], "cost_usd": 1.0, "usage": None, "duration_ms": 1, "cleanup": "confirmed", "log_path": None}, receipt_id=self.run_id)

    def states(self):
        return [(row["run_id"], row["state"]) for row in dashboard.live(self.store)["runs"]]

    def test_all_of_it_is_read_below_one_lock_and_only_once(self):
        self.store.append("main_broken", None, BROKEN)
        for name in ("one", "two"):
            self.git("worktree", "add", "-q", "-b", "feat/" + name, os.path.join(self.tmp, name), "feat/x")
        taken, locked = [], receipts.Store.locked

        def lock(store, *given, **more):
            taken.append(given)
            return locked(store, *given, **more)

        for look in (self.examine, lambda: dashboard.live(self.store)):
            seen, taken[:] = [], []
            with self.watched(seen), mock.patch.object(receipts.Store, "locked", lock):
                look()
            self.assertEqual(taken, [(fcntl.LOCK_SH,)], "one lock, and not one for each part")
            self.assertEqual({is_free for _, is_free in seen}, {False})
            self.assertEqual(sorted(name for name, _ in seen), sorted([
                "Store._load_unlocked", "outcome._load_unlocked", "runs.look", "work_ops.load_work_runs", "work_ops.load_work_runs",
                "work_ops.load_impl_links", "work_ops.load_design_links"]), "however many worktrees there are")
        self.assertTrue(self.is_free(), "and afterwards it is let go")

    def test_a_run_that_writes_its_receipt_meanwhile_is_there_once(self):
        self.store.append("main_broken", None, BROKEN)
        self.finishing()
        writer, look = threading.Thread(target=self.end), runs.look

        def slowly(*given):
            writer.start()
            time.sleep(0.3)
            return look(*given)

        with mock.patch.object(runs, "look", slowly):
            found = self.states()
        writer.join(30)
        self.assertEqual(found, [(self.run_id, "finishing")], "the receipt had to wait")
        self.assertEqual(len(self.store.load().of("implement")), 1)
        self.assertTrue(os.path.isfile(work_ops.work_run_path(self.store, self.run_id)))
        self.assertEqual(self.states(), [], "now it is over, and its record brings it back no more")
        [lane] = self.examine()["lanes"]
        self.assertEqual((lane["runs"], lane["stage"]), ([], "running"), "the worktree is held until the record is gone too")

    def test_a_run_says_how_it_has_ended_before_it_lets_go(self):
        """Its lock may go between two looks, for that needs no lock of the receipts. So its record is read after the locks."""
        self.store.append("main_broken", None, BROKEN)
        self.finishing()
        record = work_ops.load_work_runs(self.store)[0]
        begun, look = {key: value for key, value in record.items() if key != "cleanup"}, runs.look
        work_ops.save_work_run(self.store, self.run_id, begun)

        def ends(*given):
            work_ops.save_work_run(self.store, self.run_id, record)
            return look(*given)

        with mock.patch.object(runs, "look", ends):
            self.assertEqual(self.states(), [(self.run_id, "finishing")], "and not as one that crashed")

    def test_the_first_writer_comes_while_nobody_could_hold_a_lock(self):
        """Without the file of the lock there is nothing to hold, and nothing to read. Once it is there, half of what was read may be older."""
        own, seen = receipts.Store._load_unlocked, []

        def load(store):
            found = own(store)
            seen.append(os.path.lexists(store.lock))
            if len(seen) == 1:
                receipts.Store(sup.REPO_ID).append("main_broken", None, BROKEN)
            return found

        with mock.patch.object(receipts.Store, "_load_unlocked", load):
            found = dashboard._observe(self.store)
        self.assertEqual((seen, len(found.ledger.receipts)), ([False, True], 1))
        with mock.patch.object(dashboard, "_read", wraps=dashboard._read) as read:
            dashboard._observe(self.store)
            self.assertEqual(read.call_count, 1, "with a lock one look is enough")

    def test_a_look_makes_no_lock_and_waits_for_who_writes(self):
        dashboard._observe(self.store)
        with self.store.shared_locked():
            self.assertEqual(os.listdir(self.state), [])
        self.store.append("main_broken", None, BROKEN)
        with self.store.shared_locked():
            self.assertFalse(self.is_free())
            with self.store.shared_locked():
                self.assertEqual(len(self.store.load(is_locked=True).receipts), 1, "others may read as well")
                self.assertEqual(outcome.load_delivery(self.store, is_locked=True).receipts, [])
        with self.store.locked(), mock.patch.object(receipts, "LOCK_SECONDS", 0.2):
            self.assertRaisesCode("state_locked", dashboard._observe, self.store)
            self.assertEqual(len(self.store.load(is_locked=True).receipts), 1, "who holds it already does not wait for itself")

    def test_the_lock_of_a_run_is_noted_below_the_lock_of_the_receipts(self):
        """So whoever looks sees no run that has not said yet what it is."""
        seen, note = [], runs.note

        def noted(*given, **more):
            seen.append(self.is_free())
            return note(*given, **more)

        with mock.patch.object(runs, "note", noted), work._running(self.store, self.run_id):
            self.assertEqual(self.states(), [(self.run_id, "running")])
        self.assertEqual(seen, [False])


if __name__ == "__main__":
    unittest.main()
