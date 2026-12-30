import sys; sys.dont_write_bytecode = True
import fcntl
import json
import os
import signal
import stat
import subprocess
import threading
import time
import unittest
from unittest import mock

from _support import CLI, REASON, TempCase, subject, tree_hash

from ahoo_swarm import base, receipts
from ahoo_swarm.receipts import Store

BROKEN = {"action": "armed", "target_ref": "refs/heads/main", "reason": REASON}
# Starts a run in another process, says so, and stays until it is killed.
OWNER = """
import sys
sys.path.insert(0, sys.argv[1])
from ahoo_swarm.receipts import Store
import json, time
about, body, cap = json.loads(sys.argv[3])
def check(ledger):
    if len(ledger.of("started")) >= cap:
        raise SystemExit(21)
run = Store(sys.argv[4]).admit(sys.argv[2], about, body, check)
print("in", flush=True)
time.sleep(60)
"""


def started(source="cli", seconds=600):
    return {
        "source": source, "mode": "blind", "backend": "claude" if source == "cli" else "host", "destination": "anthropic:api" if source == "cli" else "host",
        "authors": ["human"], "declared_risk": "routine", "effective_risk": "routine", "requested_model": None, "requested_effort": None,
        "timeout_sec": 600, "deadline_ns": time.time_ns() + seconds * 10**9, "view_path": "/v", "view_token_sha256": "0" * 64, "input_sha256": {}, "prior_uids": [],
    }


