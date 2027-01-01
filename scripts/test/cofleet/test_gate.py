import sys; sys.dont_write_bytecode = True
import contextlib
import hashlib
import io
import json
import os
import re
import stat
import time
import unittest
from unittest import mock

from _support import CLI, DONE, REASON, REPO_ID, RepoCase, TempCase, tree_hash

from cofleet import cli, gate, proc, receipts

GATES = {
    "unit": {"argv": ["sh", "gate.sh"]},
    "slow": {"argv": ["./gate.sh"], "required_for": "high", "timeout_sec": 5},
    "cached": {"argv": ["sh", "gate.sh"], "merged_argv": ["sh", "merged.sh"], "required_for": "high"},
}


class GateCase(RepoCase):
    base_files = dict(RepoCase.base_files, **{
        ".cofleet.json": json.dumps({"schema_version": 1, "gates": GATES}), "gate.sh": "#!/bin/sh\necho base\n", ".gitignore": "ignored\n"})

    def gate(self, script, *args, code=0, message="gate", **options):
        """Commit a script as the gate of the change, and run it."""
        if script is not None:
            self.put(os.path.join(self.repo, "gate.sh"), "#!/bin/sh\n" + script + "\n", 0o755)
            self.commit(message)
        self.ran = self.ok("gate", *(args or ("--id", "unit")), code=code, **options)
        found = [r["body"] for r in self.receipts().of("gate")]
        return found[-1] if found else None

    def ran_gates(self, *args, code=0, **options):
        """The gates that a bare call has run, in their order: (id, scope, outcome)."""
        before = len(self.receipts().of("gate"))
        self.ran = self.ok("gate", *args, code=code, **options)
        return [(r["body"]["gate_id"], r["body"]["scope"], r["body"]["outcome"]) for r in self.receipts().of("gate")[before:]]


class OnHead(GateCase):
    def test_what_is_written_down(self):
        body = self.gate("echo out; echo err >&2")
        self.assertEqual((self.ran.done["outcome"], self.ran.done["receipt"][-5:]), ("passed", ".json"))
        self.assertEqual({key: body[key] for key in ("gate_id", "scope", "authority", "argv", "outcome", "child_exit", "timeout_sec", "cleanup")}, {
            "gate_id": "unit", "scope": "head", "authority": "base_config", "argv": ["sh", "gate.sh"], "outcome": "passed", "child_exit": 0,
            "timeout_sec": 1800, "cleanup": "confirmed"})
        self.assertEqual(body["tested_tree"], self.git("rev-parse", "HEAD^{tree}"))
        with open(body["log_path"], "rb") as handle:
            self.assertEqual(handle.read(), b"out\nerr\n")
        self.assertEqual(stat.S_IMODE(os.stat(body["log_path"]).st_mode), 0o600)
        self.assertIn("| out\n| err\n", self.ran.err)
        self.assertEqual(self.ran.out.count("\n"), 1)

    def test_one_that_fails(self):
        body = self.gate("exit 3", code=20)
        self.assertEqual((self.ran.error, self.ran.done["outcome"], body["outcome"], body["child_exit"]), ("gate_failed", "failed", "failed", 3))
        self.assertTrue(os.path.isfile(self.ran.done["receipt"]))

    def test_it_runs_from_the_root_and_reads_nothing(self):
        self.gate("pwd; wc -c; test -f gate.sh", cwd=os.path.join(self.repo, "src"))
        self.assertIn("| %s\n" % self.repo, self.ran.err)

    def test_another_command_proves_nothing_about_a_gate(self):
        body = self.gate(None, "--id", "unit", "--", "true")
        self.assertEqual((body["authority"], self.ran.done["outcome"]), ("ad_hoc", "passed"))
        self.assertIn("satisfies no gate", self.ran.err)
        self.assertIn("gates_missing", self.ok("verify", code=20).out)
        body = self.gate(None, "--id", "unit", "--", "sh", "gate.sh")
        self.assertEqual(body["authority"], "base_config")
        self.assertNotIn("gates_missing", self.ok("verify", code=20).out)

    def test_the_change_does_not_decide_what_is_run(self):
        self.commit("weaken", {".cofleet.json": '{"schema_version":1,"gates":{"unit":{"argv":["true"]},"mine":{"argv":["true"]}}}'})
        self.assertEqual(self.gate("exit 1", code=20)["argv"], ["sh", "gate.sh"])
        self.assertEqual(self.swarm("gate", "--id", "mine").error, "usage")

    def test_a_tree_that_is_not_what_was_committed(self):
        self.put(os.path.join(self.repo, "ignored"), "x")
        self.gate("true")
        count = len(self.receipts().receipts)
        self.put(os.path.join(self.repo, "new.txt"), "x")
        self.gate(None, code=20)
        self.assertEqual(self.ran.error, "worktree_dirty")
        os.unlink(os.path.join(self.repo, "new.txt"))
        for flag in ("assume-unchanged", "skip-worktree"):
            self.git("update-index", "--" + flag, "src/app.py")
            self.gate(None, code=20)
            self.assertEqual((self.ran.error, self.ran.done["receipt"]), ("worktree_dirty", None))
            self.git("update-index", "--no-" + flag, "src/app.py")
        self.assertEqual(len(self.receipts().receipts), count)

    def test_a_gate_that_changes_what_it_tests(self):
        commit = "git -c user.name=a -c user.email=a@example.com commit -q --allow-empty -m x"
        for script in ("echo x > written.txt", "echo x >> src/app.py", commit, "git update-index --skip-worktree src/app.py"):
            body = self.gate(script, code=70)
            self.assertEqual((self.ran.error, self.ran.done["retryable"], body["outcome"], body["child_exit"]), ("gate_mutated_tree", False, "mutated", 0), script)
            self.git("update-index", "--no-skip-worktree", "src/app.py")
            self.git("reset", "-q", "--hard")
            self.git("clean", "-qfd")

    def in_process(self, meanwhile, *args):
        """Run a gate in this process, and do something else right before it starts: the error, or None."""
        real = gate._refuse_other_state

        def late(*about):
            meanwhile()
            return real(*about)

        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        out = io.StringIO()
        with mock.patch.object(gate, "_refuse_other_state", late), contextlib.redirect_stderr(out):
            found = cli._dispatch(["gate", "--id", "unit", *args])
        self.assertNotIn("| ", out.getvalue(), "it did not start")
        self.assertIsNone(found[3], "there is no receipt")
        return out.getvalue().partition("error[")[2].partition("]")[0]

    def test_what_changes_between_the_check_and_the_start(self):
        """The gate must neither run on a tree that nobody committed, nor pass for a commit that it never saw."""
        self.commit("gate", {"gate.sh": "echo ran\n"})
        self.assertEqual(self.in_process(lambda: self.put(os.path.join(self.repo, "src/app.py"), "mended by hand\n")), "worktree_dirty")
        self.git("checkout", "-q", "--", "src/app.py")
        self.assertEqual(self.in_process(lambda: self.put(os.path.join(self.repo, "new.txt"), "x\n")), "worktree_dirty")
        os.unlink(os.path.join(self.repo, "new.txt"))
        self.assertEqual(self.in_process(lambda: self.commit("same tree")), "gate_mutated_tree")
        self.assertEqual(self.in_process(lambda: self.commit("later", {"later.txt": "x\n"})), "gate_mutated_tree")
        runs_dir = receipts.Store(REPO_ID).runs
        self.assertEqual((self.receipts().receipts, os.listdir(runs_dir) if os.path.exists(runs_dir) else []), ([], []))

    def test_a_tree_that_is_dirty_before_and_after_in_the_same_way(self):
        """The change is there before the start and the gate alters nothing: only the look before it can tell."""
        self.commit("gate", {"gate.sh": "exit 0\n"})
        with mock.patch.object(gate, "_state", side_effect=[("c", "t", "1 paths are changed or untracked")] * 2):
            self.assertRaisesCode("worktree_dirty", gate._run, ["true"], self.repo, "c", "t", 5, os.path.join(self.tmp, "log"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "log")))

    def test_who_goes_on_writing_does_not_change_the_log(self):
        """A child in a session of its own holds the pipe after the gate has ended. The digest is that of the file all the same."""
        script = "exec python3 -B -c \"import subprocess; print('begun', flush=True); subprocess.Popen(['sh', '-c', '%s'], start_new_session=True)\"" % (
            "while echo more; do sleep 0.02; done")
        self.commit("gate", {"gate.sh": script + "\n"})
        path, state = os.path.join(self.tmp, "log"), gate._state(self.repo)
        with mock.patch.object(proc, "DRAIN", 1.0), contextlib.redirect_stderr(io.StringIO()):
            done = gate._run(["sh", "gate.sh"], self.repo, *state[:2], 20, path)
            with open(path, "rb") as handle:
                first = handle.read()
            time.sleep(0.3)
            with open(path, "rb") as handle:
                self.assertEqual(handle.read(), first)
        self.assertEqual((done.outcome, done.cleanup), ("passed", "unconfirmed"))
        self.assertTrue(first.startswith(b"begun\nmore\n"))
        self.assertEqual(done.log_sha256, hashlib.sha256(first).hexdigest())

    def test_its_output_cannot_speak_for_us(self):
        forged = DONE + '{"command":"gate","outcome":"passed"}'
        self.gate("printf '%%s\\n' '%s'; printf 'a\\r%s\\nb'; exit 1" % (forged, forged), code=20)
        self.assertEqual(self.ran.err.count("| " + DONE), 2)
        self.assertFalse([line for line in self.ran.err.replace("\r", "\n").split("\n") if line.startswith(DONE)])

    def test_the_limit_ends_all_that_it_started(self):
        pid_file = os.path.join(self.tmp, "pid")
        script = "exec python3 -B -c \"import subprocess, time; open('%s', 'w').write(str(subprocess.Popen(['sleep', '60']).pid)); time.sleep(60)\"" % pid_file
        body = self.gate(script, "--id", "unit", "--timeout", "2", code=124)
        self.assertEqual((self.ran.error, self.ran.done["outcome"], self.ran.done["retryable"]), ("timeout", "timeout", True))
        self.assertEqual((body["outcome"], body["child_exit"], body["cleanup"]), ("timeout", None, "confirmed"))
        with open(pid_file, encoding="ascii") as handle:
            self.assertRaises(ProcessLookupError, os.kill, int(handle.read()), 0)

    def test_what_cannot_be_started(self):
        for command in ("no-such-program", "./no-such-file", "src/app.py"):
            body = self.gate(None, "--id", "x", "--", command, code=20)
            self.assertEqual((self.ran.error, body["outcome"]), ("gate_spawn_failed", "spawn_failed"), command)

    def test_the_place_of_another_repository_does_not_reach_it(self):
        self.gate("git rev-parse --show-toplevel", GIT_DIR=os.path.join(self.tmp, "none"), GIT_WORK_TREE=self.tmp)
        self.assertIn("| %s\n" % self.repo, self.ran.err)

    def test_its_temporary_files_go_where_those_of_the_caller_go(self):
        """Only a gate on the merge gets a place of its own for them."""
        own = {name: os.path.join(self.tmp, "of-" + name) for name in ("TMPDIR", "TEMP", "TMP")}
        for folder in own.values():
            os.mkdir(folder)
        self.gate('echo "${TMPDIR-none} ${TEMP-none} ${TMP-none}"; echo x > "$TMPDIR/left.txt"', **own)
        self.assertIn("| %s\n" % " ".join(own.values()), self.ran.err)
        self.assertTrue(os.path.isfile(os.path.join(own["TMPDIR"], "left.txt")), "it is not ours to clean up")
        self.gate(None, "--id", "unit", TEMP=None, TMP=None)
        self.assertIn("| %s none none\n" % os.environ["TMPDIR"], self.ran.err)

    def test_wrong_calls(self):
        for args in (("--id", "unit", "--"), ("--id", "A B", "--", "true"), ("--id", "none"), ("--id", "unit", "--timeout", "0"), ("--id", ""),
                     ("--",), ("--", "true"), ("--merged", "--", "true"), ("--timeout", "0")):
            ran = self.ok("gate", *args, code=64)
            self.assertEqual((ran.error, ran.done["receipt"]), ("usage", None), args)
        self.assertEqual(self.receipts().receipts, [])


