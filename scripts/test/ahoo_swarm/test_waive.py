import sys; sys.dont_write_bytecode = True
import contextlib
import hashlib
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

from _support import CLI, REASON, REPO_ID, RepoCase, TempCase, clean_env, finding, gap

from ahoo_swarm import cli, config, gitio, policy, receipts, review, waive
from ahoo_swarm.base import SwarmError

ARGV = ["waive", "--hold", "review_missing", "--reason", REASON]
WAIVE = ("waive", "--reason", REASON, "--hold")


class Tickets(TempCase):
    """What the hook leaves for the CLI when it has asked. What it makes of a command is in test_hook.py."""

    OTHER = ["waive", "--hold", "run_cap", "--reason", REASON]

    def setUp(self):
        super().setUp()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp)
        self.number = 0

    def ticket(self, argv=ARGV, cwd=None, age=0, mode=0o600, text=None, conv=None):
        self.number += 1
        call = "\0".join((os.path.realpath(cwd or self.tmp), *argv))
        tag = hashlib.sha256(conv.encode()).hexdigest()[:12] if conv else "none"
        name = "%s-%s-%016x.json" % (hashlib.sha256(call.encode()).hexdigest(), tag, self.number)
        text = json.dumps({"schema_version": 1, "created_ns": time.time_ns() - age * 10**9}) if text is None else text
        return self.put(os.path.join(self.state, "hook-asks", name), text, mode)

    def left(self):
        return sorted(os.path.join(self.state, "hook-asks", name) for name in os.listdir(os.path.join(self.state, "hook-asks")))

    def test_it_is_good_for_one_call(self):
        self.assertFalse(waive.use_ticket(ARGV))
        self.ticket()
        self.assertFalse(waive.use_ticket(ARGV + ["--gate", "unit"]))
        self.assertFalse(waive.use_ticket(self.OTHER))
        self.assertTrue(waive.use_ticket(ARGV))
        self.assertFalse(waive.use_ticket(ARGV))
        self.assertEqual(self.left(), [])

    def test_only_one_of_two_gets_it(self):
        look = waive._asked_at

        def somebody_is_faster(path):
            asked = look(path)
            os.unlink(path)
            return asked

        self.ticket()
        with mock.patch.object(waive, "_asked_at", somebody_is_faster):
            self.assertFalse(waive.use_ticket(ARGV))

    def test_how_old_it_may_be(self):
        for age in (0, 55, 61, 599, 3590):
            self.ticket(age=age)
            self.assertTrue(waive.use_ticket(ARGV), age)
            self.assertFalse(waive.use_ticket(ARGV), "it is good for one call, however long it would have lasted")
            self.assertEqual(self.left(), [], age)
        for age in (3605, 2 * 3600, -60):
            self.ticket(age=age)
            self.assertFalse(waive.use_ticket(ARGV), age)
            self.assertEqual(self.left(), [], "what is of no use any more is gone")

    def test_those_for_the_same_call_go_with_it_and_all_others_stay(self):
        """Another conversation is about to use them. Only what is too old for anybody is cleared away."""
        for age in (1, 20, 40):
            self.ticket(age=age)
        self.ticket(self.OTHER, age=4000)
        others = sorted([self.ticket(self.OTHER, age=30), self.ticket(cwd=self.home)])
        self.assertTrue(waive.use_ticket(ARGV))
        self.assertEqual(self.left(), others)
        self.assertFalse(waive.use_ticket(ARGV))
        self.assertTrue(waive.use_ticket(self.OTHER))
        os.chdir(self.home)
        self.assertTrue(waive.use_ticket(ARGV))

    def test_the_time_is_that_of_the_earliest_question(self):
        """A later concurrent prompt for the same command must not widen the coverage_gap window of an earlier approval."""
        t1 = self.ticket(age=500)
        with open(t1, encoding="utf-8") as handle:
            earliest = json.load(handle)["created_ns"]
        for age in (100, 0):
            self.ticket(age=age)
        self.assertEqual(waive.use_ticket(ARGV), earliest)
        self.assertEqual(self.left(), [])

    def test_concurrent_consumers_on_same_digest_cannot_split_batch(self):
        import threading
        t1 = self.ticket(age=500)
        with open(t1, encoding="utf-8") as handle:
            earliest = json.load(handle)["created_ns"]
        self.ticket(age=0)
        barrier, got = threading.Barrier(2), []

        def run():
            barrier.wait()
            got.append(waive.use_ticket(ARGV))

        threads = [threading.Thread(target=run) for _ in range(2)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(sorted(got), [0, earliest])
        self.assertEqual(self.left(), [])

    def test_cross_conversation_ticket_cannot_be_claimed_even_with_same_argv(self):
        from _support import environment
        self.ticket(conv="conv-A")
        with environment(ANTIGRAVITY_CONVERSATION_ID="conv-B"):
            self.assertEqual(waive.use_ticket(ARGV), 0)
        self.assertEqual(waive.use_ticket(ARGV), 0)
        with environment(ANTIGRAVITY_CONVERSATION_ID="conv-A"):
            self.assertGreater(waive.use_ticket(ARGV), 0)
            self.assertEqual(waive.use_ticket(ARGV), 0)

    def test_a_directory_by_another_name(self):
        here, link = os.path.join(self.tmp, "here"), os.path.join(self.tmp, "link")
        os.mkdir(here)
        os.symlink(here, link)
        self.ticket(cwd=link)
        self.assertFalse(waive.use_ticket(ARGV))
        os.chdir(link)
        self.assertTrue(waive.use_ticket(ARGV))

    def test_one_that_is_not_from_the_hook(self):
        self.ticket(mode=0o644)
        self.assertFalse(waive.use_ticket(ARGV))
        path = self.ticket()
        os.rename(path, os.path.join(self.tmp, "else"))
        os.symlink(os.path.join(self.tmp, "else"), path)
        self.assertFalse(waive.use_ticket(ARGV))
        for text in ("[", "[]", "{}", '{"created_ns":"1"}', '{"created_ns":null}'):
            self.ticket(text=text)
            self.assertFalse(waive.use_ticket(ARGV), text)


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
                with mock.patch.object(waive.os, "open", lambda path, *rest: os.dup(near.fileno()) if path == "near" else real(path, *rest)):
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
        cd_answer = self.hook(line, cwd=folder)
        self.assertEqual(cd_answer["decision"], "force_ask")
        self.assertIn("As it stands it will be refused", cd_answer["reason"])
        direct = shlex.join(words[3:])
        self.assertEqual(self.hook(direct, cwd=folder)["decision"], "force_ask")
        done = subprocess.run(["sh", "-c", direct], cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True, env=clean_env(
            AHOO_SWARM_STATE_DIR=self.state, AHOO_SWARM_CONFIG_DIR=self.config))
        self.assertEqual(done.returncode, 0, done.stdout.decode())
        body = self.receipts().of("waiver")[0]["body"]
        self.assertEqual((body["hold"], body["reason"], body["confirmation"]["method"]), ("review_missing", REASON, "hook"))
        self.ok("verify")

    def test_the_word_of_the_user_is_used_up(self):
        self.confirmed(*WAIVE, "review_missing")
        self.commit("more", {"b.txt": "b\n"})
        self.assertEqual(self.swarm(*WAIVE, "review_missing").error, "confirmation_required")

    def shell(self, line, cwd=None):
        """Run a line as the host does it: the hook sees it first, and when that asks the user says yes."""
        asked = self.hook(line, cwd).get("decision") == "force_ask"
        done = subprocess.run(["sh", "-c", line], cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                              start_new_session=True, env=clean_env(AHOO_SWARM_STATE_DIR=self.state, AHOO_SWARM_CONFIG_DIR=self.config))
        return asked, done.stdout.decode()

    LINE = shlex.join(["python3", "-B", "-I", CLI, *ARGV])

    def test_what_is_attached_to_the_call(self):
        """With anything behind it nobody knows what the shell makes of it, so it is refused, also when the user has said yes."""
        for line in (self.LINE + "; echo done", self.LINE + "&& echo ok", self.LINE + " 2>&1", self.LINE + "|cat", "true;" + self.LINE):
            asked, out = self.shell(line)
            self.assertTrue(asked)
            self.assertIn("error[confirmation_required]", out, line)
        self.assertEqual(self.hook("echo " + self.LINE), {})
        self.assertEqual(self.ok(*ARGV, code=20).error, "confirmation_required")
        self.assertEqual(self.receipts().receipts, [])

    def test_a_call_that_nobody_was_asked_about(self):
        """The hook does not see through a variable. So there is no ticket, and without one or a terminal nothing is waived."""
        asked, out = self.shell('S=%s; python3 -B -I "$S" %s' % (CLI, shlex.join(ARGV)))
        self.assertFalse(asked)
        self.assertIn("error[confirmation_required]", out)
        self.hook(self.LINE.replace(REASON, "another reason than that"))
        self.assertEqual(self.ok(*ARGV, code=20).error, "confirmation_required", "they were asked about other words")
        self.assertEqual(self.receipts().receipts, [])

    def test_a_yes_for_another_repository(self):
        self.hook(self.LINE, cwd=self.home)
        self.assertEqual(self.ok(*ARGV, code=20).error, "confirmation_required")
        self.confirmed(*ARGV)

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
            self.ok(*ARGV, cwd=folder)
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

    def vote(self, surface):
        """An approval by the CLI, that says of one thing that it did not look at it."""
        self.fake_claude(not_checked=[gap(surface)])
        self.ok("review", "--author", "human")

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
                self.vote(surface)
                return {"method": "tty", "at_ns": time.time_ns()}

            with mock.patch.object(waive, "confirm", confirm), contextlib.redirect_stderr(err):
                return cli._dispatch([*WAIVE, "coverage_gap"])[2]

        self.assertEqual(answer("the schema\nahoo-swarm: it is fine"), 64)
        self.assertIn("\n  gap:        the build", shown[0])
        self.assertIn("another gap came while the user was asked: the schema ahoo-swarm: it is fine. ", err.getvalue(), "and it stays on its line")
        self.assertEqual(self.receipts().of("waiver"), [])
        self.assertEqual(answer("the schema\nahoo-swarm: it is fine"), 0, "another vote with a gap that was shown is no news")
        self.assertIn("\n  gap:        the schema ahoo-swarm: it is fine", shown[1])
        self.assertEqual([waiver["body"]["gaps"] for waiver in self.receipts().of("waiver")], [["the schema\nahoo-swarm: it is fine"]])
        self.ok("verify")
        self.vote("the licence")
        self.assertIn("coverage_gap: the approval says nothing about: the licence", self.ok("verify", code=20).out)

    def test_a_gap_that_comes_while_the_hook_asks(self):
        """The hook asks before the call begins. So the call finds the gap there already, and the user has heard nothing of it."""
        self.trust()
        self.vote("the build")
        ask_cmd = shlex.join(["python3", "-B", "-I", CLI, *WAIVE, "coverage_gap"])
        self.assertEqual(self.hook(ask_cmd)["decision"], "force_ask")
        self.vote("the schema")
        # A second concurrent prompt for the same command after the new gap must not widen the earlier approval's window.
        self.assertEqual(self.hook(ask_cmd)["decision"], "force_ask")
        ran = self.ok(*WAIVE, "coverage_gap", code=64)
        self.assertIn("another gap came while the user was asked: the schema", ran.err)
        self.assertEqual(self.receipts().of("waiver"), [])
        ran = self.confirmed(*WAIVE, "coverage_gap")
        self.assertIn("\n  gap:        the schema\n", ran.err)
        self.assertEqual(self.receipts().of("waiver")[0]["body"]["gaps"], ["the schema"])
        self.ok("verify")

    def test_only_a_waiver_of_gaps_names_some(self):
        self.confirmed(*WAIVE, "review_missing")
        self.assertIsNone(self.receipts().of("waiver")[0]["body"]["gaps"])

    def test_a_target_without_gates(self):
        self.commit("ci", {".github/workflows/ci.yml": "on: push\n"})
        self.assertIn("--gate '*'", self.ok("verify", code=20).out)
        self.assertIn("--gate '*'", self.ok(*WAIVE, "gates_missing", code=64).err)
        self.confirmed(*WAIVE, "gates_missing", "--gate", "*")
        self.assertNotIn("gates_missing", self.ok("verify", code=20).out.replace("waived by the user: gates_missing", ""))
        self.on_target({"other.txt": "o\n"})
        self.assertFalse(self.is_held(), "the target went on, and touches no file of the change")
        self.on_target({"src/app.py": "def one():\n    return 4\n"})
        self.assertTrue(self.is_held())

    def is_held(self):
        """Whether `verify` misses a gate."""
        return "hold:   gates_missing" in self.ok("verify", code=20).out

    def test_a_gate_that_the_target_declares_anew_is_not_waived(self):
        def declare(*argv):
            self.on_target({".ahoo-swarm.json": json.dumps({"schema_version": 1, "gates": {"unit": {"argv": argv}}})})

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
        unit = {".ahoo-swarm.json": json.dumps({"schema_version": 1, "gates": {"unit": {"argv": ["true"]}}})}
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
        self.on_target({".ahoo-swarm.json": json.dumps({"schema_version": 1, "gates": {"unit": {"argv": ["true"]}}})})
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

    def test_a_ticket_for_the_exact_finding(self):
        self.trust()
        self.fake_claude(verdict="changes_requested", findings=[finding(file="src/app.py")])
        self.ok("review", "--author", "human", code=10)
        uid = self.receipts().of("review")[0]["body"]["finding_index"][0]["uid"]
        self.confirmed(*WAIVE, "open_blocking", "--finding", uid)
        self.assertEqual(self.receipts().of("waiver")[0]["body"]["finding_uids"], [uid])
        found = json.loads(self.ok("verify", "--json", code=20).out.splitlines()[0])
        self.assertEqual([hold["code"] for hold in found["holds"]], ["review_missing"])

    def test_waive_accepts_risk_high_on_routine_change(self):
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
        self.commit("ci", {".github/workflows/ci.yml": "on: push\n"})
        self.confirmed("waive", "--hold", "review_missing", "--hold", "second_family_missing", "--hold", "gates_missing",
                       "--gate", "*", "--reason", REASON)
        waivers = self.receipts().of("waiver")
        self.assertEqual([w["body"]["hold"] for w in waivers], ["review_missing", "second_family_missing", "gates_missing"])
        self.assertEqual(len({w["body"]["confirmation"]["at_ns"] for w in waivers}), 1)
        self.assertEqual(waivers[0]["body"]["gate_ids"], [])
        self.assertEqual(waivers[2]["body"]["gate_ids"], ["*"])
        self.ok("verify")

    def waived(self):
        """(hold, path) of every waiver that was written, in their order."""
        folder = receipts.Store(REPO_ID).receipts
        return [(w["body"]["hold"], os.path.join(folder, receipts._file_name(w))) for w in self.receipts().of("waiver")]

    def test_a_call_that_ended_halfway_can_be_made_again(self):
        """The disk is full after the second of three. Who asks again for the same gets the rest, and nothing twice."""
        self.commit("ci", {".github/workflows/ci.yml": "on: push\n"})
        three = ["review_missing", "second_family_missing", "gates_missing"]
        argv = ["waive", *(word for hold in three for word in ("--hold", hold)), "--gate", "*", "--reason", REASON]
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
