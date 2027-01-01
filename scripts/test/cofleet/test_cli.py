import sys; sys.dont_write_bytecode = True
import contextlib
import fcntl
import io
import json
import os
import shlex
import signal
import subprocess
import threading
import time
import unittest
from unittest import mock

from _support import CLI, CONFIG, CONVERSATION, PLUGIN, REASON, REPO_ID, RepoCase, clean_env, finding, gap, report, tree_hash
from test_align import FAKE_ALIGN_CLAUDE, SESSION

from cofleet import backends, base, cli, config, doctor, gitio, policy, proc, review, view, work_ops
from cofleet.backends import claude as claude_code, codex_app_server
from cofleet.receipts import CLOSING_RULES, Store

TOKEN = "gh" + "p_" + "aZ3kP9qL2mX7vB5nR8tY1wC4dF6gH0jKsW2e"
REVIEW = ("review", "--author", "human")
GATES = {".cofleet.json": '{"schema_version":1,"gates":{"unit":{"argv":["true"]}}}'}


def begin(case, *args):
    """Start a call whose reviewer sleeps, and wait until it does."""
    folder, keys = case.fake_claude(sleep=60), ("COFLEET_STATE_DIR", "COFLEET_CONFIG_DIR", "HOME", "TMPDIR", "CLAUDE_CONFIG_DIR", "PATH")
    child = subprocess.Popen(["python3", "-B", "-I", CLI, *args], cwd=case.repo, env=clean_env(**{key: os.environ[key] for key in keys}),
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    case.addCleanup(child.terminate)
    end = time.monotonic() + 30
    while not os.path.exists(os.path.join(folder, "asleep")) and time.monotonic() < end:
        time.sleep(0.05)
    return child


class Review(RepoCase):
    """A run of a backend, from the first look to the verdict on the whole change."""

    def setUp(self):
        super().setUp()
        self.fake_claude()

    def last(self):
        return self.receipts().of("review")[-1]["body"]

    def test_the_whole_way_with_rework(self):
        """On a computer where nobody has set anything, and without a question to anybody."""
        self.assertEqual(os.listdir(self.config), [])
        self.fake_claude(verdict="changes_requested", findings=[finding(file="files/src/app.py"), finding("F2", "minor", "src/app.py")])
        ran = self.ok(*REVIEW, code=10)
        self.assertEqual((ran.done["outcome"], ran.done["retryable"]), ("changes_requested", False))
        self.assertIn("[high, traced] src/app.py:1 It breaks", ran.out)
        body, uid = self.last(), self.last()["finding_index"][0]["uid"]
        self.assertEqual([entry["blocking"] for entry in body["finding_index"]], [True, False])
        self.assertIn("open_blocking: %s" % uid, self.ok("verify", code=20).out)
        self.assertEqual(self.ok(*REVIEW, "--delta", code=64).error, "nothing_to_recheck")

        self.commit("fix", {"src/app.py": "def one():\n    return 3\n" + "x = 1\n" * 10}, amend=True, GIT_COMMITTER_DATE="2026-02-02T03:04:05Z")
        self.fake_claude()
        self.assertEqual(self.ok(*REVIEW, "--delta").done["outcome"], "approved")
        self.assertIn("Prior", self.calls()[-1]["prompt"].title())
        self.assertEqual(self.last()["report"]["prior_dispositions"][0]["uid"], uid)
        out = self.ok("verify", code=20).out
        self.assertIn("review_missing: nothing approves this very tree yet", out, "it settles what was found, and approves nothing")
        self.assertNotIn("open_blocking", out)
        self.assertEqual(self.ok(*REVIEW).done["outcome"], "approved")
        self.assertEqual(self.ok("verify").done, {"command": "verify", "outcome": "ok", "retryable": False, "exit": 0, "receipt": None})

    def test_a_small_fix_that_brings_a_picture_along(self):
        """Nobody has to read a picture, so the delta run approves without a gap. Alone it does for the vote only once the picture is gone, also
        where an attribute has git count the lines of it."""
        def known():
            repo = gitio.open_repo(self.repo)
            now = review.load_situation(repo, Store(REPO_ID), config.load_user_config(), gitio.load_subject(repo, None))
            return now.delta_spans, now.delta_binaries

        self.commit("attributes", {".gitattributes": "*.png diff\n"})
        self.fake_claude(verdict="changes_requested", findings=[finding(file="src/app.py")])
        self.ok(*REVIEW, code=10)
        anchor = self.receipts().of("review")[0]["id"]
        self.fake_claude()
        picture = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"
        self.commit("fix", {"src/app.py": "def one():\n    return 3\n", "docs/logo.png": picture})
        ran = self.ok(*REVIEW, "--delta", "--json")
        self.assertEqual((ran.done["outcome"], ran.result()["coverage_gaps"]), ("approved", 0))
        self.assertEqual(known(), ({"claude": (anchor, 2)}, {"claude"}))
        found = self.ok("verify", "--json", code=20).result()
        self.assertEqual((found["risk"], [hold["code"] for hold in found["holds"]]), ("routine", ["review_missing"]))
        self.assertEqual([(one["action"], one.get("mode")) for one in found["next_actions"]], [("run_review", "blind")])

        jpeg = b"\xff\xd8\xff\xfe" + b"A" * 9000 + b"\xff\xd9"
        self.commit("fix", {"docs/logo.png": None, "assets/photo.jpg": jpeg}, amend=True)
        self.assertEqual(known(), ({"claude": (anchor, 2)}, {"claude"}))
        self.assertEqual(self.swarm(*REVIEW, "--delta").error, "nothing_to_recheck")
        self.assertEqual([hold["code"] for hold in self.ok("verify", "--json", code=20).result()["holds"]], ["review_missing"])

        self.commit("fix", {"assets/photo.jpg": None}, amend=True)
        self.assertEqual(self.ok(*REVIEW, "--delta").done["outcome"], "approved")
        self.assertEqual(known(), ({"claude": (anchor, 2)}, frozenset()))
        self.assertIn("\nnote:   first_vote: delta run ", self.ok("verify").out)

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
        self.assertNotIn("COFLEET_STATE_DIR", call["env"])
        self.assertLessEqual(set(os.listdir(os.environ["TMPDIR"])) - set(before), {"cofleet-%d" % os.getuid()})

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
        self.assertEqual((ran.done["outcome"], ran.done["exit"], ran.result()["coverage_gaps"]), ("approved", 0, 1))
        self.assertIn("cofleet: warning: approved with 1 material coverage gap(s); verify will hold until resolved or waived\n", ran.err)
        out = self.ok("verify", code=20).out
        self.assertIn("coverage_gap", out)
        self.assertIn("not_checked_material: the build", out)
        # Whoever does not approve needs no warning, and a guided run approves nothing.
        self.fake_claude(not_checked=[gap("the build")], verdict="changes_requested", findings=[finding(file="src/app.py")])
        ran = self.ok(*REVIEW, "--json", code=10)
        self.assertEqual((ran.result()["coverage_gaps"], "warning" in ran.err), (1, False))
        self.put("ask.md", "Look at the numbers.\n")
        self.fake_claude(not_checked=[gap("the build")])
        ran = self.ok(*REVIEW, "--json", "--prompt", "../ask.md")
        self.assertEqual((ran.done["outcome"], ran.result()["coverage_gaps"], "warning" in ran.err), ("recorded", 1, False))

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

    def test_a_mere_suspicion_is_advice(self):
        self.trust()
        doubt = finding(severity="medium", file="src/app.py", evidence="suspected")
        self.fake_claude(verdict="changes_requested", findings=[doubt])
        ran = self.ok(*REVIEW)
        self.assertEqual((ran.done["outcome"], self.last()["finding_index"][0]["blocking"]), ("approved", False))
        self.assertIn("[medium, suspected] src/app.py:1 It breaks", ran.out)
        self.assertIn("\nnote:   advisory: medium, suspected: src/app.py:1 It breaks\n", self.ok("verify").out)
        self.commit("more", {"b.txt": "b\n"})
        self.assertEqual(self.ok(*REVIEW, "--delta", code=64).error, "nothing_to_recheck", "nobody has to settle it")
        self.assertIn("advisory: medium, suspected", self.ok("verify", code=20).out, "the file is as it was")
        self.commit("other", {"src/app.py": "def one():\n    return 4\n"})
        self.assertNotIn("advisory", self.ok("verify", code=20).out)
        self.fake_claude(verdict="changes_requested")
        self.assertEqual(self.ok(*REVIEW, code=10).done["outcome"], "changes_requested", "nobody knows what they want")
        self.fake_claude(verdict="changes_requested", findings=[dict(doubt, evidence="traced")])
        self.assertEqual(self.ok(*REVIEW).done["outcome"], "approved")
        self.assertIn("\nnote:   advisory: medium, traced: src/app.py:1 It breaks\n", self.ok("verify").out)
        self.fake_claude(verdict="changes_requested", findings=[dict(doubt, severity="high", evidence="traced")])
        self.assertEqual(self.ok(*REVIEW, code=10).done["outcome"], "changes_requested")
        self.assertIn("open_blocking", self.ok("verify", code=20).out)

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

    def test_how_claude_code_signs_in_is_its_own_affair(self):
        """Nothing about it has to be set here, and nothing about it stops a run: a gateway, a key, a cloud, or a server for builds."""
        gate = {"ANTHROPIC_BASE_URL": "https://gate.example.com", "ANTHROPIC_AUTH_TOKEN": "t"}
        for env, dest in ((gate, "gateway:gate.example.com"), ({"ANTHROPIC_API_KEY": "k"}, "anthropic:api"),
                          ({"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": "r"}, "cloud:bedrock"), ({}, "anthropic:signed-in")):
            self.fake_claude(auth={"loggedIn": False})
            self.ok(*REVIEW, **env, CI="true", GITHUB_ACTIONS="true", GITHUB_TOKEN="forge", MAX_THINKING_TOKENS="1")
            seen = self.calls()[-1]["env"]
            self.assertEqual({name: seen.get(name) for name in env}, env)
            self.assertFalse({"GITHUB_TOKEN", "MAX_THINKING_TOKENS"} & set(seen))
            self.assertEqual(self.receipts().of("started")[-1]["body"]["destination"], dest)
        self.put(os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "settings.json"), json.dumps({"env": dict(gate, GH_TOKEN="forge"), "model": "opus"}))
        self.ok(*REVIEW)
        seen = self.calls()[-1]["env"]
        self.assertEqual(({name: seen.get(name) for name in gate}, "GH_TOKEN" in seen), (gate, False), "as in the user's own sessions")

    def test_a_model_of_another_family_gives_no_vote(self):
        """A gateway may answer with whatever it likes. What that finds is worth knowing, and it is not the look of Claude."""
        self.fake_claude(model="glm-5")
        ran = self.ok(*REVIEW)
        self.assertEqual((ran.done["outcome"], self.last()["family"], self.last()["observed_model"]), ("approved", "other", "glm-5"))
        self.assertIn("glm-5 answered in place of a claude model", ran.err)
        self.assertEqual(self.ok("verify", code=20).error, "review_missing")
        self.fake_claude(model="glm-5", verdict="changes_requested", findings=[finding(file="src/app.py")])
        self.ok(*REVIEW, code=10)
        self.assertIn("open_blocking", self.ok("verify", code=20).out)

    def test_an_effort_that_the_model_does_not_have(self):
        """Nobody has asked for the default, so a lower one is a note. Who asks for one gets it, or an error."""
        self.fake_claude(effort="high")
        self.assertIn("ran with effort high, not with the default xhigh", self.ok(*REVIEW).err)
        self.assertEqual(self.last()["observed_effort"], "high")
        self.assertEqual(self.ok(*REVIEW, "--effort", "xhigh", code=70).error, "effort_mismatch")
        self.settings(effort="max")
        self.assertEqual(self.ok(*REVIEW, code=70).error, "effort_mismatch", "the settings ask too")

    def test_a_no_from_before_still_stands(self):
        """Nobody is asked for a consent any more, and one that was given says nothing. Who has taken theirs back meant it."""
        self.put("prompt.md", "Look at the modules.\n")
        self.put("contract.json", '{"allowed_paths":["src/"]}')
        self.past_consent("granted")
        self.past_consent("revoked", "codex", "openai:signed-in")
        self.ok(*REVIEW)
        self.past_consent("revoked", destination="anthropic:api")
        for args in (REVIEW, ("architect", "--prompt", "../prompt.md"), ("implement", "--contract", "../contract.json", "--prompt", "../prompt.md")):
            ran = self.ok(*args, code=78)
            self.assertEqual((ran.error, ran.done["outcome"]), ("consent_revoked", "refused"), args)
            self.assertIn("Only they can change that", ran.err)
        self.assertEqual(len(self.calls()), 1)
        self.ok("verify")
        self.past_consent("granted")
        self.ok(*REVIEW)

    def test_a_no_that_comes_before_the_run_is_let_in(self):
        """From another conversation with an older version of this plugin, after the first look."""
        sweep, err = view.sweep, io.StringIO()

        def meanwhile():
            sweep()
            self.past_consent("revoked")

        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        with mock.patch.object(view, "sweep", meanwhile), contextlib.redirect_stderr(err):
            self.assertEqual(cli._dispatch(list(REVIEW)), ("refused", False, 78, None), err.getvalue())
        self.assertIn("error[consent_revoked]", err.getvalue())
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


