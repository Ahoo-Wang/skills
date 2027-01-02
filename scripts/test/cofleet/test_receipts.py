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

import _support
from _support import CLI, REASON, TempCase, finding, gap, oid, report, subject, tree_hash

from cofleet import base, policy, receipts, review
from cofleet.receipts import Store

COMPOSED, APART = "src/caf\u00e9.py", "src/cafe\u0301.py"  # one name, as a report spells it and as a Mac may have written it

BROKEN = {"action": "armed", "target_ref": "refs/heads/main", "reason": REASON}
# Starts a run in another process, says so, and stays until it is killed.
OWNER = """
import sys
sys.path.insert(0, sys.argv[1])
from cofleet.receipts import Store
import json, time
about, body, cap = json.loads(sys.argv[3])
def check(ledger):
    if len(ledger.of("started")) >= cap:
        raise SystemExit(21)
run = Store(sys.argv[4]).admit(sys.argv[2], about, body, check)
print("in", flush=True)
time.sleep(60)
"""
# Begins and ends many runs beside others that do the same, and says how often the file of its run was not the one that it held.
CHURN = """
import sys
sys.path.insert(0, sys.argv[1])
from cofleet import base
from cofleet.receipts import Store
import os, time
store, wrong = Store("a/b"), 0
for _ in range(int(sys.argv[2])):
    with store.locked():
        run = store.begin(base.new_id("g"))
    time.sleep(0.01)
    try:
        wrong += not os.path.samestat(os.stat(run.lock), os.fstat(run.descriptor))
    except FileNotFoundError:
        wrong += 1
    run.release()
print(wrong)
"""


class History(_support.History):
    """One in which a single run can say by which `rules` it is: True for those of today, False for those from before."""

    def review(self, about, *given, rules=None, **more):
        usual, self.is_strict = self.is_strict, self.is_strict if rules is None else rules
        try:
            return super().review(about, *given, **more)
        finally:
            self.is_strict = usual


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
        del os.environ["COFLEET_STATE_DIR"]
        self.assertEqual(Store("a/b").root, os.path.join(base.account_home(), ".local", "state", "cofleet"))
        self.assertNotIn(self.home, Store("a/b").root)

    def test_one_that_is_set_and_empty_does_not_lead_to_the_home(self):
        """Somebody wanted the receipts elsewhere, and what was to say where went wrong."""
        for value in ("", " ", "\t\n"):
            os.environ["COFLEET_STATE_DIR"] = value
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


class Attribution(TempCase):
    """Of which family a review counts, whatever an older version has written into its receipt."""

    def test_a_review_is_loaded_with_the_family_that_its_model_speaks_for(self):
        store = Store("a/b")
        for source, family, model, expected in (
            ("cli", "claude", "gpt-5", "other"), ("cli", "openai", "claude-opus-5-6", "other"), ("cli", "openai", "codestral-2508", "other"),
            ("cli", "claude", "chatglm3-6b", "other"), ("cli", "claude", "claude-opus-5-6", "claude"), ("cli", "openai", "gpt-6.3-astra", "openai"),
            ("cli", "openai", "gpt-5", "openai"), ("cli", "claude", "my-custom-critic", "claude"), ("cli", "claude", None, "claude"),
            ("cli", "other", "glm-5", "other"), ("cli", "other", "claude-opus-5-6", "other"), ("host", "gemini", "a-model", "gemini"),
        ):
            made = History().review(subject(1), outcome="changes_requested", source=source, family=family, model=model, findings=[finding()])
            path = store.append("review", made["subject"], dict(
                made["body"], observed_effort=None, observed_reads=[], cost_usd=None, usage=None, duration_ms=1, cleanup="confirmed", log_path=None))
            with open(path, "rb") as handle:
                before = handle.read()
            written, ledger = json.loads(before), store.load()
            self.assertEqual((written["body"]["family"], ledger.corrupt), (family, []), (source, family, model))
            self.assertEqual(ledger.receipts[-1], dict(written, body=dict(written["body"], family=expected)), "nothing else of it is another")
            self.assertEqual([found["title"] for _, found in receipts.blocking(ledger.receipts[-1])], ["It breaks"], "what it found counts")
            with open(path, "rb") as handle:
                self.assertEqual(handle.read(), before, "the file stays as it was written")

    def test_a_known_name_counts_wherever_it_stands_and_an_unknown_one_says_nothing(self):
        for usual in ("claude", "openai"):
            for model in ("chatglm3-6b", "mixtral-8x7b", "codestral-2508", "mistral-large", "mistralai/Codestral-2508", "glm-5", "Qwen/QwQ-32B"):
                self.assertEqual(receipts.family_of(usual, model), "other", (usual, model))
            for model in ("my-custom-critic", "solo3", "gateway/a-model", "", None):
                self.assertEqual(receipts.family_of(usual, model), usual, (usual, model))
        for usual, model, family in (
            ("claude", "claude-opus-5-6", "claude"), ("claude", "openrouter/anthropic/claude-opus-5-6", "claude"), ("openai", "gpt-6.3-astra", "openai"),
            ("openai", "openai/gpt-5", "openai"), ("claude", "gpt-5", "other"), ("claude", "anthropic/gpt-5", "other"), ("openai", "openai/claude-sonnet-4-5", "other"),
        ):
            self.assertEqual(receipts.family_of(usual, model), family, (usual, model))


class RunCase(TempCase):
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


class Runs(RunCase):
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
        self.assertEqual((store.load().receipts, os.listdir(store.runs)), ([], []))


