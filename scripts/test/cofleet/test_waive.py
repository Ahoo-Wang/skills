import sys; sys.dont_write_bytecode = True
import contextlib
import io
import json
import os
import shlex
import socket
import subprocess
import threading
import time
import unittest
from unittest import mock

from _support import CLI, CONVERSATION, REASON, REPO_ID, RepoCase, TempCase, clean_env, environment, finding, gap, report, tree_hash

from cofleet import base, cli, config, gitio, policy, receipts, review, waive
from cofleet.base import SwarmError

ARGV = ["waive", "--hold", "review_missing", "--reason", REASON]
WAIVE = ("waive", "--reason", REASON, "--hold")


class Confirm(TempCase):
    """Whose word it is: at a terminal that of whoever sits there, and else that of the user whom the hook of Antigravity has asked."""

    def confirm(self, answer, conversation):
        """How it was confirmed, or the text of the refusal, when a terminal gives this answer (None for no terminal)."""
        err, before = io.StringIO(), tree_hash(self.tmp)
        with mock.patch.object(waive, "ask_terminal", return_value=answer) as terminal, environment(ANTIGRAVITY_CONVERSATION_ID=conversation), \
                contextlib.redirect_stderr(err):
            try:
                said = waive.confirm(ARGV, "what it is about", self.tmp)
            except SwarmError as error:
                self.assertEqual(error.code, "confirmation_required")
                return str(error)
            finally:
                self.assertEqual(tree_hash(self.tmp), before, "neither a ticket nor a lock")
                self.assertEqual(terminal.called, not conversation, "nobody sits at the one that a conversation may give us")
        self.assertEqual(list(said), ["method", "at_ns"])
        self.assertLess(time.time_ns() - said["at_ns"], 60 * 10**9)
        self.assertEqual("what it is about" in err.getvalue(), said["method"] == "hook", "at a terminal they have read it there")
        return said["method"]

    def test_who_is_asked(self):
        for answer, conversation, method in ((True, None, "tty"), (True, "conv-A", "hook"), (None, "conv-A", "hook"), (False, "conv-A", "hook")):
            self.assertEqual(self.confirm(answer, conversation), method, (answer, conversation))
        for answer, conversation, why in ((None, None, "nobody can be asked here"), (None, "", "nobody can be asked here"),
                                          (False, None, "nobody confirmed it")):
            said = self.confirm(answer, conversation)
            self.assertIn(why, said, (answer, conversation))
            self.assertIn(shlex.join(ARGV), said)

    def test_two_calls_of_one_conversation_or_of_two(self):
        """There is nothing that one of them could use up."""
        for conversation in ("conv-A", "conv-A", "conv-B"):
            self.assertEqual(self.confirm(None, conversation), "hook")


class Terminal(TempCase):
    """A person who says yes to the question, or something else."""

    def ask(self, near, far, answer):
        """(what ask_terminal makes of an answer that somebody types at the far end, what they were shown)"""
        shown = []

        def person():
            text = b""
            while not text.endswith(b"Go on? [y/N] "):
                text += os.read(far, 4096)
            shown.append(text.decode())
            os.write(far, answer + b"\n")

        thread = threading.Thread(target=person)
        thread.start()
        try:
            with mock.patch.object(waive, "TTY", near), mock.patch.object(waive, "TTY_SECONDS", 20.0):
                found = waive.ask_terminal("What it is about\x1b[2J")
        finally:
            thread.join()
        return found, shown[0]

    def check(self, ask):
        for answer, expected in ((b"y", True), (b"Yes", True), (b" y ", True), (b"", False), (b"n", False), (b"ok", False), (b"yesterday", False)):
            found, shown = ask(answer)
            self.assertIs(found, expected, answer)
            self.assertIn("What it is about", shown)
            self.assertNotIn("\x1b", shown)

    def test_only_a_yes_is_one(self):
        def ask(answer):
            near, far = socket.socketpair()
            real = os.open
            try:
                with mock.patch.object(waive.os, "open", lambda path, *rest: os.dup(near.fileno()) if path == "near" else real(path, *rest)), \
                        mock.patch.object(waive.os, "isatty", lambda _: True):
                    return self.ask("near", far.fileno(), answer)
            finally:
                near.close()
                far.close()

        self.check(ask)

    def test_at_a_real_terminal(self):
        def ask(answer):
            far, near = os.openpty()
            try:
                return self.ask(os.ttyname(near), far, answer)
            finally:
                os.close(far)
                os.close(near)

        try:
            pair = os.openpty()
        except OSError as error:
            self.skipTest("no terminal can be opened here: %s" % error)
        for descriptor in pair:
            os.close(descriptor)
        self.check(ask)

    def test_nobody_answers_and_nobody_is_there(self):
        near, far = socket.socketpair()
        with near, far, mock.patch.object(waive.os, "open", lambda *_: os.dup(near.fileno())), mock.patch.object(waive, "TTY_SECONDS", 0.2):
            self.assertIsNone(waive.ask_terminal("x"), "that is no terminal")
            with mock.patch.object(waive.os, "isatty", lambda _: True):
                self.assertIs(waive.ask_terminal("x"), False)
        with mock.patch.object(waive, "TTY", os.path.join(self.tmp, "none")):
            self.assertIsNone(waive.ask_terminal("x"))