class Delta(RepoCase):
    """On high risk a delta run does for another blind one of the CLI, as long as little has changed since the last of these."""

    base_files = dict(RepoCase.base_files, **GATES)
    change = {".github/workflows/ci.yml": "on: push\n", "src/app.py": "def one():\n    return 2\n"}
    fix = {"src/app.py": "def one():\n    return 3\n"}  # two production lines

    def setUp(self):
        super().setUp()
        self.trust()
        self.fake_claude()

    def finds(self):
        """A blind run of the CLI that finds something. Its successors find nothing."""
        self.fake_claude(verdict="changes_requested", findings=[finding(file="src/app.py")])
        self.ok(*REVIEW, code=10)
        self.fake_claude()

    def host(self):
        """The blind approval of the second family."""
        self.ok(*REVIEW, "--export-view")
        place = self.receipts().of("started")[-1]["body"]["view_path"]
        with open(os.path.join(place, "index.json"), encoding="utf-8") as handle:
            index = json.load(handle)
        said = report(token=index["view_token"], files=[change["path"] for change in index["changed"]])
        self.ok("review", "--import-host-report", self.put("report.json", json.dumps(said)), "--host-model", "Gemini Carbon (High)")

    def mend(self, lines, path="src/b.py"):
        """A finding, the fix of so many lines that count, all but two of them in one file, and what everybody says to that."""
        self.finds()
        self.commit("fix", dict(self.fix, **{path: "b = 1\n" * (lines - 2)}))
        self.assertEqual(self.ok(*REVIEW, "--delta").done["outcome"], "approved")
        self.host()
        self.ok("gate")

    def span(self, ledger=None):
        """What is known about the lines since the blind review that a delta run of Claude Code would build on."""
        repo = gitio.open_repo(self.repo)
        spans = review.load_situation(repo, Store(REPO_ID), config.load_user_config(), gitio.load_subject(repo, None), ledger=ledger).delta_spans
        self.assertLessEqual(set(spans), {"claude"}, "nobody else has looked")
        return spans.get("claude")

    def blind(self):
        """A blind run of the CLI, and the id of its review."""
        self.ok(*REVIEW)
        return self.receipts().of("review")[-1]["id"]

    def test_the_whole_way_with_one_run_of_the_cli_for_each_round(self):
        self.finds()
        self.commit("fix", self.fix)
        self.ok(*REVIEW, "--delta")
        out = self.ok("verify", code=20).out
        for hold in ("review_missing", "second_family_missing", "gates_missing"):
            self.assertIn("\nhold:   %s: " % hold, out, "a delta run alone approves nothing")
        self.host()
        self.assertEqual(self.ok("gate").done["outcome"], "passed")
        ran = self.ok("verify")
        anchor, delta = (one for one in self.receipts().of("review") if one["body"]["source"] == "cli")
        self.assertIn("risk:   high", ran.out)
        self.assertIn("\nnote:   first_vote: delta run %s, 2 production lines after the blind review %s\n" % (delta["body"]["run_id"], anchor["id"]), ran.out)
        self.assertEqual(self.ok("status", "--json").result()["worktrees"][0]["holds"], [], "whoever asks gets the same answer")
        # What the run was asked is told by its receipt, or it would settle the old findings and no more. So are the rules it closes them by.
        asked = {run["id"]: run["body"]["input_sha256"] for run in self.receipts().of("started")}
        with open(os.path.join(PLUGIN, "skills", "cross-review", "prompts", "delta.md"), "rb") as handle:
            words = base.sha256(handle.read())
        rules = {CLOSING_RULES: base.sha256(CLOSING_RULES.encode())}
        self.assertEqual([asked[one["body"]["run_id"]] for one in (anchor, delta)], [{}, dict(rules, **{"prompt/delta.md": words})])

    def test_as_many_lines_as_may_have_changed(self):
        self.mend(400)
        self.assertIn(", 400 production lines after the blind review", self.ok("verify").out)

    def test_and_one_more(self):
        self.mend(401)
        self.assertIn("1 holds: review_missing", self.ok("verify", code=20).err)
        self.blind()
        self.assertNotIn("first_vote", self.ok("verify").out)

    def test_as_many_lines_of_a_skill(self):
        """It is Markdown, and an agent does what it says."""
        self.mend(400, "skills/x/SKILL.md")
        self.assertIn(", 400 production lines after the blind review", self.ok("verify").out)

    def test_and_one_more_line_of_a_skill(self):
        self.mend(401, "skills/x/SKILL.md")
        self.assertIn("1 holds: review_missing", self.ok("verify", code=20).err)

    def test_a_delta_run_and_a_blind_one_side_by_side(self):
        """They ask for different things. Two of a kind would be the same run twice."""
        self.finds()
        self.commit("fix", self.fix)
        child = begin(self, *REVIEW)
        self.fake_claude()
        self.assertEqual(self.ok(*REVIEW, code=20).error, "active_review_in_flight")
        self.assertEqual(self.ok(*REVIEW, "--delta").done["outcome"], "approved")
        child.send_signal(signal.SIGTERM)
        child.communicate(timeout=60)
        self.assertEqual(self.receipts().of("review")[-1]["body"]["outcome"], "interrupted")
        self.host()
        self.ok("gate")
        self.assertIn("first_vote: delta run", self.ok("verify").out, "a run that came to nothing is not what it builds on")

    def test_which_lines_are_counted(self):
        anchor = self.blind()
        self.assertEqual(self.span(), (anchor, 0))
        self.commit("words", {"docs/a.md": "b\n" * 900, "src/test_app.py": "x = 1\n" * 900, "logo.png": b"\x89PNG\0"})
        self.assertEqual(self.span(), (anchor, 0), "neither documents nor tests nor a picture")
        self.commit("code", {"src/b.py": "b = 1\n" * 10})
        self.assertEqual(self.span(), (anchor, 10))
        self.commit("amended", self.fix, amend=True, GIT_COMMITTER_DATE="2026-02-02T03:04:05Z")
        self.assertEqual(self.span(), (anchor, 12), "what was added and what was deleted")
        self.commit("back", {"src/b.py": None, "src/app.py": self.change["src/app.py"]})
        self.assertEqual(self.span(), (anchor, 0), "the two states are compared, and not the way between them")

    def test_what_a_rule_names_is_counted_too(self):
        """Whatever kind of file it is: such a file alone makes a change one of high risk."""
        anchor = self.blind()
        self.commit("skill", {"skills/x/SKILL.md": "w\n" * 10, "docs/b.md": "w\n" * 900})
        self.assertEqual(self.span(), (anchor, 10))
        self.commit("agent", {"tests/agents/critic.md": "w\n" * 5, "tests/critic.md": "w\n" * 900})
        self.assertEqual(self.span(), (anchor, 15), "also below tests/")
        self.commit("picture", {"schemas/shape.png": b"\x89PNG\0"})
        self.assertIsNone(self.span(), "a picture has no lines, and here it would have to be counted")

    def test_what_the_repository_names_is_counted_too(self):
        """A document or a test in high_risk_paths of the target. Two delta runs do without a blind one up to policy.SMALL_REWORK lines, so
        what is left out here would go unseen."""
        def named(*globs):
            self.on_target({".cofleet.json": json.dumps(dict(json.loads(GATES[".cofleet.json"]), high_risk_paths=globs))})

        anchor = self.blind()
        self.commit("words", {"AGENTS.md": "w\n" * 4, "tests/Shape/test_a.py": "x = 1\n" * 6, "docs/b.md": "w\n" * 900})
        self.assertEqual(self.span(), (anchor, 0), "nobody has named them")
        named("AGENTS.md")
        self.assertEqual(self.span(), (anchor, 4))
        named("AGENTS.md", "tests/shape/**")
        self.assertEqual(self.span(), (anchor, policy.SMALL_REWORK))
        self.commit("one more", {"AGENTS.md": "w\n" * 5})
        self.assertEqual(self.span(), (anchor, policy.SMALL_REWORK + 1))
        self.commit("elsewhere", {"docs/logo.png": b"\x89PNG\0"})
        self.assertEqual(self.span(), (anchor, policy.SMALL_REWORK + 1), "a picture that nobody has named")
        self.commit("picture", {"tests/Shape/logo.png": b"\x89PNG\0"})
        self.assertIsNone(self.span(), "it has no lines, so this is no small rework, and none of 400 lines either")

    def test_what_nobody_can_count_in_lines(self):
        self.assertIsNone(self.span(), "there is no blind review yet")
        anchor, reviewed = self.blind(), self.git("rev-parse", "HEAD")
        self.commit("tool", {"src/tool.bin": b"\0"})
        self.assertIsNone(self.span(), "a binary file that is no picture")
        self.git("reset", "-q", "--hard", reviewed)
        self.git("update-index", "--add", "--cacheinfo", "160000,%s,vendor/lib" % reviewed)
        self.git("commit", "-q", "-m", "module")
        self.assertIsNone(self.span(), "a submodule, which is one line however much is new in it")
        self.git("reset", "-q", "--hard", reviewed)
        ledger = self.receipts()
        self.assertEqual(self.span(ledger), (anchor, 0))
        next(one for one in ledger.receipts if one["id"] == anchor)["subject"]["head_tree"] = "0" * 39 + "1"
        self.assertIsNone(self.span(ledger), "a state whose objects are gone")

    def test_a_rebase_wants_a_blind_run(self):
        anchor = self.blind()
        self.on_target({"other.txt": "o\n"})
        self.assertEqual(self.span(), (anchor, 0), "the target alone has moved")
        self.git("rebase", "-q", "origin/main")
        self.assertIsNone(self.span())

    def test_another_run_has_become_the_one_that_counts_since_the_first_look(self):
        anchor, repo = self.blind(), gitio.open_repo(self.repo)
        self.commit("code", {"src/b.py": "b = 1\n" * 10})
        place = review.Place(repo, Store(REPO_ID), config.load_user_config(), gitio.load_subject(repo, None))
        place.situation = review.load_situation(place.repo, place.store, place.config, place.subject)
        self.assertEqual(place.situation.delta_spans, {"claude": (anchor, 10)})
        later = self.blind()
        self.assertEqual(place.learn(place.store.load()).delta_spans, {"claude": (later, 0)})