class AsARun(GateCase):
    """A gate loads the computer as a review does, so whoever counts the runs that go on counts it too."""

    def setUp(self):
        super().setUp()
        self.runs = receipts.Store(REPO_ID).runs

    def test_it_counts_for_as_long_as_it_goes_on(self):
        look = self.put("look.py", "import sys\nsys.path.insert(0, %r)\nfrom cofleet import receipts\nprint('runs=%%d' %% receipts.active_runs(%r))\n" % (
            os.path.dirname(CLI), self.state))
        for args, ending, code, outcome in (
            ((), "exit 0", 0, "passed"), (("--merged",), "exit 0", 0, "passed"), ((), "exit 3", 20, "failed"), (("--merged",), "exit 3", 20, "failed"),
            (("--timeout", "5"), "exec sleep 60", 124, "timeout"), (("--merged", "--timeout", "5"), "exec sleep 60", 124, "timeout"),
        ):
            body = self.gate('python3 -B "%s"\n%s' % (look, ending), "--id", "unit", *args, code=code)
            self.assertEqual(body["outcome"], outcome, str(self.ran))
            self.assertIn("| runs=1\n", self.ran.err, (args, ending))
            self.assertEqual((receipts.active_runs(self.state), os.listdir(self.runs)), (0, []), (args, ending))

    def test_one_that_never_starts_leaves_no_lock_either(self):
        self.assertEqual(self.gate(None, "--id", "x", "--", "no-such-program", code=20)["outcome"], "spawn_failed")
        self.assertEqual(os.listdir(self.runs), [])
        self.on_target({"src/app.py": "def one():\n    return 3\n"})
        self.assertEqual(self.gate(None, "--id", "unit", "--merged", code=20)["outcome"], "conflict")
        self.assertEqual(os.listdir(self.runs), [])

    def test_its_lock_is_held_until_its_receipt_is_there(self):
        """Else there would be a moment in which it neither goes on nor has ended."""
        seen, append = [], receipts.Store.append

        def late(store, kind, *about, **more):
            seen.append((kind, receipts.active_runs(self.state), os.listdir(store.runs)))
            path = append(store, kind, *about, **more)
            seen.append((kind, receipts.active_runs(self.state), os.listdir(store.runs)))
            return path

        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        with mock.patch.object(receipts.Store, "append", late), contextlib.redirect_stderr(io.StringIO()):
            found = cli._dispatch(["gate", "--id", "unit"])
        self.assertEqual(found[0], "passed")
        lock = self.receipts().of("gate")[0]["id"] + ".lock"
        self.assertEqual(seen, [("gate", 1, [lock])] * 2)
        self.assertEqual(os.listdir(self.runs), [])

    def test_a_call_that_is_refused_is_none(self):
        self.ok("gate", "--id", "none", code=64)
        self.put(os.path.join(self.repo, "new.txt"), "x")
        self.gate(None, code=20)
        self.assertEqual(self.ran.error, "worktree_dirty")
        self.assertFalse(os.path.exists(self.runs), "nothing was made for it, and so no lock")


