import sys; sys.dont_write_bytecode = True
import contextlib
import fcntl
import io
import json
import os
import signal
import subprocess
import time
import unittest
from unittest import mock

from _support import CLI, CONFIG, REASON, RepoCase, clean_env, finding, gap, tree_hash

from ahoo_swarm import cli, doctor, view
from ahoo_swarm.receipts import Store

TOKEN = "gh" + "p_" + "aZ3kP9qL2mX7vB5nR8tY1wC4dF6gH0jKsW2e"
REVIEW = ("review", "--author", "human")
GATES = {".ahoo-swarm.json": '{"schema_version":1,"gates":{"unit":{"argv":["true"]}}}'}


class Review(RepoCase):
    """A run of a backend, from the consent to the verdict on the whole change."""

    def setUp(self):
        super().setUp()
        self.fake_claude()

    def last(self):
        return self.receipts().of("review")[-1]["body"]

    def test_the_whole_way_with_rework(self):
        self.settings()
        ran = self.ok(*REVIEW, code=78)
        self.assertEqual((ran.error, ran.done["receipt"], self.calls()), ("consent_required", None, []))
        self.confirmed("consent", "grant")
        self.fake_claude(verdict="changes_requested", findings=[finding(file="files/src/app.py"), finding("F2", "minor", "src/app.py")])
        ran = self.ok(*REVIEW, code=10)
        self.assertEqual((ran.done["outcome"], ran.done["retryable"]), ("changes_requested", False))
        self.assertIn("[high, traced] src/app.py:1 It breaks", ran.out)
        body, uid = self.last(), self.last()["finding_index"][0]["uid"]
        self.assertEqual([entry["blocking"] for entry in body["finding_index"]], [True, False])
        self.assertIn("open_blocking: %s" % uid, self.ok("verify", code=20).out)
        self.assertEqual(self.ok(*REVIEW, "--delta", code=64).error, "nothing_to_recheck")

        self.commit("fix", {"src/app.py": "def one():\n    return 3\n"}, amend=True, GIT_COMMITTER_DATE="2026-02-02T03:04:05Z")
        self.fake_claude()
        self.assertEqual(self.ok(*REVIEW, "--delta").done["outcome"], "approved")
        self.assertIn("Prior", self.calls()[-1]["prompt"].title())
        self.assertEqual(self.last()["report"]["prior_dispositions"][0]["uid"], uid)
        out = self.ok("verify", code=20).out
        self.assertIn("review_missing: nothing approves this very tree yet", out, "it settles what was found, and approves nothing")
        self.assertNotIn("open_blocking", out)
        self.assertEqual(self.ok(*REVIEW).done["outcome"], "approved")
        self.assertEqual(self.ok("verify").done, {"command": "verify", "outcome": "ok", "retryable": False, "exit": 0, "receipt": None})

    def test_what_is_written_down(self):
        self.trust()
        before = os.listdir(os.environ["TMPDIR"])
        ran = self.ok(*REVIEW, "--author", "claude", "--model", "opus", "--json")
        body = self.last()
        self.assertEqual({key: body[key] for key in ("source", "mode", "outcome", "family", "observed_model", "observed_effort", "read_evidence", "reasons", "cleanup", "cost_usd")}, {
            "source": "cli", "mode": "blind", "outcome": "approved", "family": "claude", "observed_model": "claude-opus-5-6", "observed_effort": None,
            "read_evidence": "tool_exact", "reasons": [], "cleanup": "confirmed", "cost_usd": 0.25})
        self.assertEqual(body["coverage"], {"changed": 1, "covered": 1, "unread": [], "not_checkable": []})
        self.assertEqual(body["usage"], {
            "input_tokens": 50, "output_tokens": 60, "cache_read_tokens": 700, "cache_creation_tokens": 80, "num_turns": 3, "cost_estimated_from_partial": False})
        started = self.receipts().of("started")[0]["body"]
        self.assertEqual(started["timeout_sec"], 60)
        self.assertEqual((started["authors"], started["effective_risk"], started["requested_model"], started["destination"]), (["claude", "human"], "routine", "opus", "anthropic:signed-in"))
        self.assertFalse(os.path.exists(started["view_path"]), "the snapshot is gone")
        self.assertEqual(self.receipts().states, {body["run_id"]: "finished"})
        self.assertEqual(ran.result()["run_id"], body["run_id"])
        self.assertEqual(os.path.basename(ran.done["receipt"]).split("-")[1], "review")
        self.assertTrue(os.path.isfile(body["log_path"]))
        call = self.calls()[0]
        self.assertEqual(os.path.realpath(call["cwd"]), os.path.realpath(started["view_path"]))
        self.assertNotIn("resume", " ".join(call["argv"]))
        self.assertNotIn("AHOO_SWARM_STATE_DIR", call["env"])
        self.assertLessEqual(set(os.listdir(os.environ["TMPDIR"])) - set(before), {"ahoo-swarm-%d" % os.getuid()})

    def test_what_goes_along(self):
        self.trust()
        for name in ("task", "contract", "one", "two"):
            self.put(name + ".txt", name + "\n")
        self.ok(*REVIEW, *("--task", "../task.txt", "--contract", "../contract.txt", "--attach", "../one.txt", "--attach", "../two.txt"))
        for name in ("task.md", "contract.md", "attach-1/one.txt", "attach-2/two.txt"):
            self.assertIn("`inputs/%s`" % name, self.calls()[0]["prompt"])
        self.assertEqual(self.swarm(*REVIEW, "--task", "../none").error, "usage")

    def test_a_guided_run_approves_nothing(self):
        self.trust()
        self.put("ask.md", "Look at the numbers.\n")
        ran = self.ok(*REVIEW, "--prompt", "../ask.md")
        self.assertEqual(ran.done["outcome"], "recorded")
        self.assertIn("Look at the numbers.", self.calls()[0]["prompt"])
        self.assertIn("review_missing", self.ok("verify", code=20).out)

    def test_an_approval_with_gaps_says_so_at_once(self):
        """Not first when `verify` holds the change. The last line stays as it is, for whoever parses it."""
        self.trust()
        ran = self.ok(*REVIEW, "--json")
        self.assertEqual(ran.result()["coverage_gaps"], 0)
        self.assertNotIn("warning", ran.err)
        self.commit("logo", {"logo.png": b"\x89PNG\0\0".decode("latin-1")})
        self.fake_claude(not_checked=[gap("the build"), gap("the tone", material=False)])
        ran = self.ok(*REVIEW, "--json")
        self.assertEqual((ran.done["outcome"], ran.done["exit"], ran.result()["coverage_gaps"]), ("approved", 0, 2))
        self.assertIn("ahoo-swarm: warning: approved with 2 material coverage gap(s); verify will hold until resolved or waived\n", ran.err)
        self.assertIn("coverage_gap", self.ok("verify", code=20).out)
        # Whoever does not approve needs no warning, and a guided run approves nothing.
        self.fake_claude(not_checked=[gap("the build")], verdict="changes_requested", findings=[finding(file="src/app.py")])
        ran = self.ok(*REVIEW, "--json", code=10)
        self.assertEqual((ran.result()["coverage_gaps"], "warning" in ran.err), (2, False))
        self.put("ask.md", "Look at the numbers.\n")
        self.fake_claude(not_checked=[gap("the build")])
        ran = self.ok(*REVIEW, "--json", "--prompt", "../ask.md")
        self.assertEqual((ran.done["outcome"], ran.result()["coverage_gaps"], "warning" in ran.err), ("recorded", 2, False))

    def test_a_worktree_with_other_things_in_it_only_warns(self):
        self.trust()
        self.put(os.path.join(self.repo, "src/app.py"), "changed\n")
        self.assertIn("sees only what is committed", self.ok(*REVIEW).err)

    def test_an_answer_that_contradicts_itself(self):
        self.trust()
        self.fake_claude(verdict="approved", findings=[finding(file="src/app.py")])
        self.assertEqual(self.ok(*REVIEW, code=10).done["outcome"], "changes_requested")
        self.fake_claude(verdict="redesign_required")
        self.assertEqual(self.ok(*REVIEW, code=10).done["outcome"], "redesign_required")
        self.assertEqual(self.last()["report"]["findings"][0]["title"], "The approach has to change")
        self.fake_claude(findings=[finding(severity="minor"), finding(severity="minor")])
        self.assertEqual(self.ok(*REVIEW, code=70).error, "schema_invalid")

    def test_a_run_that_does_not_count_keeps_what_it_found(self):
        self.trust()
        self.fake_claude(verdict="changes_requested", findings=[finding(file="src/app.py")], unread=["src/app.py"])
        ran = self.ok(*REVIEW, code=70)
        self.assertEqual((ran.error, ran.done["outcome"], ran.done["retryable"]), ("unread_files", "failed", True))
        self.assertEqual((self.last()["outcome"], self.last()["coverage"]["unread"]), ("invalid", ["src/app.py"]))
        with open(ran.done["receipt"], encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["body"], self.last())
        self.assertIn("open_blocking", self.ok("verify", code=20).out)

    def test_what_was_found_in_another_snapshot_holds_nothing(self):
        self.trust()
        self.fake_claude(token="1" * 32, verdict="changes_requested", findings=[finding(file="src/app.py")])
        self.assertEqual(self.ok(*REVIEW, code=70).error, "token_mismatch")
        self.assertEqual((self.last()["report"]["findings"][0]["id"], self.last()["finding_index"]), ("F1", []))
        self.assertNotIn("open_blocking", self.ok("verify", code=20).out)

    def test_the_risk_that_counts_is_that_at_the_admission(self):
        """Between the first look and the lock another run says that the change is of high risk."""
        self.trust()
        sweep, err = view.sweep, io.StringIO()

        def meanwhile():
            sweep()
            self.ok(*REVIEW, "--risk", "high")

        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        with mock.patch.object(view, "sweep", meanwhile), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli._dispatch(list(REVIEW))[2], 0, err.getvalue())
        started = [run["body"] for run in self.receipts().of("started")]
        self.assertEqual([(run["declared_risk"], run["effective_risk"]) for run in started], [("high", "high"), ("routine", "high")])
        self.assertIn("reviews 1 files, risk high", err.getvalue())

    def test_the_next_change_on_a_branch_that_lives_on(self):
        self.trust(review={"run_cap": 1})
        self.fake_claude(verdict="changes_requested", findings=[finding(file="src/app.py")])
        self.ok(*REVIEW, code=10)
        self.on_target({"src/app.py": self.change["src/app.py"]}, message="squashed")
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("second", {"src/app.py": "def one():\n    return 22\n"})
        out = self.ok("verify", code=20).out
        self.assertIn("hold:   review_missing", out)
        self.assertNotIn("open_blocking", out)
        self.fake_claude()
        self.ok(*REVIEW)
        self.ok("verify")

    def test_the_next_change_after_a_squash_of_reworked_code(self):
        """The target gets the last state alone: neither the finding of the first one nor the runs may come along."""
        self.trust(review={"run_cap": 3})
        self.fake_claude(verdict="changes_requested", findings=[finding(file="src/app.py")])
        self.ok(*REVIEW, code=10)
        mended = {"src/app.py": "def one():\n    return 3\n"}
        self.commit("mended", mended)
        self.fake_claude()
        self.ok(*REVIEW, "--delta")
        self.ok(*REVIEW)
        self.ok("verify")
        self.on_target(mended, message="squashed")
        for start in ("main", "refs/remotes/origin/main"):  # from where the first one began, and from what was fetched
            self.git("reset", "-q", "--hard", start)
            self.commit("second", {"src/app.py": "def one():\n    return 22\n"})
            self.assertIn("1 holds: review_missing", self.ok("verify", code=20).err, start)
        self.ok(*REVIEW)
        self.ok("verify")

    def test_the_next_change_after_a_squash_on_the_branch_as_well(self):
        """Two commits with a finding became one with the rework, before the target got that as one of its own."""
        self.trust(review={"run_cap": 3})
        self.commit("more", {"src/b.py": "b\n"}, GIT_AUTHOR_DATE="2026-01-03T03:04:05Z")
        self.fake_claude(verdict="changes_requested", findings=[finding(file="src/app.py")])
        self.ok(*REVIEW, code=10)
        self.git("reset", "-q", "--soft", "main")
        mended = {"src/app.py": "def one():\n    return 3\n", "src/b.py": "b\n"}
        self.commit("all of it", mended, GIT_AUTHOR_DATE="2026-01-04T03:04:05Z")
        self.fake_claude()
        self.ok(*REVIEW, "--delta")
        self.ok(*REVIEW)
        self.ok("verify")
        self.on_target(mended, message="squashed")
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("second", {"src/app.py": "def one():\n    return 22\n"})
        self.assertIn("1 holds: review_missing", self.ok("verify", code=20).err)
        self.ok(*REVIEW)
        self.ok("verify")

    def test_a_consent_that_is_taken_back_before_the_run_is_let_in(self):
        self.settings()
        self.confirmed("consent", "grant")
        sweep, err = view.sweep, io.StringIO()

        def meanwhile():
            sweep()
            self.confirmed("consent", "revoke")

        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        with mock.patch.object(view, "sweep", meanwhile), contextlib.redirect_stderr(err):
            self.assertEqual(cli._dispatch(list(REVIEW)), ("refused", False, 78, None), err.getvalue())
        self.assertIn("error[consent_required]", err.getvalue())
        self.assertEqual((self.calls(), self.receipts().of("started"), os.listdir(view.views_dir())), ([], [], []))

    def test_how_a_backend_can_fail(self):
        self.trust(review={"run_cap": 50})
        for scenario, code, error, outcome in (
            ({"token": "1" * 32}, 70, "token_mismatch", "invalid"),
            ({"result": {"is_error": True, "result": "usage limit reached"}, "exit": 1}, 69, "rate_limited", "backend_failed"),
            ({"exit": 3, "stderr_bytes": 200000}, 69, "api_error", "backend_failed"),
            ({"model": "claude-haiku-5-5"}, 70, "model_mismatch", "invalid"),
        ):
            self.fake_claude(**scenario)
            ran = self.ok(*REVIEW, "--model", "opus", code=code)
            self.assertEqual((ran.error, self.last()["outcome"]), (error, outcome))
            self.assertIsNotNone(ran.done["receipt"])