class Dispute(RepoCase):
    """A finding that is none, and code that nobody changes for its sake."""

    ASK = ("--delta", "--dispute", "--attach", "../rebuttal.md")

    def setUp(self):
        super().setUp()
        self.put("rebuttal.md", "x is never 0 here: its only caller checks that.\n")
        self.fake_claude(verdict="changes_requested", findings=[finding(file="src/app.py")])
        self.ok(*REVIEW, code=10)
        self.uid = self.receipts().of("review")[0]["body"]["finding_index"][0]["uid"]
        self.fake_claude(settled="withdrawn")

    def host(self, status="withdrawn", code=0):
        """The critic of the host is asked the same, and says this. What its snapshot had besides the change."""
        self.ok(*REVIEW, "--export-view", *self.ASK)
        place = self.receipts().of("started")[-1]["body"]["view_path"]
        with open(os.path.join(place, "index.json"), encoding="utf-8") as handle:
            index = json.load(handle)
        said = report("approved" if status == "withdrawn" else "changes_requested", dispositions={self.uid: status}, token=index["view_token"], files=["src/app.py"])
        self.ok("review", "--import-host-report", self.put("report.json", json.dumps(said)), "--host-model", "Gemini Carbon (High)", code=code)
        return index["inputs"]

    def verified(self, code=20):
        found = self.ok("verify", "--json", code=code).result()
        return [hold["code"] for hold in found["holds"]], found

    def test_it_needs_no_other_commit(self):
        ran = self.ok(*REVIEW, "--delta", code=64)
        self.assertEqual(ran.error, "nothing_to_recheck")
        self.assertIn("--delta --dispute", ran.err, "whoever tries that is told what there is instead")
        self.assertEqual(self.ok(*REVIEW, *self.ASK).done["outcome"], "approved")
        with open(os.path.join(PLUGIN, "skills", "cross-review", "prompts", "dispute.md"), encoding="utf-8") as handle:
            words = handle.read()
        prompt = self.calls()[-1]["prompt"]
        self.assertTrue(prompt.startswith(words.rstrip("\n")), prompt[:200])
        self.assertIn("`inputs/attach-1/rebuttal.md`", prompt)
        run = self.receipts().of("started")[-1]["body"]
        self.assertEqual((run["mode"], run["prior_uids"], run["input_sha256"]["prompt/dispute.md"]), ("delta", [self.uid], base.sha256(words.encode())))
        self.assertEqual(set(run["input_sha256"]), {"prompt/dispute.md", CLOSING_RULES, "attach-1/rebuttal.md"})

        codes, found = self.verified()
        self.assertEqual(codes, ["open_blocking", "review_missing"], "who raised it does not take it back alone")
        self.assertIn(("run_dispute_round", "host"), [(one["action"], one.get("reviewer")) for one in found["next_actions"]])
        self.assertEqual(self.ok(*REVIEW, *self.ASK, code=64).error, "nothing_to_recheck", "nobody is asked twice on one tree")
        self.assertIn("inputs/dispute.md", self.host(), "the critic is told by its snapshot what it is asked")

        codes, found = self.verified(code=0)
        self.assertEqual((codes, found["next_actions"]), ([], [{"action": "ready_to_ship"}]))
        self.assertTrue([note for note in found["notes"] if note.startswith("disputed: ")], found["notes"])
        self.assertIn("\nnext:   ready_to_ship\n", self.ok("verify").out)
        [here] = self.ok("status", "--json").result()["worktrees"]
        self.assertEqual((here["holds"], here["blocking_trees"], here["next_actions"]), ([], 0, [{"action": "ready_to_ship"}]))

    def test_nothing_is_fixed_by_it(self):
        self.fake_claude(settled="fixed")
        self.assertEqual(self.ok(*REVIEW, *self.ASK, code=10).done["outcome"], "changes_requested", "nobody has changed anything")
        self.host("fixed", code=10)
        self.assertEqual(self.verified()[0], ["open_blocking", "review_missing"])

    def test_who_still_sees_it_is_not_outvoted(self):
        self.ok(*REVIEW, *self.ASK)
        self.host("open", code=10)
        self.fake_claude()
        self.ok(*REVIEW)
        codes, found = self.verified()
        self.assertEqual(codes, ["open_blocking"])
        self.assertIn("dispute_impasse", [one.get("reason") for one in found["next_actions"]])

    def test_calls_that_are_wrong(self):
        for args in (("--dispute", "--attach", "../rebuttal.md"), ("--delta", "--dispute"), ("--dispute", "--prompt", "../rebuttal.md", "--attach", "../rebuttal.md")):
            self.assertEqual(self.ok(*REVIEW, *args, code=64).error, "usage", args)
        self.assertEqual(self.ok("review", "--import-host-report", "x", "--host-model", "gemini", "--dispute", code=64).error, "usage")
        self.assertEqual(len(self.receipts().of("started")), 1)