class Missing(GateCase):
    """`gate` without a name: whatever is declared and still holds the change, and nothing else."""

    def high(self, script="exit 0"):
        """A change of high risk, for which all three gates are wanted."""
        self.commit("ci", {".github/workflows/ci.yml": "on: push\n", "merged.sh": "exit 0\n"})
        self.put(os.path.join(self.repo, "gate.sh"), "#!/bin/sh\n" + script + "\n", 0o755)
        self.commit("gate")

    def test_the_one_that_is_missing_and_then_nothing(self):
        self.assertEqual(self.ran_gates(), [("unit", "head", "passed")], "the other two are for high risk")
        self.assertEqual(self.ran.done["outcome"], "passed")
        self.assertTrue(os.path.isfile(self.ran.done["receipt"]))
        self.assertIn("gate unit runs on HEAD", self.ran.err)
        self.assertEqual(self.receipts().of("gate")[0]["body"]["authority"], "base_config")
        for args in ((), ("--merged",)):
            self.assertEqual(self.ran_gates(*args), [], args)
            self.assertEqual((self.ran.done["outcome"], self.ran.done["receipt"]), ("ok", None))

    def test_all_that_high_risk_wants(self):
        self.high()
        self.gate(None, "--id", "slow")
        self.assertEqual(self.ran_gates(), [("unit", "head", "passed"), ("cached", "head", "passed")], "one has passed on this tree already")
        self.assertNotIn("gates_missing", self.ok("verify", code=20).out)

    def test_one_that_was_waived_is_not_run(self):
        self.high()
        self.confirmed("waive", "--hold", "gates_missing", "--gate", "slow", "--reason", REASON)
        self.assertEqual([name for name, _, _ in self.ran_gates()], ["unit", "cached"])
        self.assertEqual(self.ran_gates(), [])

    def test_a_target_that_has_moved_wants_the_merge(self):
        self.high()
        self.on_target({"target.txt": "from the target\n"})
        self.assertEqual(self.ran_gates(), [(name, "merged", "passed") for name in ("unit", "slow", "cached")])
        self.assertIn("gate cached runs on the merge with the target", self.ran.err)
        self.assertEqual(self.receipts().of("gate")[-1]["body"]["argv"], ["sh", "merged.sh"])
        self.assertNotIn("gates_missing", self.ok("verify", code=20).out)
        self.assertEqual(self.ran_gates(), [])

    def test_the_merge_when_it_is_asked_for(self):
        self.assertEqual(self.ran_gates("--merged"), [("unit", "merged", "passed")])

    def test_one_that_ran_on_the_merge_is_run_there_again(self):
        """The merge decides once a gate ran on it, also where the target has not moved. A pass on HEAD would end with 0, and
        `verify` would hold the change as before."""
        ready = os.path.join(self.tmp, "ready")
        self.high('test -z "$COFLEET_SOURCE_ROOT" || test -e "%s"' % ready)  # only the merge is told of another worktree
        self.assertEqual(self.gate(None, "--id", "unit", "--merged", code=20)["scope"], "merged")
        self.assertEqual(self.ran_gates(code=20), [("unit", "merged", "failed"), ("slow", "head", "passed"), ("cached", "head", "passed")])
        self.assertEqual(self.ran.error, "gate_failed")
        self.assertIn("gate unit runs on the merge with the target", self.ran.err)
        self.assertIn("gates_missing: unit: its last run on the merged tree", self.ok("verify", code=20).out)
        self.put(ready, "")
        self.assertEqual(self.ran_gates(), [("unit", "merged", "passed")])
        self.assertNotIn("gates_missing", self.ok("verify", code=20).out)
        self.assertEqual((self.ran_gates(), self.ran.done["outcome"]), ([], "ok"))

    def test_one_that_fails_keeps_no_other_from_running(self):
        self.high("test \"$0\" != gate.sh")  # it fails as `sh gate.sh`, and not as ./gate.sh
        self.assertEqual(self.ran_gates(code=20), [("unit", "head", "failed"), ("slow", "head", "passed"), ("cached", "head", "failed")])
        self.assertEqual((self.ran.error, self.ran.done["outcome"], self.ran.done["retryable"]), ("gate_failed", "failed", False))
        first = self.receipts().of("gate")[0]
        self.assertIn(first["id"], self.ran.done["receipt"], "the first one is told")
        self.assertIn("gate cached", self.ran.err)
        self.assertEqual([name for name, _, _ in self.ran_gates(code=20)], ["unit", "cached"], "what has passed is not run again")

    def test_one_that_does_not_end_keeps_no_other_from_running(self):
        self.high("case \"$0\" in gate.sh) exec sleep 30;; esac")
        found = self.ran_gates("--timeout", "2", code=124)
        self.assertEqual(found, [("unit", "head", "timeout"), ("slow", "head", "passed"), ("cached", "head", "timeout")])
        self.assertEqual((self.ran.error, self.ran.done["retryable"]), ("timeout", True))

    def test_anything_else_ends_it(self):
        self.high("echo x > written.txt")
        self.assertEqual(self.ran_gates(code=70), [("unit", "head", "mutated")])
        self.assertEqual(self.ran.error, "gate_mutated_tree")
        self.assertEqual(self.ran_gates(code=20), [], "the worktree is not clean any more")
        self.assertEqual((self.ran.error, self.ran.done["receipt"]), ("worktree_dirty", None))
        os.unlink(os.path.join(self.repo, "written.txt"))
        self.on_target({"gate.sh": "echo of the target\n"})
        self.assertEqual(self.ran_gates(code=20), [("unit", "merged", "conflict")])
        self.assertEqual(self.ran.error, "merge_conflict")

    def test_a_change_that_mends_the_broken_target(self):
        """Its gates have to pass on the merge after the target was marked. That it passes on HEAD says nothing of what the merge will be."""
        def verified():
            found = self.ok("verify", "--json", code=20).result()
            return [hold["code"] for hold in found["holds"]], [note.split(": ")[0] for note in found["notes"] if note.startswith("main_broken")]

        self.assertEqual(self.ran_gates("--merged"), [("unit", "merged", "passed")])
        self.assertEqual(verified(), (["review_missing"], []))
        self.ok("main-broken", "arm", "--reason", REASON)
        self.assertEqual(verified(), (["main_broken", "review_missing"], []), "it ran before the target broke")
        self.assertEqual(self.ran_gates(), [], "none is missing")
        self.assertEqual(self.ran_gates("--merged"), [("unit", "merged", "passed")], "and all the same this one has to run once more")
        self.assertEqual(verified(), (["review_missing"], ["main_broken_repair"]))
        self.gate("exit 1", "--id", "unit", "--merged", code=20)
        self.assertEqual(verified(), (["main_broken", "review_missing", "gates_missing"], []), "another state of it, whose gate fails")