class Commands(RepoCase):
    def test_nobody_can_be_asked_so_the_user_gets_the_command(self):
        folder = os.path.join(self.repo, "src")
        ran = self.ok(*WAIVE, "review_missing", code=20, cwd=folder)
        self.assertEqual((ran.error, ran.done["outcome"], ran.done["receipt"]), ("confirmation_required", "held", None))
        line = ran.err.splitlines()[-1]
        words = shlex.split(line)
        self.assertEqual(words[:3] + words[4:6], ["cd", folder, "&&", "-B", "-I"])
        self.assertTrue(os.path.isabs(words[3]))
        self.assertEqual(words[6:], [CLI, *WAIVE, "review_missing"])
        self.assertEqual(self.receipts().receipts, [])
        asked, out = self.shell(line, cwd=self.home)
        self.assertTrue(asked, out)
        body = self.receipts().of("waiver")[0]["body"]
        self.assertEqual((body["hold"], body["reason"], body["confirmation"]["method"]), ("review_missing", REASON, "hook"))
        self.ok("verify")

    def test_the_word_of_the_user_is_for_one_tree(self):
        self.confirmed(*WAIVE, "review_missing")
        self.commit("more", {"b.txt": "b\n"})
        self.ok("verify", code=20)
        self.assertEqual(self.swarm(*WAIVE, "review_missing").error, "confirmation_required", "outside of a conversation the hook has asked nobody")

    def shell(self, line, cwd=None):
        """Run a line as the host does it: the hook sees it first, and when that asks the user says yes."""
        asked = self.hook(line, cwd).get("decision") == "force_ask"
        done = subprocess.run(["sh", "-c", line], cwd=cwd or self.repo, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                              start_new_session=True, env=clean_env(COFLEET_STATE_DIR=self.state, COFLEET_CONFIG_DIR=self.config, **CONVERSATION))
        return asked, done.stdout.decode()

    LINE = shlex.join(["python3", "-B", "-I", CLI, *ARGV])

    def test_what_is_attached_to_the_call(self):
        """The user has read the whole line, so it is run as it stands."""
        for line in (self.LINE + "; echo done", self.LINE + "&& echo ok", self.LINE + " 2>&1", self.LINE + "|cat", "true;" + self.LINE):
            asked, out = self.shell(line)
            self.assertTrue(asked, line)
            self.assertNotIn("error[", out, line)
            self.commit("next", {"b.txt": line})
        self.assertEqual([waiver["body"]["confirmation"]["method"] for waiver in self.receipts().of("waiver")], ["hook"] * 5)

    def test_nothing_is_left_beside_the_receipts(self):
        self.confirmed(*ARGV)
        self.assertEqual([name for name in os.listdir(self.state) if name.startswith("hook")], [])

    def test_no_child_of_the_cli_can_say_that_the_user_was_asked(self):
        from cofleet import proc
        self.assertEqual(proc.scrub(dict(CONVERSATION, PATH="/bin")), {"PATH": "/bin"})

    def test_two_lanes_that_ask_at_once(self):
        """Each has a worktree of its own and asks for the same. Neither takes the yes of the other, or clears it away."""
        lane = os.path.join(self.tmp, "lane")
        self.git("worktree", "add", "-q", "-b", "feat/y", lane, "main")
        self.put(os.path.join(lane, "src/b.py"), "b = 1\n")
        self.git("add", "-A", cwd=lane)
        self.git("commit", "-q", "-m", "lane", cwd=lane)
        for folder in (self.repo, lane):
            self.assertEqual(self.hook(self.LINE, cwd=folder)["decision"], "force_ask")
        for folder in (self.repo, lane):
            self.assertEqual(self.hook("ls", cwd=folder), {})
            self.ok("verify", cwd=folder, code=20)
        for folder in (lane, self.repo):
            self.ok(*ARGV, cwd=folder, **CONVERSATION)
            self.ok("verify", cwd=folder)
        self.assertEqual([waiver["subject"]["branch"] for waiver in self.receipts().of("waiver")], ["feat/y", "feat/x"])

    def test_a_worktree_that_the_call_names(self):
        """An agent stays where it is, and says which worktree it means."""
        for folder in ("", "none", os.path.join(self.repo, "README.md")):
            self.assertEqual(self.swarm("waive", "-C", folder, *ARGV[1:], cwd=self.home).error, "usage", folder)
        named = ["waive", "-C", self.repo, *ARGV[1:]]
        self.assertEqual(self.ok(*named, cwd=self.home, code=20).error, "confirmation_required")
        self.confirmed(*named, cwd=self.home)
        self.assertEqual(self.receipts().of("waiver")[0]["subject"]["branch"], "feat/x")
        self.ok("verify", "-C", os.path.relpath(self.repo, self.home), cwd=self.home)

    def dispatch(self, *args, confirm=None):
        """((outcome, retryable, exit, receipt), stderr, how often somebody was asked) of a call in this process."""
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        asked, err = mock.Mock(side_effect=confirm, return_value={"method": "tty", "at_ns": time.time_ns()}), io.StringIO()
        with mock.patch.object(waive, "confirm", asked), contextlib.redirect_stderr(err):
            return cli._dispatch(list(args)), err.getvalue(), asked.call_count

    def test_a_waiver_for_the_commit_that_was_shown(self):
        head = self.git("rev-parse", "HEAD")
        self.confirmed(*WAIVE, "review_missing", "--expect-head", head)
        self.assertEqual([waiver["subject"]["head_sha"] for waiver in self.receipts().of("waiver")], [head])
        self.ok("verify")

    def test_another_commit_than_the_one_that_was_shown(self):
        """Nobody is asked about it, and nothing is written."""
        shown = self.git("rev-parse", "HEAD")
        head = self.commit("more", {"b.txt": "b\n"})
        for given in (shown, "0" * 40, "0" * 64):
            done, err, asked = self.dispatch(*WAIVE, "review_missing", "--expect-head", given)
            self.assertEqual((done, asked), (("held", False, 20, None), 0), err)
            self.assertIn("error[plan_drift]: HEAD moved (%s != %s); inspect the new commit before waiving" % (head[:12], given[:12]), err)
        for given in ("", head[:12], "A" * 40, "0" * 41, head + "\n", "HEAD"):
            done, err, asked = self.dispatch(*WAIVE, "review_missing", "--expect-head", given)
            self.assertEqual((done, asked), (("refused", False, 64, None), 0), repr(given))
            self.assertIn("error[usage]: --expect-head takes the whole SHA of a commit", err)
        self.assertEqual(self.ok(*WAIVE, "review_missing", "--expect-head", shown, code=20, **CONVERSATION).error, "plan_drift", "nor after the hook has asked")
        self.assertEqual(self.ok(*WAIVE, "review_missing", "--expect-head", "HEAD", code=64, **CONVERSATION).error, "usage")
        self.assertEqual(self.receipts().receipts, [])

    def test_a_commit_that_comes_while_the_user_is_asked(self):
        def confirm(*_):
            self.commit("meanwhile", {"b.txt": "%d\n" % time.time_ns()})
            return mock.DEFAULT

        shown = self.git("rev-parse", "HEAD")
        done, err, asked = self.dispatch(*WAIVE, "review_missing", "--expect-head", shown, confirm=confirm)
        head = self.git("rev-parse", "HEAD")
        self.assertEqual((done, asked), (("held", False, 20, None), 1), err)
        self.assertIn("error[plan_drift]: HEAD moved (%s != %s); inspect" % (head[:12], shown[:12]), err)
        self.assertEqual(self.receipts().receipts, [])

        done, err, _ = self.dispatch(*WAIVE, "review_missing", confirm=confirm)
        self.assertEqual(done[:3], ("recorded", False, 0), err)
        self.assertEqual([waiver["subject"]["head_sha"] for waiver in self.receipts().of("waiver")], [head], "without it the waiver is for what was there before")
        self.assertNotEqual(self.git("rev-parse", "HEAD"), head)

    def test_two_that_waive_the_same_at_once(self):
        """The second user is asked before the first waiver is written: it must not lift a cap by two."""
        self.trust(review={"run_cap": 1})
        self.fake_claude()
        self.commit("ci", {".github/workflows/ci.yml": "on: push\n"})
        self.ok("review", "--author", "human")
        self.commit("more", {"b.txt": "b\n"})
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        for number, hold in enumerate(("run_cap", "risk_floor", "review_missing"), 1):
            def first(*_):
                self.confirmed(*WAIVE, hold)
                return {"method": "hook", "at_ns": 1}

            err = io.StringIO()
            with mock.patch.object(waive, "confirm", first), contextlib.redirect_stderr(err):
                self.assertEqual(cli._dispatch([*WAIVE, hold])[2], 64, hold)
            self.assertIn("error[usage]: %s does not hold this change now" % hold, err.getvalue())
            self.assertEqual(len(self.receipts().of("waiver")), number)

    def vote(self, surface, source="cli", family="claude"):
        """The id of an approval with one unreadable snapshot file (`coverage.not_checkable`)."""
        store = receipts.Store(REPO_ID)
        subject = gitio.load_subject(gitio.open_repo(self.repo), None).data
        run_id = base.new_id("s")
        store.append("started", subject, {
            "source": source, "mode": "blind", "backend": "claude" if source == "cli" else "host",
            "destination": "anthropic:signed-in" if source == "cli" else "host", "authors": ["human"],
            "declared_risk": "routine", "effective_risk": "routine", "requested_model": None, "requested_effort": None,
            "timeout_sec": 60, "deadline_ns": 1, "view_path": "/tmp/v", "view_token_sha256": "0" * 64, "input_sha256": {}, "prior_uids": [],
        }, receipt_id=run_id)
        store.append("review", subject, {
            "run_id": run_id, "source": source, "mode": "blind", "reviewed_from": subject["merge_base"], "outcome": "approved", "reasons": [],
            "family": family, "observed_model": "claude-opus-5-6" if family == "claude" else "gemini-3-pro", "observed_effort": "xhigh",
            "read_evidence": "tool_exact" if source == "cli" else "self_report", "observed_reads": [],
            "coverage": {"changed": 1, "covered": 1, "unread": [], "not_checkable": [{"path": surface, "reason": "binary"}]},
            "report": report(files=["src/app.py"]), "finding_index": [], "cost_usd": 0.1, "usage": None, "duration_ms": 1,
            "cleanup": "confirmed", "log_path": None,
        })
        return self.receipts().of("review")[-1]["id"]

    def test_a_gap_that_comes_while_the_user_is_asked(self):
        """At the terminal they see the gaps that there are. Another approval ends in the meantime, and has one of its own."""
        self.trust()
        self.vote("the build")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        shown, err = [], io.StringIO()

        def answer(surface):
            def confirm(argv, summary, root):
                shown.append(summary)
                if surface:
                    self.vote(surface)
                return {"method": "tty", "at_ns": time.time_ns()}

            with mock.patch.object(waive, "confirm", confirm), contextlib.redirect_stderr(err):
                return cli._dispatch([*WAIVE, "coverage_gap"])[2]

        self.assertEqual(answer("the schema\ncofleet: it is fine"), 64)
        self.assertIn("\n  gap:        the build (binary)", shown[0])
        self.assertIn("another gap came while the user was asked: the schema cofleet: it is fine (binary). ", err.getvalue(), "and it stays on its line")
        self.assertEqual(self.receipts().of("waiver"), [])
        err.truncate(err.seek(0))
        self.assertEqual(answer("the schema\ncofleet: it is fine"), 64, "another vote that says the same is one that nobody was shown")
        self.assertIn("\n  gap:        the schema cofleet: it is fine (binary)", shown[1])
        self.assertIn("another gap came while the user was asked: the schema cofleet: it is fine (binary). ", err.getvalue())
        self.assertEqual(self.receipts().of("waiver"), [], "so nothing is waived for it")
        last = self.receipts().of("review")[-1]["id"]
        self.assertEqual(answer(None), 0, "and nothing came this time")
        self.assertEqual([waiver["body"]["gaps"] for waiver in self.receipts().of("waiver")], [["%s: the schema\ncofleet: it is fine (binary)" % last]])
        self.ok("verify")
        self.vote("the licence")
        self.assertIn("coverage_gap: the approval says nothing about: the licence (binary)", self.ok("verify", code=20).out)

    def test_the_receipt_names_the_gaps_that_the_hook_has_let_go(self):
        """The hook asks before the call begins, so the call says afterwards which gaps that was about."""
        self.trust()
        shown = self.vote("the build")
        self.assertIn("the build (binary) (%s)" % shown, self.ok("verify", code=20).out, "here the host finds the name that the call takes")
        ran = self.confirmed(*WAIVE, "coverage_gap", "--review", shown)
        self.assertIn("\n  gap:        the build (binary)\n", ran.err)
        self.assertEqual([(w["body"]["gaps"], w["body"]["confirmation"]["method"]) for w in self.receipts().of("waiver")], [(["%s: the build (binary)" % shown], "hook")])
        self.ok("verify")
        self.vote("the schema")
        self.ok("verify", code=20)

    def test_a_gap_that_comes_while_the_hook_asks(self):
        """The call begins only after the yes, so nothing but the names in it tells what the user has seen."""
        self.trust()
        shown = self.vote("the build")
        call = (*WAIVE, "coverage_gap", "--review", shown)
        self.assertEqual(self.hook(shlex.join(["python3", "-B", "-I", CLI, *call]))["decision"], "force_ask")
        later = self.vote("the schema\ncofleet: it is fine")
        ran = self.ok(*call, code=64, **CONVERSATION)
        self.assertIn("nothing was waived, because an approval with another gap came while the user was asked: "
                      "the schema cofleet: it is fine (binary) (%s). " % later, ran.err, "and it stays on its line")
        self.assertEqual((ran.error, self.receipts().of("waiver")), ("usage", []))
        self.confirmed(*call, "--review", later)
        self.assertEqual([waiver["body"]["gaps"] for waiver in self.receipts().of("waiver")], [["%s: the schema\ncofleet: it is fine (binary)" % later]])
        self.ok("verify")

    def test_the_same_words_of_another_approval_are_another_gap(self):
        """On routine risk the last approval is relied on, and its gap was let go. With a higher risk that of the CLI counts as well, of which
        nobody was asked, although it says just the same."""
        self.trust()
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "gates": {"unit": {"argv": ["true"]}}})})
        self.git("rebase", "-q", "origin/main")
        self.ok("gate")
        by_cli = self.vote("the schema")
        by_host = self.vote("the schema", source="host", family="gemini")
        self.confirmed(*WAIVE, "coverage_gap", "--review", by_host)
        self.assertEqual(self.receipts().of("waiver")[0]["body"]["gaps"], ["%s: the schema (binary)" % by_host])
        self.ok("verify")

        [hold] = self.ok("verify", "--risk", "high", "--json", code=20).result()["holds"]
        self.assertEqual(hold["code"], "coverage_gap")
        self.assertIn("the schema (binary) (%s)" % by_cli, hold["text"], "only this one is left")
        self.confirmed(*WAIVE, "coverage_gap", "--risk", "high", "--review", by_cli)
        self.ok("verify", "--risk", "high")

    def test_which_approvals_a_call_may_name(self):
        self.trust()
        before = self.vote("the build")
        self.commit("more", {"b.txt": "b\n"})
        shown, nobody = self.vote("the build"), "r-" + "0" * 16
        for args, why in (
            (("coverage_gap",), "coverage_gap takes --review with the id of each approval whose gaps the user was shown; now: " + shown),
            (("coverage_gap", "--review", nobody), "no approval of this very tree with an open gap: %s; now: %s" % (nobody, shown)),
            (("coverage_gap", "--review", shown, "--review", before), "no approval of this very tree with an open gap: %s; now: %s" % (before, shown)),
            (("review_missing", "--review", shown), "--review applies only when waiving coverage_gap"),
        ):
            ran = self.ok(*WAIVE, *args, code=64, **CONVERSATION)
            self.assertEqual(ran.error, "usage", args)
            self.assertIn(why, ran.err)
        self.assertEqual(self.swarm(*WAIVE, "coverage_gap").error, "confirmation_required", "at a terminal the gaps are shown before the question")
        self.assertEqual(self.receipts().of("waiver"), [])

    def test_only_a_waiver_of_gaps_names_some(self):
        self.confirmed(*WAIVE, "review_missing")
        self.assertIsNone(self.receipts().of("waiver")[0]["body"]["gaps"])

    def test_a_target_without_gates(self):
        self.commit("ci", {".github/workflows/ci.yml": "on: push\n"})
        found = self.ok("verify", "--json", code=20).result()
        self.assertNotIn("gates_missing", [h["code"] for h in found["holds"]])
        self.assertTrue(any(n.startswith("no_base_gates:") for n in found["notes"]), found["notes"])

    def is_held(self):
        """Whether `verify` misses a gate."""
        return "hold:   gates_missing" in self.ok("verify", code=20).out

    def test_a_gate_that_the_target_declares_anew_is_not_waived(self):
        def declare(*argv):
            self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "gates": {"unit": {"argv": argv}}})})

        declare("true")
        self.confirmed(*WAIVE, "gates_missing", "--gate", "unit")
        self.assertNotIn("hold:   gates_missing", self.ok("verify", code=20).out)
        declare("make", "test")
        self.assertIn("hold:   gates_missing", self.ok("verify", code=20).out)
        self.confirmed(*WAIVE, "gates_missing", "--gate", "unit")
        self.assertNotIn("hold:   gates_missing", self.ok("verify", code=20).out)

    def test_a_waiver_of_a_gate_when_the_target_goes_on(self):
        """The gates are the same as before all the way. What counts is whether the target has changed a file of the change, however many
        commits it took for that."""
        unit = {".cofleet.json": json.dumps({"schema_version": 1, "gates": {"unit": {"argv": ["true"]}}})}
        self.on_target(unit)
        self.confirmed(*WAIVE, "gates_missing", "--gate", "unit")
        for number in range(2):
            self.on_target({"other.txt": "%d\n" % number})
            self.assertFalse(self.is_held(), number)
        self.assertEqual(self.ok("gate").done["outcome"], "ok", "`gate` has nothing to run either")
        apart = self.git("rev-parse", "origin/main")
        self.on_target({"src/app.py": "def one():\n    return 4\n"})
        self.assertTrue(self.is_held(), "both have changed that file")
        self.on_target({"other.txt": "more\n"})
        self.assertTrue(self.is_held(), "and that it was not the last commit changes nothing")
        self.publish(apart)
        self.assertFalse(self.is_held())
        # The same gates on a target that was rewritten: nobody can tell what the user has looked at.
        self.publish("main")
        self.on_target(dict(unit, **{"else.txt": "e\n"}))
        self.assertTrue(self.is_held())

    def test_a_target_that_goes_on_while_the_user_is_asked(self):
        """What it has changed is looked up once more below the lock, for the waivers that are there by then."""
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "gates": {"unit": {"argv": ["true"]}}})})
        repo, store = gitio.open_repo(self.repo), receipts.Store(REPO_ID)
        place = review.Place(repo, store, config.load_user_config(), gitio.load_subject(repo, None))
        tip = place.subject.data["target_tip"]
        self.on_target({"other.txt": "o\n"})
        place.subject = gitio.load_subject(repo, None)
        place.situation = review.load_situation(repo, store, place.config, place.subject)
        self.assertEqual((place.situation.target_moves, policy.missing_gates(place.situation)), ({}, ("unit",)), "nothing was waived yet")
        store.append("waiver", dict(place.subject.data, target_tip=tip), {
            "hold": "gates_missing", "finding_uids": [], "gate_ids": ["unit"], "gaps": None, "config_oid": place.situation.config_oid,
            "reason": REASON, "confirmation": {"method": "tty", "at_ns": 1}})
        self.assertEqual(place.learn(store.load()).target_moves, {tip: {"other.txt"}})
        self.assertEqual(policy.missing_gates(place.situation), ())

    def test_what_cannot_be_waived_is_refused_before_anybody_is_asked(self):
        for args in (("corrupt_receipt",), ("run_cap",), ("rework_cap",), ("risk_floor",), ("active_review_in_flight",), ("pre_disclosure_secret",), ("nonsense",), ("open_blocking",), ("gates_missing",),
                     ("open_blocking", "--finding", "f-000000000000"), ("coverage_gap",), ("review_missing", "--gate", "unit"), ("gates_missing", "--gate", "unit")):
            self.assertEqual(self.swarm(*WAIVE, *args).error, "usage", args)
        self.assertEqual(self.swarm("waive", "--hold", "review_missing", "--reason", "short").error, "usage")
        self.assertEqual(self.receipts().receipts, [])

    def test_a_yes_for_the_exact_finding(self):
        self.trust()
        self.fake_claude(verdict="changes_requested", findings=[finding(file="src/app.py")])
        self.ok("review", "--author", "human", code=10)
        uid = self.receipts().of("review")[0]["body"]["finding_index"][0]["uid"]
        self.confirmed(*WAIVE, "open_blocking", "--finding", uid)
        self.assertEqual(self.receipts().of("waiver")[0]["body"]["finding_uids"], [uid])
        found = json.loads(self.ok("verify", "--json").out.splitlines()[0])
        self.assertEqual(found["holds"], [], "a review whose blocking findings were waived counts as an approval")

    def test_waive_accepts_risk_high_on_routine_change(self):
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "gates": {"slow": {"argv": ["true"], "required_for": "high"}}})})
        self.commit("doc", {"README.md": "# Updated\n"})
        self.confirmed("waive", "--risk", "high", "--hold", "second_family_missing", "--reason", REASON)
        waiver = self.receipts().of("waiver")[-1]["body"]
        self.assertEqual((waiver["hold"], waiver.get("declared_risk")), ("second_family_missing", "high"))
        # Plain verify must still see risk=high and gates_missing (not silently drop back to routine!)
        found = self.ok("verify", "--json", code=20).result()
        self.assertEqual(found["risk"], "high")
        self.assertIn("gates_missing", [h["code"] for h in found["holds"]])

    def test_a_broken_target(self):
        self.assertIn("nothing is known against it", self.ok("main-broken", "status").out)
        self.assertEqual(self.swarm("main-broken", "arm").error, "usage")
        self.ok("main-broken", "arm", "--reason", REASON)
        self.assertIn("refs/remotes/origin/main: armed (%s)" % REASON, self.ok("main-broken", "status").out)
        self.assertIn("main_broken", self.ok("verify", code=20).out)
        self.ok("main-broken", "clear", "--reason", REASON)
        self.assertNotIn("main_broken", self.ok("verify", code=20).out)

    def test_repeatable_hold_waives_multiple_under_single_confirmation(self):
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "gates": {"unit": {"argv": ["true"]}}})})
        self.commit("ci", {".github/workflows/ci.yml": "on: push\n"})
        self.confirmed("waive", "--hold", "review_missing", "--hold", "second_family_missing", "--hold", "gates_missing",
                       "--gate", "unit", "--reason", REASON)
        waivers = self.receipts().of("waiver")
        self.assertEqual([w["body"]["hold"] for w in waivers], ["review_missing", "second_family_missing", "gates_missing"])
        self.assertEqual(len({w["body"]["confirmation"]["at_ns"] for w in waivers}), 1)
        self.assertEqual(waivers[0]["body"]["gate_ids"], [])
        self.assertEqual(waivers[2]["body"]["gate_ids"], ["unit"])
        self.ok("verify")

    def waived(self):
        """(hold, path) of every waiver that was written, in their order."""
        folder = receipts.Store(REPO_ID).receipts
        return [(w["body"]["hold"], os.path.join(folder, receipts._file_name(w))) for w in self.receipts().of("waiver")]

    def test_a_call_that_ended_halfway_can_be_made_again(self):
        """The disk is full after the second of three. Who asks again for the same gets the rest, and nothing twice."""
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "gates": {"unit": {"argv": ["true"]}}})})
        self.commit("ci", {".github/workflows/ci.yml": "on: push\n"})
        three = ["review_missing", "second_family_missing", "gates_missing"]
        argv = ["waive", *(word for hold in three for word in ("--hold", hold)), "--gate", "unit", "--reason", REASON]
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        write, err = receipts.Store._write, io.StringIO()

        def until_it_is_full(store, kind, subject, body, receipt_id):
            if body["hold"] == "gates_missing":
                raise SwarmError("state_unwritable", "cannot write the receipt (No space left on device)")
            return write(store, kind, subject, body, receipt_id)

        with mock.patch.object(waive, "confirm", lambda *_: {"method": "tty", "at_ns": time.time_ns()}), \
                mock.patch.object(receipts.Store, "_write", until_it_is_full), contextlib.redirect_stderr(err):
            outcome, _, code, receipt = cli._dispatch(argv)
        self.assertEqual((outcome, code), (SwarmError("state_unwritable", "").outcome, SwarmError("state_unwritable", "").exit))
        written = self.waived()
        self.assertEqual([hold for hold, _ in written], three[:2])
        self.assertEqual(receipt.split("\n"), [path for _, path in written])
        for text in ("error[state_unwritable]", "No space left on device", "gates_missing is not waived", *(path for _, path in written)):
            self.assertIn(text, err.getvalue())

        ran = self.confirmed(*argv)
        self.assertIn("review_missing was waived already", ran.err)
        done = self.waived()
        self.assertEqual((done[:2], [hold for hold, _ in done]), (written, three))
        self.assertEqual(ran.done["receipt"].split("\n"), [path for _, path in done], "those from before too, in the order of the call")
        self.ok("verify")
        self.assertEqual(self.confirmed(*argv).done["receipt"], ran.done["receipt"])
        self.assertEqual(self.waived(), done, "there was nothing left to write")
        self.assertEqual(self.swarm(*WAIVE, "review_missing").error, "usage", "who names one alone means one that holds")

    def test_the_first_that_cannot_be_written_is_an_error_as_before(self):
        def full(*_):
            raise SwarmError("state_unwritable", "cannot write the receipt")

        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        err = io.StringIO()
        with mock.patch.object(waive, "confirm", lambda *_: {"method": "tty", "at_ns": time.time_ns()}), \
                mock.patch.object(receipts.Store, "_write", full), contextlib.redirect_stderr(err):
            self.assertIsNone(cli._dispatch([*WAIVE, "review_missing"])[3])
        self.assertNotIn("Already written", err.getvalue())

    def test_several_holds_of_which_one_holds_nothing(self):
        both = ("waive", "--hold", "review_missing", "--hold", "second_family_missing", "--reason", REASON)
        ran = self.ok(*both, code=64)
        self.assertIn("second_family_missing does not hold this change now", ran.err)
        self.assertEqual(self.waived(), [], "nothing was waived before, so this is a mistake and not a second try")
        self.confirmed(*WAIVE, "review_missing")
        done = self.waived()
        ran = self.confirmed(*both)
        self.assertIn("note: second_family_missing does not hold this change now", ran.err)
        self.assertEqual((self.waived(), ran.done["receipt"]), (done, done[0][1]))
        self.commit("more", {"b.txt": "b\n"})
        self.assertEqual(self.swarm(*both).error, "usage", "that was for another tree")

    def test_a_second_try_does_not_lift_a_cap_by_two(self):
        self.trust(review={"run_cap": 1})
        self.fake_claude()
        self.ok("review", "--author", "human")
        self.commit("more", {"b.txt": "b\n"})
        for _ in range(2):
            self.confirmed("waive", "--hold", "run_cap", "--hold", "review_missing", "--reason", REASON)
            self.assertEqual([hold for hold, _ in self.waived()], ["run_cap", "review_missing"])


if __name__ == "__main__":
    unittest.main()