class Align(RepoCase):
    """`architect --mode align`: what goes to it and what is told of it. test_align.py has the turn itself."""

    ASK = ("architect", "--mode", "align", "--prompt", "../ask.md")

    def setUp(self):
        super().setUp()
        self.trust()
        self.fake_claude()
        self.put("bin/claude", FAKE_ALIGN_CLAUDE, 0o755)
        self.put("ask.md", "Do we need the cache?\n")

    def test_a_turn_tells_its_answer_and_the_session_to_go_on_with(self):
        ran = self.ok(*self.ASK, "--json")
        said = ran.result()
        self.assertEqual((said["session_id"], said["reply"], said["outcome"], said["resumed"]), (SESSION, "Cut the second store.", "ok", False))
        self.assertEqual((ran.done["command"], ran.done["outcome"], ran.done["receipt"]), ("architect", "ok", said["record_path"]))
        self.assertTrue(os.path.isfile(said["record_path"]))
        self.assertEqual(self.receipts().receipts, [], "a talk is no design, and approves nothing")
        self.assertEqual(self.ok(*self.ASK).out, "Cut the second store.\n\nSession: %s\n%s\n" % (SESSION, ran.last))

    def test_a_later_turn_goes_on_with_its_session_as_it_was_asked(self):
        self.put("bin/scenario.json", json.dumps({"effort": "high"}))
        self.put("log.txt", "abc123 add the cache\n")
        self.assertEqual(self.ok(*self.ASK, "--effort", "high", "--json").result()["session_id"], SESSION)
        ran = self.ok(*self.ASK, "--resume", SESSION, "--attach", "../log.txt", "--model", "opus", "--effort", "high", "--max-usd", "2", "--timeout", "61", "--json")
        self.assertEqual((ran.result()["session_id"], ran.result()["resumed"]), (SESSION, True))
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        call = calls[-1]
        for flag, value in (("--resume", SESSION), ("--model", "opus"), ("--effort", "high"), ("--max-budget-usd", "2")):
            self.assertEqual(call["argv"][call["argv"].index(flag) + 1], value)
        self.assertEqual(call["prompt"], "Do we need the cache?\n\n## Attached: attach-1/log.txt\n\n```\nabc123 add the cache\n```\n")
        for bad in (("--resume", "sess-unknown"), ("--resume", "-p"), ("--resume",)):
            missing = self.ok(*self.ASK, *bad, code=64)
            self.assertEqual((missing.error, missing.done["outcome"], missing.done["receipt"]), ("usage", "refused", None), bad)
            self.assertIn("start a fresh session without --resume", missing.err, bad)
        self.assertEqual(len(self.calls()), 2)

    def test_a_session_is_for_this_mode_and_a_base_for_the_others(self):
        for args in (("--mode", "upfront", "--resume", SESSION), ("--mode", "rework", "--resume", SESSION), ("--resume", SESSION),
                     ("--mode", "upfront", "--resume", ""), ("--mode", "align", "--resume", ""), ("--mode", "align", "--base", "main")):
            ran = self.ok("architect", "--prompt", "../ask.md", *args, code=64)
            self.assertEqual((ran.error, ran.done["outcome"], ran.done["receipt"]), ("usage", "refused", None), args)
        self.assertEqual(self.calls(), [])