class Endings(RepoCase):
    def gone(self):
        with open(os.path.join(self.tmp, "bin", "asleep"), encoding="ascii") as handle:
            self.assertRaises(ProcessLookupError, os.kill, int(handle.read()), 0)

    def test_the_limit(self):
        self.trust()
        self.fake_claude(sleep=60)
        ran = self.ok(*REVIEW, code=124, AHOO_SWARM_TEST_TIMEOUT=4)
        self.assertEqual((ran.error, ran.done["outcome"], ran.done["retryable"]), ("timeout", "timeout", True))
        self.assertEqual((self.receipts().of("review")[0]["body"]["outcome"], list(self.receipts().states.values())), ("timeout", ["finished"]))
        self.gone()
        started, body = (self.receipts().of(kind)[0]["body"] for kind in ("started", "review"))
        self.assertEqual((started["timeout_sec"], body["cost_usd"]), (4, None))
        self.assertEqual(body["usage"], {  # two messages, of which one came in two events
            "input_tokens": 20, "output_tokens": 6, "cache_read_tokens": 200, "cache_creation_tokens": 40, "num_turns": 2, "cost_estimated_from_partial": True})

    def test_one_that_hangs(self):
        """It is ended long before the limit, and may be tried again."""
        self.trust()
        self.fake_claude(sleep=60)
        ran = self.ok(*REVIEW, code=124, AHOO_SWARM_TEST_IDLE_TIMEOUT=3)
        self.assertEqual((ran.error, ran.done["outcome"], ran.done["retryable"]), ("idle_timeout", "timeout", True))
        self.assertIn("nothing came from the reviewer for 3 seconds", ran.err)
        self.gone()
        started, body = (self.receipts().of(kind)[0]["body"] for kind in ("started", "review"))
        self.assertEqual((body["outcome"], body["reasons"], body["cleanup"], started["timeout_sec"]), ("timeout", ["idle_timeout", "no_result"], "confirmed", 60))
        self.assertTrue(body["usage"]["cost_estimated_from_partial"])
        self.assertLess(body["duration_ms"], 40000)

    def test_a_caller_can_only_give_it_more_time(self):
        self.fake_claude()
        for settings, asked in (({}, 59), ({}, 1), ({"timeout_sec": 2700}, 2699)):
            self.trust(**settings)
            ran = self.ok(*REVIEW, "--timeout", str(asked), code=64)
            self.assertEqual((ran.error, ran.done["outcome"], ran.done["receipt"]), ("usage", "refused", None), asked)
            self.assertIn("can only raise the limit", ran.err)
        self.assertEqual(self.ok(*REVIEW, code=64, AHOO_SWARM_TEST_TIMEOUT="soon").error, "usage")
        self.assertEqual((self.calls(), self.receipts().receipts), ([], []))
        self.trust()
        for args, expected in (((), 60), (("--timeout", "60"), 60), (("--timeout", "61"), 61), (("--timeout", "14400"), 14400)):
            self.ok(*REVIEW, *args)
            started = self.receipts().of("started")[-1]
            self.assertEqual(started["body"]["timeout_sec"], expected)
            self.assertGreater(started["body"]["deadline_ns"] - started["created_ns"], expected * 10**9)

    def test_a_signal(self):
        self.trust()
        folder = self.fake_claude(sleep=60)
        keys = ("AHOO_SWARM_STATE_DIR", "AHOO_SWARM_CONFIG_DIR", "HOME", "TMPDIR", "CLAUDE_CONFIG_DIR", "PATH")
        child = subprocess.Popen(["python3", "-B", "-I", CLI, *REVIEW], cwd=self.repo, env=clean_env(**{key: os.environ[key] for key in keys}),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        end = time.monotonic() + 30
        while not os.path.exists(os.path.join(folder, "asleep")) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertEqual(self.swarm(*REVIEW).error, "active_review_in_flight")
        self.assertIn("active_review_in_flight", self.ok("verify", code=20).out)
        child.send_signal(signal.SIGTERM)
        out = child.communicate(timeout=60)[0].decode()
        done = json.loads(out.splitlines()[-1].partition(" ")[2])
        self.assertEqual((child.returncode, done["outcome"], done["exit"], done["retryable"]), (70, "failed", 70, True))
        self.assertEqual((self.receipts().of("review")[0]["body"]["outcome"], os.path.isfile(done["receipt"])), ("interrupted", True))
        self.gone()


class Refused(RepoCase):
    """What costs nothing: no run starts, and nothing is written down."""

    def refuse(self, error, code, *args, count=0, **options):
        ran = self.ok(*(args or REVIEW), code=code, **options)
        self.assertEqual((ran.error, ran.done["receipt"]), (error, None), str(ran))
        self.assertEqual((self.calls(), len(self.receipts().of("started"))), ([], count))
        return ran

    def setUp(self):
        super().setUp()
        self.fake_claude()

    def test_calls_that_are_wrong(self):
        self.trust()
        self.assertEqual(self.ok(code=64).done["command"], None)
        self.assertEqual(self.ok("--json", "review", code=64).done["command"], None)
        self.refuse("author_missing", 64, "review")
        for args in (("--author", "gpt"), ("--author", "human", "--delt"), ("--author", "human", "--prompt", "a", "--delta"), ("--author", "human", "--max-usd", "0"),
                     ("--author", "human", "--timeout", "99999"), ("--author", "human", "--risk", "low"), ("--author", "human", "--run", "s-1"), ("--author", "human", "rest")):
            self.refuse("usage", 64, "review", *args)
        self.refuse("usage", 64, *REVIEW, "--base", "nothing")
        self.refuse("empty_change", 64, *REVIEW, "--base", "feat/x")

    def test_settings(self):
        self.refuse("config_missing", 78)
        self.put(os.path.join(self.config, "config.json"), "{", 0o600)
        self.refuse("config_invalid", 78)
        self.trust()
        self.refuse("routing_conflict", 78, ANTHROPIC_BASE_URL="https://else.example.com")
        self.refuse("attended_required", 78, CI="true")
        self.trust(attended=False)
        self.refuse("attended_required", 78)
        self.trust(mode="api")
        self.refuse("auth_required", 78)
        self.trust()
        self.fake_claude(auth={"loggedIn": False})
        self.refuse("auth_required", 78)
        self.commit("broken", {".ahoo-swarm.json": "{"})
        self.publish("HEAD")
        self.commit("more", {"b.txt": "b\n"})
        self.refuse("repo_config_invalid", 78)

    def test_no_claude(self):
        self.trust()
        self.refuse("backend_missing", 69, PATH="/usr/bin:/bin")

    def test_state_that_others_can_write(self):
        self.trust()
        os.chmod(self.state, 0o777)
        self.assertEqual(self.ok(*REVIEW, code=69).error, "state_unwritable")
        self.assertEqual(self.calls(), [])

    def test_a_state_directory_that_is_set_and_empty(self):
        """It must not become the one below the home, where the receipts of real work are."""
        self.trust()
        for value in ("", "  "):
            for args in (REVIEW, ("verify",), ("doctor",), ("gate", "--id", "unit"), ("consent", "grant"), ("waive", "--hold", "run_cap", "--reason", REASON),
                         ("main-broken", "arm", "--reason", REASON)):
                ran = self.ok(*args, code=69, AHOO_SWARM_STATE_DIR=value)
                self.assertEqual((ran.error, ran.done["receipt"]), ("state_unwritable", None), args)
                self.assertIn("AHOO_SWARM_STATE_DIR is set but empty", ran.err)
        facts = self.ok("doctor", "--json", code=69, AHOO_SWARM_STATE_DIR="").result()
        for name in ("state", "active_runs_all_repos", "receipts"):
            self.assertIn("set but empty", facts[name], "the rest of what it knows is said all the same")
        self.assertIn("claude", facts)
        self.assertEqual(self.calls(), [])

    def test_the_directory_around_a_bare_repository_is_not_named_with_it(self):
        bare, tree = os.path.join(self.tmp, "all", "app.git"), os.path.join(self.tmp, "tree")
        self.git("clone", "-q", "--bare", self.repo, bare)
        self.git("worktree", "add", "-q", tree, "feat/x", cwd=bare)
        for root, code in ((os.path.dirname(bare), 78), (bare, 0), (tree, 0)):
            self.settings(dict(CONFIG, trusted_repo_roots=[root]))
            self.assertEqual(self.ok(*REVIEW, "--base", "main", cwd=tree, code=code).error, "consent_required" if code else None, root)
            self.assertIn('"consent":"%s' % ("not given" if code else "given"), self.ok("doctor", "--json", cwd=tree, code=64).out)

    def test_the_caps(self):
        self.trust(review={"run_cap": 1})
        self.ok(*REVIEW)
        os.unlink(os.path.join(self.tmp, "bin", "calls.jsonl"))
        self.commit("more", {"b.txt": "b\n"})
        self.refuse("run_cap", 21, count=1)
        self.confirmed("waive", "--hold", "run_cap", "--reason", REASON)
        self.ok(*REVIEW)

    def test_a_passing_failure_does_not_use_up_the_cap(self):
        self.trust(review={"run_cap": 1})
        self.fake_claude(result={"is_error": True, "result": "usage limit reached"}, exit=1)
        for _ in range(2):
            self.assertEqual(self.ok(*REVIEW, code=69).done["retryable"], True)
        self.fake_claude()
        self.ok(*REVIEW)
        self.ok("verify")
        self.assertEqual(self.ok(*REVIEW, code=21).error, "run_cap")
        self.assertEqual(len(self.receipts().of("started")), 3)

    def test_high_risk_with_nobody_for_the_second_vote(self):
        self.commit("ci", {".github/workflows/ci.yml": "on: push\n"})
        for host in ({"enabled": False}, {"family": "claude"}):
            self.trust(host=host)
            self.refuse("independent_reviewer_unavailable", 22)
        self.trust()
        self.ok(*REVIEW)
        out = self.ok("verify", code=20).out
        self.assertIn("ci: .github/workflows/ci.yml", out)
        self.assertIn("second_family_missing", out)

    def test_the_user_can_do_without_the_second_vote(self):
        self.commit("ci", {".github/workflows/ci.yml": "on: push\n"})
        self.trust(host={"enabled": False})
        self.refuse("independent_reviewer_unavailable", 22)
        self.confirmed("waive", "--hold", "second_family_missing", "--reason", REASON)
        self.ok(*REVIEW)
        self.assertIn("1 holds: gates_missing", self.ok("verify", code=20).err)
        self.commit("more", {"b.txt": "b\n"})
        self.assertEqual(self.ok(*REVIEW, code=22).error, "independent_reviewer_unavailable", "the waiver ends with its tree")

    def test_a_secret_in_whatever_would_leave(self):
        self.trust()
        self.put("secret.txt", "token = %s\n" % TOKEN)
        for flag, name in (("--task", "task.md"), ("--contract", "contract.md"), ("--attach", "attach-1/secret.txt"), ("--prompt", "prompt.md")):
            ran = self.refuse("pre_disclosure_secret", 20, *REVIEW, flag, "../secret.txt")
            self.assertIn("github_token inputs/%s:1" % name, ran.err)
            self.assertNotIn(TOKEN, ran.err + ran.out)
        self.on_target({"src/app.py": "KEY = '%s'\n" % TOKEN})
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("remove it", {"src/app.py": "KEY = None\n"})
        ran = self.refuse("pre_disclosure_secret", 20)
        self.assertIn("src/app.py:1", ran.err)
        fingerprint = ran.err.partition("fingerprint=")[2][:16]
        self.put(os.path.join(self.config, "leak-allowlist.txt"), fingerprint + "\n")
        self.ok(*REVIEW)
        self.assertNotIn(TOKEN, json.dumps(self.receipts().receipts))

    def test_a_secret_in_the_name_of_a_file(self):
        self.trust()
        self.commit("name", {TOKEN + ".txt": "x\n"})
        ran = self.refuse("pre_disclosure_secret", 20)
        self.assertNotIn(TOKEN, ran.err + ran.out)
        self.assertIn("<redacted>:0", ran.err)

    def test_a_secret_in_where_a_link_leads(self):
        """The link itself does not go along, but index.json says where it leads, also when nobody changed it."""
        self.trust()
        os.symlink("/srv/%s/data" % TOKEN, os.path.join(self.repo, "docs/link"))
        self.commit("link")
        place = os.path.join(self.tmp, "view")
        for _ in ("changed", "unchanged"):
            for args in (REVIEW, (*REVIEW, "--export-view", place)):
                ran = self.refuse("pre_disclosure_secret", 20, *args)
                self.assertIn("github_token docs/link:1", ran.err)
                self.assertNotIn(TOKEN, ran.err + ran.out)
                self.assertFalse(os.path.exists(place))
            self.publish()
            self.commit("more", {"b.txt": "b\n"})


class ReadOnly(RepoCase):
    def test_what_only_looks_leaves_nothing(self):
        self.fake_claude()
        self.trust()
        self.ok("main-broken", "arm", "--reason", REASON)
        self.ok("main-broken", "clear", "--reason", REASON)
        before = tree_hash(self.tmp)
        for args, code in ((("doctor",), 0), (("doctor", "--live", "--json"), 0), (("verify",), 20), (("verify", "--json"), 20), (("consent", "status"), 0),
                           (("main-broken", "status"), 0), (("review", "--help"), 0), (("--help",), 0)):
            ran = self.ok(*args, code=code)
            self.assertIsNone(ran.done["receipt"])
            self.assertEqual(tree_hash(self.tmp), before, args)

    def test_nothing_is_made_where_nothing_was(self):
        self.trust()
        before = tree_hash(self.tmp)
        self.ok("verify", code=20)
        self.ok("doctor", code=69, PATH="/usr/bin:/bin")
        self.assertEqual(tree_hash(self.tmp), before)

    def test_what_the_doctor_says(self):
        self.fake_claude()
        self.settings()
        self.on_target(GATES)
        ran = self.ok("doctor", "--live", "--json")
        facts = ran.result()
        self.assertEqual(facts["claude"], {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "max", "version": "2.1.358"})
        self.assertEqual((facts["quota"], facts["routing"]), ({"five_hour": 12, "seven_day": 38}, {"destination": "anthropic:signed-in", "variables": []}))
        self.assertEqual((facts["repository"]["id"], facts["target"]["gates"]), ("git.example.com/team/app", {"unit": "all"}))
        self.assertIn("not given for anthropic:signed-in", facts["consent"])
        ran = self.ok("doctor", "--live")
        for hidden in ("person@example.com", "Secret Org", "org-1"):
            self.assertNotIn(hidden, ran.out + ran.err)
        self.assertIn("quota:      five_hour 12, seven_day 38", ran.out)

    def test_the_doctor_counts_the_runs_of_every_repository(self):
        self.fake_claude()
        self.trust()
        self.assertEqual(self.ok("doctor", "--json").result()["active_runs_all_repos"], 0)
        for repo in ("one", "two"):
            path = self.put(os.path.join(self.state, "repos", repo, "runs", "s-1.lock"), "")
            handle = open(path, "rb")
            self.addCleanup(handle.close)
            fcntl.flock(handle, fcntl.LOCK_EX)
        ran = self.ok("doctor", "--json")
        self.assertEqual((ran.result()["active_runs_all_repos"], ran.result()["receipts"]), (2, "0 receipts, 0 runs going on"))
        self.assertIn("\nactive_runs_all_repos: 2\n", self.ok("doctor").out)
        self.assertIn("\nactive_runs_all_repos: 2\n", self.ok("doctor", cwd=self.home, code=64).out, "also outside of a repository")

    def test_the_doctor_wants_the_state_as_the_first_receipt_will(self):
        """What it calls fine takes a receipt, and what it does not takes none. It mends nothing itself."""
        self.fake_claude()
        self.trust()
        aside, body = os.path.join(self.tmp, "aside"), {"action": "armed", "target_ref": "refs/heads/main", "reason": REASON}

        def seen():
            info = os.lstat(self.state)
            return info.st_mode, info.st_ino, info.st_mtime_ns, os.listdir(self.state) if os.path.isdir(self.state) else None

        def check(fits, name):
            before = seen()
            ran = self.ok("doctor", "--json", code=0 if fits else 69)
            self.assertEqual((ran.error, "state_unwritable" in ran.result()["state"]), (None, False) if fits else ("state_unwritable", True), name)
            self.assertEqual(seen(), before, name)
            if fits:
                Store("a/b").append("main_broken", None, body)
            else:
                self.assertRaisesCode("state_unwritable", Store("a/b").append, "main_broken", None, body)

        for mode, fits in ((0o777, False), (0o770, False), (0o702, False), (0o500, False), (0o755, True), (0o700, True)):
            os.chmod(self.state, mode)
            check(fits, oct(mode))
        with mock.patch.object(os, "getuid", lambda real=os.getuid(): real + 1):
            self.assertRaisesCode("state_unwritable", doctor._state)
        os.rename(self.state, aside)
        os.symlink(aside, self.state)
        check(False, "a link to a directory that would do")
        os.unlink(self.state)
        os.symlink(os.path.join(self.tmp, "nowhere"), self.state)
        check(False, "a link that leads nowhere")
        os.unlink(self.state)
        self.put(self.state, "x")
        check(False, "a file")
        os.unlink(self.state)
        self.assertIn("not there yet", self.ok("doctor", "--json").result()["state"])
        self.assertFalse(os.path.lexists(self.state))

    def test_a_quota_that_nobody_can_read_is_no_error(self):
        self.fake_claude(usage={"other": 1})
        self.trust()
        self.assertEqual(self.ok("doctor", "--live", "--json").result()["quota"], "unavailable")

    def test_the_doctor_outside_of_a_repository_and_without_settings(self):
        ran = self.ok("doctor", "--json", cwd=self.home, code=78)
        self.assertEqual(ran.error, "config_missing")
        self.assertIn("usage", ran.result()["repository"])


class Itself(RepoCase):
    def test_it_starts_in_both_ways_from_everywhere(self):
        for python in (("python3", "-B"), ("python3", "-B", "-I")):
            for cwd in (self.repo, os.path.join(self.repo, "docs")):
                self.assertEqual(self.ok("verify", python=python, cwd=cwd, code=20).error, "review_missing")
        # A module of the repository is never taken for one of ours.
        self.put(os.path.join(self.repo, "json.py"), "raise SystemExit(99)\n")
        self.put(os.path.join(self.repo, "ahoo_swarm.py"), "raise SystemExit(99)\n")
        self.ok("verify", code=20)

    def test_the_python_of_the_system(self):
        """On a Mac that is 3.9, the oldest one that has to do."""
        python = ("/usr/bin/python3", "-B", "-I")
        if not os.path.exists(python[0]):
            self.skipTest("there is no %s" % python[0])
        self.on_target(GATES)
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("change", {"src/app.py": "x\n"})
        self.trust()
        self.fake_claude()
        for args in (("doctor", "--live"), REVIEW, ("gate", "--id", "unit"), ("gate", "--id", "unit", "--merged"), ("verify",),
                     ("review", "--author", "human", "--export-view", os.path.join(self.tmp, "view"))):
            self.ok(*args, python=python)
        # How shlex cuts a line has changed over the versions of Python.
        for after in ("; echo done", "&& echo ok", " 2>&1|cat", ""):
            self.hook("%s %s consent grant%s" % (" ".join(python), CLI, after))
            self.ok("consent", "grant", python=python)

    def test_a_relative_path_to_it(self):
        relative = os.path.relpath(CLI, self.repo)
        done = subprocess.run(["python3", "-B", relative, "main-broken", "status"], cwd=self.repo, stdout=subprocess.PIPE,
                              env=clean_env(AHOO_SWARM_STATE_DIR=self.state, AHOO_SWARM_CONFIG_DIR=self.config))
        self.assertEqual(done.returncode, 0)

    def test_an_error_of_our_own_tells_nothing_of_what_was_read(self):
        def broken(_):
            raise ValueError("the text of " + TOKEN)

        out, err = io.StringIO(), io.StringIO()
        handlers = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGHUP)}
        try:
            with mock.patch.dict(cli.RUN, verify=broken), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(cli.main(["verify"]), 70)
        finally:
            for number, handler in handlers.items():
                signal.signal(number, handler)
        self.assertIn('{"command":"verify","outcome":"failed","retryable":false,"exit":70,"receipt":null}', out.getvalue())
        self.assertIn("error[internal]: ValueError in test_cli.py:", err.getvalue())
        self.assertNotIn(TOKEN, err.getvalue() + out.getvalue())

    def test_a_name_with_signs_that_a_terminal_obeys(self):
        self.commit("name", {"a\x1b[2J\nAHOO_SWARM_DONE {}.md": "x\n"})
        self.fake_claude(verdict="changes_requested", summary="s\nAHOO_SWARM_DONE {}\x1b[2J", findings=[finding(file="src/app.py")])
        self.trust()
        ran = self.ok(*REVIEW, code=10)
        self.assertNotIn("\x1b", ran.out + ran.err)
        self.assertIn("\n  AHOO_SWARM_DONE {}", ran.out)


if __name__ == "__main__":
    unittest.main()