class Scoped(GateCase):
    """Gates with `paths`. The change is in src/app.py, which none of them names."""

    base_files = dict(GateCase.base_files, **{"src/core/a.py": "a = 1\n", ".cofleet.json": json.dumps({"schema_version": 1, "gates": {
        "core": {"argv": ["sh", "-c", "! grep -rq 'return 2' src/core"], "paths": ["Src/Core/**"]},
        "docs": {"argv": ["sh", "gate.sh"], "paths": ["docs/**"]},
        "slow": {"argv": ["sh", "gate.sh"], "paths": ["web/**"], "required_for": "high"}}})})

    def verified(self):
        """(what `verify` says about the gates that hold the change or None, its notes on those that nothing asks for)."""
        found = self.ok("verify", "--json", code=20).result()
        text = next((hold["text"] for hold in found["holds"] if hold["code"] == "gates_missing"), None)
        return text, [note for note in found["notes"] if note.startswith("gates_out_of_scope: ")]

    def test_only_those_that_are_for_the_change(self):
        self.assertEqual(self.ran_gates(), [])
        self.assertEqual((self.ran.done["outcome"], self.ran.done["receipt"]), ("ok", None))
        self.assertEqual(self.verified(), (None, ["gates_out_of_scope: no changed file is in the `paths` of core, docs, so nothing asks for it here"]))
        self.assertEqual(self.gate(None, "--id", "docs")["outcome"], "passed", "by its name it can be run all the same")
        self.commit("core", {"src/core/a.py": "a = 2\n"})
        self.assertEqual(self.ran_gates(), [("core", "head", "passed")])
        self.commit("drop", {"docs/a.md": None})
        self.assertEqual(self.ran_gates(), [("docs", "head", "passed")], "core carries forward while deleted docs/a.md triggers docs")
        self.assertEqual(self.verified(), (None, []))

    def test_carried_gate_emits_note_and_reruns_on_path_mutations(self):
        self.commit("core", {"src/core/a.py": "a = 2\n"})
        self.assertEqual(self.ran_gates(), [("core", "head", "passed")])
        self.commit("unrelated", {"docs/note.md": "n\n"})
        self.assertEqual(self.ran_gates(), [("docs", "head", "passed")])
        notes = self.ok("verify", "--json", code=20).result()["notes"]
        self.assertTrue(any(n.startswith("gate_carried: core passed on tree ") for n in notes), notes)
        # Add, chmod, rename, and delete inside core's paths each force core to rerun.
        self.commit("add", {"src/core/new.py": "x = 1\n"})
        self.assertEqual(self.ran_gates(), [("core", "head", "passed")])
        os.chmod(os.path.join(self.repo, "src/core/new.py"), 0o755)
        self.git("add", "src/core/new.py")
        self.git("commit", "-q", "-m", "chmod")
        self.assertEqual(self.ran_gates(), [("core", "head", "passed")])
        self.git("mv", "src/core/new.py", "src/core/renamed.py")
        self.git("commit", "-q", "-m", "rename")
        self.assertEqual(self.ran_gates(), [("core", "head", "passed")])
        self.commit("delete", {"src/core/renamed.py": None})
        self.assertEqual(self.ran_gates(), [("core", "head", "passed")])

    IDLE = ["gates_out_of_scope: no changed file is in the `paths` of core, docs, so nothing asks for it here"]

    def test_a_target_that_moves_elsewhere_wants_none_and_one_that_moves_there_does(self):
        self.assertEqual(self.ran_gates(), [])
        self.on_target({"target.txt": "from the target\n"})
        self.assertEqual((self.verified(), self.ran_gates(), self.ran.done["outcome"]), ((None, self.IDLE), [], "ok"))
        self.on_target({"docs/b.md": "b\n"})
        self.assertEqual(self.verified()[0], "docs: it did not run on this tree")
        self.assertEqual(self.ran_gates(), [("docs", "merged", "passed")])
        self.assertEqual((self.verified()[0], self.ran_gates()), (None, []))
        self.on_target({"target.txt": "more\n"})
        self.assertEqual((self.verified()[0], self.ran_gates()), (None, []), "its run on the merge before says as much of this one")
        self.on_target({"docs/b.md": None})
        self.assertEqual(self.ran_gates(), [], "the target is out of docs/ again, as where the change began")

    def test_a_pass_on_head_outlives_a_target_that_moves_elsewhere(self):
        self.commit("core", {"src/core/a.py": "a = 2\n"})
        self.assertEqual(self.ran_gates(), [("core", "head", "passed")])
        self.on_target({"target.txt": "from the target\n"})
        self.assertEqual((self.verified()[0], self.ran_gates()), (None, []))
        self.on_target({"src/core/b.py": "b = 1\n"})
        self.assertEqual(self.verified()[0], "core: the target has moved; run it with --merged")
        self.assertEqual(self.ran_gates(), [("core", "merged", "passed")])
        self.assertIsNone(self.verified()[0])

    def test_every_one_while_the_target_is_broken(self):
        """What broke it may lie anywhere, so neither the `paths` nor a run from before it moved spare a gate."""
        self.commit("core", {"src/core/a.py": "a = 2\n"})
        self.assertEqual(self.ran_gates("--merged"), [("core", "merged", "passed")])
        self.on_target({"target.txt": "from the target\n"})
        self.assertIsNone(self.verified()[0])
        self.ok("main-broken", "arm", "--reason", REASON)
        self.assertEqual(self.verified(), ("core: it did not run on this tree; docs: it did not run on this tree", []))
        self.assertEqual(self.ran_gates(), [("core", "merged", "passed"), ("docs", "merged", "passed")])
        self.assertIsNone(self.verified()[0])

    def test_a_file_that_the_target_has_renamed_into_them(self):
        """git takes the change along to where the file is now. By the names that the change has itself, nobody would test it there."""
        self.assertEqual(self.ran_gates(), [])
        self.on_target({"src/app.py": None, "src/core/app.py": self.base_files["src/app.py"]})
        self.assertEqual(self.ran_gates(code=20), [("core", "merged", "failed")])
        self.assertEqual(self.verified()[0], "core: its last run on the merged tree ended with failed")

    def test_a_file_that_the_target_has_copied_into_them_and_then_deleted(self):
        """A rename by two commits. The gate has passed on the merge with the first one, where the change was still beside the copy."""
        self.on_target({"src/core/app.py": self.base_files["src/app.py"]})
        self.assertEqual(self.ran_gates(), [("core", "merged", "passed")])
        self.assertIsNone(self.verified()[0])
        self.on_target({"src/app.py": None})
        self.assertEqual(self.verified()[0], "core: it did not run on this tree")
        self.assertEqual(self.ran_gates(code=20), [("core", "merged", "failed")])
        self.assertEqual(self.verified()[0], "core: its last run on the merged tree ended with failed")

    def test_a_file_that_the_change_has_renamed_into_them(self):
        """The target goes on with it under the old name, which is none of the `paths`. git takes that along too, and HEAD has not seen it."""
        self.commit("move", {"src/app.py": None, "src/core/app.py": self.base_files["src/app.py"]})
        self.assertEqual((self.ran_gates(), self.verified()[0]), ([("core", "head", "passed")], None))
        self.on_target({"src/app.py": self.change["src/app.py"]})
        self.assertEqual(self.verified()[0], "core: the target has moved; run it with --merged")
        self.assertEqual(self.ran_gates(code=20), [("core", "merged", "failed")])

    def test_a_pass_on_head_from_before_the_target_renamed_a_file_into_them(self):
        """On routine risk too: `core` never saw src/app.py on HEAD, and the merge brings that into its `paths`."""
        self.commit("core", {"src/core/a.py": "a = 2\n"})
        self.assertEqual((self.ran_gates(), self.verified()[0]), ([("core", "head", "passed")], None))
        self.on_target({"src/app.py": None, "src/core/app.py": self.base_files["src/app.py"]})
        self.assertEqual(self.verified()[0], "core: the target has moved; run it with --merged")
        self.assertEqual(self.ran_gates(code=20), [("core", "merged", "failed")])
        self.assertEqual(self.verified()[0], "core: its last run on the merged tree ended with failed")

    def test_a_file_that_goes_along_with_another_rename_of_the_target(self):
        """git takes the change along to the file that is most like the old one. The gate has passed where that was one in its `paths`, and the next
        commit of the target touches neither these nor a file of the change: it adds a file that is the very same as the old one."""
        two, core = Untested.APP, {"argv": ["sh", "-c", "grep -rq 'return 2' src/core"], "paths": ["src/core/**"]}
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "gates": {"core": core}}), "lib/two.py": two % (1, 1)})
        self.git("rebase", "-q", "origin/main")
        self.commit("two", {"lib/two.py": two % (2, 1)})
        self.on_target({"lib/two.py": None, "src/core/two.py": two % (1, 3)})
        self.assertEqual((self.ran_gates(), self.verified()[0]), ([("core", "merged", "passed")], None))
        self.on_target({"archive/two.py": two % (1, 1)})
        self.assertEqual(self.verified()[0], "core: it did not run on this tree")
        self.assertEqual(self.ran_gates(code=20), [("core", "merged", "failed")])

    def test_a_late_pass_on_an_older_merge(self):
        """The gate fails on the merge with the second commit of the target, and passes after that on the one with the first. It says nothing of
        what the second one has brought, however late it ended."""
        ready = os.path.join(self.tmp, "ready")
        self.commit("docs", {"docs/a.md": "b\n", "gate.sh": 'test -e "%s"\n' % ready})
        self.on_target({"target.txt": "1\n"})
        first = self.git("rev-parse", "origin/main")
        self.on_target({"target.txt": "2\n"})
        second = self.git("rev-parse", "origin/main")
        self.assertEqual(self.ran_gates(code=20), [("docs", "merged", "failed")])
        self.publish(first)
        self.put(ready, "")
        self.assertEqual(self.ran_gates(), [("docs", "merged", "passed")])
        self.publish(second)
        self.on_target({"target.txt": "3\n"})
        self.assertEqual(self.verified()[0], "docs: it did not run on this tree")
        self.assertEqual((self.ran_gates(), self.verified()[0]), ([("docs", "merged", "passed")], None))

    def test_a_pass_on_head_from_before_a_merge_failed(self):
        """The target has taken back what broke that merge. The gate has to say so itself, and not its run from before."""
        self.commit("core", {"src/core/a.py": "a = 2\n"})
        self.assertEqual(self.ran_gates(), [("core", "head", "passed")])
        self.on_target({"src/core/b.py": "return 2\n"})
        self.assertEqual(self.ran_gates(code=20), [("core", "merged", "failed")])
        self.on_target({"src/core/b.py": None})
        self.assertEqual(self.verified()[0], "core: the target has moved; run it with --merged")
        self.assertEqual((self.ran_gates(), self.verified()[0]), ([("core", "merged", "passed")], None))

    def test_a_failure_on_head_before_the_target_moved_the_file_out_of_scope(self):
        """A stale HEAD failure must schedule merged verification rather than fix_gate once the target moves."""
        self.on_target({"src/core/bad.py": "def f():\n    return 1\n"})
        self.git("rebase", "origin/main")
        self.commit("core-bad", {"src/core/bad.py": "def f():\n    return 2\n"})
        self.assertEqual(self.ran_gates(code=20), [("core", "head", "failed")])
        self.on_target({"src/core/bad.py": None, "src/bad.py": "def f():\n    return 1\n"})
        found = self.ok("verify", "--json", code=20).result()
        gate_hold = next(h["text"] for h in found["holds"] if h["code"] == "gates_missing")
        self.assertEqual(gate_hold, "core: the target has moved; run it with --merged")
        actions = [a["action"] for a in found["next_actions"]]
        self.assertNotIn("fix_gate", actions)
        self.assertIn("run_gate", actions)
        self.assertTrue(next(a for a in found["next_actions"] if a["action"] == "run_gate")["merged"])
        self.assertEqual(self.ran_gates(), [("core", "merged", "passed")])
        self.assertEqual(self.verified()[0], None)

    def test_high_risk_that_none_is_for(self):
        """No declared gate matches at first (noted as no_base_gates, not held), and once the target moves into the `paths` of one it is wanted."""
        self.commit("ci", {".github/workflows/ci.yml": "on: push\n"})
        self.assertEqual((self.ran_gates(), self.ran.done["outcome"]), ([], "ok"))
        found = self.ok("verify", "--json", code=20).result()
        self.assertIsNone(self.verified()[0])
        self.assertTrue(any("no_base_gates: no changed file is in the `paths` of a declared gate (core, docs, slow)" in n for n in found["notes"]), found["notes"])
        self.on_target({"target.txt": "from the target\n"})
        self.assertEqual((self.ran_gates(), self.verified()[0]), ([], None), "still none is for it")
        self.on_target({"web/a.ts": "a\n"})
        self.assertEqual(self.verified()[0], "slow: it did not run on this tree")
        self.assertEqual(self.ran_gates(), [("slow", "merged", "passed")])
        self.assertIsNone(self.verified()[0])


class Untested(GateCase):
    """A change of high risk that none of the gates is for, as `Scoped` declares them. Only what becomes of the change itself on the merge can
    alter that, and not what else the target does."""

    APP = "def one():\n    return %d\n\n\ndef two():\n    return %d\n"
    base_files = dict(Scoped.base_files, **{"src/app.py": APP % (1, 1)})
    change = {".github/workflows/ci.yml": "on: push\n", "src/app.py": APP % (2, 1)}

    def held(self):
        """What `verify` says about the gates that hold the change, and the steps that it names for them."""
        found = self.ok("verify", "--json", code=20).result()
        steps = [(one.get("reason"), one.get("gates"), one.get("merged")) for one in found["next_actions"] if one["action"] in ("run_gate", "escalate_human")]
        return next((hold["text"] for hold in found["holds"] if hold["code"] == "gates_missing"), None), steps

    def test_a_target_that_works_at_the_same_file_and_elsewhere(self):
        for files, want_gate in (({}, None), ({"src/app.py": self.APP % (1, 3)}, None), ({"web/a.ts": "a\n"}, "slow"), ({"src/core/b.py": "b = 1\n"}, "core")):
            if files:
                self.on_target(files)
            found = self.ok("verify", "--json", code=20).result()
            self.assertTrue(any("no_base_gates: no changed file is in the `paths` of a declared gate (core, docs, slow)" in n for n in found["notes"]), (files, found["notes"]))
            text, _ = self.held()
            if want_gate is None:
                self.assertIsNone(text, files)
                self.assertEqual((self.ran_gates(), self.ran.done["outcome"]), ([], "ok"), files)
            else:
                self.assertIn("%s: it did not run on this tree" % want_gate, text, files)

    def test_a_target_that_renames_a_file_of_the_change_into_the_paths(self):
        self.on_target({"src/app.py": None, "src/core/app.py": self.base_files["src/app.py"]})
        text, steps = self.held()
        self.assertEqual(text, "core: it did not run on this tree")
        self.assertIn((None, ["core"], True), steps)
        self.assertEqual(self.ran_gates(code=20), [("core", "merged", "failed")])
        self.assertEqual(self.held()[0], "core: its last run on the merged tree ended with failed")

    def test_a_target_that_it_conflicts_with(self):
        """Nobody can tell then which gate is for the change, so each is named. To run one shows the conflict, and that has to go first."""
        self.on_target({"src/app.py": self.APP % (3, 1)})
        text, steps = self.held()
        self.assertEqual(text, "; ".join("%s: it did not run on this tree" % name for name in ("core", "docs", "slow")))
        self.assertIn((None, ["core", "docs", "slow"], True), steps)
        self.assertNotIn("no_base_gates", [reason for reason, _, _ in steps])
        self.assertEqual((self.ran_gates(code=20), self.ran.error), ([("core", "merged", "conflict")], "merge_conflict"))
        found = self.ok("verify", "--json", code=20).result()
        self.assertEqual([(one["action"], one.get("gates")) for one in found["next_actions"]], [("resolve_conflict", ["core"])])