class Implemented(RepoCase):
    """What `implement` wrote in a checkout is of Claude, in the change that it was written for and in no other."""

    NEXT = {"GIT_AUTHOR_DATE": "2026-02-03T04:05:06Z"}  # another date, or git could not tell this commit from the one of the setup
    BODY = {
        "backend": "claude", "destination": "anthropic:signed-in", "requested_model": "opus", "requested_effort": "high",
        "observed_model": "claude-opus-5-6", "observed_effort": "high", "timeout_sec": 60, "outcome": "ok", "reasons": [], "session_id": None,
        "continued_from": None, "continuation_index": 0, "contract_sha256": "b" * 64, "scope_violated": False, "violating_paths": [],
        "applied_operations": [], "cost_usd": 1.0, "usage": None, "duration_ms": 1, "cleanup": "confirmed", "log_path": None,
    }

    def setUp(self):
        super().setUp()
        self.trust()
        self.fake_claude()

    def wrote(self, *paths, cwd=None):
        """The receipt of a run in a checkout, as before there were links: nobody knows for which branch it was."""
        worktree_id = base.sha256(os.path.realpath(cwd or self.repo).encode())[:16]
        Store(REPO_ID).append("implement", None, dict(self.BODY, worktree_id=worktree_id, changed_paths=list(paths)))

    def ran(self, *paths, cwd=None):
        """What a run of today leaves: the same, and beside it the branch that the checkout was on."""
        self.wrote(*paths, cwd=cwd)
        run, branch = self.receipts().of("implement")[-1], self.git("rev-parse", "--abbrev-ref", "HEAD", cwd=cwd)
        work_ops.save_impl_link(Store(REPO_ID), run["id"], branch, run["body"]["worktree_id"], run["created_ns"])

    def situation(self, cwd=None):
        repo = gitio.open_repo(cwd or self.repo)
        return review.load_situation(repo, Store(REPO_ID), config.load_user_config(), gitio.load_subject(repo, None))

    def authors(self, cwd=None):
        return policy.Lineage(self.situation(cwd)).authors

    def test_the_next_branch_of_the_same_checkout(self):
        """The first one goes to the target by a squash. What was written there is no part of what somebody else writes in the same file later."""
        self.wrote("src/app.py", "src/z.py")
        self.assertEqual(self.authors(), {"claude"})
        self.ok("review", "--author", "gemini")
        self.assertIn("(claude, gemini did)", self.ok("verify", code=20).out)
        self.git("checkout", "-q", "-b", "feat/y", "origin/main")
        self.commit("next", {"src/app.py": "def one():\n    return 3\n"}, **self.NEXT)
        self.assertEqual(self.authors(), {"claude"}, "nobody knows yet for which of the two that was")
        self.on_target(self.change)
        found = self.situation()
        self.assertEqual((found.delivered_ids, list(found.landed_ns)), (frozenset(), ["src/app.py"]), "nothing of that is about this branch")
        self.assertEqual(self.authors(), set())
        self.ok("review", "--author", "gemini")
        self.assertEqual(self.receipts().of("started")[-1]["body"]["authors"], ["gemini"])
        self.ok("verify")
        self.commit("more", {"src/z.py": "z = 1\n"}, **self.NEXT)
        self.assertIn("claude", self.authors(), "of this file nothing has landed")
        self.commit("back", {"src/z.py": None}, **self.NEXT)
        self.assertEqual(self.authors(), {"gemini"})
        self.wrote("src/app.py")
        self.assertEqual(self.authors(), {"claude", "gemini"}, "now it has written here too")

    def test_what_a_sibling_has_delivered_ends_nothing(self):
        """It has another file, and its work has nothing to do with what was written here."""
        self.wrote("src/app.py")
        lane = os.path.join(self.tmp, "lane")
        self.git("worktree", "add", "-q", "-b", "feat/y", lane, "origin/main")
        self.put(os.path.join(lane, "src/b.py"), "b = 1\n")
        self.git("add", "-A", cwd=lane)
        self.git("commit", "-q", "-m", "lane", cwd=lane, **self.NEXT)
        self.ok("review", "--author", "gemini", cwd=lane)
        self.on_target({"src/b.py": "b = 1\n"})
        self.assertEqual((self.authors(), self.situation().landed_ns), ({"claude"}, {}))

    def test_the_same_commit_in_another_worktree(self):
        """A run tells no more than where it was. The review that comes after it says for the commit who wrote that."""
        self.wrote("src/app.py")
        lane = os.path.join(self.tmp, "lane")
        self.git("worktree", "add", "-q", "--detach", lane, "feat/x")
        self.assertEqual(self.authors(lane), set())
        for number, how in enumerate(((), ("--export-view",)), 1):
            self.ok("review", "--author", "gemini", *how)
            started = self.receipts().of("started")
            self.assertEqual([run["body"]["authors"] for run in started], [["gemini", "claude"]] * number, "said once, by the CLI and the host alike")
        self.assertEqual(self.authors(lane), {"claude", "gemini"})
        self.assertIn("review_missing", self.ok("verify", code=20, cwd=lane).out)

    def test_a_sibling_that_lands_the_same_file_first(self):
        """What it has brought to the target takes nothing from what Claude wrote here, before the rebase and after it."""
        lane, two = os.path.join(self.tmp, "lane"), "\n\ndef two():\n    return 2\n"
        self.git("worktree", "add", "-q", "-b", "feat/b", lane, "origin/main")
        self.ran("src/app.py", cwd=lane)
        self.put(os.path.join(lane, "src/app.py"), self.base_files["src/app.py"] + two)
        self.git("commit", "-q", "-a", "-m", "lane", cwd=lane, **self.NEXT)
        self.assertEqual((self.authors(), self.authors(lane)), (set(), {"claude"}), "each has its own")

        self.ok("review", "--author", "gemini")
        self.ok("verify")
        self.on_target(self.change)
        self.assertEqual(self.authors(lane), {"claude"}, "the target has later work with this file, which is not of this branch")
        self.git("reset", "-q", "--hard", "origin/main", cwd=lane)  # as a rebase that somebody has to help would end
        self.put(os.path.join(lane, "src/app.py"), self.change["src/app.py"] + two)
        self.git("commit", "-q", "-a", "-m", "lane", cwd=lane, **self.NEXT)
        self.assertEqual((self.authors(lane), self.situation(lane).landed_ns), ({"claude"}, {}))
        self.ok("review", "--author", "gemini", cwd=lane)
        self.assertEqual(self.receipts().of("started")[-1]["body"]["authors"], ["gemini", "claude"])
        self.assertIn("(claude, gemini did)", self.ok("verify", code=20, cwd=lane).out, "so an approval by Claude does not do")

    def test_a_run_for_one_branch_is_not_of_the_next_one_in_the_same_checkout(self):
        """Whether the first of them has landed by then or not."""
        self.ran("src/app.py")
        self.assertEqual(self.authors(), {"claude"})
        self.git("checkout", "-q", "-b", "feat/y", "origin/main")
        self.commit("next", {"src/app.py": "def one():\n    return 3\n"}, **self.NEXT)
        self.assertEqual(self.authors(), set(), "the first one is not even there yet")
        self.ok("review", "--author", "gemini")
        self.assertEqual(self.receipts().of("started")[-1]["body"]["authors"], ["gemini"])
        self.ok("verify")

        self.git("checkout", "-q", "feat/x")
        self.assertEqual(self.authors(), {"claude"}, "and it is still of the first one")
        self.ok("review", "--author", "gemini")
        self.on_target(self.change)
        self.git("checkout", "-q", "-b", "feat/z", "origin/main")
        self.commit("after that", {"src/app.py": "def one():\n    return 4\n"}, GIT_AUTHOR_DATE="2026-03-04T05:06:07Z")
        self.assertEqual(self.authors(), set())
        self.ran("src/app.py")
        self.assertEqual(self.authors(), {"claude"}, "now it has written here too")

    def test_the_branch_itself_goes_on_after_its_delivery(self):
        self.ran("src/app.py")
        self.ok("review", "--author", "gemini")
        self.on_target(self.change)
        self.git("reset", "-q", "--hard", "origin/main")
        self.commit("next", {"src/app.py": "def one():\n    return 3\n"}, **self.NEXT)
        self.assertEqual(self.authors(), set(), "what the run wrote is delivered, and this is the next change")

    def test_a_branch_that_is_moved_to_another_worktree_before_anybody_looks(self):
        """Nothing but the link of the run tells it there: no review has said yet who wrote the commit, and there was no design."""
        self.ran("src/app.py")
        self.git("checkout", "-q", "--detach")
        lane = os.path.join(self.tmp, "lane")
        self.git("worktree", "add", "-q", lane, "feat/x")
        self.assertEqual((self.receipts().of("started"), self.authors(lane)), ([], {"claude"}))
        self.ok("review", "--author", "gemini", cwd=lane)
        self.assertEqual(self.receipts().of("started")[-1]["body"]["authors"], ["gemini", "claude"])
        self.assertIn("(claude, gemini did)", self.ok("verify", code=20, cwd=lane).out)