class Locks(RunCase):
    """The lock of a run is there for as long as the run, and that of a worktree for good."""

    def begin(self, store, run_id):
        with store.locked():
            return store.begin(run_id)

    def is_closed(self, descriptor):
        try:
            os.fstat(descriptor)
        except OSError:
            return True
        return False

    def test_the_lock_of_a_run_goes_with_it(self):
        store, run_id = Store("a/b"), "s-" + "1" * 16
        run = store.admit(run_id, subject(), started(), lambda ledger: None)
        descriptor = run.descriptor
        self.assertEqual(os.listdir(store.runs), [run_id + ".lock"])
        self.assertTrue(receipts._is_held(os.path.join(store.runs, run_id + ".lock")))
        self.assertTrue(os.path.isfile(run.receipt))
        run.release()
        self.assertTrue(self.is_closed(descriptor))
        self.assertEqual((run.descriptor, os.listdir(store.runs)), (None, []))
        self.assertEqual(self.state_of(run_id), "abandoned", "a lock that is not there is one that nobody holds")
        run.release()  # once more is no error, and closes nothing that is somebody else's by now

    def test_what_a_killed_run_has_left_goes_with_the_next_one_and_nothing_else_does(self):
        (killed, first), (alive, second) = self.own(1), self.own(2)
        for child in (first, second):
            self.assertEqual(child.stdout.readline(), b"in\n")
        first.kill()
        first.wait()
        store, own = Store("a/b"), "g-" + "5" * 16
        kept = ["wt-%s.lock" % ("0" * 16), "s-1.lock", "x-%s.lock" % ("0" * 16), "s-%s.lock.old" % ("0" * 16), "s-%s.json" % ("0" * 16), alive + ".lock"]
        left = [killed + ".lock"] + ["%s-%s.lock" % (kind, "7" * 16) for kind in "aig"]
        for name in {*kept, *left} - {alive + ".lock", killed + ".lock"}:
            self.put(os.path.join(store.runs, name), "")
        store.load()
        receipts.active_runs(self.state)
        self.assertEqual(set(os.listdir(store.runs)), {*kept, *left}, "who only looks deletes nothing")

        run = self.begin(store, own)
        self.assertEqual(set(os.listdir(store.runs)), {*kept, own + ".lock"})
        self.assertEqual((self.state_of(killed), self.state_of(alive)), ("abandoned", "running"))
        self.assertEqual(receipts.active_runs(self.state), 2)
        run.release()
        self.assertEqual(set(os.listdir(store.runs)), set(kept))

    def test_many_that_begin_and_end_at_once_each_keep_their_own_file(self):
        children = [subprocess.Popen([sys.executable, "-B", "-c", CHURN, os.path.dirname(CLI), "15"], stdout=subprocess.PIPE,
                                     env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1")) for _ in range(5)]
        for child in children:
            self.addCleanup(child.wait)
            self.addCleanup(child.kill)
        self.assertEqual([child.communicate(timeout=60)[0] for child in children], [b"0\n"] * len(children))
        self.assertEqual(os.listdir(Store("a/b").runs), [])

    def test_who_sweeps_is_not_taken_for_a_run(self):
        """It holds what it deletes for a moment, and somebody may count the runs just then."""
        store, seen, unlink = Store("a/b"), [], os.unlink
        store.append("main_broken", None, BROKEN)
        for digit in "12":
            self.put(os.path.join(store.runs, "s-%s.lock" % (digit * 16)), "")

        def look(path):
            seen.append((os.path.basename(path)[:3], receipts.active_runs(self.state)))
            unlink(path)

        with mock.patch.object(os, "unlink", look):
            run = self.begin(store, "g-" + "3" * 16)
        self.assertEqual(seen, [("s-1", 1), ("s-2", 1)], "only the one that begins")
        run.release()
        self.assertEqual(os.listdir(store.runs), [])

    def test_a_run_whose_start_cannot_be_written_leaves_nothing(self):
        store, begun, begin = Store("a/b"), [], Store.begin

        def watched(where, run_id):
            run = begin(where, run_id)
            begun.append((run, run.descriptor))
            return run

        full = base.SwarmError("state_unwritable", "the disk is full")
        with mock.patch.object(Store, "_write", side_effect=full), mock.patch.object(Store, "begin", watched):
            self.assertRaisesCode("state_unwritable", store.admit, "s-" + "1" * 16, subject(), started(), lambda ledger: None)
        [(run, descriptor)] = begun
        self.assertTrue(self.is_closed(descriptor))
        self.assertEqual((run.descriptor, os.listdir(store.runs)), (None, []))

    def test_a_lock_that_cannot_be_deleted_is_let_go_all_the_same(self):
        store = Store("a/b")
        run = self.begin(store, "i-" + "1" * 16)
        descriptor = run.descriptor
        with mock.patch.object(os, "unlink", side_effect=PermissionError):
            run.release()
        self.assertTrue(self.is_closed(descriptor))
        self.assertEqual((os.listdir(store.runs), receipts.active_runs(self.state)), (["i-%s.lock" % ("1" * 16)], 0))
        self.begin(store, "i-" + "2" * 16).release()
        self.assertEqual(os.listdir(store.runs), [], "a later run deletes it")

    def test_a_lock_that_cannot_be_made_lets_no_run_in(self):
        if not os.geteuid():
            self.skipTest("root may write everywhere")
        store = Store("a/b")
        store.append("main_broken", None, BROKEN)
        os.chmod(store.runs, 0o500)
        self.addCleanup(os.chmod, store.runs, 0o700)
        self.assertRaisesCode("state_unwritable", store.admit, "s-" + "1" * 16, subject(), started(), lambda ledger: None)
        self.assertEqual(store.load().of("started"), [])

    def test_the_lock_of_a_worktree_is_given_up_soon_and_stays(self):
        store = Store("a/b")
        path = os.path.join(store.runs, "wt-%s.lock" % ("1" * 16))
        about = {"path": path, "busy": "somebody works here"}
        with store.locked(**about):
            made = os.stat(path).st_ino
            begun = time.monotonic()
            error = self.assertRaisesCode("state_locked", store.locked(**about).__enter__)
            self.assertLess(time.monotonic() - begun, receipts.LOCK_SECONDS / 2)
            self.assertEqual((str(error), error.retryable), ("somebody works here", True))
            self.begin(store, "i-" + "2" * 16).release()  # the receipts are free all the while
            self.assertEqual(receipts.active_runs(self.state), 0, "it is no run")
        self.begin(store, "i-" + "3" * 16).release()
        self.assertEqual(os.listdir(store.runs), [os.path.basename(path)])
        with store.locked(**about):
            self.assertEqual(os.stat(path).st_ino, made, "the same file for every run, or two could hold one each")

    def test_a_look_at_the_lock_of_a_worktree_is_waited_for(self):
        store = Store("a/b")
        store.append("main_broken", None, BROKEN)
        path = os.path.join(store.runs, "wt-%s.lock" % ("1" * 16))
        descriptor = receipts._open_lock(path)
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        timer = threading.Timer(0.2, os.close, (descriptor,))
        timer.start()
        with store.locked(path=path, busy="somebody works here"):
            self.assertTrue(receipts._is_held(path))
        timer.join()


class FindingResolution(unittest.TestCase):
    def _raise_cli(self):
        history = History()
        raised = history.review(subject(1), outcome="changes_requested", findings=[finding()])
        uid = raised["body"]["finding_index"][0]["uid"]
        return history, raised, uid

    def test_parallel_open_beats_fixed_independent_of_completion_order(self):
        t2 = subject(2)
        for first_family, first_status, second_family, second_status in (
            ("claude", "open", "openai", "fixed"),
            ("openai", "fixed", "claude", "open"),
        ):
            history, raised, uid = self._raise_cli()
            r1 = history.review(t2, mode="delta", family=first_family,
                                outcome="changes_requested" if first_status == "open" else "approved",
                                dispositions={uid: first_status})
            r2 = history.review(t2, mode="delta", family=second_family,
                                outcome="changes_requested" if second_status == "open" else "approved",
                                dispositions={uid: second_status})
            expected_receipt = r1 if first_status == "open" else r2
            said, by = receipts.last_word(uid, raised, history.receipts)
            self.assertEqual((said, by["id"]), ("open", expected_receipt["id"]), (first_family, second_family))

    def test_parallel_withdrawn_beats_fixed_independent_of_completion_order(self):
        t2 = subject(2)
        for order in ((("claude", "withdrawn"), ("openai", "fixed")), (("openai", "fixed"), ("claude", "withdrawn"))):
            history, raised, uid = self._raise_cli()
            made = [history.review(t2, mode="delta", family=fam, dispositions={uid: status}) for fam, status in order]
            expected = made[0] if order[0][1] == "withdrawn" else made[1]
            said, by = receipts.last_word(uid, raised, history.receipts)
            self.assertEqual((said, by["id"]), ("withdrawn", expected["id"]), order)

    def test_same_family_retry_on_same_tree_supersedes_its_earlier_open(self):
        t2 = subject(2)
        history, raised, uid = self._raise_cli()
        history.review(t2, mode="delta", family="claude", dispositions={uid: "fixed"})
        history.review(t2, mode="delta", family="openai", outcome="changes_requested", dispositions={uid: "open"})
        self.assertEqual(receipts.last_word(uid, raised, history.receipts)[0], "open")
        r_fixed = history.review(t2, mode="delta", family="openai", dispositions={uid: "fixed"})
        self.assertEqual(receipts.last_word(uid, raised, history.receipts), ("fixed", r_fixed))

    def test_newer_tree_supersedes_older_tree_and_failed_or_host_runs_do_not_interfere(self):
        t2, t3 = subject(2), subject(3)
        history, raised, uid = self._raise_cli()
        history.review(t2, mode="delta", family="claude", outcome="changes_requested", dispositions={uid: "open"})
        history.review(t2, mode="delta", family="openai", dispositions={uid: "fixed"})
        self.assertEqual(receipts.last_word(uid, raised, history.receipts)[0], "open")
        r3 = history.review(t3, mode="delta", family="claude", dispositions={uid: "fixed"})
        history.review(t3, mode="delta", family="openai", outcome="timeout", dispositions={uid: "open"})
        history.review(t3, mode="delta", source="host", family="gemini", outcome="changes_requested", dispositions={uid: "open"})
        self.assertEqual(receipts.last_word(uid, raised, history.receipts), ("fixed", r3))

    def test_no_word_a_tie_and_a_return_to_an_earlier_tree(self):
        t2, t3 = subject(2), subject(3)
        history, raised, uid = self._raise_cli()
        self.assertEqual(receipts.last_word(uid, raised, history.receipts), (None, None))
        history.review(t2, mode="delta", family="claude", dispositions={uid: "fixed"})
        latest = history.review(t2, mode="delta", family="openai", dispositions={uid: "fixed"})
        self.assertEqual(receipts.last_word(uid, raised, history.receipts), ("fixed", latest), "of equal words the latest")
        still_open = history.review(t2, mode="delta", family="claude", outcome="changes_requested", dispositions={uid: "open"})
        fixed = history.review(t3, mode="delta", family="claude", dispositions={uid: "fixed"})
        self.assertEqual(receipts.last_word(uid, raised, history.receipts), ("fixed", fixed), "the later tree alone")
        history.review(t2, mode="delta", family="openai", dispositions={uid: "fixed"})
        self.assertEqual(receipts.last_word(uid, raised, history.receipts), ("open", still_open), "back on the tree where a family left it open")

    def _say(self, history, about, uid, family, status):
        return history.review(about, mode="delta", family=family, outcome="changes_requested" if status == "open" else "approved",
                              dispositions={uid: status})

    def _open_blocking(self, history, about):
        verdict = policy.evaluate(policy.Situation(about, history.receipts, history.states))
        return [hold.items for hold in verdict.holds if hold.code == "open_blocking"]

    def _assert_stays_open(self, history, raised, uid, expected, note):
        """The word is "open" and never the unknown one, it closes nothing although the file changed, and the change is held."""
        t2 = subject(2)
        said, by = receipts.last_word(uid, raised, history.receipts)
        self.assertEqual((said, by["id"]), ("open", expected["id"]), note)
        self.assertFalse(receipts.closes(said, "src/a.py", raised["subject"], by["subject"], t2), note)
        self.assertEqual(self._open_blocking(history, t2), [(uid,)], note)

    def test_an_unknown_word_alone_is_open(self):
        for unknown in ("deferred", "FIXED", ""):
            history, raised, uid = self._raise_cli()
            made = self._say(history, subject(2), uid, "claude", unknown)
            self._assert_stays_open(history, raised, uid, made, repr(unknown))

    def test_an_unknown_word_beats_fixed_independent_of_completion_order(self):
        for order in ((("claude", "deferred"), ("openai", "fixed")), (("openai", "fixed"), ("claude", "deferred"))):
            history, raised, uid = self._raise_cli()
            made = {status: self._say(history, subject(2), uid, family, status) for family, status in order}
            self._assert_stays_open(history, raised, uid, made["deferred"], order)

    def test_an_unknown_word_beside_open_is_open_independent_of_completion_order(self):
        for order in ((("claude", "deferred"), ("openai", "open")), (("openai", "open"), ("claude", "deferred"))):
            history, raised, uid = self._raise_cli()
            made = [self._say(history, subject(2), uid, family, status) for family, status in order]
            self._assert_stays_open(history, raised, uid, made[-1], order)  # both count as "open", and of equals the latest is given

    def test_only_fixed_and_withdrawn_close_a_finding_whose_file_changed(self):
        t1, t2 = subject(1), subject(2)
        for said, expected in (("fixed", True), ("withdrawn", True), ("open", False), ("deferred", False), ("", False), (None, False)):
            self.assertIs(receipts.closes(said, "src/a.py", t1, t2, t2), expected, repr(said))
        history, raised, uid = self._raise_cli()
        self._say(history, t2, uid, "claude", "fixed")
        self.assertEqual(self._open_blocking(history, t2), [], "the same history with a known word is let go")


class Closing(unittest.TestCase):
    """Who may close a finding, and by which run, since a delta run names CLOSING_RULES in its receipt."""

    def setUp(self):
        self.history = History(is_strict=True)

    def found(self, severity="high", family="claude", file="src/a.py"):
        """What a blind run has found in tree 1 (including legacy blocking=True medium receipts)."""
        self.raised = self.history.review(subject(1, files=(file, "logo.png")), outcome="changes_requested", family=family, source=self.source(family),
                                          findings=[finding(severity=severity, file=file)])
        self.raised["body"]["finding_index"][0]["blocking"] = True
        self.uid, self.files = self.raised["body"]["finding_index"][0]["uid"], (file, "logo.png")
        return self

    def source(self, family):
        return "host" if family == "gemini" else "cli"

    def say(self, family, status, tree=2, **more):
        return self.history.review(subject(tree, files=self.files), **dict({
            "mode": "delta", "family": family, "source": self.source(family), "outcome": "changes_requested" if status == "open" else "approved",
            "dispositions": {self.uid: status}}, **more))

    def word(self, *authors):
        return receipts.last_word(self.uid, self.raised, self.history.receipts, frozenset(authors))[0]

    def open_items(self, tree=2):
        """What `verify` holds the change for."""
        verdict = policy.evaluate(policy.Situation(subject(tree, files=self.files), self.history.receipts, self.history.states))
        return [uid for hold in verdict.holds if hold.code == "open_blocking" for uid in hold.items]

    def test_the_family_that_raised_it_closes_it_alone(self):
        for severity in ("critical", "high"):
            for status in ("fixed", "withdrawn"):
                for family in ("claude", "openai", "gemini"):
                    self.setUp()
                    self.found(severity, family).say(family, status)
                    self.assertEqual((self.word("claude", "openai", "gemini"), self.open_items()), (status, []), (severity, status, family))

    def test_another_family_alone_closes_nothing_serious_and_two_together_do(self):
        for severity in ("critical", "high"):
            for order in (("openai", "gemini"), ("gemini", "openai")):
                self.setUp()
                self.found(severity)
                for _ in range(2):
                    self.say(order[0], "fixed")
                    self.assertEqual((self.word(), self.open_items()), ("open", [self.uid]), "one family is one, however often it says so")
                self.say(order[1], "fixed")
                self.assertEqual((self.word(), self.open_items()), ("fixed", []), (severity, order))

    def test_a_model_of_no_known_family_is_not_the_second_one(self):
        self.found().say("openai", "fixed")
        self.say("other", "fixed")
        self.assertEqual((self.word(), self.open_items()), ("open", [self.uid]))

    def test_two_models_of_no_known_family_are_not_the_same_one(self):
        """glm-5 has raised it and qwen calls it fixed. Both are "other", and that is all that they have in common."""
        for severity in ("critical", "high"):
            for status in ("fixed", "withdrawn"):
                self.setUp()
                self.found(severity, "other").say("other", status, model="qwen")
                self.assertEqual((self.word(), self.open_items()), ("open", [self.uid]), (severity, status))
        self.setUp()
        self.found("high", "other").say("other", "fixed")
        self.say("openai", "fixed")
        self.assertEqual(self.word(), "open", "nor is one of them the second beside a known one")
        self.say("claude", "fixed")
        self.assertEqual((self.word(), self.open_items()), ("fixed", []))
        # What a run from before these rules has closed stays so.
        self.setUp()
        self.history.is_strict = False
        self.found("high", "other").say("other", "fixed")
        self.assertEqual((self.word(), self.open_items()), ("fixed", []))

    def blobs(self, tree, a, b):
        """A state in which these are the contents of the two files."""
        return subject(tree, files=("src/a.py", "src/b.py"), blobs={"src/a.py": a, "src/b.py": b})

    def test_two_that_closed_it_together_have_to_be_right_about_the_tree_of_now(self):
        """One mended it in src/b.py, and the other in src/a.py. When src/b.py goes back, what the first one said is over, also when nobody
        has looked again: what the second one said is still right, and is that of one family."""
        self.raised = self.history.review(self.blobs(1, 11, 21), outcome="changes_requested", findings=[finding()])
        self.uid = self.raised["body"]["finding_index"][0]["uid"]
        said = {"mode": "delta", "dispositions": {self.uid: "fixed"}}

        def held(about):
            verdict = policy.evaluate(policy.Situation(about, self.history.receipts, self.history.states))
            return [uid for hold in verdict.holds if hold.code == "open_blocking" for uid in hold.items]

        def word(now):
            return receipts.last_word(self.uid, self.raised, self.history.receipts, frozenset(), now)[0]

        self.history.review(self.blobs(2, 11, 22), family="openai", **said)
        third, fourth = self.blobs(3, 12, 22), self.blobs(4, 12, 21)
        self.assertEqual(held(third), [self.uid], "one family is not enough")
        self.history.review(third, family="gemini", source="host", **said)
        self.assertEqual((word(None), word(third), held(third)), ("fixed", "fixed", []))
        self.assertEqual((word(None), word(fourth), held(fourth)), ("fixed", "open", [self.uid]))
        self.assertEqual(held(self.blobs(5, 13, 22)), [], "work goes on in the file with the finding")
        self.history.review(fourth, family="openai", **said)
        self.assertEqual((word(fourth), held(fourth)), ("fixed", []), "now both have seen it so")

    def test_one_of_medium_weight_takes_any_family_that_did_not_write_the_change(self):
        """Even legacy blocking=True medium receipts are never treated as blocking by receipts.blocking()."""
        self.setUp()
        self.found("medium")
        self.assertEqual(receipts.blocking(self.raised), [])
        self.assertEqual(self.open_items(), [])

    def test_only_who_raised_a_serious_one_takes_it_back(self):
        self.found().say("openai", "withdrawn")
        self.say("gemini", "withdrawn")
        self.assertEqual((self.word(), self.open_items()), ("open", [self.uid]), "two others do not do for that")
        self.say("gemini", "fixed")
        self.assertEqual(self.word(), "open", "nor does one of them that calls it fixed")
        self.say("claude", "withdrawn")
        self.assertEqual((self.word(), self.open_items()), ("withdrawn", []))

    def test_the_order_in_which_two_come_back_changes_nothing(self):
        """Both look at the same tree at once. As long as one of them leaves it open, it is."""
        for said in ({"claude": "open", "openai": "fixed"}, {"claude": "fixed", "openai": "open"}):
            seen = []
            for order in (("claude", "openai"), ("openai", "claude")):
                self.setUp()
                self.found()
                runs = {family: self.history.start(subject(2, files=self.files), mode="delta") for family in ("claude", "openai")}
                for family in order:
                    self.say(family, said[family], run_id=runs[family]["id"])
                seen.append((self.word(), self.open_items() == [self.uid]))
            self.assertEqual(seen, [("open", True)] * 2, said)

    def test_the_latest_tree_is_that_of_the_run_that_began_last(self):
        for order in ((2, 3), (3, 2)):
            self.setUp()
            self.found()
            runs = {tree: self.history.start(subject(tree, files=self.files), mode="delta") for tree in (2, 3)}
            for tree in order:
                self.say("claude", "open" if tree == 2 else "fixed", tree, run_id=runs[tree]["id"])
            self.assertEqual((self.word(), self.open_items(3)), ("fixed", []), order)

    def test_before_these_rules_it_was_that_of_the_run_that_ended_last(self):
        """An update of the plugin changes nothing about what was said until then, and neither does the first run of today."""
        for family, expected in (("claude", "fixed"), ("gemini", "open")):
            self.setUp()
            self.history.is_strict = False
            self.found()
            runs = {tree: self.history.start(subject(tree, files=self.files), mode="delta") for tree in (2, 3)}
            self.say("claude", "fixed", 3, run_id=runs[3]["id"])
            self.assertEqual((self.word(), self.open_items(3)), ("fixed", []))
            self.say("claude", "open", 2, run_id=runs[2]["id"])
            self.assertEqual((self.word(), self.open_items(3)), ("open", [self.uid]), "it began first, and was written last")
            self.history.is_strict = True
            self.say(family, "fixed", 4)
            self.assertEqual((self.word(), self.open_items(4)), (expected, [self.uid] if expected == "open" else []),
                             "%s alone, for what was fixed on tree 3 was found wanting on tree 2 after that" % family)
        self.say("openai", "fixed", 4)
        self.assertEqual((self.word(), self.open_items(4)), ("fixed", []), "two others that have seen it since")

    def test_what_is_open_on_the_tree_of_now_is_not_closed_by_what_was_said_of_another(self):
        """The work goes back to tree 2, where somebody has looked and found it as bad as before. That tree 3 was better helps nobody."""
        for family in ("claude", "gemini"):
            self.setUp()
            self.found().say(family, "open")
            self.say("claude", "fixed", 3)
            self.assertEqual((self.word(), self.open_items(3), self.open_items(2)), ("fixed", [], [self.uid]), family)
            self.say(family, "fixed")
            self.assertEqual(self.open_items(2), [], "each family's last word on that tree counts, and not its first")

    def test_a_model_of_no_known_family_does_not_speak_for_another_one(self):
        """What glm-5 leaves open is not settled by qwen, only because nobody knows the family of either."""
        self.found().say("other", "open", model="glm-5")
        self.say("claude", "fixed")
        self.say("other", "fixed", model="qwen")
        self.assertEqual((self.word(), self.open_items()), ("open", [self.uid]))
        self.say("other", "fixed", model=None)
        self.assertEqual((self.word(), self.open_items()), ("open", [self.uid]), "nor by one that says no name")
        self.say("other", "fixed", model="glm-5")
        self.assertEqual((self.word(), self.open_items()), ("fixed", []), "it may change its own mind")

    def test_two_that_looked_at_different_trees(self):
        self.found().say("openai", "fixed")
        self.say("gemini", "fixed", 3)
        self.assertEqual((self.word(), self.open_items(3)), ("fixed", []), "the file is still mended")
        self.say("gemini", "open", 4)
        self.say("gemini", "fixed", 5)
        self.assertEqual((self.word(), self.open_items(5)), ("open", [self.uid]), "what was said before somebody found it wanting is over")
        self.say("openai", "fixed", 5)
        self.assertEqual((self.word(), self.open_items(5)), ("fixed", []))

    def test_a_run_that_left_out_what_matters_closes_nothing_serious(self):
        for severity, expected in (("critical", (None, True)), ("high", (None, True))):
            self.setUp()
            self.found(severity).say("claude", "fixed", not_checked=(gap("the schema"),))
            self.assertEqual((self.word(), self.open_items() == [self.uid]), expected, severity)
        self.setUp()
        self.found("critical").say("claude", "fixed", not_checked=(gap("the tests, which nobody can run here", material=False),))
        self.assertEqual((self.word(), self.open_items()), ("fixed", []), "that tests were not run is not material")
        self.say("claude", "open", not_checked=(gap("the schema"),))
        self.assertEqual((self.word(), self.open_items()), ("open", [self.uid]), "what it leaves open is open")

    def test_what_nobody_could_read_counts_for_that_file_alone(self):
        for path, expected in (("logo.png", ("fixed", False)), ("src/auth.py", (None, True))):
            self.setUp()
            self.found("critical", file="src/auth.py").say("claude", "fixed", not_checkable=(path,))
            self.assertEqual((self.word(), self.open_items() == [self.uid]), expected, path)

    def test_what_nobody_could_read_is_told_by_the_name_that_git_has(self):
        """A report spells the file in the usual form, and git has it in the other one, as a Mac may write it. It is one file all the same."""
        composed, apart = "src/caf\u00e9.py", "src/cafe\u0301.py"
        _, settled, _ = review.settle(report("changes_requested", [finding(severity="critical", file=composed)]), "s-" + "0" * 16, (), {apart})
        self.raised = self.history.review(subject(1, files=(apart,)), outcome="changes_requested", findings=settled["findings"])
        self.uid, self.files = self.raised["body"]["finding_index"][0]["uid"], (apart,)
        self.say("claude", "fixed", not_checkable=(apart,))
        self.assertEqual((self.word(), self.open_items()), (None, [self.uid]), "whoever could not read it closes nothing there")
        self.say("claude", "fixed")
        self.assertEqual((self.word(), self.open_items()), ("fixed", []), "and whoever could does")

    def test_a_gap_counts_in_whatever_way_it_spells_the_file(self):
        """A finding may name its file in another form than git has it, as when that was none of the changed ones, or as it lies in the snapshot."""
        closed, held = ("fixed", False), (None, True)
        for file, path, expected in (
            (COMPOSED, APART, held), (APART, COMPOSED, held), (COMPOSED, "files/" + APART, held), (COMPOSED, "./base/" + APART, held),
            (COMPOSED, "src/cafe.py", closed), ("src/auth.py", "files/src/auth.py", held), ("src/auth.py", "docs/src/auth.py", closed),
        ):
            self.setUp()
            self.found("critical", file=file).say("claude", "fixed", not_checkable=(path,))
            self.assertEqual((self.word(), self.open_items() == [self.uid]), expected, (ascii(file), ascii(path)))

    def test_a_changed_file_is_another_spot_in_whatever_way_it_is_spelled(self):
        before, after = subject(1, files=("src/b.py",)), subject(2, files=("src/b.py", APART))
        for file, expected in ((COMPOSED, False), (APART, False), ("files/" + COMPOSED, False), ("src/c.py", True)):
            self.assertIs(receipts.is_same_spot(file, before, after), expected, ascii(file))
        later = subject(3, files=("src/b.py", APART), blobs={APART: 2})
        self.assertTrue(receipts.is_same_spot(COMPOSED, after, later), "it is the same there, and the other file is not")
        self.assertFalse(receipts.is_same_spot(COMPOSED, after, subject(4, files=("src/b.py", APART))))
        ring, angstrom, either = "src/\u00c5.py", "src/\u212b.py", "src/A\u030a.py"
        one, two = (subject(tree, files=(ring, angstrom, "src/b.py"), blobs={ring: 1, angstrom: 1}) for tree in (1, 2))
        self.assertEqual([receipts.is_same_spot(file, one, two) for file in (ring, angstrom, either)], [True, True, False], "nobody knows which is meant")

    def test_an_unsound_run_still_finds_something(self):
        self.found()
        made = self.say("claude", "fixed", outcome="changes_requested", not_checked=(gap("the schema"),), findings=[finding("F2")])
        self.assertEqual(self.open_items(), [self.uid, made["body"]["finding_index"][0]["uid"]])

    def test_the_host_has_a_say_over_the_cli(self):
        self.found().say("claude", "fixed")
        self.say("gemini", "open")
        self.assertEqual((self.word(), self.open_items()), ("open", [self.uid]))

    def test_a_run_from_before_these_rules_counts_as_it_did(self):
        """An update of the plugin in the middle of the work neither opens again what was closed nor closes what was open."""
        self.history.is_strict = False
        self.found("critical").say("openai", "fixed", not_checked=(gap("the schema"),))
        self.assertEqual((self.word("openai"), self.open_items()), ("fixed", []))
        self.say("gemini", "open")
        self.assertEqual(self.word(), "fixed", "the host had no say over the CLI")
        self.history.is_strict = True
        self.say("gemini", "fixed", 3)
        self.assertEqual((self.word(), self.open_items(3)), ("fixed", []), "beside a new one it is worth as much as before")
        self.say("openai", "open", 4)
        self.say("openai", "fixed", 5)
        self.assertEqual((self.word(), self.open_items(5)), ("open", [self.uid]), "from here on the rules of today hold")

    def is_closed(self, now):
        return receipts.is_closed(self.uid, self.raised, self.history.receipts, frozenset(), now)

    def test_what_somebody_left_open_comes_back_with_its_code(self):
        """Tree 2 was found wanting, and tree 3 was not. A rebase of tree 2 and one more commit on it are other trees, with the code of tree 2."""
        self.raised = self.history.review(self.blobs(1, 11, 21), outcome="changes_requested", findings=[finding()])
        self.uid, second = self.raised["body"]["finding_index"][0]["uid"], self.blobs(2, 12, 21)
        self.history.review(second, mode="delta", outcome="changes_requested", dispositions={self.uid: "open"})
        self.history.review(self.blobs(3, 13, 21), mode="delta", dispositions={self.uid: "fixed"})
        rebased = dict(self.blobs(4, 12, 21), patch_id=second["patch_id"], merge_base=oid(200))
        for name, now, expected in (
            ("as it was mended", self.blobs(3, 13, 21), True), ("work goes on from there", self.blobs(6, 16, 21), True), ("reverted", second, False),
            ("reverted and rebased", rebased, False), ("reverted, and work elsewhere", self.blobs(5, 12, 25), False),
        ):
            self.assertIs(self.is_closed(now), expected, name)
        self.history.review(rebased, mode="delta", dispositions={self.uid: "fixed"})
        self.assertTrue(self.is_closed(rebased), "they who left it open have looked at this code once more")

    def test_who_raised_it_takes_it_back_when_only_a_test_came_to_it(self):
        """The test shows that there is no defect. To take back what somebody else has found, that is not enough."""
        for severity, family, expected in (("high", "claude", True), ("critical", "claude", True), ("high", "openai", False), ("critical", "openai", False)):
            self.setUp()
            self.raised = self.history.review(self.blobs(1, 11, 21), outcome="changes_requested", findings=[finding(severity=severity)])
            self.raised["body"]["finding_index"][0]["blocking"] = True
            self.uid, tested = self.raised["body"]["finding_index"][0]["uid"], self.blobs(2, 11, 22)
            self.history.review(tested, mode="delta", family=family, dispositions={self.uid: "withdrawn"})
            self.assertIs(self.is_closed(tested), expected, (severity, family))
            self.assertFalse(self.is_closed(self.blobs(3, 11, 21)), "without the test it is what it was")


class Dispute(TempCase):
    """What is said of a finding by a run that was asked whether it is one at all, on code that nobody has changed."""

    ALL = frozenset(("claude", "gemini", "openai"))

    def found(self, severity="high", family="claude", file="src/a.py"):
        """What a blind run has found in tree 1 (including legacy blocking=True medium receipts)."""
        self.history = History(is_strict=True)
        self.raised = self.history.review(subject(1), outcome="changes_requested", family=family, source="host" if family == "gemini" else "cli",
                                          findings=[finding(severity=severity, file=file)])
        self.raised["body"]["finding_index"][0]["blocking"] = True
        self.uid = self.raised["body"]["finding_index"][0]["uid"]
        return self

    def say(self, *families, said="withdrawn", about=None, **more):
        for family in families:
            self.history.dispute(about or subject(1), [self.uid], family, said, **more)
        return self

    def is_over(self, *authors, now=None, reachable=ALL):
        return receipts.is_closed(self.uid, self.raised, self.history.receipts, frozenset(authors), now or subject(1), reachable)

    def test_a_serious_one_takes_who_raised_it_and_one_that_did_not_write_the_change(self):
        for severity in ("critical", "high"):
            for order in (("claude", "gemini"), ("gemini", "claude")):
                self.found(severity).say(order[0])
                self.assertFalse(self.is_over(), "%s alone does not do" % order[0])
                self.say(order[1])
                self.assertEqual((self.is_over(), self.is_over("claude"), self.is_over("gemini")), (True, True, False), (severity, order))
                self.assertEqual(receipts.last_word(self.uid, self.raised, self.history.receipts, frozenset(), subject(1), self.ALL)[0], "withdrawn")
        self.found().say("claude", "other")
        self.assertFalse(self.is_over(), "nobody knows of which family the second one is")

    def test_two_others_do_only_when_who_raised_it_cannot_be_asked(self):
        away = frozenset(("gemini", "openai"))
        self.found().say("openai")
        self.assertFalse(self.is_over(reachable=away))
        self.say("gemini")
        self.assertEqual((self.is_over(reachable=away), self.is_over("openai", reachable=away), self.is_over()), (True, False, False))
        self.assertTrue(self.found().say("claude", "gemini").is_over(reachable=away), "it had said so while it could be asked")

    def test_one_of_medium_weight_takes_who_raised_it_or_one_non_author_or_session_only_author(self):
        self.found("medium")
        self.assertEqual(receipts.blocking(self.raised), [])

    def test_nobody_outvotes_who_still_sees_a_serious_one(self):
        for family in ("claude", "openai", "other"):
            for severity in ("critical", "high"):
                self.found(severity).say(family, said="open").say(*sorted({"claude", "gemini", "openai"} - {family}))
                self.assertEqual((self.is_over(), self.is_over(reachable=frozenset(("gemini", "openai")))), (False, False), (family, severity))

    def test_nothing_is_fixed_in_code_that_nobody_has_changed(self):
        for severity in ("high", "critical"):
            self.found(severity).say("claude", "gemini", "openai", said="fixed")
            self.assertFalse(self.is_over(), severity)
            self.assertEqual(receipts.said_here(self.uid, self.raised, self.history.receipts, subject(1)), dict.fromkeys(("claude", "gemini", "openai"), ("open", True)))
        for said in ("fixed", "withdrawn"):  # by delta runs that were asked for something else
            self.found("high")
            for family in ("claude", "openai"):
                self.history.review(subject(1), mode="delta", family=family, dispositions={self.uid: said})
            self.assertFalse(self.is_over(), said)

    def test_who_takes_it_back_has_to_say_why(self):
        self.found().say("gemini")
        for rationale, expected in (("no", False), ("x" * 19, False), ("  " + "x" * 19 + "  ", False), ("x" * 20, True)):
            self.say("claude", rationale=rationale)
            self.assertIs(self.is_over(), expected, rationale)

    def test_a_run_that_left_out_what_matters_or_failed_has_no_say(self):
        for more, expected in (({"not_checked": (gap("the schema"),)}, False), ({"not_checkable": ("src/a.py",)}, False), ({"outcome": "timeout"}, False),
                               ({"outcome": "invalid"}, False), ({"not_checked": (gap("the tests", material=False),)}, True)):
            self.found().say("gemini").say("claude", **more)
            self.assertIs(self.is_over(), expected, more)

    def test_it_counts_for_as_long_as_the_code_is_the_same(self):
        self.found().say("claude", "gemini")
        both = ("src/a.py", "src/b.py")
        elsewhere = subject(2, files=both, blobs={"src/a.py": 1})
        self.assertTrue(self.is_over(now=elsewhere), "work goes on in another file")
        self.assertTrue(self.is_over(now=subject(3, base=200, patch=subject(1)["patch_id"])), "it was rebased")
        self.assertFalse(self.is_over(now=subject(4)), "the file with it is another one now, so somebody has to look again")
        self.history.review(elsewhere, mode="delta", outcome="changes_requested", dispositions={self.uid: "open"})
        self.assertEqual((self.is_over(now=elsewhere), self.is_over()), (False, False), "who looked later still sees it")
        self.found(file="").say("claude", "gemini")
        self.assertEqual((self.is_over(), self.is_over(now=elsewhere)), (True, False), "one that names no file goes with the whole")

    def test_only_a_dispute_on_its_own_state_says_that_it_never_was_one(self):
        def never(*authors):
            return receipts.is_taken_back(self.uid, self.raised, self.history.receipts, frozenset(authors), self.ALL)

        self.found().say("claude", "gemini")
        self.assertEqual((never(), never("gemini")), (True, False))
        later = subject(2, files=("src/a.py", "src/b.py"), blobs={"src/a.py": 1})
        self.found().say("claude", "gemini", about=later)
        self.assertEqual((self.is_over(now=later), never()), (True, False), "they may have gone by what was added in the other file")

    def test_its_receipt_is_as_the_schema_of_v1_has_it(self):
        rules = {"input_sha256": dict.fromkeys((receipts.DISPUTE_PROMPT, receipts.CLOSING_RULES, receipts.FINAL_RULES), "0" * 64), "prior_uids": ["f-" + "0" * 12]}
        store = Store("a/b")
        store.append("started", subject(1), dict(started(), mode="delta", **rules))
        ledger = store.load()
        self.assertEqual((ledger.corrupt, [run["body"]["mode"] for run in ledger.of("started")]), ([], ["delta"]))

    def test_plain_delta_confirmation_does_not_reopen_dispute_and_current_tree_open_holds(self):
        self.found().say("claude", "openai")
        elsewhere = subject(2, files=("src/a.py", "src/b.py"), blobs={"src/a.py": 1})
        self.history.review(elsewhere, mode="delta", family="openai", dispositions={self.uid: "withdrawn"})
        self.assertTrue(self.is_over(now=elsewhere), "a plain delta confirmation must not overwrite a dispute withdrawal")
        self.found().say("claude").say("gemini", said="open").say("gemini", about=elsewhere)
        self.assertFalse(self.is_over(now=subject(1)), "current-tree open on serious finding is never overridden by another tree")

    def test_out_of_scope_dispute_stays_settled_across_bases_when_blob_matches(self):
        self.found(file="src/other.py").say("claude", "gemini")
        merged = subject(2, base=200, files=("src/b.py",))
        same = {(subject(1)["head_tree"], "src/other.py"): ("a" * 40, "100644"), (merged["head_tree"], "src/other.py"): ("a" * 40, "100644")}
        diff = {(subject(1)["head_tree"], "src/other.py"): ("a" * 40, "100644"), (merged["head_tree"], "src/other.py"): ("b" * 40, "100644")}
        self.assertTrue(receipts.is_closed(self.uid, self.raised, self.history.receipts, frozenset(), merged, self.ALL, same))
        self.assertFalse(receipts.is_closed(self.uid, self.raised, self.history.receipts, frozenset(), merged, self.ALL, diff))

    def test_legacy_revoked_word_cannot_close_and_legacy_other_collapses(self):
        t1, t2 = subject(1), subject(2)
        history = History()
        raised = history.review(t1, family="claude", outcome="changes_requested", findings=[finding()])
        uid = raised["body"]["finding_index"][0]["uid"]
        # Legacy Codex fixed -> legacy Codex open -> strict Codex fixed on T2 must NOT credit revoked legacy fixed as Claude.
        history.review(t2, mode="delta", family="openai", dispositions={uid: "fixed"}, rules=False)
        history.review(t2, mode="delta", family="openai", outcome="changes_requested", dispositions={uid: "open"}, rules=False)
        history.review(t2, mode="delta", family="openai", dispositions={uid: "fixed"}, rules=True)
        self.assertFalse(receipts.is_closed(uid, raised, history.receipts, frozenset(), t2, self.ALL))
        # Legacy non-strict other models collapse by family (glm-5 open -> qwen fixed closes).
        h2 = History()
        r2 = h2.review(t1, family="claude", outcome="changes_requested", findings=[finding()])
        u2 = r2["body"]["finding_index"][0]["uid"]
        h2.review(t2, mode="delta", family="other", model="glm-5", outcome="changes_requested", dispositions={u2: "open"}, rules=False)
        h2.review(t2, mode="delta", family="other", model="qwen", dispositions={u2: "fixed"}, rules=False)
        self.assertTrue(receipts.is_closed(u2, r2, h2.receipts, frozenset(), t2, self.ALL))

    def test_what_a_word_from_before_these_rules_is_worth_once_somebody_has_left_the_finding_open(self):
        """Each run is (family, model, what it says, whether it is by the rules of today), all of them on tree 2."""
        codex, glm, qwen, gemini = ("openai", "gpt-6.3-astra"), ("other", "glm-5"), ("other", "qwen"), ("gemini", "gemini-3-pro")
        for name, runs, expected in (
            ("alone it closes as before", [(*codex, "fixed", False)], True),
            ("revoked, and then repeated by one family", [(*codex, "fixed", False), (*codex, "open", False), (*codex, "fixed", True)], False),
            ("the same by a model of no known family", [(*glm, "fixed", False), (*glm, "open", False), (*glm, "fixed", True)], False),
            ("revoked by another family, which then changes its mind", [(*glm, "fixed", False), (*codex, "open", True), (*codex, "fixed", True)], False),
            ("its real family is still one of two", [(*codex, "fixed", False), (*gemini, "open", True), (*gemini, "fixed", True)], True),
            ("said after the open one it closes as before", [(*codex, "open", False), (*codex, "fixed", False)], True),
            ("of no known family all were one before", [(*glm, "open", False), (*qwen, "fixed", False)], True),
            ("and since then they are two", [(*glm, "open", True), (*qwen, "fixed", True), ("claude", "claude-opus-5-6", "fixed", True)], False),
        ):
            history, about = History(), subject(2)
            raised = history.review(subject(1), outcome="changes_requested", findings=[finding()])
            uid = raised["body"]["finding_index"][0]["uid"]
            for family, model, said, rules in runs:
                history.review(about, mode="delta", family=family, model=model, rules=rules, dispositions={uid: said},
                               outcome="changes_requested" if said == "open" else "approved")
            self.assertIs(receipts.is_closed(uid, raised, history.receipts, frozenset(), about, self.ALL), expected, name)

    def test_a_dispute_ends_with_a_change_of_its_file_in_whatever_way_that_is_spelled(self):
        self.found(file=COMPOSED).say("claude", "gemini")
        for other, expected in (("src/b.py", True), (APART, False)):
            self.assertIs(self.is_over(now=subject(2, files=("src/a.py", other), blobs={"src/a.py": 1})), expected, ascii(other))


class Final(unittest.TestCase):
    """Since FINAL_RULES the last word on a `high` finding is that of Claude Code, whoever raised it. About a `critical` one nothing is new: the
    classes before this one have that, and what a receipt without the marker is worth."""

    ALL, BOTH = frozenset(("claude", "gemini", "openai")), ("src/a.py", "src/b.py")

    def found(self, severity="high", family="openai"):
        """What a blind run of a family has found in tree 1."""
        self.history = History(is_final=True)
        self.raised = self.history.review(subject(1), outcome="changes_requested", family=family, source="host" if family == "gemini" else "cli",
                                          findings=[finding(severity=severity)])
        self.uid = self.raised["body"]["finding_index"][0]["uid"]
        return self

    def say(self, family, status="fixed", about=None, **more):
        """A plain delta run, on tree 2 when nothing else is said."""
        self.history.review(about or subject(2), **dict({
            "mode": "delta", "family": family, "source": "host" if family == "gemini" else "cli", "dispositions": {self.uid: status},
            "outcome": "changes_requested" if status == "open" else "approved"}, **more))
        return self

    def dispute(self, family, said="withdrawn", about=None, **more):
        self.history.dispute(about or subject(1), [self.uid], family, said, **more)
        return self

    def is_over(self, now=None):
        """For Claude as an author too: who would look again otherwise is the one that wrote it."""
        return receipts.is_closed(self.uid, self.raised, self.history.receipts, frozenset(("claude",)), now or subject(2), self.ALL)

    def test_the_marker_stands_beside_the_one_before_it(self):
        self.assertEqual((receipts.CLOSING_RULES, receipts.FINAL_RULES), ("policy/closing-v2", "policy/final-v1"), "an older CLI goes by the first")

    def test_it_settles_what_any_family_has_raised(self):
        for family in ("claude", "openai", "gemini", "other"):
            for status in ("fixed", "withdrawn"):
                self.assertTrue(self.found("high", family).say("claude", status).is_over(), (family, status))
                self.assertIs(self.found("critical", family).say("claude", status).is_over(), family == "claude", (family, status))

    def test_in_a_dispute_it_does_alone_whoever_spoke_first(self):
        for severity, expected in (("high", True), ("critical", False)):
            for other in ("openai", "gemini"):
                self.assertIs(self.found(severity).dispute(other, "open").dispute("claude").is_over(subject(1)), expected, (severity, other))
                self.assertIs(self.found(severity).dispute("claude").dispute(other, "open").is_over(subject(1)), expected, (severity, other))
        self.assertEqual(self.found().dispute("claude").history.receipts[-1],
                         receipts.last_word(self.uid, self.raised, self.history.receipts, frozenset(), subject(1), self.ALL)[1])

    def test_what_it_leaves_open_nobody_else_closes(self):
        self.assertFalse(self.found().say("claude", "open").say("openai", "fixed").is_over(), "not even who raised it")
        self.assertTrue(self.say("claude", "fixed").is_over())
        self.assertFalse(self.found().dispute("claude").dispute("claude", "open").is_over(subject(1)), "its last word counts, and not its first")

    def test_what_the_run_has_to_be(self):
        for more, expected in (
            ({}, True), ({"read_evidence": "none"}, False), ({"model": None}, False), ({"source": "host"}, False),
            ({"outcome": "timeout"}, False), ({"not_checked": (gap("the schema"),)}, False), ({"not_checkable": ("src/a.py",)}, False),
            ({"not_checkable": ("logo.png",)}, True), ({"not_checked": (gap("the tests", material=False),)}, True),
        ):
            self.assertIs(self.found().say("claude", **more).is_over(), expected, more)
            self.assertIs(self.found().dispute("claude", **more).is_over(subject(1)), expected, more)
        self.assertEqual((self.found().say("other").is_over(), self.found().dispute("other").is_over(subject(1))), (False, False), "another model answered")
        self.assertFalse(self.found().dispute("claude", rationale="no").is_over(subject(1)), "it has to say why")
        self.assertFalse(self.found().dispute("claude", "fixed").is_over(subject(1)), "nobody has changed the code")

    def test_a_run_from_before_is_worth_what_it_was(self):
        self.found().history.is_final = False
        self.assertFalse(self.say("claude").is_over())
        self.history.is_final = True
        self.assertTrue(self.say("claude").is_over(), "one of today settles it")
        self.found().dispute("claude").history.is_final = False
        self.assertFalse(self.dispute("claude", "open").is_over(subject(1)), "an older CLI beside it holds more, and never less")

    def test_it_answers_for_what_was_said_of_the_same_code_and_not_for_what_comes_later(self):
        """Work went on in another file before Claude was asked. On tree 1 itself nobody has answered Codex."""
        elsewhere, later = (subject(tree, files=self.BOTH, blobs={"src/a.py": 1}) for tree in (2, 3))
        self.found().dispute("openai", "open").dispute("claude", about=elsewhere)
        self.assertEqual((self.is_over(elsewhere), self.is_over(later), self.is_over(subject(1))), (True, True, False))
        self.assertFalse(self.is_over(subject(4)), "the file is another one, so somebody has to look again")
        self.say("openai", "open", later)
        self.assertFalse(self.is_over(later), "who sees it in a later state is heard")
        self.assertTrue(self.dispute("claude", about=later).is_over(later), "until Claude has looked at that one too")

    def test_reopening_invalidates_earlier_final_credit_for_later_prefinal_fixed(self):
        self.found().say("claude", "fixed")
        self.history.is_final = False
        self.say("claude", "open").say("claude", "fixed")
        self.assertFalse(self.is_over(), "pre-final fixed cannot inherit superseded final credit after an intervening open")
        self.history.is_final = True
        self.assertTrue(self.say("claude", "fixed").is_over(), "a fresh final fixed closes it")


class Landed(unittest.TestCase):
    """What stays behind with work that the target has by now."""

    def test_what_is_open_in_the_code_of_now_is_not_settled_by_other_code_that_landed(self):
        """Tree 2 was found wanting and tree 3 was not. That one has landed, and then the branch goes back to tree 2."""
        for name, commits in (("by the same commit", lambda tree: [{"sha": oid(1000 + tree), "patch_id": oid(5000 + tree), "key": "a" * 16}]),
                              ("by what the landed run has closed", lambda tree: None)):
            history = History(is_strict=True)
            raised = history.review(subject(1, commits=commits(1)), outcome="changes_requested", findings=[finding()])
            uid, first = raised["body"]["finding_index"][0]["uid"], {raised["id"], raised["body"]["run_id"]}
            history.review(subject(2, commits=commits(2)), mode="delta", outcome="changes_requested", dispositions={uid: "open"})
            history.review(subject(3, commits=commits(3)), mode="delta", dispositions={uid: "fixed"})
            landed = frozenset(r["id"] for r in history.receipts[-2:])
            for tree, left, items in ((2, set(), [(uid,)]), (5, first, [])):
                now = subject(tree, base=200, commits=commits(tree))
                behind = receipts.with_earlier_states(history.receipts, landed, now)
                self.assertEqual(first & behind, left, (name, tree))
                verdict = policy.evaluate(policy.Situation(now, history.receipts, history.states, delivered_ids=behind))
                self.assertEqual([hold.items for hold in verdict.holds if hold.code == "open_blocking"], items, (name, tree))


if __name__ == "__main__":
    unittest.main()