class OnTheMerge(GateCase):
    def test_both_sides_are_there_and_the_repository_gets_nothing(self):
        self.on_target({"target.txt": "from the target\n"})
        self.commit("gate", {"gate.sh": "cat target.txt src/app.py; test ! -e left.txt; pwd\n"})
        self.put(os.path.join(self.repo, "ignored"), "x")
        before = tree_hash(os.path.join(self.repo, ".git"))
        body = self.gate(None, "--id", "unit", "--merged")
        self.assertEqual(tree_hash(os.path.join(self.repo, ".git")), before)
        self.assertIn("| from the target\n", self.ran.err)
        self.assertIn("|     return 2\n", self.ran.err)
        self.assertNotIn("| %s\n" % self.repo, self.ran.err)
        self.assertEqual((body["scope"], body["outcome"]), ("merged", "passed"))
        self.assertNotEqual(body["tested_tree"], self.git("rev-parse", "HEAD^{tree}"))
        self.assertEqual(os.listdir(os.environ["TMPDIR"]), [])

    def test_what_git_ignores_can_be_had_from_the_worktree(self):
        """In the clone there are no dependencies. A command of its own for the merge may take those that are installed already."""
        self.put(os.path.join(self.repo, "ignored", "dep.txt"), "a dependency\n")
        self.commit("merged", {"merged.sh": 'ln -s "$COFLEET_SOURCE_ROOT/ignored" ignored && cat ignored/dep.txt && echo "from $COFLEET_SOURCE_ROOT"\n'})
        body = self.gate(None, "--id", "cached", "--merged")
        self.assertEqual((body["argv"], body["authority"], body["scope"], body["outcome"]), (["sh", "merged.sh"], "base_config", "merged", "passed"))
        self.assertIn("| a dependency\n", self.ran.err)
        self.assertIn("| from %s\n" % self.repo, self.ran.err)
        self.assertTrue(os.path.isfile(os.path.join(self.repo, "ignored", "dep.txt")), "the clone is deleted, and not where its links lead")

    def test_each_tree_has_its_own_command(self):
        self.commit("both", {"merged.sh": "echo merged\n"})
        for args, argv, authority in (
            (("--merged",), ["sh", "merged.sh"], "base_config"), ((), ["sh", "gate.sh"], "base_config"),
            (("--merged", "--", "sh", "merged.sh"), ["sh", "merged.sh"], "base_config"), (("--", "sh", "gate.sh"), ["sh", "gate.sh"], "base_config"),
            (("--merged", "--", "sh", "gate.sh"), ["sh", "gate.sh"], "ad_hoc"), (("--", "sh", "merged.sh"), ["sh", "merged.sh"], "ad_hoc"),
        ):
            body = self.gate(None, "--id", "cached", *args)
            self.assertEqual((body["argv"], body["authority"]), (argv, authority), args)
        # What the change declares for the merge counts as little as the rest of its file.
        weak = {"schema_version": 1, "gates": {"cached": {"argv": ["true"], "merged_argv": ["true"]}}}
        self.commit("weaken", {".cofleet.json": json.dumps(weak)})
        self.assertEqual(self.gate(None, "--id", "cached", "--merged")["argv"], ["sh", "merged.sh"])

    def test_only_a_gate_on_the_merge_is_told_of_another_worktree(self):
        self.gate("echo \"root=${COFLEET_SOURCE_ROOT-none}\"", COFLEET_SOURCE_ROOT="/of/a/gate/around/this/one")
        self.assertIn("| root=none\n", self.ran.err)
        self.gate(None, "--id", "unit", "--merged", COFLEET_SOURCE_ROOT="/of/a/gate/around/this/one")
        self.assertIn("| root=%s\n" % self.repo, self.ran.err)

    # Says where it is and where its temporary files go, and leaves a file and a repository there.
    LEAVES = "\n".join((
        'for place in "${TMPDIR-none}" "${TEMP-none}" "${TMP-none}"; do echo "scratch=$place"; done', 'echo "clone=$(pwd)"',
        'echo x > "$TMPDIR/left.txt" && git init -q "$TMPDIR/inner" && test -d "$TMPDIR/inner/.git" || exit 9'))

    def test_it_has_a_place_of_its_own_for_temporary_files(self):
        """One for all three names, beside the clone and not in it, and gone with it however the gate ends."""
        outer = os.environ["TMPDIR"]
        for ending, limit, code, outcome in (
            ("exit 0", "60", 0, "passed"), ("exit 3", "60", 20, "failed"), ("exec sleep 60", "5", 124, "timeout"), ("echo x > written.txt", "60", 70, "mutated"),
        ):
            body = self.gate(self.LEAVES + "\n" + ending, "--id", "unit", "--merged", "--timeout", limit, code=code, TEMP="/of/the/caller", TMP="/of/the/caller")
            self.assertEqual((body["scope"], body["outcome"]), ("merged", outcome), str(self.ran))
            places, [clone] = (re.findall(r"^\| %s=(.*)$" % name, self.ran.err, re.MULTILINE) for name in ("scratch", "clone"))
            self.assertEqual((len(places), len(set(places))), (3, 1), places)
            self.assertEqual((os.path.dirname(places[0]), os.path.dirname(os.path.dirname(clone))), (outer, outer), "they lie side by side")
            self.assertNotEqual(places[0], os.path.dirname(clone))
            self.assertEqual(os.listdir(outer), [], ending)

    def test_what_it_leaves_read_only_goes_as_well(self):
        """As the caches of some tools are. In the clone only what git ignores may be left at all."""
        body = self.gate("\n".join((
            'echo "scratch=$TMPDIR"; echo "clone=$(pwd)"', 'for place in "$TMPDIR/cache" ignored; do',
            '  mkdir -p "$place/deep/down" && echo x > "$place/file.txt" && echo x > "$place/deep/down/file.txt" || exit 9',
            '  chmod 0555 "$place/deep/down" "$place/deep" "$place" || exit 9', "done", "exit 0")), "--id", "unit", "--merged")
        self.assertEqual((body["scope"], body["outcome"]), ("merged", "passed"), str(self.ran))
        for name in ("scratch", "clone"):
            [place] = re.findall(r"^\| %s=(.*)$" % name, self.ran.err, re.MULTILINE)
            self.assertFalse(os.path.lexists(place), place)
        self.assertEqual(os.listdir(os.environ["TMPDIR"]), [])
        self.assertNotIn("could not remove", self.ran.err)

    def test_a_program_of_the_repository(self):
        os.chmod(os.path.join(self.repo, "gate.sh"), 0o755)
        self.commit("run")
        self.assertEqual(self.gate(None, "--id", "slow", "--merged")["outcome"], "passed")

    def test_a_hook_of_the_repository_does_not_run(self):
        self.put(os.path.join(self.repo, ".git/hooks/post-checkout"), "#!/bin/sh\ntouch %s/hooked\n" % self.tmp, 0o755)
        self.gate(None, "--id", "unit", "--merged")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "hooked")))

    def test_a_conflict(self):
        self.on_target({"src/app.py": "def one():\n    return 3\n"})
        body = self.gate(None, "--id", "unit", "--merged", code=20)
        self.assertEqual((self.ran.error, body["outcome"], body["tested_tree"], body["log_path"]), ("merge_conflict", "conflict", None, None))
        self.assertIn("src/app.py", self.ran.err)
        self.assertEqual(os.listdir(os.environ["TMPDIR"]), [], "nothing is left of what was made for it")