class Files(TempCase):
    def setUp(self):
        super().setUp()
        self.store = Store("a/b")

    def write(self, **more):
        return self.store.append("main_broken", None, dict(BROKEN, **more))

    def test_nothing_is_made_before_something_is_written(self):
        self.assertEqual(self.store.load().receipts, [])
        self.assertEqual(os.listdir(self.state), [])

    def test_a_receipt_is_private_and_stays_as_it_is(self):
        path = self.write()
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode), 0o700)
        with self.assertRaises(FileExistsError):
            base.durable_write(os.path.dirname(path), os.path.basename(path), b"other")
        self.assertEqual(len(os.listdir(os.path.dirname(path))), 1, "no temporary file is left")
        receipt = self.store.load().receipts[0]
        self.assertEqual((receipt["repo_id"], receipt["body"], receipt["state_overridden"]), ("a/b", BROKEN, True))
        self.assertRegex(os.path.basename(path), r"\A\d{20}-main_broken-m-[0-9a-f]{16}\.json\Z")

    def test_a_clock_that_was_set_back_changes_no_order(self):
        with mock.patch.object(base, "now_ns", side_effect=[5000, 3000, 3000, 1, 1, 1]):
            for number in range(3):
                self.write(reason="the reason number %d" % number)
        found = self.store.load().receipts
        self.assertEqual([r["created_ns"] for r in found], [5000, 5001, 5002])
        self.assertEqual([r["body"]["reason"][-1] for r in found], ["0", "1", "2"])

    def test_what_is_wrong_with_a_file_is_told(self):
        def spoil(change, rename=lambda name: name):
            path = self.write()
            with open(path, encoding="utf-8") as handle:
                text = change(handle.read())
            os.unlink(path)
            self.put(os.path.join(os.path.dirname(path), rename(os.path.basename(path))), text)
            found = self.store.load()
            self.assertEqual((len(found.receipts), len(found.corrupt)), (0, 1))
            os.unlink(os.path.join(os.path.dirname(path), rename(os.path.basename(path))))
            return found.corrupt[0]

        def with_digest(text, **more):
            receipt = dict(json.loads(text), **more)
            return json.dumps(dict(receipt, digest=receipts.digest_of(receipt)))

        self.assertIn("Unterminated", spoil(lambda text: text[:20]))
        self.assertIn("digest", spoil(lambda text: text.replace("looked", "peeked")))
        self.assertIn("unknown key", spoil(lambda text: with_digest(text, more=1)))
        self.assertIn("name of another", spoil(lambda text: text, lambda name: "0" + str(int(name[1]) ^ 1) + name[2:]))
        self.assertIn("another repository", spoil(lambda text: with_digest(text, repo_id="c/d")))
        self.assertIn("update the plugin", spoil(lambda text: with_digest(text, schema_version=2)))

    def test_what_is_no_receipt_is_left_alone(self):
        path = self.write()
        self.put(os.path.join(os.path.dirname(path), ".tmp-1"), "half")
        self.put(os.path.join(os.path.dirname(path), ".DS_Store"), "x")
        self.assertEqual((len(self.store.load().receipts), self.store.load().corrupt), (1, []))

    def test_a_directory_that_others_can_reach_is_refused(self):
        path = self.write()
        os.chmod(os.path.dirname(path), 0o755)
        self.assertRaisesCode("state_unwritable", self.write)
        self.assertRaisesCode("state_unwritable", self.store.load)
        os.chmod(os.path.dirname(path), 0o700)
        os.chmod(self.state, 0o777)
        self.assertRaisesCode("state_unwritable", self.write)
        os.chmod(self.state, 0o700)
        os.chmod(os.path.join(self.state, "repos"), 0o500)
        self.assertRaisesCode("state_unwritable", Store("c/d").append, "main_broken", None, BROKEN)
        os.chmod(os.path.join(self.state, "repos"), 0o700)

    def test_two_repositories_do_not_meet(self):
        self.write()
        self.assertEqual(Store("a-b").load().receipts, [])
        self.assertNotEqual(Store("a-b").folder, self.store.folder)

    def test_a_lock_that_is_held_is_waited_for_and_then_given_up(self):
        self.write()
        with self.store.locked(), mock.patch.object(receipts, "LOCK_SECONDS", 0.2):
            self.assertRaisesCode("state_locked", self.write)
            self.assertRaisesCode("state_locked", self.store.load)

    def test_nobody_writes_while_somebody_reads(self):
        """Else a run could end between the look at the files and the look at who is alive, and its findings would be lost."""
        self.write()
        free, names = [], Store._names

        def look(store):
            for how in (fcntl.LOCK_EX, fcntl.LOCK_SH):
                with open(store.lock, "rb") as handle:
                    try:
                        fcntl.flock(handle, how | fcntl.LOCK_NB)
                        free.append(True)
                    except BlockingIOError:
                        free.append(False)
            return names(store)

        with mock.patch.object(Store, "_names", look):
            self.assertEqual(len(self.store.load().receipts), 1)
        self.assertEqual(free, [False, True], "another reader does not wait")

    def test_a_check_sees_what_is_there_below_the_lock_that_it_holds(self):
        self.write()
        seen = []
        self.store.append("main_broken", None, BROKEN, check=lambda ledger: seen.append(len(ledger.receipts)))
        self.assertEqual((seen, len(self.store.load().receipts)), ([1], 2))

    def test_without_a_state_directory_it_goes_below_the_home_of_the_account(self):
        del os.environ["AHOO_SWARM_STATE_DIR"]
        self.assertEqual(Store("a/b").root, os.path.join(base.account_home(), ".local", "state", "ahoo-swarm"))
        self.assertNotIn(self.home, Store("a/b").root)

    def test_one_that_is_set_and_empty_does_not_lead_to_the_home(self):
        """Somebody wanted the receipts elsewhere, and what was to say where went wrong."""
        for value in ("", " ", "\t\n"):
            os.environ["AHOO_SWARM_STATE_DIR"] = value
            for call in (base.state_root, lambda: Store("a/b")):
                self.assertIn("set but empty", str(self.assertRaisesCode("state_unwritable", call)), repr(value))

    def test_an_update_of_the_plugin_does_not_show_in_the_receipts_of_a_run(self):
        plugin = os.path.join(self.tmp, "plugin")
        self.addCleanup(base.cli_version.cache_clear)
        base.cli_version.cache_clear()
        with mock.patch.object(base, "PLUGIN_DIR", plugin):
            for version in ("1.0.0+old", "1.0.0+new"):
                self.put("plugin/.antigravity-plugin/plugin.json", json.dumps({"version": version}))
                self.write()
        self.assertEqual([receipt["cli_version"] for receipt in self.store.load().receipts], ["1.0.0+old"] * 2)