class Endings(RepoCase):
    def gone(self):
        with open(os.path.join(self.tmp, "bin", "asleep"), encoding="ascii") as handle:
            self.assertRaises(ProcessLookupError, os.kill, int(handle.read()), 0)

    def test_the_limit(self):
        self.trust()
        self.fake_claude(sleep=60)
        ran = self.ok(*REVIEW, code=124, COFLEET_TEST_TIMEOUT=4)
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
        ran = self.ok(*REVIEW, code=124, COFLEET_TEST_IDLE_TIMEOUT=3)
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
        self.assertEqual(self.ok(*REVIEW, code=64, COFLEET_TEST_TIMEOUT="soon").error, "usage")
        self.assertEqual((self.calls(), self.receipts().receipts), ([], []))
        self.trust()
        for args, expected in (((), 60), (("--timeout", "60"), 60), (("--timeout", "61"), 61), (("--timeout", "14400"), 14400)):
            self.ok(*REVIEW, *args)
            started = self.receipts().of("started")[-1]
            self.assertEqual(started["body"]["timeout_sec"], expected)
            self.assertGreater(started["body"]["deadline_ns"] - started["created_ns"], expected * 10**9)

    def test_a_signal(self):
        self.trust()
        child = begin(self, *REVIEW)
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
        self.refuse("usage", 64, "consent", "grant")  # there was one before v2
        self.refuse("author_missing", 64, "review")
        for args in (("--author", "gpt"), ("--author", "human", "--delt"), ("--author", "human", "--prompt", "a", "--delta"), ("--author", "human", "--max-usd", "0"),
                     ("--author", "human", "--timeout", "99999"), ("--author", "human", "--risk", "low"), ("--author", "human", "--run", "s-1"), ("--author", "human", "rest")):
            self.refuse("usage", 64, "review", *args)
        self.refuse("usage", 64, *REVIEW, "--base", "nothing")
        self.refuse("empty_change", 64, *REVIEW, "--base", "feat/x")

    def test_settings(self):
        self.put(os.path.join(self.config, "config.json"), "{", 0o600)
        self.refuse("config_invalid", 78)
        self.trust()
        own = self.put(os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "settings.json"), "{")
        self.refuse("config_invalid", 78)
        os.unlink(own)
        self.commit("broken", {".cofleet.json": "{"})
        self.publish("HEAD")
        self.commit("more", {"b.txt": "b\n"})
        self.refuse("repo_config_invalid", 78)

    def test_a_target_whose_file_is_wrong(self):
        """It is never taken for none: a gate or a path of high risk would be gone, and nobody would hear of it. That the Makefile of the target
        says how it is tested does not make up for that."""
        self.trust()
        self.on_target({".cofleet.json": '{"schema_version":1,"gates":{"A b":{"argv":["true"]}}}', "Makefile": "test:\n\ttrue\n"})
        for args in (REVIEW, ("verify",), ("gate", "--id", "unit"), ("status",), ("waive", "--hold", "review_missing", "--reason", REASON),
                     (*REVIEW, "--export-view", os.path.join(self.tmp, "view"))):
            self.assertIn(".cofleet.json of the target branch", self.refuse("repo_config_invalid", 78, *args).err, args)
        self.assertIn("repo_config_invalid: ", self.refuse("repo_config_invalid", 78, "doctor", "--json").result()["target"])
        self.on_target(GATES)
        self.ok("gate", "--id", "unit")

    def test_no_claude(self):
        self.trust()
        self.refuse("backend_missing", 69, PATH=self.no_agents_path())

    def test_state_that_others_can_write(self):
        self.trust()
        os.chmod(self.state, 0o777)
        self.assertEqual(self.ok(*REVIEW, code=69).error, "state_unwritable")
        self.assertEqual(self.calls(), [])

    def test_a_state_directory_that_is_set_and_empty(self):
        """It must not become the one below the home, where the receipts of real work are."""
        self.trust()
        for value in ("", "  "):
            for args in (REVIEW, ("verify",), ("doctor",), ("gate", "--id", "unit"), ("waive", "--hold", "run_cap", "--reason", REASON),
                         ("main-broken", "arm", "--reason", REASON)):
                ran = self.ok(*args, code=69, COFLEET_STATE_DIR=value)
                self.assertEqual((ran.error, ran.done["receipt"]), ("state_unwritable", None), args)
                self.assertIn("COFLEET_STATE_DIR is set but empty", ran.err)
        facts = self.ok("doctor", "--json", code=69, COFLEET_STATE_DIR="").result()
        for name in ("state", "active_runs_all_repos", "receipts"):
            self.assertIn("set but empty", facts[name], "the rest of what it knows is said all the same")
        self.assertIn("claude", facts)
        self.assertEqual(self.calls(), [])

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

    def without_codex(self, **host):
        """Settings by which only the host is left for a second vote."""
        self.settings(dict(CONFIG, host=host, backends=dict(CONFIG["backends"], codex={"enabled": False})))

    def test_high_risk_with_nobody_for_the_second_vote(self):
        self.commit("ci", {".github/workflows/ci.yml": "on: push\n"})
        for host in ({"enabled": False}, {"family": "claude"}):
            self.without_codex(**host)
            self.refuse("independent_reviewer_unavailable", 22)
        self.trust()
        self.ok(*REVIEW)
        out = self.ok("verify", code=20).out
        self.assertIn("ci: .github/workflows/ci.yml", out)
        self.assertIn("second_family_missing", out)

    def test_the_user_can_do_without_the_second_vote(self):
        self.commit("ci", {".github/workflows/ci.yml": "on: push\n"})
        self.without_codex(enabled=False)
        self.refuse("independent_reviewer_unavailable", 22)
        self.confirmed("waive", "--hold", "second_family_missing", "--reason", REASON)
        self.ok(*REVIEW)
        self.assertIn("no_base_gates:", self.ok("verify").out)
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
        """The link itself does not go along, but index.json says where it leads. When nobody changed it, it says no more than its name."""
        self.trust()
        os.symlink("/srv/%s/data" % TOKEN, os.path.join(self.repo, "docs/link"))
        self.commit("link")
        place = os.path.join(self.tmp, "view")
        for args in (REVIEW, (*REVIEW, "--export-view", place)):
            ran = self.refuse("pre_disclosure_secret", 20, *args)
            self.assertIn("github_token docs/link:1", ran.err)
            self.assertNotIn(TOKEN, ran.err + ran.out)
            self.assertFalse(os.path.exists(place))
        self.publish()
        self.commit("more", {"b.txt": "b\n"})
        for args in (REVIEW, (*REVIEW, "--export-view", place)):
            ran = self.ok(*args)
            self.assertIn("stay out of the snapshot: docs/link\n", ran.err)
            self.assertNotIn(TOKEN, ran.err + ran.out)
        with open(os.path.join(place, "index.json"), encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["not_checkable"], [{"path": "docs/link", "reason": "withheld", "material": False}])

    def test_a_secret_in_a_file_that_nobody_changed(self):
        """It stays out of the snapshot. The change has nothing to do with it, so it has not to wait until the repository is clean."""
        self.on_target({"old/key.txt": "KEY = '%s'\n" % TOKEN, "old/.env": "A=1\n"})
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("change", self.change)
        ran = self.ok(*REVIEW)
        self.assertRegex(ran.err, r"note: \d file\(s\) that did not change look like a secret and stay out of the snapshot: .*old/key\.txt")
        self.assertNotIn(TOKEN, ran.err + ran.out + json.dumps(self.calls()))
        self.ok("verify")
        place = os.path.join(self.tmp, "view")
        self.ok(*REVIEW, "--export-view", place)
        self.assertEqual((os.path.exists(os.path.join(place, "files/old/key.txt")), os.path.exists(os.path.join(place, "files/README.md"))), (False, True))
        for name in ("index.json", "diffs/0001.patch"):
            with open(os.path.join(place, name), encoding="utf-8") as handle:
                self.assertNotIn(TOKEN, handle.read())
        self.commit("touch it", {"old/key.txt": "KEY = '%s'  # old\n" % TOKEN})
        self.assertEqual(self.ok(*REVIEW, code=20).error, "pre_disclosure_secret", "now it is part of what has to be read")