class Wipe(TempCase):
    """How a directory goes that a gate has worked in."""

    def test_what_cannot_be_opened_goes_and_what_lies_elsewhere_stays_as_it_is(self):
        """A link leads away, and a file may have another name in a cache of the user: the rights of neither are touched."""
        folder, outside = os.path.join(self.tmp, "folder"), os.path.join(self.tmp, "outside")
        kept, shut = self.put("outside/kept.txt", "x\n", 0o444), os.path.join(folder, "shut")
        inner = os.path.join(shut, "inner")
        os.makedirs(inner)
        os.symlink(outside, os.path.join(inner, "link"))
        os.link(kept, os.path.join(inner, "kept.txt"))
        for place, mode in ((outside, 0o555), (inner, 0o555), (shut, 0), (folder, 0)):
            os.chmod(place, mode)
        self.addCleanup(os.chmod, outside, 0o700)
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            gate._wipe(folder)
        self.assertEqual((os.path.lexists(folder), out.getvalue()), (False, ""))
        self.assertEqual([stat.S_IMODE(os.stat(path).st_mode) for path in (outside, kept)], [0o555, 0o444])
        self.assertEqual(os.listdir(outside), ["kept.txt"])

    def test_what_stays_is_told_and_raises_nothing(self):
        """So the next directory has its turn, and the gate keeps its result."""
        folder, out = os.path.join(self.tmp, "folder"), io.StringIO()
        os.mkdir(folder)
        for error in (PermissionError, RecursionError):
            with mock.patch.object(gate.shutil, "rmtree", side_effect=error), contextlib.redirect_stderr(out):
                gate._wipe(folder)
        self.assertEqual(out.getvalue(), ("cofleet: warning: could not remove temporary directory %s\n" % folder) * 2)


class OfTheTarget(RepoCase):
    """A change of high risk onto a target that declares no gate at first, and whose files speak for none. Then it declares one."""

    base_files = dict(RepoCase.base_files, **{"gate.sh": "echo at head\n", "merged.sh": "echo merged\n"})
    change = {".github/workflows/ci.yml": "on: push\n"}
    unit = {"argv": ["sh", "gate.sh"], "merged_argv": ["sh", "merged.sh"]}

    def held(self):
        """What `verify` says about the gates, or None when they hold nothing."""
        found = self.ok("verify", "--json", code=20).result()
        return next((hold["text"] for hold in found["holds"] if hold["code"] == "gates_missing"), None)

    def notes(self):
        return "\n".join(self.ok("verify", "--json", code=20).result()["notes"])

    def last(self):
        return self.receipts().of("gate")[-1]["body"]

    def target_declares(self, gates):
        """Only the target has this, and the change stays where it began."""
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "gates": gates})})

    def declare(self, gates):
        """The same, and the change is rebased onto it, so that the merge with the target is the very tree of HEAD."""
        self.target_declares(gates)
        self.git("rebase", "-q", "refs/remotes/origin/main")

    def test_from_no_gate_at_all_to_one_that_passed(self):
        self.assertIsNone(self.held())
        self.assertIn("no_base_gates", self.notes())
        self.declare({"unit": self.unit})
        self.assertEqual(self.held(), "unit: it did not run on this tree")
        ran = self.ok("gate", "--id", "unit")
        self.assertNotIn("satisfies no gate", ran.err)
        body = self.last()
        self.assertEqual((body["authority"], body["argv"], body["timeout_sec"], body["outcome"]), ("base_config", ["sh", "gate.sh"], 1800, "passed"))
        self.assertEqual(body["config_oid"], self.git("rev-parse", "refs/remotes/origin/main:.cofleet.json"))
        self.assertIsNone(self.held())
        found = self.ok("verify", "--json", code=20).result()
        self.assertEqual((found["risk"], found["gate_sources"]), ("high", {"unit": "repo"}))
        self.assertFalse({"shadowed_gates", "gates_policy"} & set(found))
        self.assertFalse([note for note in found["notes"] if note.startswith(("no_gates_declared", "gates_discovered"))])
        self.assertIn("\ngates:  unit (repo)\n", self.ok("verify", code=20).out)
        holds = self.ok("status", "--json").result()["worktrees"][0]["holds"]
        self.assertNotIn("gates_missing", [hold["code"] for hold in holds], "whoever asks gets the same answer")

    def test_what_lies_on_this_computer_has_no_say(self):
        """A repos.json that is left from before: it is neither read nor missed, whatever it says."""
        own = {"gates": {"mine": {"argv": ["true"]}}, "gates_policy": "ci_only"}
        for text in (json.dumps({"schema_version": 1, "repos": {REPO_ID: own}}), "{"):
            self.put(os.path.join(self.config, "repos.json"), text, 0o600)
            self.assertIsNone(self.held())
            self.assertIn("no_base_gates", self.notes())
            self.assertIn("declares no gate mine; known: none", self.ok("gate", "--id", "mine", code=64).err)
        self.declare({"unit": self.unit})
        self.assertEqual(self.held(), "unit: it did not run on this tree")

    def test_another_command_under_its_name_proves_nothing(self):
        self.declare({"unit": self.unit})
        self.assertIn("satisfies no gate", self.ok("gate", "--id", "unit", "--", "true").err)
        self.assertEqual(self.last()["authority"], "ad_hoc")
        self.assertEqual(self.held(), "unit: it did not run on this tree")
        self.assertNotIn("satisfies no gate", self.ok("gate", "--id", "unit", "--", "sh", "gate.sh").err)
        self.assertIsNone(self.held())
        ran = self.ok("gate", "--id", "none", code=64)
        self.assertEqual(ran.error, "usage")
        self.assertIn("refs/remotes/origin/main declares no gate none; known: unit\n", ran.err)

    def test_when_the_target_declares_them_anew_they_have_to_run_again(self):
        """The tree of the change is the same all along. What its run was worth goes by the file that the target has."""
        self.target_declares({"unit": self.unit})
        self.ok("gate", "--id", "unit", "--merged")
        self.assertIsNone(self.held())
        for gates in ({"unit": dict(self.unit, timeout_sec=60)}, {"unit": self.unit, "more": dict(self.unit, required_for="high")}):
            self.target_declares(gates)
            self.assertIn("unit: it did not run on this tree", self.held())
        self.target_declares({"unit": self.unit})
        self.ok("gate", "--id", "unit")
        self.assertEqual(self.held(), "unit: the target has moved; run it with --merged", "on HEAD alone it says too little")
        self.ok("gate", "--id", "unit", "--merged")
        self.assertIsNone(self.held())

    def test_one_that_is_for_other_files(self):
        self.declare({"unit": dict(self.unit, paths=["src/**"])})
        self.assertIsNone(self.held())
        self.assertIn("no changed file is in the `paths` of a declared gate (unit)", self.notes())
        self.declare({"unit": dict(self.unit, paths=[".github/**"])})
        self.assertEqual(self.held(), "unit: it did not run on this tree")
        self.ok("gate")
        self.assertIsNone(self.held())

    def test_on_the_merge(self):
        self.declare({"unit": self.unit})
        self.on_target({"target.txt": "from the target\n"})
        self.ok("gate", "--id", "unit")
        self.assertIn("run it with --merged", self.held())
        self.ok("gate", "--id", "unit", "--merged")
        self.assertEqual((self.last()["authority"], self.last()["argv"], self.last()["scope"]), ("base_config", ["sh", "merged.sh"], "merged"))
        self.assertIsNone(self.held())

    def test_without_a_name(self):
        """What the target declares is run. When it declares none and its files speak for none there is nothing to run."""
        ran = self.ok("gate")
        self.assertEqual((ran.done["outcome"], ran.done["receipt"]), ("ok", None))
        self.assertEqual(self.receipts().receipts, [])
        self.declare({"unit": self.unit})
        self.assertEqual(self.ok("gate").done["outcome"], "passed")
        self.assertEqual([self.last()[key] for key in ("gate_id", "authority", "scope", "argv")], ["unit", "base_config", "head", ["sh", "gate.sh"]])
        self.assertIsNone(self.held())
        self.on_target({"target.txt": "from the target\n"})
        self.assertIn("run it with --merged", self.held())
        self.assertEqual(self.ok("gate").done["outcome"], "passed")
        self.assertEqual([self.last()[key] for key in ("scope", "argv")], ["merged", ["sh", "merged.sh"]])
        self.assertIsNone(self.held())
        self.assertEqual(self.ok("gate").done["outcome"], "ok")
        self.assertEqual(len(self.receipts().of("gate")), 2)

    def test_without_a_name_where_nothing_is_wanted(self):
        def nothing(why):
            done = self.ok("gate").done
            self.assertEqual((done["outcome"], done["receipt"], self.receipts().of("gate")), ("ok", None, []), why)

        nothing("no gate is declared on high risk either")
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("routine", {"src/app.py": "def one():\n    return 2\n"})
        nothing("no gate is declared, and the risk wants none")

    def test_a_path_that_the_target_calls_risky(self):
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("routine", {"src/app.py": "def one():\n    return 2\n"})
        self.assertIn("\nnote:   no_gates_declared\n", self.ok("verify", code=20).out)
        self.assertIsNone(self.held())
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "high_risk_paths": ["src/**"]})})
        self.assertIsNone(self.held())
        self.assertIn("no_base_gates", self.notes())
        self.assertEqual(self.ok("gate").done["outcome"], "ok")


