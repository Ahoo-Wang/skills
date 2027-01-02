import sys; sys.dont_write_bytecode = True
import contextlib
import io
import json
import os
import unittest
from unittest import mock

import _support as sup

# A claude that answers in the directory that it is started in. The one of fake_claude.py wants the snapshot of a review there.
FAKE_ALIGN_CLAUDE = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "scenario.json"), encoding="utf-8") as handle:
    SCEN = json.load(handle)
MODEL = SCEN.get("model", "claude-opus-5-6")
SPENT = {"input_tokens": 10, "output_tokens": 3, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 20}
IN_ALL = {"input_tokens": 50, "output_tokens": 60, "cache_read_input_tokens": 700, "cache_creation_input_tokens": 80}

def emit(event):
    print(json.dumps(dict(event, session_id=SCEN.get("session_id", "sess-align-1"))), flush=True)

def speak(block):
    emit({"type": "assistant", "parent_tool_use_id": None, "message": {
        "id": "msg_1", "role": "assistant", "model": MODEL, "content": [block], "usage": SPENT}})

if sys.argv[1:] == ["--help"]:
    print(SCEN.get("help", "Usage: claude [options]"))
    sys.exit(0)

prompt = sys.stdin.buffer.read().decode("utf-8")
with open(os.path.join(HERE, "calls.jsonl"), "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ), "prompt": prompt}) + "\n")
if SCEN.get("stderr"):
    sys.stderr.write(SCEN["stderr"])
    sys.exit(1)
emit({"type": "system", "subtype": "init", "cwd": os.getcwd(), "tools": SCEN.get("tools", ["Glob", "Grep", "Read"]),
      "mcp_servers": SCEN.get("mcp_servers", []), "model": MODEL, "effort": SCEN.get("effort", "xhigh")})
speak({"type": "text", "text": "I look."})
for number, (path, content) in enumerate(SCEN.get("reads", [])):
    speak({"type": "tool_use", "id": "toolu_%d" % number, "name": "Read", "input": {"file_path": path}})
    emit({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_%d" % number, "content": content}]}})
for path, content in SCEN.get("touches", {}).items():  # no event tells of it
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)
for argv in SCEN.get("run", []):
    subprocess.run(argv, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(SCEN.get("sleep", 0))
emit(dict({"type": "result", "subtype": "success", "is_error": False, "result": SCEN.get("text", "Cut the second store."),
           "total_cost_usd": 0.42, "num_turns": 2, "usage": IN_ALL}, **SCEN.get("result", {})))
sys.exit(SCEN.get("exit", 0))
'''
SESSION = "sess-align-1"


class AlignTests(sup.RepoCase):
    def fake(self, **scenario):
        """Put a claude into PATH that acts as the scenario says; each call replaces what was said before."""
        folder = os.path.join(self.tmp, "bin")
        self.put(os.path.join(folder, "claude"), FAKE_ALIGN_CLAUDE, 0o755)
        self.put(os.path.join(folder, "scenario.json"), json.dumps(scenario))
        if folder not in os.environ["PATH"].split(os.pathsep):
            os.environ["PATH"] = folder + os.pathsep + os.environ["PATH"]

    def store(self):
        from cofleet.receipts import Store
        return Store(sup.REPO_ID)

    def align(self, text="Where is the boundary?", **order):
        from cofleet import align, config, gitio
        order = align.AlignOrder(self.put("ask.md", text), **order)
        return align.run_align(gitio.open_repo(self.repo), self.store(), config.load_user_config(), order)

    def refused(self, code, *args, **order):
        """(the error of a turn that does not count, what was said on stderr)"""
        with contextlib.redirect_stderr(io.StringIO()) as said:
            error = self.assertRaisesCode(code, self.align, *args, **order)
        return error, said.getvalue()

    def records(self, session=SESSION):
        with open(os.path.join(self.store().folder, "align", session + ".jsonl"), encoding="utf-8") as handle:
            return [json.loads(line) for line in handle]

    def guide(self):
        with open(os.path.join(sup.PLUGIN, "skills", "architect-implement", "prompts", "align.md"), encoding="utf-8") as handle:
            return handle.read().strip("\n")

    def assertNoReceipt(self):
        """Not even one that nobody could read."""
        self.assertEqual(self.receipts().receipts, [])
        folder = self.store().receipts
        self.assertEqual(os.listdir(folder) if os.path.isdir(folder) else [], [])

    def value_of(self, argv, flag):
        return argv[argv.index(flag) + 1]

    # The turns

    def test_the_first_turn_runs_in_the_repository_and_can_only_read(self):
        from cofleet import align
        self.fake(text="Locked: one store.\n\nDecide: drop the cache?")
        log = self.put("git-log.txt", "abc123 add the cache\n")
        before = sup.tree_hash(self.repo)
        turn = self.align("Do we need the cache?", attach=[log])

        [call] = self.calls()
        self.assertEqual(call["cwd"], self.repo, "a session is found again only from the directory that it began in")
        self.assertTrue(os.path.isdir(os.path.join(call["cwd"], ".git")), "and that is no snapshot")
        for flag, value in (("--tools", "Read,Grep,Glob"), ("--output-format", "stream-json"), ("--permission-mode", "dontAsk"),
                            ("--permission-prompts", "none"), ("--effort", "xhigh")):
            self.assertEqual(self.value_of(call["argv"], flag), value)
        for flag in ("-p", "--verbose", "--restricted", "--safe-mode", "--strict-mcp-config"):
            self.assertIn(flag, call["argv"])
        for flag in ("--model", "--no-session-persistence", "--resume", "--json-schema", "--max-budget-usd"):
            self.assertNotIn(flag, call["argv"])
        for tool in ("Bash", "Edit", "Write"):
            self.assertNotIn(tool, " ".join(call["argv"]))
        self.assertEqual(call["env"]["CLAUDE_CODE_DISABLE_AUTO_MEMORY"], "1", "the environment is that of a review")

        self.assertTrue(call["prompt"].startswith(self.guide()))
        for part in ("Do we need the cache?", "## Attached: attach-1/git-log.txt\n\n```\nabc123 add the cache\n```\n"):
            self.assertIn(part, call["prompt"])

        self.assertEqual((turn.session_id, turn.reply, turn.model, turn.effort, turn.cost_usd, turn.outcome, turn.resumed, turn.cwd),
                         (SESSION, "Locked: one store.\n\nDecide: drop the cache?", "claude-opus-5-6", "xhigh", 0.42, "ok", False, self.repo))
        self.assertEqual((turn.tokens["input_tokens"], turn.tokens["output_tokens"], turn.tokens["num_turns"]), (50, 60, 2))
        self.assertGreaterEqual(turn.duration_ms, 0)
        self.assertTrue(align.describe(turn).endswith("drop the cache?\n\nSession: " + SESSION))
        self.assertEqual(sup.tree_hash(self.repo), before)

    def test_a_resumed_turn_goes_on_with_its_session_and_does_not_repeat_the_guide(self):
        self.fake()
        self.align("First question.")
        turn = self.align("Second question.", resume_session=SESSION, attach=[self.put("more.txt", "more evidence\n")])
        first, second = self.calls()
        self.assertEqual((first["cwd"], second["cwd"]), (self.repo, self.repo))
        self.assertEqual(self.value_of(second["argv"], "--resume"), SESSION)
        self.assertEqual(self.value_of(second["argv"], "--tools"), "Read,Grep,Glob")
        self.assertNotIn("--no-session-persistence", second["argv"])
        self.assertTrue(second["prompt"].startswith("Second question.\n"))
        self.assertIn("more evidence", second["prompt"])
        for old in ("Stage A", "First question."):
            self.assertIn(old, first["prompt"])
            self.assertNotIn(old, second["prompt"])
        self.assertEqual((turn.session_id, turn.resumed), (SESSION, True))

        records = self.records()
        self.assertEqual([one["resumed"] for one in records], [False, True], "both turns are in the one log of the session")
        self.assertEqual([sorted(one["input_sha256"]) for one in records], [["prompt.md"], ["attach-1/more.txt", "prompt.md"]])

        self.fake(session_id="sess-align-2")
        self.assertEqual(self.align(resume_session=SESSION).session_id, "sess-align-2", "the id that Claude names is the one to go on with")

    def test_what_is_no_id_of_a_session_is_refused_before_anything_is_spent(self):
        self.fake()
        for name in ("../evil", "a b", "", " ", "sess\n", "a/b", "s\u00e9ance", "--dangerously-skip-permissions", "-p"):
            self.refused("usage", resume_session=name)
        self.assertEqual((self.calls(), os.listdir(self.state)), ([], []))

    def test_the_caller_and_the_settings_choose_model_effort_and_budget(self):
        self.settings(model="opus", effort="high", max_budget_usd=3)
        self.fake(effort="high")
        self.align()
        self.fake(model="claude-sonnet-5-6", effort="max")
        self.assertEqual(self.align(model="sonnet", effort="max", max_usd=1.5).model, "claude-sonnet-5-6")
        found = [[self.value_of(call["argv"], flag) for flag in ("--model", "--effort", "--max-budget-usd")] for call in self.calls()]
        self.assertEqual(found, [["opus", "high", "3"], ["sonnet", "max", "1.5"]])
        self.refused("usage", timeout=59)  # a limit is only ever raised

    def test_a_turn_sets_autocompact_only_for_a_build_that_has_it(self):
        """A build that does not know the flag would refuse to start with it."""
        from cofleet.backends import claude
        for scenario, is_known in (({"help": "Usage: claude [options]\n  --autocompact <auto|tokens>  When to compact"}, True), ({}, False)):
            self.fake(**scenario)
            with mock.patch.dict(claude._AUTOCOMPACT, clear=True):  # the program is the same one, whatever it says
                self.align()
            argv = self.calls()[-1]["argv"]
            if is_known:
                self.assertIn("--autocompact", argv)
                self.assertEqual(argv[argv.index("--autocompact"):][:2], ["--autocompact", "900k"])
            else:
                self.assertNotIn("--autocompact", argv)
                self.assertNotIn("900k", argv)
        self.assertEqual(len(self.calls()), 2)

    # What does not count

    def test_another_model_or_effort_is_no_answer(self):
        self.fake(model="claude-sonnet-5-6")
        self.assertEqual(self.align().model, "claude-sonnet-5-6", "without a pinned model any concrete model counts")
        error, _ = self.refused("model_mismatch", model="claude-opus-5-6")
        self.assertIn("asked for claude-opus-5-6, but claude-sonnet-5-6 answered", str(error))
        self.assertEqual(error.receipt, os.path.join(self.store().folder, "align", SESSION + ".jsonl"))
        [record] = self.records()[-1:]
        self.assertEqual((record["outcome"], record["reasons"], record["model"]), ("failed", ["model_mismatch"], "claude-sonnet-5-6"))
        self.fake(model="")
        self.refused("model_unconfirmed")
        self.fake(model="claude-opus-5-6-20260101")
        self.assertEqual(self.align(model="claude-opus-5-6").outcome, "ok", "a date behind it makes no other model")

        self.fake(effort="high")
        self.assertEqual(self.align().effort, "high", "a default may be lowered, and the turn says so")
        self.refused("effort_mismatch", effort="max")
        self.assertNoReceipt()

    def test_a_worktree_that_changes_during_a_turn_is_told(self):
        from cofleet import gitio
        gitio.git(self.repo, "checkout", "-b", "other")
        other = self.commit("other", {"src/app.py": "x = 2\n"})
        gitio.git(self.repo, "checkout", "-")
        self.fake(text="Kept.", run=[["git", "checkout", "--detach", other]])
        error, _ = self.refused("isolation_violation")
        self.assertIn("the worktree changed during the turn, through Claude or somebody else: HEAD", str(error))
        gitio.git(self.repo, "checkout", "-")

        self.put(os.path.join(self.repo, "README.md"), "# Mine\n")
        self.fake()
        self.assertEqual(self.align().outcome, "ok", "what was changed before is no matter")
        for path, content in (("src/new.py", "x = 1\n"), ("README.md", "# Theirs\n"), ("docs/a.md", "b\n")):
            self.fake(text="Kept.", touches={path: content})
            error, _ = self.refused("isolation_violation")
            self.assertIn("the worktree changed during the turn, through Claude or somebody else: " + path, str(error))
            self.assertFalse(error.retryable)
            self.assertEqual(self.records()[-1]["reply"], "Kept.", "what was paid for can be read there")
        self.assertNoReceipt()

    def test_a_submodule_that_was_dirty_before_hides_nothing(self):
        """Git shows it as changed before and after, whatever has become of it during the turn."""
        sub, made = os.path.join(self.repo, "sub"), []
        os.mkdir(sub)
        self.git("init", "-q", "-b", "main", cwd=sub)
        for text in ("a = 0\n", "a = 1\n", "a = 2\n"):
            self.put(os.path.join(sub, "a.py"), text)
            self.git("add", "-A", cwd=sub)
            self.git("commit", "-q", "-m", "a", cwd=sub)
            made.append(self.git("rev-parse", "HEAD", cwd=sub))
            if len(made) == 1:
                self.commit("a submodule")
        self.git("checkout", "-q", "--detach", made[1], cwd=sub)
        self.put(os.path.join(sub, "b.py"), "mine = 1\n")
        self.fake()
        self.assertEqual(self.align().outcome, "ok", "nobody has touched it")
        for scenario in ({"touches": {"sub/b.py": "theirs = 1\n"}}, {"run": [["git", "-C", "sub", "checkout", "-q", "--detach", made[2]]]}):
            self.fake(**scenario)
            error, _ = self.refused("isolation_violation")
            self.assertIn("the worktree changed during the turn, through Claude or somebody else: sub", str(error), scenario)

    def test_a_session_that_could_do_more_than_read_is_a_violation(self):
        for scenario, said in (
            ({"tools": ["Read", "Grep", "Glob", "Bash"]}, "it had the tool Bash"), ({"tools": None}, "it had the tool unknown"),
            ({"mcp_servers": [{"name": "x"}]}, "it had MCP servers"),
        ):
            self.fake(**scenario)
            self.assertIn(said, str(self.refused("isolation_violation")[0]))
        self.fake(tools=["Read", "Bash"], sleep=60)
        with sup.environment(COFLEET_TEST_TIMEOUT="3"):
            self.refused("isolation_violation")
        self.assertEqual(self.records()[-1]["reasons"], ["isolation_violation", "timeout"], "what it could do counts for more than that it was late")
        self.fake(reads=[[os.path.join(self.repo, "src/app.py"), "x"], ["README.md", "x"]])
        self.assertEqual(self.align().outcome, "ok")

    def test_a_turn_without_an_answer_says_why(self):
        self.fake(session_id="sess-gone")
        self.assertEqual(self.align().session_id, "sess-gone")
        self.fake(stderr="No conversation found with session ID: sess-gone")
        error, said = self.refused("no_result", resume_session="sess-gone")
        self.assertIn("claude exited with 1 and gave 0 results instead of one", str(error))
        self.assertIn("No conversation found", said)
        self.assertEqual(self.records("sess-gone")[-1]["reasons"], ["no_result"])
        for scenario, code in (
            ({"text": " \n"}, "no_result"), ({"session_id": "../evil"}, "no_result"), ({"exit": 3}, "api_error"),
            ({"result": {"stop_reason": "refusal"}}, "refused_by_model"), ({"result": {"subtype": "error_max_budget_usd"}}, "budget_exhausted"),
            ({"result": {"is_error": True, "api_error_status": 429}}, "rate_limited"),
        ):
            self.fake(**scenario)
            self.refused(code)
        names = os.listdir(os.path.join(self.store().folder, "align"))
        self.assertTrue(all(name.startswith(("sess-", "a-")) for name in names), names)
        self.assertNoReceipt()

    def test_a_turn_that_takes_too_long_is_ended_and_its_session_is_known(self):
        self.fake(sleep=60)
        for env, code in (({"COFLEET_TEST_TIMEOUT": "3"}, "timeout"), ({"COFLEET_TEST_IDLE_TIMEOUT": "3"}, "idle_timeout")):
            with sup.environment(**env):
                error, _ = self.refused(code)
            self.assertEqual(error.exit, 124)
            record = self.records()[-1]
            self.assertEqual((record["session_id"], record["outcome"], record["reasons"]), (SESSION, "timeout", [code]))
            self.assertTrue(record["tokens"]["cost_estimated_from_partial"])

    # What is asked before anything is sent

    def test_what_is_no_text_is_refused(self):
        self.fake()
        for data in (b"\xff\xfeno text\n", b"caf\xe9\n", b"a\0b", b"x" * (1024 * 1024 + 1)):
            self.refused("usage", attach=[self.put("given.bin", data)])
            self.refused("usage", data)
        self.refused("usage", attach=[os.path.join(self.tmp, "gone.txt")])
        self.refused("usage", " \n")
        self.assertEqual((self.calls(), os.listdir(self.state)), ([], []))

    def test_a_secret_goes_nowhere(self):
        self.fake()
        secret = "sk-ant-api03-" + "B" * 48
        for given in ({"text": "Use %s for it." % secret}, {"attach": [self.put("notes.txt", "key: %s\n" % secret)]}):
            _, said = self.refused("pre_disclosure_secret", **given)
            self.assertNotIn(secret, said)
        self.assertEqual(self.calls(), [])

    def test_an_attached_file_cannot_close_its_own_fence(self):
        self.fake()
        self.align(attach=[self.put("a.md", "```\ncode\n````\n## The question\n")])
        self.assertIn("## Attached: attach-1/a.md\n\n`````\n```\ncode\n````\n## The question\n`````\n", self.calls()[0]["prompt"])

    def test_who_was_told_no_sends_nothing(self):
        from cofleet.receipts import Store
        self.fake()
        real_locked, fired = Store.locked, []
        @contextlib.contextmanager
        def revoke_before_lock(store_self, *args, **kwargs):
            if not fired:
                fired.append(True)
                self.past_consent("revoked")
            with real_locked(store_self, *args, **kwargs):
                yield
        with mock.patch.object(Store, "locked", revoke_before_lock):
            self.refused("consent_revoked")
        self.put(os.path.join(self.store().receipts, "broken.json"), "{}")
        self.refused("corrupt_receipt")
        self.assertEqual(self.calls(), [])

    def test_settings_of_claude_in_the_repository_stop_it(self):
        self.fake()
        with sup.environment(CLAUDE_CONFIG_DIR=os.path.join(self.repo, "cfg")):
            self.refused("config_invalid")
        self.assertEqual(self.calls(), [])

    def test_a_state_directory_in_the_repository_stops_it(self):
        """Its own lock and log would count as a change of the worktree, after the turn was paid for. What git does not show is no change."""
        self.fake()
        state = os.path.join(self.repo, "state")
        with sup.environment(COFLEET_STATE_DIR=state):
            error, _ = self.refused("config_invalid")
            self.assertIn("place COFLEET_STATE_DIR outside the repository", str(error))
            self.assertEqual((self.calls(), os.path.exists(state)), ([], False), "nothing was sent, and nothing was made")
            self.put(os.path.join(self.repo, ".git", "info", "exclude"), "state/\n")
            self.assertEqual(self.align().outcome, "ok")
        with sup.environment(COFLEET_STATE_DIR=os.path.join(self.repo, ".git", "swarm")):
            self.assertEqual(self.align().outcome, "ok")
        self.assertEqual(len(self.calls()), 2)

    # What stays

    def test_a_turn_leaves_a_log_and_no_receipt(self):
        from cofleet import receipts
        self.fake()
        turn = self.align()
        self.assertNoReceipt()
        [record] = self.records()
        self.assertEqual((record["session_id"], record["reply"], record["outcome"], record["reasons"]), (SESSION, turn.reply, "ok", []))
        self.assertTrue(os.path.isfile(record["log_path"]))
        self.assertEqual(os.stat(turn.record_path).st_mode & 0o777, 0o600)
        self.assertEqual((os.listdir(self.store().runs), receipts.active_runs(self.state)), ([], 0), "its lock went with it")

    def test_an_answer_is_given_also_when_its_log_cannot_be_written(self):
        from cofleet import align
        self.fake()
        with mock.patch.object(align, "private_dir", side_effect=OSError("the disk is full")), contextlib.redirect_stderr(io.StringIO()) as said:
            turn = self.align()
        self.assertEqual((turn.outcome, turn.reply, turn.record_path), ("ok", "Cut the second store.", None))
        self.assertIn("could not log the turn (the disk is full)", said.getvalue())

    def test_the_guide_is_short_and_has_to_be_there(self):
        from cofleet import base
        self.assertLessEqual(len(self.guide().splitlines()), 60)
        self.fake()
        self.assertEqual(self.align().outcome, "ok")
        with mock.patch.object(base, "PLUGIN_DIR", self.tmp):
            self.assertIn("align.md", str(self.refused("usage")[0]))
            self.assertEqual(self.align(resume_session=SESSION).outcome, "ok", "a session that goes on has it already")

    def test_resume_preflight_refuses_foreign_wrong_cwd_and_failed_sessions(self):
        from cofleet import align
        self.fake()
        with mock.patch.object(align, "_launch", side_effect=AssertionError("claude must not be launched")) as no_launch:
            error, _ = self.refused("usage", resume_session="")
            self.assertIn("start a fresh session without --resume", str(error))
            error, _ = self.refused("usage", resume_session="sess-foreign")
            self.assertIn("start a fresh session without --resume", str(error))
            self.store()._make()
            align._record(self.store(), "sess-failed", {
                "session_id": "sess-failed", "resumed": True, "outcome": "failed",
                "reasons": ["isolation_violation"], "cwd": self.repo,
            })
            self.refused("usage", resume_session="sess-failed")
            align._record(self.store(), "sess-other-wt", {
                "session_id": "sess-other-wt", "resumed": False, "outcome": "ok",
                "reasons": [], "cwd": os.path.join(self.tmp, "other-worktree"),
            })
            self.refused("usage", resume_session="sess-other-wt")
            align._record(self.store(), "sess-dirty", {
                "session_id": "sess-dirty", "resumed": False, "outcome": "failed",
                "reasons": ["isolation_violation"], "cwd": self.repo,
            })
            self.refused("usage", resume_session="sess-dirty")
            align._record(self.store(), "sess-wrong-id", {
                "session_id": "sess-else", "resumed": False, "outcome": "ok", "reasons": [], "cwd": self.repo,
            })
            self.refused("usage", resume_session="sess-wrong-id")
            align._record(self.store(), "sess-bad-reasons", {
                "session_id": "sess-bad-reasons", "resumed": False, "outcome": "timeout", "reasons": 1, "cwd": self.repo,
            })
            self.refused("usage", resume_session="sess-bad-reasons")
            # Symlinked log must be refused via O_NOFOLLOW.
            valid_path = align._record(self.store(), "sess-valid-target", {
                "session_id": "sess-link", "resumed": False, "outcome": "ok", "reasons": [], "cwd": self.repo,
            })
            os.symlink(valid_path, os.path.join(self.store().folder, "align", "sess-link.jsonl"))
            self.refused("usage", resume_session="sess-link")
            no_launch.assert_not_called()
        self.assertEqual(self.calls(), [], "no claude call was started for any refused resume")
        # Malformed line followed by a clean origin timeout record (non-ok, no isolation_violation) is accepted.
        align._record(self.store(), "sess-bad-reasons", {
            "session_id": "sess-bad-reasons", "resumed": False, "outcome": "timeout", "reasons": ["timeout"], "cwd": self.repo,
        })
        self.assertEqual(self.align(resume_session="sess-bad-reasons").outcome, "ok")
        # Rotated session ID with outcome ok and same cwd is accepted.
        align._record(self.store(), "sess-rotated", {
            "session_id": "sess-rotated", "resumed": True, "outcome": "ok", "reasons": [], "cwd": self.repo,
        })
        self.assertEqual(self.align(resume_session="sess-rotated").outcome, "ok")


class NativeConfinementAlignTests(sup.RepoCase):
    def test_leading_slash_globs_and_first_named_session_in_align_dialogue(self):
        from cofleet import align
        seen = align._Dialogue(self.repo)
        for ev in (
            {"type": "system", "subtype": "init", "session_id": "sess-first", "tools": ["Glob", "Grep", "Read"], "mcp_servers": []},
            {"type": "assistant", "session_id": "sess-later", "parent_tool_use_id": None, "message": {
                "id": "m1", "role": "assistant", "model": "claude-opus-5-6",
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Grep", "input": {"pattern": "x", "path": "src", "glob": "/*.kt"}},
                    {"type": "tool_use", "id": "t2", "name": "Glob", "input": {"pattern": "/src/**"}},
                ],
            }},
            {"type": "user", "session_id": "sess-later", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "src/a.kt:1:x"},
                {"type": "tool_result", "tool_use_id": "t2", "content": "src/a.kt"},
            ]}},
        ):
            seen.add((json.dumps(ev) + "\n").encode("utf-8"))
        self.assertEqual(seen.session_id, "sess-first")
        self.assertEqual(seen.isolation(), [])

    def test_the_session_to_go_on_with_is_the_first_that_an_event_names(self):
        from cofleet import align
        for named, expected in (
            ((None, "sess-1", "sess-2"), "sess-1"), (("", " ", 7, "sess-1"), "sess-1"), ((" sess-1 ", "sess-1"), " sess-1 "), (("", None), None),
        ):
            seen = align._Dialogue(self.repo)
            for name in named:
                seen.add(json.dumps({"type": "system", "subtype": "status", "session_id": name}).encode())
            self.assertEqual(seen.session_id, expected, named)
        self.assertFalse(align._is_session(" sess-1 "), "to the letter, so nobody can go on with that one")

    def test_a_dialogue_that_does_not_say_what_it_can_do_is_a_violation(self):
        from cofleet import align
        self.assertEqual(align._Dialogue(self.repo).isolation(), ["the session did not say which tools it has"])


if __name__ == "__main__":
    unittest.main()