class ReadOnly(RepoCase):
    def test_what_only_looks_leaves_nothing(self):
        self.fake_claude()
        self.trust()
        self.ok("main-broken", "arm", "--reason", REASON)
        self.ok("main-broken", "clear", "--reason", REASON)
        before = tree_hash(self.tmp)
        for args, code in ((("doctor",), 0), (("doctor", "--live", "--json"), 0), (("verify",), 20), (("verify", "--json"), 20),
                           (("main-broken", "status"), 0), (("review", "--help"), 0), (("--help",), 0)):
            ran = self.ok(*args, code=code)
            self.assertIsNone(ran.done["receipt"])
            self.assertEqual(tree_hash(self.tmp), before, args)

    def test_nothing_is_made_where_nothing_was(self):
        self.trust()
        before = tree_hash(self.tmp)
        self.ok("verify", code=20)
        self.ok("doctor", code=69, PATH=self.no_agents_path())
        self.assertEqual(tree_hash(self.tmp), before)

    def test_what_the_doctor_says(self):
        """Nobody has set anything on this computer, and nothing is missing."""
        self.fake_claude()
        self.on_target(GATES)
        ran = self.ok("doctor", "--live", "--json")
        facts = ran.result()
        self.assertEqual(facts["claude"], {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "max", "version": "2.1.358",
                                           "destination": "anthropic:signed-in"})
        self.assertEqual((facts["quota"], facts["config"]["effort"]), ({"five_hour": 12, "seven_day": 38}, "xhigh"))
        self.assertEqual((facts["repository"]["id"], facts["target"]["gates"]), ("git.example.com/team/app", {"unit": "all"}))
        self.assertFalse({"quota_error", "consent", "routing"} & set(facts))
        ran = self.ok("doctor", "--live")
        for hidden in ("person@example.com", "Secret Org", "org-1"):
            self.assertNotIn(hidden, ran.out + ran.err)
        self.assertIn("quota:      five_hour 12, seven_day 38", ran.out)

    def test_the_doctor_says_whose_gates_they_are(self):
        self.fake_claude()
        self.trust()
        self.on_target(GATES)
        self.assertEqual(self.ok("doctor", "--json").result()["target"], {
            "target": "refs/remotes/origin/main", "gates": {"unit": "all"}, "sources": {"unit": "repo"}})
        slow = {"unit": {"argv": ["true"]}, "slow": {"argv": ["true"], "required_for": "high"}}
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "gates": slow}), "go.mod": "module x\n"})
        self.assertEqual(self.ok("doctor", "--json").result()["target"], {
            "target": "refs/remotes/origin/main", "gates": {"unit": "all", "slow": "high"}, "sources": {"unit": "repo", "slow": "repo"}})
        self.assertIn("slow repo", self.ok("doctor").out)
        self.on_target({".cofleet.json": None, "pom.xml": "<project/>\n"})
        self.assertEqual(self.ok("doctor", "--json").result()["target"], {
            "target": "refs/remotes/origin/main", "gates": {"go-test": "all", "maven-test": "all"}, "sources": {"go-test": "auto", "maven-test": "auto"}})
        self.assertIn("maven-test auto", self.ok("doctor").out)
        self.on_target({"go.mod": None, "pom.xml": None})
        self.assertEqual(self.ok("doctor", "--json").result()["target"], {"target": "refs/remotes/origin/main", "gates": {}, "sources": {}})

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
        facts = self.ok("doctor", "--live", "--json").result()
        self.assertEqual((facts["quota"], facts["quota_error"]), ("unavailable", "api_error"))

    def test_the_doctor_outside_of_a_repository(self):
        self.fake_claude()
        ran = self.ok("doctor", "--json", cwd=self.home, code=64)
        self.assertEqual(ran.error, "usage")
        self.assertIn("usage", ran.result()["repository"])
        self.assertEqual(ran.result()["claude"]["version"], "2.1.358")