class Runs(TempCase):
    def own(self, number, cap=8, seconds=600, repo="a/b"):
        """Another process that starts a run and keeps it."""
        run_id = "s-%016x" % number
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", OWNER, os.path.dirname(CLI), run_id, json.dumps([subject(), started(seconds=seconds), cap]), repo],
            stdout=subprocess.PIPE, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return run_id, child

    def state_of(self, run_id):
        return Store("a/b").load().states[run_id]

    def test_a_run_that_was_killed_holds_nothing_and_still_counts(self):
        run_id, child = self.own(1)
        self.assertEqual(child.stdout.readline(), b"in\n")
        self.assertEqual(self.state_of(run_id), "running")
        child.send_signal(signal.SIGKILL)
        child.wait()
        self.assertEqual(self.state_of(run_id), "abandoned")
        self.assertEqual(len(Store("a/b").load().of("started")), 1)

    def test_a_run_past_its_deadline_goes_on_while_somebody_holds_its_lock(self):
        run_id, child = self.own(1, seconds=-1)
        child.stdout.readline()
        self.assertEqual(self.state_of(run_id), "running", "the computer slept, and the reviewer still writes")
        child.kill()
        child.wait()
        self.assertEqual(self.state_of(run_id), "abandoned")

    def test_of_two_that_want_the_last_place_one_gets_it(self):
        store = Store("a/b")
        store.admit("s-" + "f" * 16, subject(), started(), lambda ledger: None).release()
        children = [self.own(number, cap=2)[1] for number in (1, 2, 3)]
        answers = sorted(child.stdout.readline() for child in children)
        self.assertEqual(answers, [b"", b"", b"in\n"])
        self.assertEqual(len(store.load().of("started")), 2)

    def test_the_host_has_no_process_and_only_a_deadline(self):
        store = Store("a/b")
        store.admit("s-" + "1" * 16, subject(), started("host"), lambda ledger: None)
        store.admit("s-" + "2" * 16, subject(), started("host", -1), lambda ledger: None)
        self.assertEqual(sorted(store.load().states.values()), ["abandoned", "running"])

    def test_the_runs_of_all_repositories(self):
        self.assertEqual(receipts.active_runs(self.state), 0)
        self.assertEqual(receipts.active_runs(os.path.join(self.tmp, "nowhere")), 0)
        self.assertEqual(os.listdir(self.state), [], "to look makes nothing")
        children = [self.own(number, repo=repo)[1] for number, repo in ((1, "a/b"), (2, "c/d"), (3, "c/d"))]
        for child in children:
            self.assertEqual(child.stdout.readline(), b"in\n")
        Store("e/f").admit("s-" + "e" * 16, subject(), started("host"), lambda ledger: None)
        Store("e/f").admit("s-" + "f" * 16, subject(), started(), lambda ledger: None).release()
        self.put(os.path.join(self.state, "repos", ".DS_Store"), "x")
        before = tree_hash(self.state)
        self.assertEqual(receipts.active_runs(self.state), 3, "neither the host, which has no process, nor a run that is over")
        self.assertEqual(tree_hash(self.state), before)
        children[1].kill()
        children[1].wait()
        self.assertEqual(receipts.active_runs(self.state), 2)
        os.chmod(os.path.join(self.state, "repos"), 0)
        self.assertRaisesCode("state_unwritable", receipts.active_runs, self.state)
        os.chmod(os.path.join(self.state, "repos"), 0o700)

    def test_who_counts_the_runs_keeps_none_out(self):
        """Another command tries the lock of a run right when that is made, and holds it for a moment."""
        store, run_id = Store("a/b"), "s-" + "1" * 16
        store.append("main_broken", None, BROKEN)
        descriptor = receipts._open_lock(os.path.join(store.runs, run_id + ".lock"))
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        timer = threading.Timer(0.3, os.close, (descriptor,))
        timer.start()
        run = store.admit(run_id, subject(), started(), lambda ledger: None)
        timer.join()
        self.assertEqual(self.state_of(run_id), "running")
        run.release()

    def test_a_check_that_refuses_writes_nothing(self):
        def refuse(ledger):
            raise base.SwarmError("run_cap", "no")

        store = Store("a/b")
        self.assertRaisesCode("run_cap", store.admit, "s-" + "1" * 16, subject(), started(), refuse)
        self.assertEqual(store.load().receipts, [])


if __name__ == "__main__":
    unittest.main()