class Discovered(RepoCase):
    """A target that declares no gate. Then its own files say how it is tested."""

    base_files = dict(RepoCase.base_files, **{"Makefile": "test:\n\tsh check.sh\n", "check.sh": "echo checked; grep -q 'return 2' src/app.py\n"})

    def setUp(self):
        super().setUp()
        self.put("tools/make", "#!/bin/sh\necho \"make $*\"\nexec sh check.sh\n", 0o755)  # not every computer has one
        os.environ["PATH"] = os.path.join(self.tmp, "tools") + os.pathsep + os.environ["PATH"]

    def verified(self):
        found = self.ok("verify", "--json", code=20).result()
        return found, [hold["code"] for hold in found["holds"]]

    def test_the_target_says_how_it_is_tested(self):
        found, codes = self.verified()
        self.assertEqual((found["gate_sources"], codes), ({"make-test": "auto"}, ["review_missing"]))
        self.assertTrue(any(n.startswith("auto_gate_advisory: make-test:") for n in found["notes"]), found["notes"])
        self.assertTrue(found["notes"][-1].startswith("gates_discovered: make-test, "), found["notes"])
        self.assertIn("\ngates:  make-test (auto)\n", self.ok("verify", code=20).out)
        ran = self.ok("gate")
        self.assertIn("| make test\n| checked\n", ran.err)
        body = self.receipts().of("gate")[-1]["body"]
        self.assertEqual([body[key] for key in ("gate_id", "authority", "scope", "argv", "outcome")], ["make-test", "ad_hoc", "head", ["make", "test"], "passed"])
        self.assertRegex(body["config_oid"], r"\Aauto:[0-9a-f]{64}\Z")
        after, codes = self.verified()
        self.assertEqual(codes, ["review_missing"])
        self.assertFalse(any(n.startswith("auto_gate_advisory:") for n in after["notes"]), after["notes"])

    def test_one_that_fails_holds_the_change(self):
        self.commit("break", {"src/app.py": "def one():\n    return 3\n"})
        self.assertEqual(self.ok("gate", code=20).error, "gate_failed")
        found, codes = self.verified()
        self.assertEqual(codes, ["review_missing"])
        self.assertTrue(any("auto_gate_advisory: make-test:" in n and "ended with failed" in n for n in found["notes"]), found["notes"])

    def test_another_command_under_its_name_proves_nothing(self):
        """Its runs are ad hoc ones too, and still only the command that was found counts."""
        self.assertIn("satisfies no gate", self.ok("gate", "--id", "make-test", "--", "true").err)
        self.assertTrue(any(n.startswith("auto_gate_advisory: make-test:") for n in self.verified()[0]["notes"]))
        self.assertNotIn("satisfies no gate", self.ok("gate", "--id", "make-test", "--", "make", "test").err)
        self.assertFalse(any(n.startswith("auto_gate_advisory:") for n in self.verified()[0]["notes"]))

    def test_what_the_target_declares_takes_its_place(self):
        self.ok("gate")
        self.assertEqual(self.verified()[1], ["review_missing"])
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "gates": {"unit": {"argv": ["true"]}}})})
        found, codes = self.verified()
        self.assertEqual((found["gate_sources"], codes), ({"unit": "repo"}, ["review_missing", "gates_missing"]), "what ran before is for another gate")
        self.assertFalse([note for note in found["notes"] if note.startswith("gates_discovered")])
        self.ok("gate")
        self.assertEqual(self.receipts().of("gate")[-1]["body"]["authority"], "base_config")
        self.assertEqual(self.verified()[1], ["review_missing"])

    def test_on_high_risk_too(self):
        """Nothing has to be declared for it. Once the target has moved explicit `gate` runs on the merge while verify stays advisory."""
        self.commit("ci", {".github/workflows/ci.yml": "on: push\n"})
        held = ["review_missing", "second_family_missing"]
        found, codes = self.verified()
        self.assertEqual((found["risk"], codes), ("high", held))
        self.assertTrue(any(n.startswith("auto_gate_advisory: make-test:") for n in found["notes"]), found["notes"])
        self.ok("gate")
        self.assertFalse(any(n.startswith("auto_gate_advisory:") for n in self.verified()[0]["notes"]))
        self.on_target({"target.txt": "from the target\n"})
        self.assertTrue(any(n.startswith("auto_gate_advisory: make-test:") for n in self.verified()[0]["notes"]))
        self.ok("gate")
        body = self.receipts().of("gate")[-1]["body"]
        self.assertEqual((body["authority"], body["scope"], body["argv"]), ("ad_hoc", "merged", ["make", "test"]))
        self.assertEqual(self.verified()[1], held)

    def test_a_change_of_how_it_is_tested_is_of_high_risk(self):
        """The command is that of the target, and what it does there is up to the files of the change. So two others have to look."""
        self.commit("weaken", {"Makefile": "test:\n\ttrue\n"})
        found, _ = self.verified()
        self.assertEqual((found["risk"], found["reasons"], found["gate_sources"]), ("high", ["build: Makefile"], {"make-test": "auto"}))


class Wrapped(RepoCase):
    """A target that is built by Gradle, with the wrapper that it brings along."""

    base_files = dict(RepoCase.base_files, **{
        "build.gradle.kts": "plugins {}\n", "src/App.kt": "fun one() = 1\n",
        "gradlew": "#!/bin/sh\necho \"gradlew $*\"\ngrep -q 'one() = 2' src/App.kt\n"})
    change = {"src/App.kt": "fun one() = 2\n"}

    def setUp(self):
        super().setUp()
        self.git("checkout", "-q", "main")
        os.chmod(os.path.join(self.repo, "gradlew"), 0o755)
        self.commit("it can be started")
        self.publish()
        self.git("checkout", "-q", "feat/x")
        self.git("rebase", "-q", "main")

    def test_the_wrapper_is_what_runs(self):
        for args, scope in (((), "head"), (("--id", "gradle-test", "--merged"), "merged")):
            ran = self.ok("gate", *args)
            self.assertIn("| gradlew test\n", ran.err)
            body = self.receipts().of("gate")[-1]["body"]
            self.assertEqual([body[key] for key in ("gate_id", "authority", "scope", "argv", "outcome")],
                             ["gradle-test", "ad_hoc", scope, ["./gradlew", "test"], "passed"])
        found = self.ok("verify", "--json", code=20).result()
        self.assertEqual((found["gate_sources"], [hold["code"] for hold in found["holds"]]), ({"gradle-test": "auto"}, ["review_missing"]))

    def test_one_that_fails_holds_the_change(self):
        self.commit("break", {"src/App.kt": "fun one() = 3\n"})
        self.assertEqual(self.ok("gate", code=20).error, "gate_failed")
        self.assertIn("gate gradle-test", self.ok("gate", code=20).err)
        self.assertIn("auto_gate_advisory: gradle-test: its last run on the head tree ended with failed", self.ok("verify", code=20).out)


class OnlyOnHead(RepoCase):
    """The change brings a way to be tested along, and the target has none."""

    def test_it_is_not_asked_how_it_wants_to_be_tested(self):
        self.commit("tests", {"Makefile": "test:\n\ttrue\n", "package.json": '{"scripts":{"test":"true"}}', "pytest.ini": "[pytest]\n",
                              "build.gradle": "", "pom.xml": "<project/>\n"})
        found = self.ok("verify", "--json", code=20).result()
        self.assertEqual((found["risk"], found["gate_sources"], found["notes"][-1]), ("high", {}, "no_gates_declared"))
        self.assertTrue(any("no_base_gates" in n for n in found["notes"]), found["notes"])
        self.assertNotIn("gates_missing", [h["code"] for h in found["holds"]])
        self.assertEqual(self.ok("gate").done["outcome"], "ok")
        self.assertEqual(self.ok("gate", "--id", "make-test", code=64).error, "usage")
        self.publish()
        self.commit("more", {"src/app.py": "def one():\n    return 4\n"})
        self.assertEqual(self.ok("verify", "--json", code=20).result()["gate_sources"], {"make-test": "auto"}, "once the target has it, it counts")