class Doctor(RepoCase):
    """It asks Claude Code and Codex side by side, and waits for neither beyond the limit."""

    ORDER = ["claude", "quota", "codex"]
    SEEN = {"version": "2.1.0", "destination": "anthropic:signed-in"}

    def setUp(self):
        super().setUp()
        self.released = threading.Event()
        self.addCleanup(self.released.set)

    def hang(self, *_, **__):
        self.released.wait(60)
        raise base.SwarmError("interrupted", "nobody waits for this any more")

    def look(self, live=True, **said):
        """What the doctor finds when the backends act like this: claude, quota, codex and server are called instead of them."""
        claude, codex = type(backends.get("claude")), type(backends.get("codex"))
        facts = {"logged_in": True, "read_boundary": "machine"}
        with mock.patch.object(claude, "probe", said.get("claude", lambda *_: backends.Probe("2.1.0"))), \
                mock.patch.object(claude, "usage", said.get("quota", lambda *_: {"five_hour": 12})), \
                mock.patch.object(codex, "probe", said.get("codex", lambda *_, **__: backends.Probe("0.1.0", facts))), \
                mock.patch.object(codex, "live_probe", said.get("server", lambda *_: {"models": []})):
            return doctor.examine(self.repo, live)

    def names(self, report):
        return [name for name in report.facts if name in (*self.ORDER, "quota_error")]

    def test_both_at_once_and_always_in_the_same_order(self):
        asked = threading.Event()

        def after_codex(*_):
            """Claude Code is asked first. It answers only when the server of Codex has been asked too."""
            if not asked.wait(30):
                raise AssertionError("one after the other")
            return backends.Probe("2.1.0")

        report = self.look(claude=after_codex, server=lambda *_: asked.set() or {"models": []})
        self.assertIsNone(report.problem)
        self.assertEqual(self.names(report), self.ORDER)
        self.assertEqual((report.facts["claude"], report.facts["quota"], report.facts["codex"]["available"]), (self.SEEN, {"five_hour": 12}, True))
        self.assertEqual(self.names(self.look(live=False)), [name for name in self.ORDER if name != "quota"])

    def test_one_that_does_not_answer_in_time(self):
        for limit, live in (("LIMIT", False), ("LIVE_LIMIT", True)):
            with mock.patch.object(doctor, limit, 2.0):
                report = self.look(live=live, claude=self.hang)
                self.assertEqual((report.facts["claude"], report.problem.code), ("timeout: probe timed out", "timeout"))
                self.assertEqual(self.names(report), ["claude", "codex"])
                self.assertTrue(report.facts["codex"]["available"], "the other one has nothing to do with it")

                report = self.look(live=live, codex=self.hang)
                self.assertEqual(report.facts["codex"], {
                    "available": False, "reason_code": "timeout", "status": "timeout: codex probe timed out", "read_boundary": "machine"})
                self.assertEqual((report.facts["claude"], report.problem), (self.SEEN, None), "nobody needs codex")

    def test_a_quota_that_does_not_come_in_time_says_nothing_against_claude(self):
        with mock.patch.object(doctor, "LIVE_LIMIT", 2.0):
            report = self.look(quota=self.hang)
        self.assertEqual((report.facts["claude"], report.facts["quota"], report.facts["quota_error"]), (self.SEEN, "unavailable", "timeout"))
        self.assertIsNone(report.problem)

    def test_the_limits_are_longer_than_all_that_a_backend_can_take(self):
        """Whoever hangs is stopped by its own limit, also when it obeys only the last signal, and so before the doctor goes on without it."""
        stopping = sum(seconds for _, seconds in proc.GRACE)
        claude, codex = 2 * claude_code.PROBE_SECONDS, 2 * codex_app_server.PROBE_SECONDS
        self.assertGreater(doctor.LIMIT, max(claude, codex))
        self.assertGreater(doctor.LIVE_LIMIT, claude + claude_code.USAGE_SECONDS + proc.SETTLE + stopping)
        self.assertGreater(doctor.LIVE_LIMIT, codex + codex_app_server.LIVE_SECONDS + codex_app_server.EOF_SETTLE + stopping + proc.DRAIN)

    def test_children_that_hang_leave_nothing_behind(self):
        for name in ("claude", "codex"):
            self.put("hung/" + name, "#!/bin/sh\nexec sleep 60\n", 0o755)
        os.environ["PATH"] = os.path.join(self.tmp, "hung") + os.pathsep + os.environ["PATH"]
        before = set(threading.enumerate())
        with mock.patch.object(claude_code, "PROBE_SECONDS", 1.0), mock.patch.object(codex_app_server, "PROBE_SECONDS", 1.0):
            report = doctor.examine(self.repo, True)
        self.assertEqual((report.problem.code, report.facts["codex"]["available"]), ("backend_missing", False))
        self.assertEqual(set(threading.enumerate()) - before, set(), "no thread outlives it")
        self.assertEqual([name for name in os.listdir(os.environ["TMPDIR"]) if name.startswith("cofleet-doctor-")], [])

    def test_what_is_told_of_one_that_still_writes_no_longer_changes(self):
        begun = threading.Event()

        def find(report):
            report.note(claude="a")
            begun.set()
            self.released.wait(60)

        one = doctor._Asked(find)
        self.assertTrue(begun.wait(30))
        found, late = one.told()
        one.report.note(base.SwarmError("timeout", "later"), claude="b", codex="c")
        self.assertEqual((found.facts, found.problem, late), ({"claude": "a"}, None, True))
        with one.report.lock:
            reader = threading.Thread(target=one.told, daemon=True)
            reader.start()
            reader.join(0.2)
            self.assertTrue(reader.is_alive(), "it waits for who is writing")
        reader.join(30)
        self.assertFalse(reader.is_alive())

    def test_a_mistake_of_our_own_is_not_passed_over(self):
        def broken(*_, **__):
            raise ValueError("a mistake")

        for name in ("claude", "codex"):
            self.assertRaises(ValueError, self.look, **{name: broken})

    def test_a_no_from_before_is_said_beside_what_it_is_about(self):
        for name, other in (("claude", "codex"), ("codex", "claude")):
            self.past_consent("granted", other)
            self.past_consent("revoked", name)
            report = self.look()
            self.assertIs(report.facts[name]["revoked"], True)
            self.assertNotIn("revoked", report.facts[other])
            self.assertIsNone(report.problem, "it is what the user wants")


class Itself(RepoCase):
    def test_it_starts_in_both_ways_from_everywhere(self):
        for python in (("python3", "-B"), ("python3", "-B", "-I")):
            for cwd in (self.repo, os.path.join(self.repo, "docs")):
                self.assertEqual(self.ok("verify", python=python, cwd=cwd, code=20).error, "review_missing")
        # A module of the repository is never taken for one of ours.
        self.put(os.path.join(self.repo, "json.py"), "raise SystemExit(99)\n")
        self.put(os.path.join(self.repo, "cofleet.py"), "raise SystemExit(99)\n")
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
        for args in (("doctor", "--live"), REVIEW, ("gate",), ("gate", "--id", "unit"), ("gate", "--id", "unit", "--merged"), ("verify",),
                     ("review", "--author", "human", "--export-view", os.path.join(self.tmp, "view"))):
            self.ok(*args, python=python)
        self.commit("more", {"b.txt": "b\n"})
        words = ("waive", "--hold", "review_missing", "--reason", REASON)
        self.hook("%s %s %s" % (" ".join(python), CLI, shlex.join(words)))
        self.ok(*words, python=python, **CONVERSATION)

    def test_a_relative_path_to_it(self):
        relative = os.path.relpath(CLI, self.repo)
        done = subprocess.run(["python3", "-B", relative, "main-broken", "status"], cwd=self.repo, stdout=subprocess.PIPE,
                              env=clean_env(COFLEET_STATE_DIR=self.state, COFLEET_CONFIG_DIR=self.config))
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
        self.commit("name", {"a\x1b[2J\nCOFLEET_DONE {}.md": "x\n"})
        self.fake_claude(verdict="changes_requested", summary="s\nCOFLEET_DONE {}\x1b[2J", findings=[finding(file="src/app.py")])
        self.trust()
        ran = self.ok(*REVIEW, code=10)
        self.assertNotIn("\x1b", ran.out + ran.err)
        self.assertIn("\n  COFLEET_DONE {}", ran.out)


if __name__ == "__main__":
    unittest.main()
