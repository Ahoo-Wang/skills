import sys; sys.dont_write_bytecode = True
import contextlib
import hashlib
import io
import json
import os
import stat
import time
import unittest
from unittest import mock

from _support import DONE, RepoCase, tree_hash

from ahoo_swarm import cli, gate, proc

GATES = {
    "unit": {"argv": ["sh", "gate.sh"]},
    "slow": {"argv": ["./gate.sh"], "required_for": "high", "timeout_sec": 5},
    "cached": {"argv": ["sh", "gate.sh"], "merged_argv": ["sh", "merged.sh"], "required_for": "high"},
}


class GateCase(RepoCase):
    base_files = dict(RepoCase.base_files, **{
        ".ahoo-swarm.json": json.dumps({"schema_version": 1, "gates": GATES}), "gate.sh": "#!/bin/sh\necho base\n", ".gitignore": "ignored\n"})

    def gate(self, script, *args, code=0, message="gate", **options):
        """Commit a script as the gate of the change, and run it."""
        if script is not None:
            self.put(os.path.join(self.repo, "gate.sh"), "#!/bin/sh\n" + script + "\n", 0o755)
            self.commit(message)
        self.ran = self.ok("gate", *(args or ("--id", "unit")), code=code, **options)
        found = [r["body"] for r in self.receipts().of("gate")]
        return found[-1] if found else None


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
        self.commit("weaken", {".ahoo-swarm.json": '{"schema_version":1,"gates":{"unit":{"argv":["true"]},"mine":{"argv":["true"]}}}'})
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
        self.assertEqual(self.receipts().receipts, [])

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

    def test_wrong_calls(self):
        for args in (("--id", "unit", "--"), ("--id", "A B", "--", "true"), ("--id", "none"), ("--id", "unit", "--timeout", "0"), ()):
            self.assertEqual(self.swarm("gate", *args).error, "usage", args)
        self.assertEqual(self.receipts().receipts, [])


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
        self.commit("merged", {"merged.sh": 'ln -s "$AHOO_SWARM_SOURCE_ROOT/ignored" ignored && cat ignored/dep.txt && echo "from $AHOO_SWARM_SOURCE_ROOT"\n'})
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
        self.commit("weaken", {".ahoo-swarm.json": json.dumps(weak)})
        self.assertEqual(self.gate(None, "--id", "cached", "--merged")["argv"], ["sh", "merged.sh"])

    def test_only_a_gate_on_the_merge_is_told_of_another_worktree(self):
        self.gate("echo \"root=${AHOO_SWARM_SOURCE_ROOT-none}\"", AHOO_SWARM_SOURCE_ROOT="/of/a/gate/around/this/one")
        self.assertIn("| root=none\n", self.ran.err)
        self.gate(None, "--id", "unit", "--merged", AHOO_SWARM_SOURCE_ROOT="/of/a/gate/around/this/one")
        self.assertIn("| root=%s\n" % self.repo, self.ran.err)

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


if __name__ == "__main__":
    unittest.main()