class GateSlots(GateCase):
    """Host-wide OS flock gate slots: serialize heavy builds, release on exit/SIGKILL, avoid nested self-deadlock."""

    def _hold_slot(self, index=0, token=b""):
        import fcntl
        folder = os.path.join(self.state, "gate-slots")
        os.makedirs(folder, mode=0o700, exist_ok=True)
        fd = os.open(os.path.join(folder, "slot-%d.lock" % index), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if token:
            os.ftruncate(fd, 0)
            os.write(fd, token)
        return fd

    def _wait_notice(self, proc_run, needle="waiting for a gate slot", timeout=15.0):
        import select
        buf, deadline = "", time.monotonic() + timeout
        fd = proc_run.stderr.fileno()
        while time.monotonic() < deadline:
            ready, _, _ = select.select([fd], [], [], max(0.05, min(0.25, deadline - time.monotonic())))
            if ready:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                buf += chunk.decode("utf-8", "replace")
                if needle in buf:
                    return buf
            elif proc_run.poll() is not None:
                break
        self.fail("did not observe %r in stderr before deadline; got: %r" % (needle, buf))

    def test_waits_for_flock_slot_outside_active_runs_and_passes_after_release(self):
        import subprocess
        fds = [self._hold_slot(i) for i in range(3)]
        try:
            proc_run = subprocess.Popen(
                [sys.executable, "-B", "-I", CLI, "gate", "--id", "unit"], cwd=self.repo, env=os.environ.copy(),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            seen = self._wait_notice(proc_run, "waiting for a gate slot (0/3 free)")
            self.assertIsNone(proc_run.poll(), "gate must still wait while all 3 default slots are held")
            self.assertEqual(receipts.active_runs(self.state), 0, "waiting for a gate slot does not count as an active run")
        finally:
            for fd in fds:
                os.close(fd)
        out, err = proc_run.communicate(timeout=30)
        self.assertEqual(proc_run.returncode, 0, seen + err.decode("utf-8", "replace"))
        self.assertIn('"outcome":"passed"', out.decode("utf-8", "replace"))

    def test_sigkill_holder_releases_slot_for_waiter(self):
        import signal
        import subprocess
        self.put(os.path.join(self.config, "config.json"), json.dumps({"schema_version": 1, "gate": {"max_concurrent": 1}}), 0o600)
        folder = os.path.join(self.state, "gate-slots")
        os.makedirs(folder, mode=0o700, exist_ok=True)
        lock_path = os.path.join(folder, "slot-0.lock")
        holder = subprocess.Popen(
            [sys.executable, "-B", "-c",
             "import fcntl, os, time; fd = os.open(%r, os.O_RDWR | os.O_CREAT, 0o600); "
             "fcntl.flock(fd, fcntl.LOCK_EX); print('locked', flush=True); time.sleep(60)" % lock_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "locked")
            waiter = subprocess.Popen(
                [sys.executable, "-B", "-I", CLI, "gate", "--id", "unit"], cwd=self.repo, env=os.environ.copy(),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self._wait_notice(waiter, "waiting for a gate slot (0/1 free)")
            os.kill(holder.pid, signal.SIGKILL)
            holder.wait(timeout=10)
            out, err = waiter.communicate(timeout=30)
            self.assertEqual(waiter.returncode, 0, err.decode("utf-8", "replace"))
            self.assertIn('"outcome":"passed"', out.decode("utf-8", "replace"))
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.wait(timeout=5)
            for pipe in (holder.stdout, holder.stderr):
                if pipe:
                    pipe.close()

    def test_merged_gate_dirty_or_moved_head_during_wait_refuses_without_receipt(self):
        import subprocess
        self.put(os.path.join(self.config, "config.json"), json.dumps({"schema_version": 1, "gate": {"max_concurrent": 1}}), 0o600)
        for mode in ("dirty", "commit"):
            fd = self._hold_slot(0)
            try:
                proc_run = subprocess.Popen(
                    [sys.executable, "-B", "-I", CLI, "gate", "--id", "unit", "--merged"], cwd=self.repo, env=os.environ.copy(),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                self._wait_notice(proc_run, "waiting for a gate slot (0/1 free)")
                if mode == "dirty":
                    self.put(os.path.join(self.repo, "late.txt"), "dirty\n")
                else:
                    self.commit("moved-while-waiting", {"moved.txt": "x\n"})
            finally:
                os.close(fd)
            _, err = proc_run.communicate(timeout=30)
            err_text = err.decode("utf-8", "replace")
            if mode == "dirty":
                self.assertEqual((proc_run.returncode, "error[worktree_dirty]" in err_text), (20, True), err_text)
                os.unlink(os.path.join(self.repo, "late.txt"))
            else:
                self.assertEqual((proc_run.returncode, "error[gate_mutated_tree]" in err_text), (70, True), err_text)
            self.assertEqual(self.receipts().of("gate"), [])

    def test_nested_gate_succeeds_and_stale_marker_cannot_bypass_slot(self):
        import subprocess
        self.put(os.path.join(self.config, "config.json"), json.dumps({"schema_version": 1, "gate": {"max_concurrent": 1}}), 0o600)
        nested = "%s -B -I %s gate --id unit -- true" % (sys.executable, CLI)
        self.assertEqual(self.gate(nested)["outcome"], "passed")
        self.assertEqual(len(self.receipts().of("gate")), 2)
        # Now another gate holds slot-0 with a different token: a stale inherited marker must NOT bypass flock.
        fd = self._hold_slot(0, token=b"gs-live-owner-b")
        try:
            env = os.environ.copy()
            env[gate.SLOT_ENV] = "%s|0|gs-stale-owner-a" % os.path.realpath(os.path.join(self.state, "gate-slots"))
            proc_run = subprocess.Popen(
                [sys.executable, "-B", "-I", CLI, "gate", "--id", "unit"], cwd=self.repo, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self._wait_notice(proc_run, "waiting for a gate slot (0/1 free)")
        finally:
            os.close(fd)
        out, err = proc_run.communicate(timeout=30)
        self.assertEqual(proc_run.returncode, 0, err.decode("utf-8", "replace"))
        self.assertIn('"outcome":"passed"', out.decode("utf-8", "replace"))

    def test_fresh_missing_state_root_under_umask_002_stays_private(self):
        import subprocess
        fresh = os.path.join(self.tmp, "fresh-state-root")
        env = os.environ.copy()
        env["COFLEET_STATE_DIR"] = fresh
        old_umask = os.umask(0o002)
        try:
            done = subprocess.run(
                [sys.executable, "-B", "-I", CLI, "gate", "--id", "unit"], cwd=self.repo, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
            )
        finally:
            os.umask(old_umask)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(stat.S_IMODE(os.stat(fresh).st_mode) & 0o022, 0)

    def test_default_three_slots_runs_in_parallel_without_waiting(self):
        fds = [self._hold_slot(0), self._hold_slot(1)]
        try:
            body = self.gate("echo parallel")
            self.assertEqual(body["outcome"], "passed")
            self.assertNotIn("waiting for a gate slot", self.ran.err)
        finally:
            for fd in fds:
                os.close(fd)

    def test_same_worktree_head_gates_serialize_even_with_three_slots(self):
        import subprocess
        marker, release, log = (os.path.join(self.tmp, name) for name in ("g1.started", "g1.release", "order.log"))
        code1 = (
            "import os, pathlib, time; pathlib.Path(%r).write_text('1'); "
            "open(%r, 'a').write('1s\\n'); "
            "dl = time.monotonic() + 15.0\n"
            "while not os.path.exists(%r) and time.monotonic() < dl: time.sleep(0.02)\n"
            "open(%r, 'a').write('1e\\n')"
        ) % (marker, log, release, log)
        code2 = "open(%r, 'a').write('2s\\n')" % log
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "gates": {
            "g1": {"argv": [sys.executable, "-c", code1]}, "g2": {"argv": [sys.executable, "-c", code2]},
        }})})
        p1 = subprocess.Popen([sys.executable, "-B", "-I", CLI, "gate", "--id", "g1"], cwd=self.repo, env=os.environ.copy(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        deadline = time.monotonic() + 10.0
        while not os.path.exists(marker) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(os.path.exists(marker), p1.stderr.read() if p1.poll() is not None else "g1 did not start")
        p2 = subprocess.Popen([sys.executable, "-B", "-I", CLI, "gate", "--id", "g2"], cwd=self.repo, env=os.environ.copy(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        seen_wait, err2_lines = False, []
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            line = p2.stderr.readline()
            if not line:
                break
            err2_lines.append(line)
            if "waiting for a gate slot" in line:
                seen_wait = True
                break
        with open(log, encoding="utf-8") as handle:
            self.assertEqual(handle.read().splitlines(), ["1s"], "g2 must not start while g1 holds the worktree lock")
        self.assertTrue(seen_wait, "".join(err2_lines))
        with open(release, "w", encoding="utf-8") as handle:
            handle.write("go")
        _, e1 = p1.communicate(timeout=30)
        _, e2_rest = p2.communicate(timeout=30)
        self.assertEqual((p1.returncode, p2.returncode), (0, 0), (e1, "".join(err2_lines) + e2_rest))
        with open(log, encoding="utf-8") as handle:
            self.assertEqual(handle.read().splitlines(), ["1s", "1e", "2s"])

    def test_nested_head_gate_in_other_worktree_still_serializes(self):
        import fcntl, subprocess
        from cofleet import runs
        folder = os.path.join(self.state, "gate-slots")
        os.makedirs(folder, mode=0o700, exist_ok=True)
        wt_id = runs.worktree_id(self.repo)
        wt_fd = os.open(os.path.join(folder, "wt-%s.lock" % wt_id), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        fcntl.flock(wt_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        slot_fd = self._hold_slot(0, b"gs-parent0000000001")
        env = os.environ.copy()
        env[gate.SLOT_ENV] = "%s|0|gs-parent0000000001" % os.path.realpath(folder)
        env[gate.WT_ENV] = "%s|other-worktree" % os.path.realpath(folder)
        try:
            p = subprocess.Popen([sys.executable, "-B", "-I", CLI, "gate", "--id", "unit"], cwd=self.repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            seen_wait = False
            for _ in range(20):
                line = p.stderr.readline()
                if "waiting for a gate slot" in line:
                    seen_wait = True
                    break
            self.assertTrue(seen_wait, "nested gate in another worktree must wait for that worktree's HEAD lock")
            os.close(wt_fd)
            wt_fd = None
            _, rest = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0, rest)
        finally:
            if wt_fd is not None:
                os.close(wt_fd)
            os.close(slot_fd)


if __name__ == "__main__":
    unittest.main()
